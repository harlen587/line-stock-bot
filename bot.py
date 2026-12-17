#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LINE 股票查詢機器人

功能：查詢台股、美股、日股、韓股、陸股股價、K 線圖（日/週/月/年）、
新聞、台股三大法人買賣超、個股指標評分與大盤盤前/盤中/盤後短評。
所有文字回覆預設精簡在 50 字內（可用 MAX_REPLY_CHARS 環境變數調整）。

資料來源（皆為公開資料）：
- 即時報價/加權指數：台灣證交所 MIS（mis.twse.com.tw）
- 歷史 OHLC 與海外報價：Yahoo Finance chart API
- 三大法人：台灣證交所 T86（上市個股）與 BFI82U（全市場金額）
- 全市場日行情/漲跌家數/成交金額：證交所 OpenAPI STOCK_DAY_ALL、MI_INDEX
- 新聞：Google News RSS（zh-TW）

本機器人不下單、不提供投資建議；分析結論僅供參考，投資決定請自行判斷。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CHART_DIR = Path(os.environ.get("CHART_DIR", BASE_DIR / "charts"))
CACHE_DIR = Path(os.environ.get("CACHE_DIR", BASE_DIR / "cache"))
MAX_REPLY_CHARS = int(os.environ.get("MAX_REPLY_CHARS", "50"))
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", "1048576"))  # 1 MiB
CHART_RETENTION_DAYS = int(os.environ.get("CHART_RETENTION_DAYS", "3"))
INCLUDE_NEWS_URL = os.environ.get("INCLUDE_NEWS_URL", "0") == "1"
ALLOW_UNSIGNED_WEBHOOK = os.environ.get("ALLOW_UNSIGNED_WEBHOOK", "0") == "1"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "15"))

TAIPEI = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (compatible; LineStockBot/1.0)"}

NAME_TO_CODE = {
    "元大台灣50": "0050", "台灣50": "0050",
    "主動統一台股增長": "00981A", "統一台股增長": "00981A",
    "主動群益科技創新": "00992A", "群益科技創新": "00992A",
    "主動中信台灣收益": "00406A", "中信台灣收益": "00406A",
    "復華台灣科技優息": "00929", "台灣科技優息": "00929",
    "台積電": "2330", "鴻海": "2317", "聯發科": "2454",
    "元大高股息": "0056", "國泰永續高股息": "00878", "永續高股息": "00878",
    "群益台灣精選高息": "00919", "台灣精選高息": "00919",
    "長榮": "2603", "富邦金": "2881", "國泰金": "2882",
    "台達電": "2308", "廣達": "2382", "中華電": "2412",
}
CODE_TO_NAME = {
    "0050": "元大台灣50", "00981A": "主動統一台股增長", "00992A": "主動群益科技創新",
    "00406A": "主動中信台灣收益", "00929": "復華台灣科技優息", "2330": "台積電",
    "2317": "鴻海", "2454": "聯發科", "0056": "元大高股息",
    "00878": "國泰永續高股息", "00919": "群益台灣精選高息",
    "2603": "長榮", "2881": "富邦金", "2882": "國泰金",
    "2308": "台達電", "2382": "廣達", "2412": "中華電",
}

PERIOD_LABEL = {"day": "日K", "week": "週K", "month": "月K", "year": "年K"}
PERIOD_RANGE = {"day": "6mo", "week": "2y", "month": "5y", "year": "10y"}

_cache_lock = threading.Lock()
_chart_lock = threading.Lock()
_history_cache: dict = {}
_market_cache: dict = {}


# ---------------------------------------------------------------- utilities
def now_taipei() -> datetime:
    return datetime.now(TAIPEI)


def http_get(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    last_err = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - retry once, then surface
            last_err = exc
            time.sleep(0.4)
    raise RuntimeError(f"連線失敗（{type(last_err).__name__}）")


def http_get_json(url: str) -> dict:
    return json.loads(http_get(url).decode("utf-8", "replace"))


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + f".{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _cleanup_old_charts() -> None:
    if CHART_RETENTION_DAYS <= 0 or not CHART_DIR.exists():
        return
    cutoff = time.time() - CHART_RETENTION_DAYS * 86400
    for f in CHART_DIR.glob("*.png"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def fmt_num(x, digits=2):
    if x is None:
        return "無"
    if abs(x) >= 1000:
        return f"{x:,.{digits}f}"
    return f"{x:.{digits}f}"


def fmt_price(x):
    if x is None:
        return "無"
    if abs(x) >= 100:
        return f"{x:,.1f}".rstrip("0").rstrip(".")
    return f"{x:.2f}".rstrip("0").rstrip(".")


def fmt_signed(x, digits=2):
    if x is None:
        return "無"
    return f"{x:+,.{digits}f}"


def fmt_lots_short(x):
    """股數 -> 精簡張數（例：+1.2萬張、-520張）。"""
    if x is None:
        return "無"
    lots = x / 1000.0
    if abs(lots) >= 10000:
        return f"{lots / 10000:+.1f}萬張"
    return f"{lots:+,.0f}張"


def short_name(name: str, limit: int = 6) -> str:
    if not name:
        return ""
    return name if len(name) <= limit else name[:limit]


def clip_text(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    """確保回覆文字不超過上限；若含 URL 且啟用 INCLUDE_NEWS_URL 則放寬。"""
    t = (text or "").strip()
    if limit <= 0 or len(t) <= limit:
        return t
    return t[: max(1, limit - 1)].rstrip() + "…"


# ---------------------------------------------------------------- parsing
_CODE_RE = re.compile(r"(?<!\d)(\d{4,6}[A-Za-z]?)(?!\d)")
# 常見非美股大寫英文詞，避免一般對話誤判成美股查詢
_IGNORED_EN_WORDS = {
    "K", "OK", "HI", "NO", "YES", "ETF", "LINE", "APP", "API", "AI", "PC",
    "TW", "US", "JP", "KR", "CN", "MA", "RSI", "MACD", "NEWS", "HELP",
}


def extract_code(text: str):
    """從句子裡找台股代號或已知名稱；回傳 (code, name) 或 (None, None)。"""
    cleaned = re.sub(r"(?<=\d)[kK](?=線|$|\s)", " K", text)
    for name in sorted(NAME_TO_CODE, key=len, reverse=True):
        if name in cleaned:
            return NAME_TO_CODE[name], CODE_TO_NAME[NAME_TO_CODE[name]]
    m = _CODE_RE.search(cleaned)
    if m:
        code = m.group(1).upper()
        return code, CODE_TO_NAME.get(code, "")
    return None, None


MARKET_LABEL = {"TW": "台股", "US": "美股", "JP": "日股", "KR": "韓股", "CN": "陸股"}
MARKET_CURRENCY = {"TW": "TWD", "US": "USD", "JP": "JPY", "KR": "KRW", "CN": "CNY"}

OVERSEAS_NAMES = {
    "蘋果": ("US", "AAPL", "AAPL", "蘋果"), "微軟": ("US", "MSFT", "MSFT", "微軟"),
    "輝達": ("US", "NVDA", "NVDA", "輝達"), "英偉達": ("US", "NVDA", "NVDA", "輝達"),
    "特斯拉": ("US", "TSLA", "TSLA", "特斯拉"), "亞馬遜": ("US", "AMZN", "AMZN", "亞馬遜"),
    "谷歌": ("US", "GOOGL", "GOOGL", "谷歌"), "臉書": ("US", "META", "META", "Meta"),
    "波克夏": ("US", "BRK.B", "BRK-B", "波克夏"), "超微": ("US", "AMD", "AMD", "超微"),
    "博通": ("US", "AVGO", "AVGO", "博通"), "奈飛": ("US", "NFLX", "NFLX", "Netflix"),
    "迪士尼": ("US", "DIS", "DIS", "迪士尼"), "摩根大通": ("US", "JPM", "JPM", "摩根大通"),
    "台積電ADR": ("US", "TSM", "TSM", "台積電ADR"),
    "豐田": ("JP", "7203", "7203.T", "豐田"), "トヨタ": ("JP", "7203", "7203.T", "豐田"),
    "索尼": ("JP", "6758", "6758.T", "索尼"), "ソニー": ("JP", "6758", "6758.T", "索尼"),
    "任天堂": ("JP", "7974", "7974.T", "任天堂"), "軟銀": ("JP", "9984", "9984.T", "軟銀"),
    "本田": ("JP", "7267", "7267.T", "本田"), "日立": ("JP", "6501", "6501.T", "日立"),
    "優衣庫": ("JP", "9983", "9983.T", "迅銷"),
    "三星電子": ("KR", "005930", ["005930.KS", "005930.KQ"], "三星電子"),
    "SK海力士": ("KR", "000660", ["000660.KS", "000660.KQ"], "SK海力士"),
    "海力士": ("KR", "000660", ["000660.KS", "000660.KQ"], "SK海力士"),
    "現代汽車": ("KR", "005380", ["005380.KS", "005380.KQ"], "現代汽車"),
    "貴州茅台": ("CN", "600519", "600519.SS", "貴州茅台"),
    "茅台": ("CN", "600519", "600519.SS", "貴州茅台"),
    "平安銀行": ("CN", "000001", "000001.SZ", "平安銀行"),
    "寧德時代": ("CN", "300750", "300750.SZ", "寧德時代"),
    "比亞迪": ("CN", "002594", "002594.SZ", "比亞迪"),
    "中芯國際": ("CN", "688981", "688981.SS", "中芯國際"),
    "工商銀行": ("CN", "601398", "601398.SS", "工商銀行"),
    "招商銀行": ("CN", "600036", "600036.SS", "招商銀行"),
    "中國平安": ("CN", "601318", "601318.SS", "中國平安"),
    "五糧液": ("CN", "000858", "000858.SZ", "五糧液"),
    "京東方": ("CN", "000725", "000725.SZ", "京東方"),
}
KNOWN_US_TICKERS = {
    "AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "GOOG", "META",
    "AMD", "AVGO", "NFLX", "DIS", "JPM", "TSM", "SPY", "QQQ", "VOO",
    "BRK", "INTC", "MU", "ARM", "PLTR", "COIN", "MSTR",
}


def _sym(market, code, symbol, name="", fallbacks=None):
    symbols = symbol if isinstance(symbol, list) else [symbol]
    return {"market": market, "code": code, "symbols": symbols,
            "name": name, "fallbacks": fallbacks or []}


def cn_suffix(code: str):
    if code[:3] in ("600", "601", "603", "605", "688", "689", "900"):
        return ".SS"
    if code[:3] in ("000", "001", "002", "003", "200", "300", "301"):
        return ".SZ"
    if code.startswith(("4", "8")) or code.startswith("920"):
        return ".BJ"
    return None


def overseas_fallbacks(code: str) -> list:
    out = []
    if re.fullmatch(r"\d{4}", code):
        out.append(_sym("JP", code, f"{code}.T"))
    elif re.fullmatch(r"\d{6}", code):
        suffix = cn_suffix(code)
        if suffix:
            out.append(_sym("CN", code, code + suffix))
        out.append(_sym("KR", code, [f"{code}.KS", f"{code}.KQ"]))
    return out


_SUFFIX_MARKET = {"TW": "TW", "TWO": "TW", "T": "JP", "KS": "KR", "KQ": "KR",
                  "SS": "CN", "SZ": "CN", "BJ": "CN"}
_MARKET_PREFIX = [("美股", "US"), ("美國", "US"), ("日股", "JP"), ("日本", "JP"),
                  ("韓股", "KR"), ("韓國", "KR"), ("陸股", "CN"), ("A股", "CN"),
                  ("中國", "CN"), ("大陸", "CN"), ("台股", "TW"), ("台灣", "TW")]


def parse_symbol(text: str):
    t = text or ""
    # 1) 明確 Yahoo 後綴
    m = re.search(r"(?<![A-Za-z0-9])([A-Za-z0-9]{1,10})\.(TW|TWO|T|KS|KQ|SS|SZ|BJ)(?![A-Za-z])", t)
    if m:
        base, suffix = m.group(1).upper(), m.group(2)
        market = _SUFFIX_MARKET[suffix]
        name = CODE_TO_NAME.get(base, "") if market == "TW" else ""
        return _sym(market, base, f"{base}.{suffix}", name)
    # 2) 美股含點/斜線代號
    m = re.search(r"(?<![A-Za-z])([A-Za-z]{1,5})[./]([A-Za-z])(?![A-Za-z])", t)
    if m:
        disp = f"{m.group(1).upper()}.{m.group(2).upper()}"
        return _sym("US", disp, disp.replace(".", "-"))
    # 3) 市場前綴
    for word, market in _MARKET_PREFIX:
        if word not in t:
            continue
        rest = t.replace(word, " ")
        for name in sorted(OVERSEAS_NAMES, key=len, reverse=True):
            if OVERSEAS_NAMES[name][0] == market and name in rest:
                mk, code, symbol, zh = OVERSEAS_NAMES[name]
                return _sym(mk, code, symbol, zh)
        if market == "US":
            m = re.search(r"(?<![A-Za-z])([A-Za-z]{1,5})(?![A-Za-z])", rest)
            if m and m.group(1).upper() not in _IGNORED_EN_WORDS:
                code = m.group(1).upper()
                return _sym("US", code, code)
        elif market == "JP":
            m = re.search(r"(?<!\d)(\d{4,5})(?!\d)", rest)
            if m:
                return _sym("JP", m.group(1), f"{m.group(1)}.T")
        elif market == "KR":
            m = re.search(r"(?<!\d)(\d{6})(?!\d)", rest)
            if m:
                code = m.group(1)
                return _sym("KR", code, [f"{code}.KS", f"{code}.KQ"])
        elif market == "CN":
            m = re.search(r"(?<!\d)(\d{6})(?!\d)", rest)
            if m:
                code = m.group(1)
                suffix = cn_suffix(code) or ".SS"
                return _sym("CN", code, code + suffix)
        else:
            code, name = extract_code(rest)
            if code:
                return _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name)
        break
    # 4) 海外公司名稱
    for name in sorted(OVERSEAS_NAMES, key=len, reverse=True):
        if name in t:
            mk, code, symbol, zh = OVERSEAS_NAMES[name]
            return _sym(mk, code, symbol, zh)
    # 5) 台股名稱/代號（優先）
    code, name = extract_code(t)
    if code:
        return _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name,
                    fallbacks=[] if name else overseas_fallbacks(code))
    # 6) 美股字母代號（排除常見非股票詞）
    for tok in re.findall(r"(?<![A-Za-z])([A-Za-z]{1,5})(?![A-Za-z])", t):
        up = tok.upper()
        if up in _IGNORED_EN_WORDS:
            continue
        if tok.isupper() or up in KNOWN_US_TICKERS:
            return _sym("US", up, up)
    return None


MARKET_SESSIONS = {"盤前": "pre", "盤中": "intra", "盤後": "post"}
SESSION_LABEL = {"pre": "盤前", "intra": "盤中", "post": "盤後"}


def parse_command(text: str) -> dict:
    t = (text or "").strip()
    low = t.lower()
    if low in ("help", "說明", "功能", "選單", "menu", "?", "？") or "怎麼用" in t:
        return {"action": "help", "code": None, "name": "", "period": None}
    m_ai = re.match(r"^(?:問\s*[aA][iI]|[aA][iI]|問)\s+(.+)$", t)
    if m_ai:
        q = m_ai.group(1).strip()
        return {"action": "ai", "code": None, "name": "", "period": None,
                "query": q, "sym": parse_symbol(q)}
    compact = re.sub(r"\s+", "", t)
    m = re.fullmatch(r"(盤前|盤中|盤後)(短評|分析|報告)?", compact)
    if m:
        return {"action": "market", "code": None, "name": "", "period": None,
                "session": MARKET_SESSIONS[m.group(1)]}
    if compact in ("分析師", "分析師短評", "市場分析", "大盤分析",
                   "今日短評", "市場短評", "大盤短評", "大盤"):
        return {"action": "market", "code": None, "name": "", "period": None,
                "session": "auto"}
    if "分析師" in t and not parse_symbol(t):
        return {"action": "market", "code": None, "name": "", "period": None,
                "session": "auto"}
    sym = parse_symbol(t)
    if not sym:
        return {"action": "unknown", "code": None, "name": "", "period": None}
    code, name = sym["code"], sym["name"]

    period = None
    if re.search(r"年\s*[kK線]|年線", t):
        period = "year"
    elif re.search(r"月\s*[kK線]|月線", t):
        period = "month"
    elif re.search(r"[週周]\s*[kK線]|[週周]線", t):
        period = "week"
    elif re.search(r"日\s*[kK線]|日線", t):
        period = "day"
    elif re.search(r"[kK]\s*線|走勢圖|線圖", t):
        period = "day"
    if period:
        return {"action": "chart", "code": code, "name": name, "period": period, "sym": sym}
    if "新聞" in t or "消息" in t:
        return {"action": "news", "code": code, "name": name, "period": None, "sym": sym}
    if "法人" in t or "籌碼" in t or "外資" in t or "投信" in t:
        return {"action": "institutional", "code": code, "name": name, "period": None, "sym": sym}
    if any(k in t for k in ("分析", "結論", "怎麼看", "看法", "評估", "多空")):
        return {"action": "analysis", "code": code, "name": name, "period": None, "sym": sym}
    if re.search(r"(?<![A-Za-z])[aA][iI](?![A-Za-z])", t):
        return {"action": "ai", "code": code, "name": name, "period": None,
                "query": t, "sym": sym}
    if any(k in t for k in ("多少錢", "股價", "報價", "現在", "即時", "價格", "多少", "幾元")):
        return {"action": "quote", "code": code, "name": name, "period": None, "sym": sym}
    return {"action": "full", "code": code, "name": name, "period": None, "sym": sym}


HELP_TEXT = "股價：2330/AAPL｜K線：2330 週K\n法人｜新聞｜分析｜AI 問題｜盤後"
WELCOME = "歡迎！輸入「2330」「AAPL」「2330 週K」或「盤後」即可查詢。"


# ---------------------------------------------------------------- quote (TWSE MIS)
def _mis_float(m: dict, key: str):
    v = m.get(key)
    try:
        return float(v) if v not in (None, "", "-") else None
    except (TypeError, ValueError):
        return None


def fetch_quote(code: str) -> dict:
    for ex in ("tse", "otc"):
        url = ("https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
               f"?ex_ch={ex}_{code}.tw&json=1&delay=0")
        try:
            data = http_get_json(url)
        except Exception:
            continue
        arr = data.get("msgArray") or []
        if not arr:
            continue
        m = arr[0]
        trade_z = (m.get("trade") or {}).get("z")
        try:
            trade_z = float(trade_z) if trade_z not in (None, "", "-") else None
        except (TypeError, ValueError):
            trade_z = None
        price = _mis_float(m, "z") or trade_z or _mis_float(m, "pz")
        if price is None and not (m.get("n") or "").strip():
            continue
        prev = _mis_float(m, "y")
        date_raw = m.get("d") or ""
        date = (f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                if len(date_raw) == 8 else date_raw)
        return {
            "code": code, "name": m.get("n") or CODE_TO_NAME.get(code, ""),
            "exchange": "上市" if ex == "tse" else "上櫃",
            "price": price, "prev_close": prev,
            "open": _mis_float(m, "o"), "high": _mis_float(m, "h"), "low": _mis_float(m, "l"),
            "volume_lots": _mis_float(m, "v"),
            "date": date, "time": m.get("t") or m.get("%") or "",
            "source": "MIS",
        }
    raise RuntimeError(f"查無 {code}")


def is_market_open_now(q: dict) -> bool:
    now = now_taipei()
    if q["date"] != now.strftime("%Y-%m-%d") or now.weekday() >= 5:
        return False
    return (9, 0) <= (now.hour, now.minute) <= (13, 30)


def format_quote(q: dict) -> str:
    change = (q["price"] - q["prev_close"]
              if q["price"] is not None and q["prev_close"] else None)
    pct = (change / q["prev_close"] * 100
           if change is not None and q["prev_close"] else None)
    arrow = "▲" if (change or 0) > 0 else ("▼" if (change or 0) < 0 else "－")
    mmdd = q["date"][5:].replace("-", "/") if len(q["date"]) == 10 else q["date"]
    tag = f"即時{q['time'][:5]}" if is_market_open_now(q) else f"{mmdd}收"
    vol = f"{q['volume_lots']:,.0f}張" if q["volume_lots"] is not None else "無"
    name = short_name(q["name"], 5)
    chg = f"{arrow}{pct:+.1f}%" if pct is not None else arrow
    return f"{q['code']} {name} {fmt_price(q['price'])} {chg}\n量{vol}｜{tag} MIS"


# ---------------------------------------------------------------- overseas quote (Yahoo)
def fetch_yahoo_chart(symbol: str, range_: str = "1d") -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?range={range_}&interval=1d")
    data = http_get_json(url)
    result = (data.get("chart") or {}).get("result")
    if not result:
        raise RuntimeError(f"查無 {symbol}")
    return result[0]


def fetch_overseas_quote(sym: dict) -> dict:
    for symbol in sym["symbols"]:
        try:
            result = fetch_yahoo_chart(symbol, "1d")
        except Exception:
            continue
        meta = result.get("meta") or {}
        ts = meta.get("regularMarketTime")
        when = datetime.fromtimestamp(ts, TAIPEI) if ts else None
        return {
            "market": sym["market"], "code": sym["code"], "symbol": symbol,
            "name": sym["name"] or meta.get("shortName") or meta.get("longName") or "",
            "currency": meta.get("currency") or MARKET_CURRENCY.get(sym["market"], ""),
            "price": meta.get("regularMarketPrice"),
            "prev_close": meta.get("chartPreviousClose") or meta.get("previousClose"),
            "volume": meta.get("regularMarketVolume"),
            "time_taipei": when,
            "source": "Yahoo",
        }
    if any(x.endswith(".BJ") for x in sym["symbols"]):
        raise RuntimeError("不支援北交所(.BJ)")
    raise RuntimeError(f"查無 {sym['code']}")


def format_overseas_quote(q: dict) -> str:
    change = (q["price"] - q["prev_close"]
              if q["price"] is not None and q["prev_close"] else None)
    pct = (change / q["prev_close"] * 100
           if change is not None and q["prev_close"] else None)
    arrow = "▲" if (change or 0) > 0 else ("▼" if (change or 0) < 0 else "－")
    when = q["time_taipei"].strftime("%m/%d %H:%M") if q["time_taipei"] else "無"
    name = short_name(q["name"], 6)
    chg = f"{arrow}{pct:+.1f}%" if pct is not None else arrow
    return f"{q['code']} {name} {fmt_price(q['price'])}{q['currency']} {chg}\n{when} Yahoo"


# ---------------------------------------------------------------- history (Yahoo)
def fetch_history_symbol(sym: dict, range_: str = "1y") -> list:
    key = (tuple(sym["symbols"]), range_)
    with _cache_lock:
        cached = _history_cache.get(key)
        if cached and time.time() - cached[0] < 600:
            return cached[1]
    for symbol in sym["symbols"]:
        try:
            result = fetch_yahoo_chart(symbol, range_)
            ts = result["timestamp"]
            quote = result["indicators"]["quote"][0]
            offset = (result.get("meta") or {}).get("gmtoffset")
            tz = timezone(timedelta(seconds=offset)) if offset is not None else TAIPEI
        except Exception:
            continue
        rows = []
        for i, t in enumerate(ts):
            o, h, l, c, v = (quote["open"][i], quote["high"][i], quote["low"][i],
                             quote["close"][i], quote["volume"][i])
            if None in (o, h, l, c):
                continue
            d = datetime.fromtimestamp(t, tz).date()
            rows.append({"date": d, "open": o, "high": h, "low": l,
                         "close": c, "volume": v or 0})
        if rows:
            with _cache_lock:
                _history_cache[key] = (time.time(), rows)
            return rows
    if any(x.endswith(".BJ") for x in sym["symbols"]):
        raise RuntimeError("不支援北交所(.BJ)")
    raise RuntimeError(f"查無 {sym['code']} 歷史資料")


def resample(rows: list, period: str) -> list:
    if period == "day":
        return rows
    groups: dict = {}
    order = []
    for r in rows:
        d = r["date"]
        if period == "week":
            iso = d.isocalendar()
            k = (iso[0], iso[1])
        elif period == "month":
            k = (d.year, d.month)
        else:
            k = (d.year,)
        if k not in groups:
            groups[k] = dict(r)
            order.append(k)
        else:
            g = groups[k]
            g["high"] = max(g["high"], r["high"])
            g["low"] = min(g["low"], r["low"])
            g["close"] = r["close"]
            g["volume"] += r["volume"]
            g["date"] = r["date"]
    return [groups[k] for k in order]


# ---------------------------------------------------------------- institutional (T86)
def _find_col(fields: list, keywords: tuple, fallback_idx: int) -> int:
    for i, f in enumerate(fields):
        if all(k in f for k in keywords):
            return i
    return fallback_idx


def _t86_day(date_str: str):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"t86_{date_str}.json"
    if cache_file.exists():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            return {k: tuple(v) for k, v in raw.items()} if raw else None
        except Exception:
            pass
    url = (f"https://www.twse.com.tw/rwd/zh/fund/T86?date={date_str}"
           "&selectType=ALL&response=json")
    data = http_get_json(url)
    if data.get("stat") != "OK" or not data.get("data"):
        if date_str < now_taipei().strftime("%Y%m%d"):
            _atomic_write_text(cache_file, "{}")
        return None

    fields = data.get("fields") or []
    i_code = _find_col(fields, ("證券代號",), 0)
    i_f1 = _find_col(fields, ("外陸資買賣超股數",), 4)
    i_f2 = _find_col(fields, ("外資自營商買賣超股數",), 7)
    i_trust = _find_col(fields, ("投信買賣超股數",), 10)
    i_dealer = _find_col(fields, ("自營商買賣超股數",), 11)
    i_total = _find_col(fields, ("三大法人買賣超股數",), 18)

    def num(s):
        try:
            return int(str(s).replace(",", ""))
        except ValueError:
            return 0

    out = {}
    for row in data["data"]:
        try:
            foreign = num(row[i_f1]) + num(row[i_f2])
            out[row[i_code].strip()] = (
                foreign, num(row[i_trust]), num(row[i_dealer]), num(row[i_total]))
        except IndexError:
            continue
    _atomic_write_text(cache_file, json.dumps(out))
    return out


def fetch_institutional(code: str, max_days: int = 20) -> dict:
    collected = []
    day = now_taipei().date()
    scanned = 0
    while len(collected) < max_days and scanned < 35:
        if day.weekday() < 5:
            try:
                table = _t86_day(day.strftime("%Y%m%d"))
            except Exception:
                table = None
            if table is not None:
                if code in table:
                    collected.append((day, *table[code]))
                elif collected or scanned > 8:
                    break
            time.sleep(0.03)
        day -= timedelta(days=1)
        scanned += 1
    if not collected:
        return {"found": False, "days": []}
    sums = {}
    for n in (5, 10, 20):
        part = collected[:n]
        sums[n] = {
            "count": len(part),
            "foreign": sum(r[1] for r in part),
            "trust": sum(r[2] for r in part),
            "dealer": sum(r[3] for r in part),
            "total": sum(r[4] for r in part),
        }
    return {"found": True, "days": collected, "sums": sums,
            "from": collected[-1][0], "to": collected[0][0]}


def format_institutional(code: str, name: str, inst: dict) -> str:
    if not inst["found"]:
        return f"查無 {code} 法人資料（T86僅上市）"
    s5, s20 = inst["sums"][5], inst["sums"][20]
    latest = inst["days"][0]
    mmdd = latest[0].strftime("%m/%d")
    return (f"{code} 法人 5日{fmt_lots_short(s5['total'])} "
            f"20日{fmt_lots_short(s20['total'])}\n"
            f"最新{fmt_lots_short(latest[4])}｜{mmdd} T86")


# ---------------------------------------------------------------- news (Google News RSS)
def fetch_news(code: str, name: str, limit: int = 5) -> list:
    query = urllib.parse.quote(f"{name} {code}".strip())
    url = (f"https://news.google.com/rss/search?q={query}"
           "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
    root = ET.fromstring(http_get(url))
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        source = (item.findtext("source") or "").strip()
        if source and title.endswith(f" - {source}"):
            title = title[: -len(source) - 3]
        when = ""
        pub = item.findtext("pubDate")
        if pub:
            try:
                when = parsedate_to_datetime(pub).astimezone(TAIPEI).strftime("%m/%d")
            except Exception:
                when = ""
        items.append({"title": title, "link": link, "source": source, "time": when})
        if len(items) >= limit:
            break
    return items


def format_news(code: str, name: str, items: list) -> str:
    if not items:
        return f"{code} 目前查無相關新聞。"
    top = items[0]
    head = f"{code} 新聞 {top['time']}"
    src = f"({short_name(top['source'], 4)})" if top["source"] else ""
    budget = max(10, MAX_REPLY_CHARS - len(head) - len(src) - 1)
    title = clip_text(top["title"], budget)
    msg = f"{head}\n{title}{src}"
    if INCLUDE_NEWS_URL and top["link"]:
        return msg + f"\n{top['link']}"
    return msg


# ---------------------------------------------------------------- indicators & analysis
def sma(values: list, n: int):
    return sum(values[-n:]) / n if len(values) >= n else None


def ema_series(values: list, n: int) -> list:
    k = 2 / (n + 1)
    out, cur = [], values[0]
    for v in values:
        cur = v * k + cur * (1 - k)
        out.append(cur)
    return out


def rsi14(closes: list):
    if len(closes) < 15:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g, avg_l = sum(gains[:14]) / 14, sum(losses[:14]) / 14
    for i in range(14, len(gains)):
        avg_g = (avg_g * 13 + gains[i]) / 14
        avg_l = (avg_l * 13 + losses[i]) / 14
    if avg_l == 0:
        return 100.0
    return 100 - 100 / (1 + avg_g / avg_l)


def macd_hist(closes: list):
    if len(closes) < 35:
        return None, None
    fast, slow = ema_series(closes, 12), ema_series(closes, 26)
    macd = [f - s for f, s in zip(fast, slow)]
    signal = ema_series(macd, 9)
    return macd[-1], macd[-1] - signal[-1]


POS_WORDS = ["上漲", "大漲", "創新高", "買超", "調升", "成長", "獲利", "優於預期",
             "擴產", "訂單", "利多", "看好", "目標價上修", "營收創高"]
NEG_WORDS = ["下跌", "大跌", "創新低", "賣超", "調降", "衰退", "虧損", "不如預期",
             "利空", "看壞", "目標價下修", "警示", "違約", "下修"]


def sentiment_counts(items: list):
    pos = sum(any(w in it["title"] for w in POS_WORDS) for it in items)
    neg = sum(any(w in it["title"] for w in NEG_WORDS) for it in items)
    return pos, neg


def analyze_metrics(code: str, name: str, sym: dict = None) -> dict:
    """回傳精簡指標與透明評分。"""
    sym = sym or _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name)
    rows = fetch_history_symbol(sym, "1y")
    closes = [r["close"] for r in rows]
    volumes = [r["volume"] for r in rows]
    last, last_date = closes[-1], rows[-1]["date"]
    ma5, ma20, ma60 = sma(closes, 5), sma(closes, 20), sma(closes, 60)
    rsi = rsi14(closes)
    _, hist = macd_hist(closes)
    ret5 = (closes[-1] / closes[-6] - 1) * 100 if len(closes) > 5 else None
    ret20 = (closes[-1] / closes[-21] - 1) * 100 if len(closes) > 20 else None
    avg_vol20 = sma(volumes[:-1], 20) if len(volumes) > 20 else None
    vol_ratio = volumes[-1] / avg_vol20 if avg_vol20 else None
    day_change = closes[-1] - closes[-2] if len(closes) > 1 else 0

    score = 0.0
    if ma20:
        score += 1 if last > ma20 else -1
    if ma5 and ma20:
        score += 1 if ma5 > ma20 else -1
    if ma20 and ma60:
        score += 1 if ma20 > ma60 else -1
    if ma60:
        score += 1 if last > ma60 else -1
    if rsi is not None:
        if 50 <= rsi <= 70:
            score += 1
        elif rsi > 70:
            score -= 1
        elif rsi >= 30:
            score -= 0.5
    if hist is not None:
        score += 1 if hist > 0 else -1
    if ret20 is not None:
        score += 1 if ret20 > 5 else -1 if ret20 < -5 else 0
    if ret5 is not None:
        score += 0.5 if ret5 > 3 else -0.5 if ret5 < -3 else 0
    if vol_ratio and vol_ratio > 1.2:
        score += 0.5 if day_change > 0 else (-0.5 if day_change < 0 else 0)
    if sym["market"] == "TW":
        try:
            inst = fetch_institutional(code, 20)
            if inst.get("found"):
                score += 1 if inst["sums"][20]["total"] > 0 else -1
                score += 0.5 if inst["sums"][5]["total"] > 0 else -0.5
        except Exception:
            pass
    try:
        items = fetch_news(code, name or CODE_TO_NAME.get(code, ""), 10)
        pos, neg = sentiment_counts(items)
        score += 0.5 if pos > neg else -0.5 if neg > pos else 0
    except Exception:
        pass

    if score >= 3:
        verdict = "偏多"
    elif score >= 1:
        verdict = "偏多"
    elif score > -1:
        verdict = "中性"
    elif score > -3:
        verdict = "偏空"
    else:
        verdict = "偏空"

    support = min(r["low"] for r in rows[-20:])
    resistance = max(r["high"] for r in rows[-20:])
    return {
        "code": code, "name": name, "last": last, "date": last_date,
        "rsi": rsi, "score": score, "verdict": verdict,
        "support": support, "resistance": resistance,
    }


def analyze(code: str, name: str, sym: dict = None) -> str:
    m = analyze_metrics(code, name, sym)
    rsi_txt = f" RSI{m['rsi']:.0f}" if m["rsi"] is not None else ""
    return (f"{code} {m['verdict']}({m['score']:+.1f}) "
            f"收{fmt_price(m['last'])}{rsi_txt}\n"
            f"撐{fmt_price(m['support'])} 壓{fmt_price(m['resistance'])}｜僅參考")


# ---------------------------------------------------------------- market analyst brief
WATCHLIST = ["0050", "00981A", "00992A", "00406A", "00929", "2330", "2317",
             "2454", "0056", "00878", "00919", "2603", "2881", "2882",
             "2308", "2382", "2412"]


def _cached(key: str, ttl: int, fn):
    with _cache_lock:
        hit = _market_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    value = fn()
    with _cache_lock:
        _market_cache[key] = (time.time(), value)
    return value


def session_for_time(now: datetime):
    if now.weekday() >= 5:
        return "post", True
    minutes = now.hour * 60 + now.minute
    if minutes < 9 * 60:
        return "pre", False
    if minutes <= 13 * 60 + 30:
        return "intra", False
    return "post", False


def fetch_mis_multi(codes: list) -> list:
    ex_ch = "|".join(f"tse_{c}.tw" for c in codes)
    url = (f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
           f"?ex_ch={ex_ch}&json=1&delay=0")
    data = http_get_json(url)
    out = []
    for m in data.get("msgArray") or []:
        if not m.get("c"):
            continue
        trade_z = (m.get("trade") or {}).get("z")
        try:
            trade_z = float(trade_z) if trade_z not in (None, "", "-") else None
        except (TypeError, ValueError):
            trade_z = None
        price = _mis_float(m, "z") or trade_z or _mis_float(m, "pz")
        prev = _mis_float(m, "y")
        date_raw = m.get("d") or ""
        date = (f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                if len(date_raw) == 8 else date_raw)
        out.append({
            "code": m["c"], "name": m.get("n") or CODE_TO_NAME.get(m["c"], ""),
            "price": price, "prev_close": prev, "date": date,
            "time": m.get("t") or "",
            "pct": ((price / prev - 1) * 100 if price and prev else None),
        })
    return out


def fetch_index_and_watchlist() -> dict:
    def _fetch():
        rows = fetch_mis_multi(["t00"] + WATCHLIST)
        index = next((r for r in rows if r["code"] == "t00"), None)
        watch = [r for r in rows if r["code"] != "t00" and r["pct"] is not None]
        return {"index": index, "watchlist": watch}
    return _cached("mis_watchlist", 45, _fetch)


def _roc_to_iso(roc: str) -> str:
    roc = str(roc).strip()
    if len(roc) == 7 and roc.isdigit():
        return f"{int(roc[:3]) + 1911}-{roc[3:5]}-{roc[5:7]}"
    return roc


def fetch_index_close_day():
    def _fetch():
        rows = http_get_json(
            "https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX")
        for r in rows:
            if r.get("指數") == "發行量加權股價指數":
                sign = -1 if str(r.get("漲跌", "")).strip() == "-" else 1
                return {"date": _roc_to_iso(r["日期"]),
                        "close": float(str(r["收盤指數"]).replace(",", "")),
                        "change": sign * float(str(r["漲跌點數"]).replace(",", "")),
                        "pct": float(r["漲跌百分比"])}
        return None
    return _cached("index_close_day", 600, _fetch)


def fetch_bfi82u() -> dict:
    def _fetch():
        data = http_get_json(
            "https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&response=json")
        if data.get("stat") != "OK":
            raise RuntimeError("BFI82U 查無資料")
        date_raw = data.get("date", "")
        date = (f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                if len(date_raw) == 8 else date_raw)

        def num(s):
            try:
                return int(str(s).replace(",", ""))
            except ValueError:
                return 0

        vals = {row[0]: num(row[3]) for row in data.get("data", [])}
        return {"date": date, "total": vals.get("合計", 0)}
    return _cached("bfi82u", 600, _fetch)


def fetch_market_news(limit: int = 5) -> list:
    for q in ("台股 when:1d", "台股"):
        url = (f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}"
               "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
        root = ET.fromstring(http_get(url))
        items = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            source = (item.findtext("source") or "").strip()
            if source and title.endswith(f" - {source}"):
                title = title[: -len(source) - 3]
            items.append({"title": title, "source": source})
        if len(items) >= 3 or q == "台股":
            return items[:limit]
    return []


def score_market(index_pct, inst_total_yi, news_pos, news_neg) -> float:
    score = 0.0
    if index_pct is not None:
        score += (2 if index_pct >= 1 else 1 if index_pct >= 0.3 else
                  -2 if index_pct <= -1 else -1 if index_pct <= -0.3 else 0)
    if inst_total_yi is not None:
        score += (1.5 if inst_total_yi >= 100 else 0.75 if inst_total_yi > 0 else
                  -1.5 if inst_total_yi <= -100 else -0.75 if inst_total_yi < 0 else 0)
    if news_pos is not None and news_neg is not None:
        diff = news_pos - news_neg
        score += 0.5 if diff >= 2 else -0.5 if diff <= -2 else 0
    return score


def market_verdict(score: float) -> str:
    if score >= 2:
        return "偏多"
    if score <= -2:
        return "偏空"
    return "震盪"


def market_brief(session: str = "auto", now: datetime = None) -> str:
    now = now or now_taipei()
    if session == "auto":
        session, _ = session_for_time(now)
    today = now.strftime("%Y-%m-%d")

    def safe(fn):
        try:
            return fn()
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_mis = pool.submit(safe, fetch_index_and_watchlist)
        f_inst = pool.submit(safe, fetch_bfi82u)
        f_news = pool.submit(safe, lambda: fetch_market_news(5))
        f_close = pool.submit(safe, fetch_index_close_day)
        mis, inst, news, close_day = (
            f_mis.result(), f_inst.result(), f_news.result(), f_close.result())

    index = (mis or {}).get("index")
    if session == "pre" and close_day:
        idx_val, idx_pct, idx_date = close_day["close"], close_day["pct"], close_day["date"]
    elif session == "post" and close_day and close_day["date"] == today:
        idx_val, idx_pct, idx_date = close_day["close"], close_day["pct"], close_day["date"]
    elif index and index["price"] is not None:
        idx_val, idx_pct, idx_date = index["price"], index["pct"], index["date"]
    elif close_day:
        idx_val, idx_pct, idx_date = close_day["close"], close_day["pct"], close_day["date"]
    else:
        idx_val = idx_pct = None
        idx_date = ""

    inst_yi = inst["total"] / 1e8 if inst else None
    news_pos, news_neg = sentiment_counts(news) if news else (None, None)
    score = score_market(idx_pct, inst_yi, news_pos, news_neg)
    verdict = market_verdict(score)
    idx_txt = (f"{idx_val:,.0f}({idx_pct:+.1f}%)"
               if idx_val is not None and idx_pct is not None else "無")
    inst_txt = f"法人{inst_yi:+,.0f}億" if inst_yi is not None else "法人待公布"
    mmdd = idx_date[5:].replace("-", "/") if len(idx_date) == 10 else ""
    return (f"{SESSION_LABEL[session]} {verdict}({score:+.1f}) 加權{idx_txt}\n"
            f"{inst_txt} {mmdd}｜僅參考")


# ---------------------------------------------------------------- chart (matplotlib OO API)
def make_chart(code: str, name: str, period: str, sym: dict = None) -> Path:
    sym = sym or _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name)
    rows = resample(fetch_history_symbol(sym, PERIOD_RANGE[period]), period)
    if not rows:
        raise RuntimeError(f"查無 {code} {PERIOD_LABEL.get(period, '')}資料")
    closes = [r["close"] for r in rows]

    with _chart_lock:
        import matplotlib
        import matplotlib.font_manager as fm
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from matplotlib.patches import Rectangle

        try:
            available = {f.name for f in fm.fontManager.ttflist}
            for candidate in ("Noto Sans CJK TC", "Noto Sans TC", "Microsoft JhengHei",
                              "Noto Sans CJK JP", "Noto Sans CJK SC"):
                if candidate in available:
                    matplotlib.rcParams["font.family"] = candidate
                    break
        except Exception:
            pass
        matplotlib.rcParams["axes.unicode_minus"] = False

        fig = Figure(figsize=(10, 6))
        FigureCanvasAgg(fig)
        ax, axv = fig.subplots(2, 1, sharex=True,
                               gridspec_kw={"height_ratios": [3, 1], "hspace": 0.05})
        for i, r in enumerate(rows):
            color = "#d32f2f" if r["close"] >= r["open"] else "#2e7d32"
            ax.plot([i, i], [r["low"], r["high"]], color=color, linewidth=0.8)
            bottom = min(r["open"], r["close"])
            height = abs(r["close"] - r["open"]) or 0.01
            ax.add_patch(Rectangle((i - 0.35, bottom), 0.7, height,
                                   facecolor=color, edgecolor=color))
            axv.bar(i, r["volume"] / 1000 if sym["market"] == "TW" else r["volume"],
                    color=color, width=0.7)
        has_legend = False
        for n, style in ((5, "-"), (20, "-"), (60, "--")):
            if len(closes) >= n:
                ma = [None] * (n - 1) + [
                    sum(closes[i - n + 1:i + 1]) / n for i in range(n - 1, len(closes))]
                ax.plot(range(len(rows)), ma, linewidth=1, linestyle=style, label=f"MA{n}")
                has_legend = True
        if has_legend:
            ax.legend(loc="upper left", fontsize=8, framealpha=0.8)
        ax.grid(alpha=0.25)
        axv.grid(alpha=0.25)
        axv.set_ylabel("量（張）" if sym["market"] == "TW" else "量（股）", fontsize=9)
        step = max(1, len(rows) // 8)
        ticks = list(range(0, len(rows), step))
        axv.set_xticks(ticks)
        fmt = "%Y" if period == "year" else "%Y/%m" if period in ("month", "week") else "%m/%d"
        axv.set_xticklabels([rows[i]["date"].strftime(fmt) for i in ticks], fontsize=8)
        last = rows[-1]
        ax.set_title(
            f"{code} {name}（{MARKET_LABEL.get(sym['market'], '')}）"
            f"{PERIOD_LABEL[period]}線（{rows[0]['date']}～{last['date']}，"
            f"收 {fmt_price(last['close'])}）\n來源：Yahoo Finance", fontsize=11)

        CHART_DIR.mkdir(parents=True, exist_ok=True)
        _cleanup_old_charts()
        safe_code = re.sub(r"[^A-Za-z0-9]+", "-", code)
        out = CHART_DIR / f"{safe_code}_{period}_{last['date'].strftime('%Y%m%d')}.png"
        tmp = out.with_name(f".{out.stem}.{threading.get_ident()}.tmp.png")
        fig.savefig(tmp, dpi=130, bbox_inches="tight")
        os.replace(tmp, out)
        return out


# ---------------------------------------------------------------- AI (Gemini)
def _build_ai_context(sym: dict = None) -> str:
    if not sym:
        return ""
    parts = [f"標的：{sym['code']} {sym.get('name', '')}（{MARKET_LABEL.get(sym['market'], '')}）"]
    try:
        m = analyze_metrics(sym["code"], sym.get("name", ""), sym)
        rsi_txt = f"RSI={m['rsi']:.0f}" if m["rsi"] is not None else "RSI=無"
        parts.append(
            f"收盤={fmt_price(m['last'])}（{m['date']}）"
            f"評分={m['score']:+.1f}({m['verdict']}) {rsi_txt} "
            f"支撐={fmt_price(m['support'])} 壓力={fmt_price(m['resistance'])}")
    except Exception:
        pass
    try:
        items = fetch_news(sym["code"], sym.get("name", "") or CODE_TO_NAME.get(sym["code"], ""), 3)
        if items:
            titles = "；".join(it["title"] for it in items[:2])
            parts.append(f"近期新聞：{titles}")
    except Exception:
        pass
    return "\n".join(parts)


def ask_gemini(question: str, sym: dict = None) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip().strip('"').strip("'")
    if not api_key:
        return "請先設定 GEMINI_API_KEY 環境變數。"
    model = os.environ.get("GEMINI_MODEL", GEMINI_MODEL).strip() or "gemini-3.5-flash-lite"
    context = _build_ai_context(sym)
    system_prompt = (
        f"你是臺灣股市查詢助理，使用繁體中文（臺灣用語）。"
        f"回答必須精簡在 {MAX_REPLY_CHARS} 字以內、純文字、不用 Markdown 或項目符號。"
        f"只依據提供的資料回答，沒有的即時價格請明說不知道，勿編造數字；不提供買賣指令。"
    )
    user_content = f"背景資料：\n{context}\n\n問題：{question}" if context else question
    payload = json.dumps({
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_content}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 200},
    }).encode("utf-8")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{urllib.parse.quote(model)}:generateContent")
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": UA["User-Agent"],
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=GEMINI_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        print(f"[error] Gemini HTTP {exc.code}: {detail[:300]}", file=sys.stderr)
        err_map = {
            400: "AI 請求或金鑰格式有誤(400)，請檢查設定。",
            401: "AI 金鑰無效(401)，請檢查 GEMINI_API_KEY。",
            403: "AI 金鑰無權限(403)，請檢查 GEMINI_API_KEY。",
            404: "AI 模型不存在(404)，請檢查 GEMINI_MODEL。",
            429: "AI 額度或頻率已滿(429)，請稍後再試。",
        }
        return err_map.get(exc.code, f"AI 服務異常({exc.code})，請看伺服器紀錄。")
    except Exception as exc:  # noqa: BLE001
        print(f"[error] Gemini request failed: {exc!r}", file=sys.stderr)
        return "AI 連線失敗，請稍後再試。"
    candidates = data.get("candidates") or []
    if not candidates:
        return "AI 未回傳內容，請稍後再試。"
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    answer = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    answer = re.sub(r"\s+", " ", answer)
    return clip_text(answer, MAX_REPLY_CHARS) if answer else "AI 未回傳內容。"


# ---------------------------------------------------------------- message handling
def _qr_item(label: str, text: str) -> dict:
    return {
        "type": "action",
        "action": {"type": "message", "label": label[:20], "text": text},
    }


def _symbol_query_prefix(sym: dict) -> str:
    if sym["market"] in ("JP", "KR", "CN"):
        return f"{MARKET_LABEL[sym['market']]} {sym['code']}"
    return sym["code"]


def stock_quick_reply(sym: dict) -> dict:
    prefix = _symbol_query_prefix(sym)
    items = [
        _qr_item("日K", f"{prefix} 日K"),
        _qr_item("週K", f"{prefix} 週K"),
    ]
    if sym["market"] == "TW":
        items.append(_qr_item("法人", f"{prefix} 法人"))
    items.extend([
        _qr_item("新聞", f"{prefix} 新聞"),
        _qr_item("分析", f"{prefix} 分析"),
        _qr_item("AI", f"{prefix} AI"),
    ])
    return {"items": items}


def general_quick_reply() -> dict:
    return {
        "items": [
            _qr_item("盤前", "盤前"),
            _qr_item("盤中", "盤中"),
            _qr_item("盤後", "盤後"),
            _qr_item("2330", "2330"),
            _qr_item("AAPL", "AAPL"),
        ]
    }


def attach_quick_reply(messages: list, quick_reply: dict) -> list:
    if messages and quick_reply:
        messages[-1]["quickReply"] = quick_reply
    return messages


def text_msg(text: str, limit: int = MAX_REPLY_CHARS, quick_reply: dict = None) -> dict:
    msg = {"type": "text", "text": clip_text(text, limit)}
    if quick_reply:
        msg["quickReply"] = quick_reply
    return msg


def _display_name(sym: dict) -> str:
    if sym["name"]:
        return sym["name"]
    if sym["market"] != "TW":
        try:
            return fetch_overseas_quote(sym)["name"]
        except Exception:
            return ""
    return CODE_TO_NAME.get(sym["code"], "")


def _quote_text(sym: dict) -> str:
    if sym["market"] == "TW":
        return format_quote(fetch_quote(sym["code"]))
    return format_overseas_quote(fetch_overseas_quote(sym))


def _full_text(sym: dict) -> str:
    if sym["market"] == "TW":
        q = fetch_quote(sym["code"])
        name = short_name(q["name"], 4)
        change = q["price"] - q["prev_close"] if q["price"] is not None and q["prev_close"] else None
        pct = change / q["prev_close"] * 100 if change is not None and q["prev_close"] else None
        chg = f"{pct:+.1f}%" if pct is not None else ""
        try:
            m = analyze_metrics(sym["code"], q["name"], sym)
            return (f"{q['code']} {name} {fmt_price(q['price'])} {chg} "
                    f"{m['verdict']}({m['score']:+.1f})\n"
                    f"撐{fmt_price(m['support'])} 壓{fmt_price(m['resistance'])}｜僅參考")
        except Exception:
            return format_quote(q)
    q = fetch_overseas_quote(sym)
    try:
        m = analyze_metrics(sym["code"], q["name"], sym)
        return (f"{q['code']} {fmt_price(q['price'])}{q['currency']} "
                f"{m['verdict']}({m['score']:+.1f})\n"
                f"撐{fmt_price(m['support'])} 壓{fmt_price(m['resistance'])}｜僅參考")
    except Exception:
        return format_overseas_quote(q)


def _do_action(action: str, sym: dict, cmd: dict) -> list:
    code, name = sym["code"], sym["name"]
    qr = stock_quick_reply(sym)
    if action == "quote":
        return attach_quick_reply([text_msg(_quote_text(sym))], qr)
    if action == "news":
        qname = _display_name(sym)
        raw = format_news(code, qname, fetch_news(code, qname))
        return attach_quick_reply(
            [text_msg(raw, limit=0 if INCLUDE_NEWS_URL else MAX_REPLY_CHARS)], qr)
    if action == "institutional":
        if sym["market"] != "TW":
            return attach_quick_reply([text_msg("海外股無台股三大法人資料。")], qr)
        return attach_quick_reply(
            [text_msg(format_institutional(code, name, fetch_institutional(code)))], qr)
    if action == "ai":
        q = cmd.get("query") or f"{code} {name} 重點整理"
        return attach_quick_reply([text_msg(ask_gemini(q, sym))], qr)
    if action == "analysis":
        return attach_quick_reply([text_msg(analyze(code, _display_name(sym), sym))], qr)
    if action == "chart":
        dname = _display_name(sym)
        path = make_chart(code, dname, cmd["period"], sym)
        base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        last_date = path.stem.split("_")[-1]
        mmdd = f"{last_date[4:6]}/{last_date[6:8]}" if len(last_date) == 8 else ""
        caption = f"{code} {PERIOD_LABEL[cmd['period']]}｜{mmdd} Yahoo"
        if base.startswith("https://"):
            url = f"{base}/chart/{path.name}"
            return attach_quick_reply([
                text_msg(caption),
                {"type": "image", "originalContentUrl": url, "previewImageUrl": url},
            ], qr)
        if base:
            print(f"[warn] PUBLIC_BASE_URL 必須為 https:// 才能傳圖片：{base}", file=sys.stderr)
            return attach_quick_reply([text_msg(f"{caption}\n圖片網址須為 HTTPS。")], qr)
        return attach_quick_reply([text_msg(f"{caption}\n請設定 PUBLIC_BASE_URL。")], qr)
    return attach_quick_reply([text_msg(_full_text(sym))], qr)


def handle_text(text: str) -> list:
    cmd = parse_command(text)
    action, code = cmd["action"], cmd["code"]
    if action == "help":
        return [text_msg(HELP_TEXT, quick_reply=general_quick_reply())]
    if action == "market":
        try:
            return [text_msg(market_brief(cmd.get("session", "auto")),
                             quick_reply=general_quick_reply())]
        except Exception:
            return [text_msg("短評暫時無法產生，請稍後再試。",
                             quick_reply=general_quick_reply())]
    if action == "ai":
        return [text_msg(ask_gemini(cmd.get("query", text), cmd.get("sym")),
                         quick_reply=stock_quick_reply(cmd["sym"]) if cmd.get("sym") else general_quick_reply())]
    if action == "unknown":
        if os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip():
            return [text_msg(ask_gemini(text), quick_reply=general_quick_reply())]
        return [text_msg("找不到代號，試「2330」「AAPL」「盤後」或「說明」。",
                         quick_reply=general_quick_reply())]
    sym = cmd["sym"]
    try:
        return _do_action(action, sym, cmd)
    except Exception as primary_exc:  # noqa: BLE001
        print(f"[warn] {action} {code} failed: {primary_exc!r}", file=sys.stderr)
        for fb in sym.get("fallbacks") or []:
            try:
                msgs = _do_action(action, fb, cmd)
            except Exception:
                continue
            prefix = f"({MARKET_LABEL[fb['market']]}) "
            if msgs and msgs[0].get("type") == "text":
                existing_qr = msgs[0].get("quickReply")
                msgs[0] = text_msg(prefix + msgs[0]["text"], quick_reply=existing_qr)
            return msgs
        return [text_msg(f"查無 {code} 資料，請確認代號或稍後再試。")]


# ---------------------------------------------------------------- LINE API
def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    if not secret or not signature:
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, signature)


def line_reply(reply_token: str, messages: list) -> None:
    messages = messages[:5]
    if os.environ.get("LINE_DRY_RUN") == "1":
        print("[dry-run] reply:", json.dumps(messages, ensure_ascii=False))
        return
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
    if not token:
        print("[warn] LINE_CHANNEL_ACCESS_TOKEN 未設定，無法回覆", file=sys.stderr)
        return
    payload = json.dumps({"replyToken": reply_token, "messages": messages}).encode()
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/reply", data=payload, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"LINE reply HTTP {exc.code}: {detail}") from exc


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}")

    def _send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_get(self, send_body: bool = True):
        req_path = urllib.parse.urlsplit(self.path).path
        if req_path == "/health":
            body = json.dumps({"ok": True, "time": now_taipei().isoformat()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if send_body:
                self.wfile.write(body)
        elif req_path.startswith("/chart/"):
            name = Path(urllib.parse.unquote(req_path[7:])).name
            file = CHART_DIR / name
            if file.is_file() and name.endswith(".png"):
                body = file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "public, max-age=300")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if send_body:
                    self.wfile.write(body)
            else:
                self._send(404, b'{"error":"not found"}')
        else:
            self._send(404, b'{"error":"not found"}')

    def do_GET(self):
        self._handle_get(send_body=True)

    def do_HEAD(self):
        self._handle_get(send_body=False)

    def do_POST(self):
        if self.path != "/webhook":
            self._send(404, b'{"error":"not found"}')
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(400, b'{"error":"bad content-length"}')
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(413, b'{"error":"payload too large"}')
            return
        body = self.rfile.read(length)
        secret = os.environ.get("LINE_CHANNEL_SECRET", "")
        signature = self.headers.get("X-Line-Signature", "")
        if not secret and not ALLOW_UNSIGNED_WEBHOOK:
            self._send(500, b'{"error":"missing channel secret"}')
            return
        if secret and not verify_signature(body, signature, secret):
            self._send(403, b'{"error":"bad signature"}')
            return
        self._send(200, b'{"ok":true}')
        try:
            events = json.loads(body or b"{}").get("events", [])
        except Exception:
            return
        for event in events:
            try:
                token = event.get("replyToken", "")
                if event.get("type") == "follow" and token:
                    line_reply(token, [text_msg(WELCOME, quick_reply=general_quick_reply())])
                elif (event.get("type") == "message"
                      and event.get("message", {}).get("type") == "text" and token):
                    line_reply(token, handle_text(event["message"]["text"]))
            except Exception as exc:  # noqa: BLE001
                print(f"[error] event handling: {exc}", file=sys.stderr)


def serve():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"LINE stock bot listening on :{port}  (POST /webhook, GET /health)")
    server.serve_forever()


# ---------------------------------------------------------------- CLI demo
def demo(query: str):
    sym = parse_symbol(query)
    if not sym:
        print(f"無法解析：{query}")
        return
    code, name = sym["code"], _display_name(sym)
    print(_quote_text(sym))
    print(format_news(code, name, fetch_news(code, name)))
    if sym["market"] == "TW":
        print(format_institutional(code, name, fetch_institutional(code)))
    else:
        print("海外股無台股三大法人資料。")
    print(analyze(code, name, sym))
    for period in ("day", "week", "month", "year"):
        path = make_chart(code, name, period, sym)
        print(f"chart {period}: {path} ({path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "brief":
        session = args[1] if len(args) >= 2 else "auto"
        session = {"盤前": "pre", "盤中": "intra", "盤後": "post"}.get(session, session)
        t0 = time.time()
        print(market_brief(session))
        print(f"\n[brief 耗時 {time.time() - t0:.1f} 秒]")
    elif args and args[0] == "demo" and len(args) >= 2:
        demo(args[1])
    elif args and args[0] == "chart" and len(args) >= 3:
        _sym_cli = parse_symbol(args[1])
        if not _sym_cli:
            print(f"無法解析：{args[1]}")
            sys.exit(1)
        print(make_chart(_sym_cli["code"], _display_name(_sym_cli), args[2], _sym_cli))
    elif args and args[0] == "ask" and len(args) >= 2:
        for msg in handle_text(" ".join(args[1:])):
            print(msg.get("text") or msg)
    else:
        serve()