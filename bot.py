#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LINE 金融分析師機器人（Gemini API 驅動）

定位：專注於「數據為本、觀點銳利」的市場分析師，支援：
- 盤前 / 盤中 / 盤後 / 大盤銳評（加權指數＋法人＋美股連動＋新聞）
- 法人買賣超銳評（全市場 BFI82U／上市個股 T86）
- 個股銳評與完整查詢（台股/美股/日股/韓股/陸股：報價＋技術指標＋籌碼＋新聞）
- K 線圖（日/週/月/年，紅漲綠跌＋MA5/20/60＋成交量）
- 美股市場銳評（道瓊/那指/標普/費半/台積電ADR＋新聞）
- 世界局勢銳評（國際/地緣政治新聞與市場傳導影響）
- 總體經濟銳評（美債10Y/美元指數/USD-TWD/黃金/原油＋總經新聞）
- 個體經濟銳評（產業/供應鏈/定價權/財報/護城河）
- 自由問答（自動帶入相關標的即時資料）

資料來源（皆為公開資料，不捏造未取得之即時價格）：
- 台股即時/加權指數：台灣證交所 MIS
- 歷史 OHLC、海外股、美股指數、總經指標：Yahoo Finance chart API
- 三大法人：台灣證交所 BFI82U（全市場金額）與 T86（上市個股張數）
- 官方收盤指數：證交所 OpenAPI MI_INDEX
- 即時新聞：Google News RSS（zh-TW）
- 分析師銳評：Google Gemini API（預設 gemini-3.5-flash-lite）

環境變數：
- LINE_CHANNEL_SECRET / LINE_CHANNEL_ACCESS_TOKEN（必填）
- GEMINI_API_KEY（AI 銳評必填；未設定時自動退回純資料摘要）
- GEMINI_MODEL（預設 gemini-3.5-flash-lite）
- PUBLIC_BASE_URL（選填，https://... 才可傳送 K 線圖片）
- MAX_REPLY_CHARS（預設 180；設為 50 可切回極簡模式）

本機器人不下單、不提供明確買賣指令，所有分析僅供參考。
"""
from __future__ import annotations

import base64
import contextvars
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
MAX_REPLY_CHARS = int(os.environ.get("MAX_REPLY_CHARS", "180"))
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", "1048576"))  # 1 MiB
CHART_RETENTION_DAYS = int(os.environ.get("CHART_RETENTION_DAYS", "3"))
INCLUDE_NEWS_URL = os.environ.get("INCLUDE_NEWS_URL", "0") == "1"
ALLOW_UNSIGNED_WEBHOOK = os.environ.get("ALLOW_UNSIGNED_WEBHOOK", "0") == "1"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_TIMEOUT = int(os.environ.get("GEMINI_TIMEOUT", "15"))

TAIPEI = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (compatible; LineAnalystBot/2.0)"}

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
MARKET_LABEL = {"TW": "台股", "US": "美股", "JP": "日股", "KR": "韓股", "CN": "陸股"}
MARKET_CURRENCY = {"TW": "TWD", "US": "USD", "JP": "JPY", "KR": "KRW", "CN": "CNY"}
MARKET_SESSIONS = {"盤前": "pre", "盤中": "intra", "盤後": "post"}
SESSION_LABEL = {"pre": "盤前", "intra": "盤中", "post": "盤後"}

OVERSEAS_NAMES = {
    "蘋果": ("US", "AAPL", "AAPL", "蘋果"), "微軟": ("US", "MSFT", "MSFT", "微軟"),
    "輝達": ("US", "NVDA", "NVDA", "輝達"), "英偉達": ("US", "NVDA", "NVDA", "輝達"),
    "特斯拉": ("US", "TSLA", "TSLA", "特斯拉"), "亞馬遜": ("US", "AMZN", "AMZN", "亞馬遜"),
    "谷歌": ("US", "GOOGL", "GOOGL", "谷歌"), "臉書": ("US", "META", "META", "Meta"),
    "波克夏": ("US", "BRK.B", "BRK-B", "波克夏"), "超微": ("US", "AMD", "AMD", "超微"),
    "博通": ("US", "AVGO", "AVGO", "博通"), "奈飛": ("US", "NFLX", "NFLX", "Netflix"),
    "迪士尼": ("US", "DIS", "DIS", "迪士尼"), "摩根大通": ("US", "JPM", "JPM", "摩根大通"),
    "台積電ADR": ("US", "TSM", "TSM", "台積電ADR"),
    "豐田": ("JP", "7203", "7203.T", "豐田"), "索尼": ("JP", "6758", "6758.T", "索尼"),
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
_IGNORED_EN_WORDS = {
    "K", "OK", "HI", "NO", "YES", "ETF", "LINE", "APP", "API", "AI", "PC",
    "TW", "US", "JP", "KR", "CN", "MA", "RSI", "MACD", "NEWS", "HELP",
    "FED", "CPI", "PPI", "GDP", "PMI", "FOMC", "EPS", "PE", "PB", "ROE",
}

US_INDEX_SPECS = [
    ("^DJI", "道瓊"),
    ("^IXIC", "那斯達克"),
    ("^GSPC", "標普500"),
    ("^SOX", "費半"),
    ("TSM", "台積電ADR"),
]
MACRO_SPECS = [
    ("^TNX", "美債10Y"),
    ("DX-Y.NYB", "美元指數"),
    ("TWD=X", "美元台幣"),
    ("GC=F", "黃金"),
    ("CL=F", "WTI原油"),
]

_cache_lock = threading.Lock()
_no_ai_var = contextvars.ContextVar("no_ai", default=False)
_NO_AI_PREFIX_RE = re.compile(r"^(?:純資料|純數據|不用\s*[aA][iI]|無\s*[aA][iI]|no\s*ai)[：:\s]+(.+)$", re.IGNORECASE)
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
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(0.35)
    raise RuntimeError(f"連線失敗（{type(last_err).__name__}）")


def http_get_json(url: str) -> dict:
    return json.loads(http_get(url).decode("utf-8", "replace"))


def _cached(key: str, ttl: int, fn):
    with _cache_lock:
        hit = _market_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    value = fn()
    with _cache_lock:
        _market_cache[key] = (time.time(), value)
    return value


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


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


def fmt_price(x):
    if x is None:
        return "無"
    if abs(x) >= 100:
        return f"{x:,.1f}".rstrip("0").rstrip(".")
    return f"{x:.2f}".rstrip("0").rstrip(".")


def fmt_lots_short(x):
    if x is None:
        return "無"
    lots = x / 1000.0
    if abs(lots) >= 10000:
        return f"{lots / 10000:+.1f}萬張"
    return f"{lots:+,.0f}張"


def fmt_yi(yuan) -> str:
    if yuan is None:
        return "無"
    return f"{yuan / 1e8:+,.1f}億"


def short_name(name: str, limit: int = 6) -> str:
    if not name:
        return ""
    return name if len(name) <= limit else name[:limit]


def clip_text(text: str, limit: int = MAX_REPLY_CHARS) -> str:
    t = (text or "").strip()
    if limit <= 0 or len(t) <= limit:
        return t
    return t[: max(1, limit - 1)].rstrip() + "…"


# ---------------------------------------------------------------- symbol parsing
_CODE_RE = re.compile(r"(?<!\d)(\d{4,6}[A-Za-z]?)(?!\d)")
_SUFFIX_MARKET = {"TW": "TW", "TWO": "TW", "T": "JP", "KS": "KR", "KQ": "KR",
                  "SS": "CN", "SZ": "CN", "BJ": "CN"}
_MARKET_PREFIX = [("美股", "US"), ("美國", "US"), ("日股", "JP"), ("日本", "JP"),
                  ("韓股", "KR"), ("韓國", "KR"), ("陸股", "CN"), ("A股", "CN"),
                  ("中國", "CN"), ("大陸", "CN"), ("台股", "TW"), ("台灣", "TW")]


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


def extract_code(text: str):
    cleaned = re.sub(r"(?<=\d)[kK](?=線|$|\s)", " K", text)
    for name in sorted(NAME_TO_CODE, key=len, reverse=True):
        if name in cleaned:
            return NAME_TO_CODE[name], CODE_TO_NAME[NAME_TO_CODE[name]]
    m = _CODE_RE.search(cleaned)
    if m:
        code = m.group(1).upper()
        return code, CODE_TO_NAME.get(code, "")
    return None, None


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
    # 6) 美股字母代號
    for tok in re.findall(r"(?<![A-Za-z])([A-Za-z]{1,5})(?![A-Za-z])", t):
        up = tok.upper()
        if up in _IGNORED_EN_WORDS:
            continue
        if tok.isupper() or up in KNOWN_US_TICKERS:
            return _sym("US", up, up)
    return None


# ---------------------------------------------------------------- command routing
def parse_command(text: str) -> dict:
    t = (text or "").strip()
    low = t.lower()
    compact = re.sub(r"\s+", "", t)

    if low in ("help", "說明", "功能", "選單", "menu", "?", "？") or "怎麼用" in t:
        return {"action": "help"}

    # 明確 AI 提問
    m_ai = re.match(r"^(?:問\s*[aA][iI]|[aA][iI]|問|銳評)\s+(.+)$", t)
    if m_ai:
        q = m_ai.group(1).strip()
        sym = parse_symbol(q)
        return {"action": "ai", "query": q, "sym": sym}

    # 盤前 / 盤中 / 盤後 / 大盤
    m_sess = re.fullmatch(r"(盤前|盤中|盤後)(銳評|短評|分析|報告)?", compact)
    if m_sess:
        return {"action": "market", "session": MARKET_SESSIONS[m_sess.group(1)], "query": t}
    if compact in ("大盤", "台股", "台股大盤", "分析師", "分析師短評", "市場分析",
                   "大盤分析", "今日短評", "市場短評", "大盤短評", "大盤銳評", "盤勢"):
        return {"action": "market", "session": "auto", "query": t}

    # 專題銳評（沒有指定個股時）
    sym = parse_symbol(t)
    if not sym:
        if any(k in t for k in ("三大法人", "法人買賣超", "法人動向", "法人")) and not any(k in t for k in ("總經", "個經")):
            return {"action": "market_inst", "query": t}
        if any(k in t for k in ("美股", "美盤", "費半", "那斯達克", "那指", "標普", "道瓊", "S&P", "Nasdaq")):
            return {"action": "us_market", "query": t}
        if any(k in t for k in ("世界局勢", "國際局勢", "地緣政治", "國際新聞", "世界", "國際", "戰爭", "關稅", "局勢", "全球")):
            return {"action": "world", "query": t}
        if any(k in t for k in ("個經", "個體經濟", "產業", "供應鏈", "定價權", "護城河", "毛利率", "市佔", "商業模式")):
            return {"action": "micro", "query": t}
        if any(k in t for k in ("總經", "總體經濟", "聯準會", "Fed", "CPI", "通膨", "降息", "升息", "匯率", "美債", "景氣", "GDP")) or re.search(r"(?<!毛)利率", t):
            return {"action": "macro", "query": t}
        return {"action": "ai_or_unknown", "query": t}

    # 個股指令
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
        return {"action": "news", "code": code, "name": name, "sym": sym}
    if any(k in t for k in ("法人", "籌碼", "外資", "投信")):
        return {"action": "institutional", "code": code, "name": name, "sym": sym}
    if any(k in t for k in ("多少錢", "股價", "報價", "現在", "即時", "價格", "多少", "幾元")):
        return {"action": "quote", "code": code, "name": name, "sym": sym}
    # 個股 + 分析 / 銳評 / AI / 或直接丟代號 -> 分析師銳評
    return {"action": "stock_analyst", "code": code, "name": name, "sym": sym, "query": t}


HELP_TEXT = (
    "【金融分析師指令】\n"
    "盤勢：盤前｜盤中｜盤後｜大盤\n"
    "總體：法人｜美股｜世界局勢｜總經｜個經\n"
    "個股：2330｜AAPL｜2330 週K｜2330 法人｜2330 新聞\n"
    "自由問：直接打問題，或「銳評 問題」\n"
    "不用AI：加前綴「純資料 / 不用AI / noai」"
)
WELCOME = (
    "歡迎！我是你的 AI 金融分析師。\n"
    "點下方按鈕看「盤前/盤中/盤後/法人/美股/世界局勢/總經/個經」銳評，"
    "或直接輸入「2330」「AAPL」進行個股分析。"
)


# ---------------------------------------------------------------- market data fetchers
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
            "volume_lots": _mis_float(m, "v"),
            "date": date, "time": m.get("t") or m.get("%") or "",
            "source": "TWSE MIS",
        }
    raise RuntimeError(f"查無 {code}")


def is_market_open_now(q: dict) -> bool:
    now = now_taipei()
    if q["date"] != now.strftime("%Y-%m-%d") or now.weekday() >= 5:
        return False
    return (9, 0) <= (now.hour, now.minute) <= (13, 30)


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
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        pct = ((price / prev - 1) * 100) if (price is not None and prev) else None
        return {
            "market": sym["market"], "code": sym["code"], "symbol": symbol,
            "name": sym["name"] or meta.get("shortName") or meta.get("longName") or "",
            "currency": meta.get("currency") or MARKET_CURRENCY.get(sym["market"], ""),
            "price": price, "prev_close": prev, "pct": pct,
            "volume": meta.get("regularMarketVolume"),
            "time_taipei": when, "source": "Yahoo",
        }
    if any(x.endswith(".BJ") for x in sym["symbols"]):
        raise RuntimeError("不支援北交所(.BJ)")
    raise RuntimeError(f"查無 {sym['code']}")


def fetch_quotes_batch(specs: list, cache_key: str, ttl: int = 300) -> list:
    def _fetch():
        out = []
        with ThreadPoolExecutor(max_workers=len(specs) or 1) as pool:
            futs = [
                pool.submit(_safe, lambda s=sym: fetch_overseas_quote(_sym("US", s, s, lbl)))
                for sym, lbl in specs
            ]
            for (_, lbl), fut in zip(specs, futs):
                q = fut.result()
                if q and q.get("price") is not None:
                    q["label"] = lbl
                    out.append(q)
        return out
    return _cached(cache_key, ttl, _fetch)


def format_batch_lines(items: list) -> str:
    if not items:
        return "（暫無即時報價）"
    parts = []
    for q in items:
        pct_txt = f"{q['pct']:+.2f}%" if q.get("pct") is not None else ""
        parts.append(f"{q['label']} {fmt_price(q['price'])}({pct_txt})")
    return "｜".join(parts)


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


def fetch_rss_news(query: str, limit: int = 5) -> list:
    url = (f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}"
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


def fetch_tw_index_mis():
    url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw&json=1&delay=0"
    data = http_get_json(url)
    arr = data.get("msgArray") or []
    if not arr:
        return None
    m = arr[0]
    price = _mis_float(m, "z") or _mis_float(m, "pz")
    prev = _mis_float(m, "y")
    date_raw = m.get("d") or ""
    date = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}" if len(date_raw) == 8 else date_raw
    pct = ((price / prev - 1) * 100) if (price is not None and prev) else None
    return {"price": price, "prev": prev, "pct": pct, "date": date, "time": m.get("t") or ""}


def _roc_to_iso(roc: str) -> str:
    roc = str(roc).strip()
    if len(roc) == 7 and roc.isdigit():
        return f"{int(roc[:3]) + 1911}-{roc[3:5]}-{roc[5:7]}"
    return roc


def fetch_index_close_day():
    def _fetch():
        rows = http_get_json("https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX")
        for r in rows:
            if r.get("指數") == "發行量加權股價指數":
                sign = -1 if str(r.get("漲跌", "")).strip() == "-" else 1
                return {
                    "date": _roc_to_iso(r["日期"]),
                    "close": float(str(r["收盤指數"]).replace(",", "")),
                    "change": sign * float(str(r["漲跌點數"]).replace(",", "")),
                    "pct": float(r["漲跌百分比"]),
                }
        return None
    return _cached("index_close_day", 600, _fetch)


def fetch_bfi82u() -> dict:
    def _fetch():
        data = http_get_json("https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&response=json")
        if data.get("stat") != "OK":
            raise RuntimeError("BFI82U 查無資料")
        date_raw = data.get("date", "")
        date = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}" if len(date_raw) == 8 else date_raw

        def num(s):
            try:
                return int(str(s).replace(",", ""))
            except ValueError:
                return 0

        vals = {row[0]: num(row[3]) for row in data.get("data", [])}
        foreign = vals.get("外資及陸資(不含外資自營商)", 0) + vals.get("外資自營商", 0)
        dealer = vals.get("自營商(自行買賣)", 0) + vals.get("自營商(避險)", 0)
        return {
            "date": date,
            "foreign": foreign,
            "trust": vals.get("投信", 0),
            "dealer": dealer,
            "total": vals.get("合計", 0),
        }
    return _cached("bfi82u", 600, _fetch)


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
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={date_str}&selectType=ALL&response=json"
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
            out[row[i_code].strip()] = (
                num(row[i_f1]) + num(row[i_f2]),
                num(row[i_trust]), num(row[i_dealer]), num(row[i_total]),
            )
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
            table = _safe(lambda d=day.strftime("%Y%m%d"): _t86_day(d))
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


# ---------------------------------------------------------------- technical indicators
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
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g, avg_l = sum(gains[:14]) / 14, sum(losses[:14]) / 14
    for i in range(14, len(gains)):
        avg_g = (avg_g * 13 + gains[i]) / 14
        avg_l = (avg_l * 13 + losses[i]) / 14
    return 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)


def macd_hist(closes: list):
    if len(closes) < 35:
        return None, None
    fast, slow = ema_series(closes, 12), ema_series(closes, 26)
    macd = [f - s for f, s in zip(fast, slow)]
    signal = ema_series(macd, 9)
    return macd[-1], macd[-1] - signal[-1]


def analyze_metrics(code: str, name: str, sym: dict = None) -> dict:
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
    day_chg = closes[-1] - closes[-2] if len(closes) > 1 else 0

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
        score += 0.5 if day_chg > 0 else (-0.5 if day_chg < 0 else 0)

    inst_text = ""
    if sym["market"] == "TW":
        inst = _safe(lambda: fetch_institutional(code, 20))
        if inst and inst.get("found"):
            s5, s20 = inst["sums"][5], inst["sums"][20]
            score += 1 if s20["total"] > 0 else -1
            score += 0.5 if s5["total"] > 0 else -0.5
            inst_text = (f"近5日外資{fmt_lots_short(s5['foreign'])}/"
                         f"投信{fmt_lots_short(s5['trust'])}/合計{fmt_lots_short(s5['total'])}；"
                         f"近20日合計{fmt_lots_short(s20['total'])}")

    verdict = "偏多" if score >= 1 else ("偏空" if score <= -1 else "中性")
    return {
        "code": code, "name": name, "last": last, "date": last_date,
        "ma5": ma5, "ma20": ma20, "ma60": ma60,
        "rsi": rsi, "macd_hist": hist, "ret5": ret5, "ret20": ret20,
        "vol_ratio": vol_ratio, "score": score, "verdict": verdict,
        "support": min(r["low"] for r in rows[-20:]),
        "resistance": max(r["high"] for r in rows[-20:]),
        "inst_text": inst_text,
    }


# ---------------------------------------------------------------- Gemini Analyst AI
def call_gemini(topic: str, question: str, context: str = "", fallback: str = "") -> str:
    if _no_ai_var.get():
        return fallback or "已略過 AI；此主題目前無純資料摘要。"
    api_key = os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip().strip('"').strip("'")
    if not api_key:
        return fallback or "請先設定 GEMINI_API_KEY 環境變數。"
    model = os.environ.get("GEMINI_MODEL", GEMINI_MODEL).strip() or "gemini-3.5-flash-lite"
    system_prompt = (
        "你是一位犀利、專業、重視數據的臺灣金融市場分析師，使用繁體中文（臺灣用語）。"
        f"現在時間（台北）：{now_taipei().strftime('%Y-%m-%d %H:%M')}。"
        "風格：銳評——結論先行、點出核心驅動力與關鍵矛盾、敢講風險但論點有憑有據、不說空話與官腔。"
        "嚴格規則："
        f"1. 純文字、不使用 Markdown/星號/項目符號，字數控制在 {MAX_REPLY_CHARS} 字以內。"
        "2. 只依據提供的背景資料與總經/個經常識分析，若無即時數字絕不捏造價格。"
        "3. 不給明確買賣指令（如叫人買進/放空），結尾點出關鍵觀察指標或風險。"
    )
    user_parts = [f"主題：{topic}"]
    if context:
        user_parts.append(f"即時資料與新聞：\n{context}")
    user_parts.append(f"提問：{question}")
    payload = json.dumps({
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": "\n\n".join(user_parts)}]}],
        "generationConfig": {"temperature": 0.45, "maxOutputTokens": 400},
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
            400: "AI 請求或金鑰格式有誤(400)",
            401: "AI 金鑰無效(401)",
            403: "AI 金鑰無權限(403)",
            404: "AI 模型不存在(404)",
            429: "AI 額度或頻率已滿(429)",
        }
        prefix = err_map.get(exc.code, f"AI 異常({exc.code})")
        return f"{prefix}\n{fallback}" if fallback else prefix
    except Exception as exc:  # noqa: BLE001
        print(f"[error] Gemini request failed: {exc!r}", file=sys.stderr)
        return fallback or "AI 連線失敗，請稍後再試。"
    candidates = data.get("candidates") or []
    if not candidates:
        return fallback or "AI 未回傳內容，請稍後再試。"
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    answer = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    answer = re.sub(r"\n{3,}", "\n\n", answer)
    answer = answer.replace("**", "").replace("##", "").strip()
    return clip_text(answer, MAX_REPLY_CHARS) if answer else (fallback or "AI 未回傳內容。")


# ---------------------------------------------------------------- analyst handlers
def session_for_time(now: datetime) -> str:
    if now.weekday() >= 5:
        return "post"
    minutes = now.hour * 60 + now.minute
    if minutes < 9 * 60:
        return "pre"
    if minutes <= 13 * 60 + 30:
        return "intra"
    return "post"


def analyst_market(session: str = "auto") -> str:
    now = now_taipei()
    if session == "auto":
        session = session_for_time(now)
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_mis = pool.submit(_safe, fetch_tw_index_mis)
        f_cls = pool.submit(_safe, fetch_index_close_day)
        f_inst = pool.submit(_safe, fetch_bfi82u)
        f_us = pool.submit(_safe, lambda: fetch_quotes_batch(US_INDEX_SPECS, "us_idx", 300))
        f_news = pool.submit(_safe, lambda: fetch_rss_news("台股 when:1d", 5))
        mis, close_day, inst, us_items, news = (
            f_mis.result(), f_cls.result(), f_inst.result(), f_us.result(), f_news.result()
        )

    lines = []
    if session == "pre" and close_day:
        lines.append(f"台股前收（{close_day['date']}）：{close_day['close']:,.0f}（{close_day['pct']:+.2f}%）")
    elif mis and mis.get("price") is not None:
        pct = f"{mis['pct']:+.2f}%" if mis.get("pct") is not None else ""
        lines.append(f"加權指數（{mis['date']} {mis['time'][:5]}）：{mis['price']:,.0f}（{pct}）")
    elif close_day:
        lines.append(f"加權指數（{close_day['date']}）：{close_day['close']:,.0f}（{close_day['pct']:+.2f}%）")
    if inst:
        lines.append(
            f"三大法人（{inst['date']}）：外資{fmt_yi(inst['foreign'])}、"
            f"投信{fmt_yi(inst['trust'])}、自營商{fmt_yi(inst['dealer'])}、合計{fmt_yi(inst['total'])}"
        )
    if us_items:
        lines.append("美股參考：" + format_batch_lines(us_items))
    if news:
        lines.append("台股新聞：" + "；".join(n["title"] for n in news[:4]))

    ctx = "\n".join(lines)
    fallback = clip_text(
        f"【{SESSION_LABEL[session]}】" + (lines[0] if lines else "資料暫無"), MAX_REPLY_CHARS
    )
    q = f"請做台股{SESSION_LABEL[session]}分析師銳評，點出多空關鍵、法人態度、美股連動與操作心法風險。"
    return call_gemini(f"台股{SESSION_LABEL[session]}銳評", q, ctx, fallback)


def analyst_market_inst() -> str:
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_inst = pool.submit(_safe, fetch_bfi82u)
        f_news = pool.submit(_safe, lambda: fetch_rss_news("台股 三大法人 外資 投信 when:1d", 4))
        inst, news = f_inst.result(), f_news.result()
    lines = []
    if inst:
        lines.append(
            f"BFI82U（{inst['date']}）：外資{fmt_yi(inst['foreign'])}、"
            f"投信{fmt_yi(inst['trust'])}、自營商{fmt_yi(inst['dealer'])}、合計{fmt_yi(inst['total'])}"
        )
    if news:
        lines.append("籌碼新聞：" + "；".join(n["title"] for n in news[:3]))
    fallback = clip_text(lines[0] if lines else "法人資料暫無/待公布。", MAX_REPLY_CHARS)
    return call_gemini(
        "台股三大法人買賣超銳評",
        "解讀三大法人動向（外資、投信、自營商是否對作）及短線籌碼風險。",
        "\n".join(lines), fallback
    )


def analyst_us_market() -> str:
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_us = pool.submit(_safe, lambda: fetch_quotes_batch(US_INDEX_SPECS, "us_idx", 300))
        f_news = pool.submit(_safe, lambda: fetch_rss_news("美股 費半 輝達 聯準會 when:1d", 5))
        us_items, news = f_us.result(), f_news.result()
    lines = []
    if us_items:
        lines.append("美股主要指數：" + format_batch_lines(us_items))
    if news:
        lines.append("美股頭條：" + "；".join(n["title"] for n in news[:4]))
    fallback = clip_text("美股：" + format_batch_lines(us_items or []), MAX_REPLY_CHARS)
    return call_gemini(
        "美股盤勢與台股連動銳評",
        "分析美股四大指數與台積電ADR強弱，點出對台股電子股與大盤的影響。",
        "\n".join(lines), fallback
    )


def analyst_world(query: str) -> str:
    news = _safe(lambda: fetch_rss_news("國際 財經 地緣政治 關稅 when:2d", 6)) or []
    ctx = "國際頭條：" + "；".join(f"{n['title']}({n['time']})" for n in news[:5]) if news else ""
    fallback = clip_text(news[0]["title"] if news else "國際局勢新聞暫無。", MAX_REPLY_CHARS)
    return call_gemini(
        "世界局勢與地緣政治銳評",
        f"{query}（請分析對全球股市、原物料與台股的傳導風險）",
        ctx, fallback
    )


def analyst_macro(query: str) -> str:
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_m = pool.submit(_safe, lambda: fetch_quotes_batch(MACRO_SPECS, "macro_idx", 300))
        f_n = pool.submit(_safe, lambda: fetch_rss_news("總經 聯準會 通膨 利率 匯率 when:2d", 5))
        macro_items, news = f_m.result(), f_n.result()
    lines = []
    if macro_items:
        lines.append("總經市場指標：" + format_batch_lines(macro_items))
    if news:
        lines.append("總經新聞：" + "；".join(n["title"] for n in news[:4]))
    fallback = clip_text("總經：" + format_batch_lines(macro_items or []), MAX_REPLY_CHARS)
    return call_gemini(
        "總體經濟銳評",
        f"{query}（請結合利率、美元、通膨與資金流向銳評）",
        "\n".join(lines), fallback
    )


def analyst_micro(query: str) -> str:
    news = _safe(lambda: fetch_rss_news("台灣 產業 供應鏈 財報 毛利 when:2d", 5)) or []
    ctx = "產業新聞：" + "；".join(n["title"] for n in news[:4]) if news else ""
    fallback = clip_text(news[0]["title"] if news else "請提供想分析的產業或個經主題。", MAX_REPLY_CHARS)
    return call_gemini(
        "個體經濟與產業銳評",
        f"{query}（請從供需、定價權、護城河與毛利率角度銳評）",
        ctx, fallback
    )


def _display_name(sym: dict) -> str:
    if sym["name"]:
        return sym["name"]
    if sym["market"] != "TW":
        q = _safe(lambda: fetch_overseas_quote(sym))
        return q["name"] if q else ""
    return CODE_TO_NAME.get(sym["code"], "")


def analyst_stock(sym: dict, query: str = "") -> str:
    code = sym["code"]
    name = _display_name(sym)
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_q = pool.submit(_safe, lambda: fetch_quote(code) if sym["market"] == "TW" else fetch_overseas_quote(sym))
        f_m = pool.submit(_safe, lambda: analyze_metrics(code, name, sym))
        f_n = pool.submit(_safe, lambda: fetch_rss_news(f"{name} {code}".strip(), 4))
        q, m, news = f_q.result(), f_m.result(), f_n.result()
    if not q and not m:
        raise RuntimeError(f"查無 {code}")
    lines = [f"標的：{code} {name}（{MARKET_LABEL.get(sym['market'], '')}）"]
    if q:
        if sym["market"] == "TW":
            pct = ((q["price"] / q["prev_close"] - 1) * 100) if (q.get("price") and q.get("prev_close")) else None
            tag = "即時" if is_market_open_now(q) else f"{q['date']}收"
            lines.append(f"報價：{fmt_price(q['price'])}元（{pct:+.2f}%）量{q.get('volume_lots', 0):,.0f}張 [{tag}]" if pct is not None else f"報價：{fmt_price(q['price'])}元 [{tag}]")
        else:
            pct = f"{q['pct']:+.2f}%" if q.get("pct") is not None else ""
            lines.append(f"報價：{fmt_price(q['price'])} {q['currency']}（{pct}）")
    if m:
        rsi_txt = f"RSI={m['rsi']:.0f}" if m["rsi"] is not None else ""
        lines.append(
            f"技術面（{m['date']}）：評分{m['score']:+.1f}({m['verdict']}) {rsi_txt} "
            f"支撐{fmt_price(m['support'])} 壓力{fmt_price(m['resistance'])}"
        )
        if m.get("inst_text"):
            lines.append("三大法人：" + m["inst_text"])
    if news:
        lines.append("近期新聞：" + "；".join(n["title"] for n in news[:3]))
    fallback = clip_text(" ".join(lines[:2]), MAX_REPLY_CHARS)
    prompt_q = query if query and len(query) > len(code) + 2 else f"請給 {code} {name} 分析師銳評（技術面、籌碼面、關鍵價位與最大風險）。"
    return call_gemini(f"個股銳評：{code} {name}", prompt_q, "\n".join(lines), fallback)


def format_quote_only(sym: dict) -> str:
    if sym["market"] == "TW":
        q = fetch_quote(sym["code"])
        pct = ((q["price"] / q["prev_close"] - 1) * 100) if (q.get("price") and q.get("prev_close")) else None
        arrow = "▲" if (pct or 0) > 0 else ("▼" if (pct or 0) < 0 else "－")
        tag = f"即時 {q['time'][:5]}" if is_market_open_now(q) else f"{q['date']} 收盤"
        vol = f"{q['volume_lots']:,.0f}張" if q.get("volume_lots") is not None else "無"
        chg = f"{arrow} {pct:+.2f}%" if pct is not None else arrow
        return f"{q['code']} {q['name']} {fmt_price(q['price'])}元 {chg}\n量 {vol}｜{tag}（TWSE MIS）"
    q = fetch_overseas_quote(sym)
    arrow = "▲" if (q.get("pct") or 0) > 0 else ("▼" if (q.get("pct") or 0) < 0 else "－")
    chg = f"{arrow} {q['pct']:+.2f}%" if q.get("pct") is not None else arrow
    when = q["time_taipei"].strftime("%m/%d %H:%M") if q.get("time_taipei") else "無"
    return f"{q['code']} {q['name']} {fmt_price(q['price'])} {q['currency']} {chg}\n{when}（Yahoo）"


def format_news_only(sym: dict) -> str:
    name = _display_name(sym)
    items = fetch_rss_news(f"{name} {sym['code']}".strip(), 3)
    if not items:
        return f"{sym['code']} 目前查無相關新聞。"
    lines = [f"{sym['code']} {name} 最新新聞："]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. {it['title']}({it['source']} {it['time']})")
        if INCLUDE_NEWS_URL and it.get("link"):
            lines.append(it["link"])
    return clip_text("\n".join(lines), 0 if INCLUDE_NEWS_URL else MAX_REPLY_CHARS)


def analyst_stock_inst(sym: dict) -> str:
    if sym["market"] != "TW":
        return "海外股無台股三大法人資料。"
    code, name = sym["code"], _display_name(sym)
    inst = fetch_institutional(code)
    if not inst["found"]:
        return f"查無 {code} 法人資料（T86僅涵蓋上市股）。"
    s5, s20 = inst["sums"][5], inst["sums"][20]
    latest = inst["days"][0]
    ctx = (
        f"標的：{code} {name}（{inst['from']}～{inst['to']}）\n"
        f"最新({latest[0]})：外資{fmt_lots_short(latest[1])}、投信{fmt_lots_short(latest[2])}、自營{fmt_lots_short(latest[3])}、合計{fmt_lots_short(latest[4])}\n"
        f"近5日：外資{fmt_lots_short(s5['foreign'])}、投信{fmt_lots_short(s5['trust'])}、合計{fmt_lots_short(s5['total'])}\n"
        f"近20日合計：{fmt_lots_short(s20['total'])}"
    )
    fallback = clip_text(ctx, MAX_REPLY_CHARS)
    return call_gemini(
        f"{code} 三大法人籌碼銳評",
        "請銳評這檔股票的法人籌碼結構與短線續航力/風險。",
        ctx, fallback
    )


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


# ---------------------------------------------------------------- Quick Reply & routing
def _qr_item(label: str, text: str) -> dict:
    return {
        "type": "action",
        "action": {"type": "message", "label": label[:20], "text": text},
    }


def _symbol_query_prefix(sym: dict) -> str:
    if sym["market"] in ("JP", "KR", "CN"):
        return f"{MARKET_LABEL[sym['market']]} {sym['code']}"
    return sym["code"]


def general_quick_reply() -> dict:
    return {
        "items": [
            _qr_item("盤前", "盤前"),
            _qr_item("盤中", "盤中"),
            _qr_item("盤後", "盤後"),
            _qr_item("大盤", "大盤"),
            _qr_item("法人", "法人"),
            _qr_item("美股", "美股"),
            _qr_item("世界局勢", "世界局勢"),
            _qr_item("總經", "總經"),
            _qr_item("個經", "個經"),
        ]
    }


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
        _qr_item("銳評", f"{prefix} 銳評"),
        _qr_item("美股", "美股"),
        _qr_item("總經", "總經"),
    ])
    return {"items": items}


def attach_quick_reply(messages: list, quick_reply: dict) -> list:
    if messages and quick_reply:
        messages[-1]["quickReply"] = quick_reply
    return messages


def text_msg(text: str, limit: int = MAX_REPLY_CHARS, quick_reply: dict = None) -> dict:
    msg = {"type": "text", "text": clip_text(text, limit)}
    if quick_reply:
        msg["quickReply"] = quick_reply
    return msg


def _do_stock_action(action: str, sym: dict, cmd: dict) -> list:
    code = sym["code"]
    qr = stock_quick_reply(sym)
    if action == "quote":
        return attach_quick_reply([text_msg(format_quote_only(sym))], qr)
    if action == "news":
        raw = format_news_only(sym)
        return attach_quick_reply([text_msg(raw, limit=0 if INCLUDE_NEWS_URL else MAX_REPLY_CHARS)], qr)
    if action == "institutional":
        return attach_quick_reply([text_msg(analyst_stock_inst(sym))], qr)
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
    return attach_quick_reply([text_msg(analyst_stock(sym, cmd.get("query", "")))], qr)


def handle_text(text: str) -> list:
    raw_text = (text or "").strip()
    no_ai = False
    m_noai = _NO_AI_PREFIX_RE.match(raw_text)
    if m_noai:
        no_ai = True
        raw_text = m_noai.group(1).strip()
    token = _no_ai_var.set(no_ai)
    try:
        return _handle_text_inner(raw_text, no_ai)
    finally:
        _no_ai_var.reset(token)


def _handle_text_inner(text: str, no_ai: bool = False) -> list:
    cmd = parse_command(text)
    action = cmd["action"]
    gqr = general_quick_reply()
    if action == "help":
        return [text_msg(HELP_TEXT, quick_reply=gqr)]
    if action == "market":
        return [text_msg(analyst_market(cmd.get("session", "auto")), quick_reply=gqr)]
    if action == "market_inst":
        return [text_msg(analyst_market_inst(), quick_reply=gqr)]
    if action == "us_market":
        return [text_msg(analyst_us_market(), quick_reply=gqr)]
    if action == "world":
        return [text_msg(analyst_world(cmd.get("query", text)), quick_reply=gqr)]
    if action == "macro":
        return [text_msg(analyst_macro(cmd.get("query", text)), quick_reply=gqr)]
    if action == "micro":
        return [text_msg(analyst_micro(cmd.get("query", text)), quick_reply=gqr)]
    if action == "ai":
        sym = cmd.get("sym")
        if sym:
            return attach_quick_reply([text_msg(analyst_stock(sym, cmd.get("query", text)))], stock_quick_reply(sym))
        return [text_msg(call_gemini("金融分析師自由問答", cmd.get("query", text)), quick_reply=gqr)]
    if action == "ai_or_unknown":
        if not no_ai and os.environ.get("GEMINI_API_KEY", GEMINI_API_KEY).strip():
            return [text_msg(call_gemini("金融分析師自由問答", text), quick_reply=gqr)]
        return [text_msg(HELP_TEXT, quick_reply=gqr)]

    sym = cmd["sym"]
    code = sym["code"]
    try:
        return _do_stock_action(action, sym, cmd)
    except Exception as primary_exc:  # noqa: BLE001
        print(f"[warn] {action} {code} failed: {primary_exc!r}", file=sys.stderr)
        for fb in sym.get("fallbacks") or []:
            try:
                msgs = _do_stock_action(action, fb, cmd)
            except Exception:
                continue
            prefix = f"({MARKET_LABEL[fb['market']]}) "
            if msgs and msgs[0].get("type") == "text":
                existing_qr = msgs[0].get("quickReply")
                msgs[0] = text_msg(prefix + msgs[0]["text"], quick_reply=existing_qr)
            return msgs
        return [text_msg(f"查無 {code} 資料，請確認代號或稍後再試。", quick_reply=gqr)]


# ---------------------------------------------------------------- LINE API & HTTP server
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
    print(f"LINE analyst bot listening on :{port}  (POST /webhook, GET /health)")
    server.serve_forever()


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "ask" and len(args) >= 2:
        for msg in handle_text(" ".join(args[1:])):
            print(msg.get("text") or msg)
    elif args and args[0] == "chart" and len(args) >= 3:
        _sym_cli = parse_symbol(args[1])
        if not _sym_cli:
            print(f"無法解析：{args[1]}")
            sys.exit(1)
        print(make_chart(_sym_cli["code"], _display_name(_sym_cli), args[2], _sym_cli))
    else:
        serve()