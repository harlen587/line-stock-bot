#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LINE 股票查詢機器人（哈尼專用）

功能：對話查詢台股、美股、日股、韓股、陸股股價、K 線圖（日/週/月/年）、
新聞、台股三大法人累積買賣超，
透明評分的個股分析結論，以及依財經新聞、漲跌、法人進出、強勢/弱勢股
整理的市場分析師盤前/盤中/盤後短評。

資料來源（皆為公開資料，只用真實數據）：
- 即時報價/加權指數：台灣證交所 MIS（mis.twse.com.tw），盤中即時、盤後為最後成交價
- 歷史 OHLC 與海外報價：Yahoo Finance chart API（台股 .TW/.TWO、美股無後綴、
  日股 .T、韓股 .KS/.KQ、陸股 .SS/.SZ；北交所 .BJ 經實測 Yahoo 不支援，會明說）
- 三大法人：台灣證交所 T86（個股，僅上市）與 BFI82U（全市場買賣超金額）
- 全市場日行情/漲跌家數/成交金額：證交所 OpenAPI STOCK_DAY_ALL、MI_INDEX
- 新聞：Google News RSS（zh-TW）

誠實原則：每則回覆標示資料日期/時間與來源；非交易時段明確標示
「最後交易日」，絕不把舊資料冒充即時；查無資料就說查無/待公布。

本機器人不下單、不提供投資建議；分析結論僅供參考，投資決定由使用者自己做。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CHART_DIR = Path(os.environ.get("CHART_DIR", BASE_DIR / "charts"))
CACHE_DIR = Path(os.environ.get("CACHE_DIR", BASE_DIR / "cache"))
TAIPEI = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (compatible; LineStockBot/1.0)"}
DISCLAIMER = "※ 以上為公開資料整理與指標評分，僅供參考，不構成投資建議；投資決定請依自身風險承受度自行判斷，本機器人不下單。"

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
CODE_TO_NAME = {}
for _n, _c in NAME_TO_CODE.items():
    CODE_TO_NAME.setdefault(_c, _n)
CODE_TO_NAME.update({
    "0050": "元大台灣50", "00981A": "主動統一台股增長", "00992A": "主動群益科技創新",
    "00406A": "主動中信台灣收益", "00929": "復華台灣科技優息", "2330": "台積電",
    "0056": "元大高股息", "00878": "國泰永續高股息", "00919": "群益台灣精選高息",
})

PERIOD_LABEL = {"day": "日K", "week": "週K", "month": "月K", "year": "年K"}
# period -> (Yahoo range, 說明)
PERIOD_RANGE = {"day": "6mo", "week": "2y", "month": "5y", "year": "10y"}

_history_cache: dict = {}


# ---------------------------------------------------------------- utilities
def now_taipei() -> datetime:
    return datetime.now(TAIPEI)


def http_get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    last_err = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - retry once, then surface
            last_err = exc
            time.sleep(0.6)
    raise RuntimeError(f"連線失敗：{url}（{last_err}）")


def http_get_json(url: str) -> dict:
    return json.loads(http_get(url).decode("utf-8", "replace"))


def fmt_num(x, digits=2):
    if x is None:
        return "查無"
    if abs(x) >= 1000:
        return f"{x:,.{digits}f}"
    return f"{x:.{digits}f}"


def fmt_signed(x, digits=2):
    if x is None:
        return "查無"
    return f"{x:+,.{digits}f}"


def fmt_shares(x):
    """股數 -> 張（1 張 = 1000 股），法人買賣超常用單位。"""
    if x is None:
        return "查無"
    lots = x / 1000.0
    return f"{lots:+,.0f} 張（{x:+,} 股）"


# ---------------------------------------------------------------- parsing
_CODE_RE = re.compile(r"(?<!\d)(\d{4,6}[A-Za-z]?)(?!\d)")


def extract_code(text: str):
    """從句子裡找股票代號或已知名稱；回傳 (code, name) 或 (None, None)。"""
    # 名稱優先（最長匹配，避免「台灣50」蓋掉「元大台灣50」）
    for name in sorted(NAME_TO_CODE, key=len, reverse=True):
        if name in text:
            return NAME_TO_CODE[name], CODE_TO_NAME[NAME_TO_CODE[name]]
    m = _CODE_RE.search(text)
    if m:
        code = m.group(1).upper()
        return code, CODE_TO_NAME.get(code, "")
    return None, None



# ---------------------------------------------------------------- overseas symbols
# 消歧原則：台股優先。純數字代號先當台股查，查無才依序嘗試海外並標明市場；
# 海外最可靠的查法是帶市場前綴（美股/日股/韓股/陸股）、Yahoo 後綴
# （.T/.KS/.KQ/.SS/.SZ）或公司名稱。美股字母代號（AAPL）與台股不衝突，可直接查。
MARKET_LABEL = {"TW": "台股", "US": "美股", "JP": "日股", "KR": "韓股", "CN": "陸股"}
MARKET_CURRENCY = {"TW": "TWD", "US": "USD", "JP": "JPY", "KR": "KRW", "CN": "CNY"}

# 名稱 -> (市場, 顯示代號, Yahoo symbol 或候選 list, 中文名)
OVERSEAS_NAMES = {
    "蘋果": ("US", "AAPL", "AAPL", "蘋果"), "微軟": ("US", "MSFT", "MSFT", "微軟"),
    "輝達": ("US", "NVDA", "NVDA", "輝達"), "英偉達": ("US", "NVDA", "NVDA", "輝達"),
    "特斯拉": ("US", "TSLA", "TSLA", "特斯拉"), "亞馬遜": ("US", "AMZN", "AMZN", "亞馬遜"),
    "谷歌": ("US", "GOOGL", "GOOGL", "谷歌"), "臉書": ("US", "META", "META", "Meta"),
    "波克夏": ("US", "BRK.B", "BRK-B", "波克夏"), "超微": ("US", "AMD", "AMD", "超微"),
    "博通": ("US", "AVGO", "AVGO", "博通"), "奈飛": ("US", "NFLX", "NFLX", "Netflix"),
    "迪士尼": ("US", "DIS", "DIS", "迪士尼"), "摩根大通": ("US", "JPM", "JPM", "摩根大通"),
    "台積電ADR": ("US", "TSM", "TSM", "台積電 ADR"),
    "豐田": ("JP", "7203", "7203.T", "豐田"), "トヨタ": ("JP", "7203", "7203.T", "豐田"),
    "索尼": ("JP", "6758", "6758.T", "索尼"), "ソニー": ("JP", "6758", "6758.T", "索尼"),
    "任天堂": ("JP", "7974", "7974.T", "任天堂"), "軟銀": ("JP", "9984", "9984.T", "軟銀"),
    "本田": ("JP", "7267", "7267.T", "本田"), "日立": ("JP", "6501", "6501.T", "日立"),
    "優衣庫": ("JP", "9983", "9983.T", "迅銷（優衣庫）"),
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
KNOWN_US_TICKERS = {"AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "GOOG", "META",
                    "AMD", "AVGO", "NFLX", "DIS", "JPM", "TSM", "SPY", "QQQ", "VOO",
                    "BRK", "INTC", "MU", "ARM", "PLTR", "COIN", "MSTR"}


def _sym(market, code, symbol, name="", fallbacks=None):
    symbols = symbol if isinstance(symbol, list) else [symbol]
    return {"market": market, "code": code, "symbols": symbols,
            "name": name, "fallbacks": fallbacks or []}


def cn_suffix(code: str):
    """陸股 6 碼依開頭判斷交易所後綴；北交所回 .BJ（Yahoo 實測不支援）。"""
    if code[:3] in ("600", "601", "603", "605", "688", "689", "900"):
        return ".SS"   # 上交所（含科創板 688）
    if code[:3] in ("000", "001", "002", "003", "200", "300", "301"):
        return ".SZ"   # 深交所（含創業板 300）
    if code.startswith(("4", "8")) or code.startswith("920"):
        return ".BJ"   # 北交所
    return None


def overseas_fallbacks(code: str) -> list:
    """純數字代號台股查無時，依序嘗試的海外候選（標明市場）。"""
    out = []
    if re.fullmatch(r"\d{4}", code):
        out.append(_sym("JP", code, f"{code}.T"))
    elif re.fullmatch(r"\d{6}", code):
        suffix = cn_suffix(code)
        if suffix and suffix != ".BJ":
            out.append(_sym("CN", code, code + suffix))
        if suffix == ".BJ":
            out.append(_sym("CN", code, code + ".BJ"))
        out.append(_sym("KR", code, [f"{code}.KS", f"{code}.KQ"]))
    return out


_SUFFIX_MARKET = {"TW": "TW", "TWO": "TW", "T": "JP", "KS": "KR", "KQ": "KR",
                  "SS": "CN", "SZ": "CN", "BJ": "CN"}
_MARKET_PREFIX = [("美股", "US"), ("美國", "US"), ("日股", "JP"), ("日本", "JP"),
                  ("韓股", "KR"), ("韓國", "KR"), ("陸股", "CN"), ("A股", "CN"),
                  ("中國", "CN"), ("大陸", "CN"), ("台股", "TW"), ("台灣", "TW")]


def parse_symbol(text: str):
    """解析標的：回傳 {market, code, symbols, name, fallbacks} 或 None。"""
    t = text or ""
    # 1) 明確 Yahoo 後綴：7203.T / 005930.KS / 600519.SS / 000001.SZ / 2330.TW
    m = re.search(r"(?<![A-Za-z0-9])([A-Za-z0-9]{1,10})\.(TW|TWO|T|KS|KQ|SS|SZ|BJ)(?![A-Za-z])", t)
    if m:
        base, suffix = m.group(1).upper(), m.group(2)
        market = _SUFFIX_MARKET[suffix]
        name = CODE_TO_NAME.get(base, "") if market == "TW" else ""
        return _sym(market, base, f"{base}.{suffix}", name)
    # 2) 美股含點/斜線代號：BRK.B / BRK/B -> Yahoo BRK-B
    m = re.search(r"(?<![A-Za-z])([A-Za-z]{1,5})[./]([A-Za-z])(?![A-Za-z])", t)
    if m:
        disp = f"{m.group(1).upper()}.{m.group(2).upper()}"
        return _sym("US", disp, disp.replace(".", "-"))
    # 3) 市場前綴：美股 NVDA / 日股 7203 / 韓股三星電子 / 陸股茅台 / 陸股 600519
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
            if m and m.group(1).upper() not in ("K",):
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
        else:  # TW 前綴：照台股解析
            code, name = extract_code(rest)
            if code:
                return _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name)
        break
    # 4) 海外公司名稱（蘋果股價 / 豐田 / 三星電子 / 茅台）
    for name in sorted(OVERSEAS_NAMES, key=len, reverse=True):
        if name in t:
            mk, code, symbol, zh = OVERSEAS_NAMES[name]
            return _sym(mk, code, symbol, zh)
    # 5) 台股名稱/代號（既有行為優先）；純數字附海外 fallback
    code, name = extract_code(t)
    if code:
        # 已知台股名稱/代號不 fallback，避免台股來源暫時失敗時誤查海外同號股
        return _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name,
                    fallbacks=[] if name else overseas_fallbacks(code))
    # 6) 美股字母代號：大寫 token，或已知代號小寫（AAPL / nvda 日K）
    for tok in re.findall(r"(?<![A-Za-z])([A-Za-z]{1,5})(?![A-Za-z])", t):
        if tok.upper() == "K":
            continue
        if tok.isupper() or tok.upper() in KNOWN_US_TICKERS:
            code = tok.upper()
            return _sym("US", code, code)
    return None


MARKET_SESSIONS = {"盤前": "pre", "盤中": "intra", "盤後": "post"}
SESSION_LABEL = {"pre": "盤前", "intra": "盤中", "post": "盤後"}


def parse_command(text: str) -> dict:
    """把自然語言/指令解析成 {action, code, name, period, session}。"""
    t = (text or "").strip()
    low = t.lower()
    if low in ("help", "說明", "功能", "選單", "menu", "?", "？") or "怎麼用" in t:
        return {"action": "help", "code": None, "name": "", "period": None}
    # 市場分析師短評：必須在個股解析之前判斷，避免「分析師」被個股分析誤吞
    compact = re.sub(r"\s+", "", t)
    m = re.fullmatch(r"(盤前|盤中|盤後)(短評|分析|報告)?", compact)
    if m:
        return {"action": "market", "code": None, "name": "", "period": None,
                "session": MARKET_SESSIONS[m.group(1)]}
    if compact in ("分析師", "分析師短評", "市場分析", "大盤分析",
                   "今日短評", "市場短評", "大盤短評"):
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
    if any(k in t for k in ("多少錢", "股價", "報價", "現在", "即時", "價格", "多少", "幾元")):
        return {"action": "quote", "code": code, "name": name, "period": None, "sym": sym}
    # 只丟代號/名稱，或其他問法 -> 完整查詢（報價 + 分析結論）
    return {"action": "full", "code": code, "name": name, "period": None, "sym": sym}


HELP_TEXT = """哈尼，我是股票查詢機器人（台股＋美股/日股/韓股/陸股），這樣跟我說話就可以：

📈 即時股價
「2330」或「台積電現在多少錢」

🕯 K 線圖（日/週/月/年）
「2330 日K」「0050 週線」「00981A 月K」「台積電 年線」

📰 新聞
「2330 新聞」

🏦 三大法人累積買賣超（近 5/10/20 日）
「2330 法人」

🧭 個股分析結論（指標評分：趨勢/RSI/MACD/量能/法人/新聞）
「2330 分析」或直接丟代號給完整查詢

🗞 分析師市場短評（大盤/漲跌家數/法人進出/強弱勢股/財經新聞）
「盤前」「盤中」「盤後」指定時段
「分析師」或「今日短評」依現在時間自動判斷時段

支援代號與名稱，例如 0050、00981A、00992A、00406A、00929、2330 台積電、2317 鴻海、2454 聯發科。

🌏 海外股價（美股/日股/韓股/陸股，含各交易所）
「AAPL」「蘋果股價」「美股 NVDA」「BRK.B」（NYSE/NASDAQ/AMEX 等）
「日股 7203」「7203.T」「豐田」（東京證交所等）
「韓股 005930」「005930.KS」「三星電子」（KOSPI/KOSDAQ）
「陸股 600519」「600519.SS」「茅台」「000001.SZ」（上交所/深交所；北交所 Yahoo 不支援，會明說）
海外也可查 K 線/新聞/分析：「NVDA 日K」「7203.T 分析」「蘋果 新聞」；法人僅台股。
⚠️ 純數字代號台股優先（2330 仍是台積電）；台股查無才試海外並標明市場。
要查海外數字代號，請加前綴或後綴才不會混淆，例如「日股 7203」「韓股 005930」「陸股 600519」。

※ 資料來自證交所 MIS、Yahoo Finance、證交所 T86、Google News；非交易時段顯示最後交易日資料並會標示，海外行情可能延遲。分析僅供參考，不構成投資建議，我不下單。"""


# ---------------------------------------------------------------- quote (TWSE MIS)
def fetch_quote(code: str) -> dict:
    """證交所 MIS 即時報價；上市 tse_、上櫃 otc_ 依序嘗試。"""
    for ex in ("tse", "otc"):
        # 注意：MIS 代號大小寫敏感，00981A 的 A 必須大寫，小寫會查無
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

        def f(key):
            v = m.get(key)
            try:
                return float(v) if v not in (None, "", "-") else None
            except (TypeError, ValueError):
                return None

        # z=最近成交價（盤中常為 "-"，此時用 trade.z 最後一筆成交），pz=試撮/前值
        trade_z = (m.get("trade") or {}).get("z")
        try:
            trade_z = float(trade_z) if trade_z not in (None, "", "-") else None
        except (TypeError, ValueError):
            trade_z = None
        price = f("z") or trade_z or f("pz")
        if price is None and not (m.get("n") or "").strip():
            continue  # MIS 對查無代號回空欄位列，視為查無（觸發海外 fallback）
        prev = f("y")
        date_raw = m.get("d") or ""  # YYYYMMDD
        date = (f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                if len(date_raw) == 8 else date_raw)
        return {
            "code": code, "name": m.get("n") or CODE_TO_NAME.get(code, ""),
            "exchange": "上市" if ex == "tse" else "上櫃",
            "price": price, "prev_close": prev,
            "open": f("o"), "high": f("h"), "low": f("l"),
            "volume_lots": f("v"),  # 總量（張）
            "date": date, "time": m.get("t") or m.get("%") or "",
            "source": "台灣證交所 MIS",
        }
    raise RuntimeError(f"查無 {code} 的報價（可能代號錯誤，或非上市/上櫃證券）")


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
    live = is_market_open_now(q)
    when = (f"即時（{q['date']} {q['time']}）" if live
            else f"最後交易日 {q['date']} {q['time']}（非交易時段，非即時）")
    lines = [
        f"📈 {q['code']} {q['name']}（{q['exchange']}）",
        f"成交價 {fmt_num(q['price'])} 元 {arrow} {fmt_signed(change)}（{fmt_signed(pct)}%）",
        f"開 {fmt_num(q['open'])}｜高 {fmt_num(q['high'])}｜低 {fmt_num(q['low'])}｜昨收 {fmt_num(q['prev_close'])}",
        f"成交量 {fmt_num(q['volume_lots'], 0)} 張",
        f"資料時間：{when}",
        f"來源：{q['source']}",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- overseas quote (Yahoo)
_EXCHANGE_ZH = {
    "NasdaqGS": "NASDAQ", "NasdaqGM": "NASDAQ", "NasdaqCM": "NASDAQ",
    "NYSE": "NYSE（紐約證交所）", "NYSEArca": "NYSE Arca", "AMEX": "AMEX",
    "Tokyo": "東京證交所", "KSE": "韓國交易所 KOSPI", "KOSDAQ": "KOSDAQ",
    "Shanghai": "上海證交所", "Shenzhen": "深圳證交所", "Taiwan": "台灣證交所",
}


def fetch_yahoo_chart(symbol: str, range_: str = "1d") -> dict:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?range={range_}&interval=1d")
    data = http_get_json(url)
    result = (data.get("chart") or {}).get("result")
    if not result:
        err = ((data.get("chart") or {}).get("error") or {}).get("description", "")
        raise RuntimeError(f"Yahoo Finance 查無 {symbol}（{err or '無資料'}）")
    return result[0]


def fetch_overseas_quote(sym: dict) -> dict:
    """海外報價（Yahoo chart meta）；KR 依序試 .KS/.KQ。"""
    last_err = None
    for symbol in sym["symbols"]:
        try:
            result = fetch_yahoo_chart(symbol, "1d")
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            continue
        meta = result.get("meta") or {}
        quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
        opens = [x for x in (quote.get("open") or []) if x is not None]
        ts = meta.get("regularMarketTime")
        when = (datetime.fromtimestamp(ts, TAIPEI) if ts else None)
        full_ex = meta.get("fullExchangeName") or meta.get("exchangeName") or ""
        return {
            "market": sym["market"], "code": sym["code"], "symbol": symbol,
            "name": sym["name"] or meta.get("longName") or meta.get("shortName") or "",
            "exchange": _EXCHANGE_ZH.get(full_ex, full_ex),
            "currency": meta.get("currency") or MARKET_CURRENCY.get(sym["market"], ""),
            "price": meta.get("regularMarketPrice"),
            "prev_close": meta.get("chartPreviousClose") or meta.get("previousClose"),
            "open": opens[-1] if opens else None,
            "high": meta.get("regularMarketDayHigh"),
            "low": meta.get("regularMarketDayLow"),
            "volume": meta.get("regularMarketVolume"),
            "time_taipei": when,
            "source": "Yahoo Finance",
        }
    if any(x.endswith(".BJ") for x in sym["symbols"]):
        raise RuntimeError(
            f"{sym['code']} 為北京證交所（北交所）代號，Yahoo Finance 經實測"
            "不支援北交所（.BJ）報價，目前查不到；請改查上交所/深交所標的，"
            "或至北交所官網查詢。")
    raise RuntimeError(f"查無 {MARKET_LABEL.get(sym['market'], '')} {sym['code']} 的報價"
                       f"（{last_err}）")


def format_overseas_quote(q: dict) -> str:
    change = (q["price"] - q["prev_close"]
              if q["price"] is not None and q["prev_close"] else None)
    pct = (change / q["prev_close"] * 100
           if change is not None and q["prev_close"] else None)
    arrow = "▲" if (change or 0) > 0 else ("▼" if (change or 0) < 0 else "－")
    when = (q["time_taipei"].strftime("%Y-%m-%d %H:%M") + "（台北時間）"
            if q["time_taipei"] else "查無")
    vol = f"{q['volume']:,.0f} 股" if q["volume"] is not None else "查無"
    lines = [
        f"📈 {q['code']} {q['name']}（{MARKET_LABEL.get(q['market'], '')}・{q['exchange']}）",
        f"最新價 {fmt_num(q['price'])} {q['currency']} {arrow} "
        f"{fmt_signed(change)}（{fmt_signed(pct)}%）",
        f"開 {fmt_num(q['open'])}｜高 {fmt_num(q['high'])}｜低 {fmt_num(q['low'])}"
        f"｜昨收 {fmt_num(q['prev_close'])}",
        f"成交量 {vol}",
        f"資料時間：{when}；幣別 {q['currency']}",
        f"來源：{q['source']}（海外行情可能延遲，休市時為最後交易日資料，"
        "請以交易所公告為準）",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- history (Yahoo)
def fetch_history_symbol(sym: dict, range_: str = "1y") -> list:
    """任一市場日線 OHLCV（Yahoo）；日期以交易所時區換算。"""
    key = (tuple(sym["symbols"]), range_)
    cached = _history_cache.get(key)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    last_err = None
    for symbol in sym["symbols"]:
        try:
            result = fetch_yahoo_chart(symbol, range_)
            ts = result["timestamp"]
            quote = result["indicators"]["quote"][0]
            offset = (result.get("meta") or {}).get("gmtoffset")
            tz = timezone(timedelta(seconds=offset)) if offset is not None else TAIPEI
        except Exception as exc:  # noqa: BLE001
            last_err = exc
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
            _history_cache[key] = (time.time(), rows)
            return rows
    if any(x.endswith(".BJ") for x in sym["symbols"]):
        raise RuntimeError("北京證交所（北交所）標的 Yahoo Finance 經實測不支援，查無歷史行情")
    raise RuntimeError(f"查無 {sym['code']} 的歷史行情（{last_err}）")


def fetch_history(code: str, range_: str = "1y") -> list:
    """台股日線 OHLCV，.TW 後 .TWO（既有介面保留）。"""
    return fetch_history_symbol(
        _sym("TW", code, [f"{code}.TW", f"{code}.TWO"]), range_)


def resample(rows: list, period: str) -> list:
    """日線 -> 週/月/年線（open=首日開、close=末日收、high/low=區間極值、量加總）。"""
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
        else:  # year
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
def _t86_day(date_str: str):
    """單日 T86；回傳 {code: (外資, 投信, 自營商, 合計)} 股，或 None（非交易日）。結果快取到磁碟。"""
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
        # 非交易日/未公布：只快取過去日期，今天不快取（可能稍後公布）
        if date_str < now_taipei().strftime("%Y%m%d"):
            cache_file.write_text("{}", encoding="utf-8")
        return None

    def num(s):
        try:
            return int(str(s).replace(",", ""))
        except ValueError:
            return 0

    out = {}
    for row in data["data"]:
        # 欄位：0代號 4外陸資買賣超 7外資自營買賣超 10投信 11自營商 18合計
        foreign = num(row[4]) + num(row[7])
        out[row[0].strip()] = (foreign, num(row[10]), num(row[11]), num(row[18]))
    cache_file.write_text(json.dumps(out), encoding="utf-8")
    return out


def fetch_institutional(code: str, max_days: int = 20) -> dict:
    """近 max_days 個交易日的三大法人累積買賣超（5/10/20 日）。"""
    collected = []  # [(date, foreign, trust, dealer, total)] 新到舊
    day = now_taipei().date()
    scanned = 0
    while len(collected) < max_days and scanned < 60:
        if day.weekday() < 5:
            try:
                table = _t86_day(day.strftime("%Y%m%d"))
            except Exception:
                table = None
            if table is not None:
                if code in table:
                    collected.append((day, *table[code]))
                elif collected:
                    break  # 已有資料卻突然查無 -> 停止，避免跨越異常
                # 尚未收集到且查無：可能是上櫃股，繼續往前確認幾天
                elif scanned > 10:
                    break
            time.sleep(0.05)
        day -= timedelta(days=1)
        scanned += 1
    if not collected:
        return {"found": False, "days": []}
    sums = {}
    for n in (5, 10, 20):
        part = collected[:n]
        sums[n] = {
            "count": len(part),
            "foreign": sum(r[1] for r in part), "trust": sum(r[2] for r in part),
            "dealer": sum(r[3] for r in part), "total": sum(r[4] for r in part),
        }
    return {"found": True, "days": collected, "sums": sums,
            "from": collected[-1][0], "to": collected[0][0]}


def format_institutional(code: str, name: str, inst: dict) -> str:
    if not inst["found"]:
        return (f"🏦 {code} {name} 三大法人\n"
                "證交所 T86 查無此代號的法人買賣超資料。\n"
                "（T86 僅涵蓋上市證券；上櫃股法人資料待公布/不在此來源，請至櫃買中心查詢。）")
    lines = [f"🏦 {code} {name} 三大法人累積買賣超",
             f"資料區間：{inst['from']} ～ {inst['to']}（共 {len(inst['days'])} 個交易日）"]
    for n in (5, 10, 20):
        s = inst["sums"][n]
        lines.append(
            f"近{s['count']}日：外資 {fmt_shares(s['foreign'])}｜投信 {fmt_shares(s['trust'])}"
            f"｜自營商 {fmt_shares(s['dealer'])}｜合計 {fmt_shares(s['total'])}")
    latest = inst["days"][0]
    lines.append(f"最近一日（{latest[0]}）：合計 {fmt_shares(latest[4])}"
                 f"（外資 {fmt_shares(latest[1])}、投信 {fmt_shares(latest[2])}、自營商 {fmt_shares(latest[3])}）")
    lines.append("來源：台灣證交所 T86 三大法人買賣超日報（盤後公布，今日資料約 15:00 後）")
    return "\n".join(lines)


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
                when = parsedate_to_datetime(pub).astimezone(TAIPEI).strftime("%m/%d %H:%M")
            except Exception:
                when = pub
        items.append({"title": title, "link": link, "source": source, "time": when})
        if len(items) >= limit:
            break
    return items


def format_news(code: str, name: str, items: list) -> str:
    if not items:
        return f"📰 {code} {name} 新聞\n目前查無相關新聞（Google News）。"
    lines = [f"📰 {code} {name} 最新新聞（Google News）"]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. {it['title']}\n   {it['source']} {it['time']}\n   {it['link']}")
    return "\n".join(lines)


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
    for i in range(14, len(gains)):  # Wilder smoothing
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
    """新聞標題關鍵字情緒計數（僅供參考）：回傳 (偏多則數, 偏空則數)。"""
    pos = sum(any(w in it["title"] for w in POS_WORDS) for it in items)
    neg = sum(any(w in it["title"] for w in NEG_WORDS) for it in items)
    return pos, neg


def analyze(code: str, name: str, sym: dict = None) -> str:
    """透明評分分析：每個分項都列出實際數字，缺資料就明說並排除。"""
    sym = sym or _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name)
    rows = fetch_history_symbol(sym, "1y")
    closes = [r["close"] for r in rows]
    volumes = [r["volume"] for r in rows]
    last, last_date = closes[-1], rows[-1]["date"]
    ma5, ma20, ma60 = sma(closes, 5), sma(closes, 20), sma(closes, 60)
    rsi = rsi14(closes)
    macd, hist = macd_hist(closes)
    ret5 = (closes[-1] / closes[-6] - 1) * 100 if len(closes) > 5 else None
    ret20 = (closes[-1] / closes[-21] - 1) * 100 if len(closes) > 20 else None
    avg_vol20 = sma(volumes[:-1], 20) if len(volumes) > 20 else None
    vol_ratio = volumes[-1] / avg_vol20 if avg_vol20 else None
    day_change = closes[-1] - closes[-2] if len(closes) > 1 else 0

    score, reasons, risks = 0.0, [], []

    def add(points, text):
        nonlocal score
        score += points
        reasons.append(f"{'＋' if points > 0 else '－' if points < 0 else '・'}{abs(points):.1f} {text}")

    # 趨勢（MA 排列）
    if ma20:
        add(1 if last > ma20 else -1,
            f"收盤 {fmt_num(last)} {'高於' if last > ma20 else '低於'} MA20 {fmt_num(ma20)}")
    if ma5 and ma20:
        add(1 if ma5 > ma20 else -1,
            f"MA5 {fmt_num(ma5)} {'高於' if ma5 > ma20 else '低於'} MA20（短線{'多頭' if ma5 > ma20 else '空頭'}排列）")
    if ma20 and ma60:
        add(1 if ma20 > ma60 else -1,
            f"MA20 {'高於' if ma20 > ma60 else '低於'} MA60 {fmt_num(ma60)}（中期趨勢{'向上' if ma20 > ma60 else '向下'}）")
    if ma60:
        add(1 if last > ma60 else -1,
            f"收盤 {'站上' if last > ma60 else '跌破'} MA60")
        if last < ma60:
            risks.append("收盤在 MA60 之下，中期趨勢偏弱，反彈先看 MA20/MA60 壓力")
    # RSI
    if rsi is not None:
        if 50 <= rsi <= 70:
            add(1, f"RSI14 {rsi:.0f}，動能偏強且未過熱")
        elif rsi > 70:
            add(-1, f"RSI14 {rsi:.0f}，短線過熱")
            risks.append("RSI > 70，追高風險高，易拉回")
        elif rsi >= 30:
            add(-0.5, f"RSI14 {rsi:.0f}，動能偏弱")
        else:
            add(0, f"RSI14 {rsi:.0f}，超賣區（有反彈機會但趨勢弱，不加分）")
            risks.append("RSI < 30 超賣，反彈不代表趨勢反轉")
    else:
        reasons.append("・RSI 資料不足，排除評分")
    # MACD
    if hist is not None:
        add(1 if hist > 0 else -1,
            f"MACD 柱狀 {hist:+.2f}（{'多方' if hist > 0 else '空方'}動能）")
    else:
        reasons.append("・MACD 資料不足，排除評分")
    # 報酬動能
    if ret20 is not None:
        add(1 if ret20 > 5 else -1 if ret20 < -5 else 0,
            f"近20日報酬 {ret20:+.1f}%")
    if ret5 is not None:
        add(0.5 if ret5 > 3 else -0.5 if ret5 < -3 else 0,
            f"近5日報酬 {ret5:+.1f}%")
    # 量能
    if vol_ratio:
        if vol_ratio > 1.2 and day_change > 0:
            add(0.5, f"量比 {vol_ratio:.2f}（對20日均量），上漲帶量")
        elif vol_ratio > 1.2 and day_change < 0:
            add(-0.5, f"量比 {vol_ratio:.2f}，下跌帶量")
            risks.append("下跌帶量，賣壓未止穩前不宜急著承接")
        else:
            add(0, f"量比 {vol_ratio:.2f}，量能中性")
    # 法人（僅台股；海外明說不適用並排除評分）
    if sym["market"] != "TW":
        inst = {"found": False, "overseas": True}
    else:
        try:
            inst = fetch_institutional(code, 20)
        except Exception:
            inst = {"found": False}
    if inst.get("found"):
        s20, s5 = inst["sums"][20], inst["sums"][5]
        add(1 if s20["total"] > 0 else -1,
            f"法人近{s20['count']}日合計 {fmt_shares(s20['total'])}"
            f"（{inst['from']}～{inst['to']}）")
        add(0.5 if s5["total"] > 0 else -0.5,
            f"法人近{s5['count']}日合計 {fmt_shares(s5['total'])}")
        if s20["total"] < 0:
            risks.append("法人近20日累積賣超，籌碼面逆風")
    elif inst.get("overseas"):
        reasons.append("・三大法人為台股資料，海外股不適用，排除評分")
    else:
        reasons.append("・法人資料查無（可能為上櫃股），排除評分")
    # 新聞情緒（關鍵字計數，僅供參考）
    try:
        items = fetch_news(code, name or CODE_TO_NAME.get(code, ""), 10)
        pos, neg = sentiment_counts(items)
        add(0.5 if pos > neg else -0.5 if neg > pos else 0,
            f"新聞標題情緒：偏多 {pos} 則、偏空 {neg} 則（關鍵字計數，僅供參考）")
    except Exception:
        reasons.append("・新聞抓取失敗，排除評分")

    if score >= 3:
        verdict = "偏多"
    elif score >= 1:
        verdict = "中性偏多"
    elif score > -1:
        verdict = "中性"
    elif score > -3:
        verdict = "中性偏空"
    else:
        verdict = "偏空"

    support = min(r["low"] for r in rows[-20:])
    resistance = max(r["high"] for r in rows[-20:])
    high60 = max(r["high"] for r in rows[-60:])
    drawdown = (last / high60 - 1) * 100
    if drawdown < -15:
        risks.append(f"距近60日高點 {fmt_num(high60)} 已回檔 {drawdown:.1f}%")
    if not risks:
        risks.append("目前指標未見明顯過熱或破線訊號，但仍須留意大盤與消息面變化")

    lines = [
        f"🧭 {code} {name}（{MARKET_LABEL.get(sym['market'], '')}）分析結論：{verdict}（評分 {score:+.1f}）",
        f"資料日期：{last_date} 收盤 {fmt_num(last)} {MARKET_CURRENCY.get(sym['market'], '')}"
        "（Yahoo Finance 日線，可能延遲；法人/新聞日期見下）",
        "評分依據（透明列出，可自行核對）：",
        *reasons,
        f"觀察價位：支撐約 {fmt_num(support)}（近20日低點）"
        + (f"、MA60 {fmt_num(ma60)}" if ma60 else "")
        + f"；壓力約 {fmt_num(resistance)}（近20日高點）",
        "風險提醒：" + "；".join(risks),
        "哈尼，你的輪廓是 R2 穩健、T4 超長期：若要調整部位，請先確認風險承受度、投資期間與每月現金流需求，再分批執行，不要單日重壓。",
        DISCLAIMER,
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- market analyst brief
# 觀察清單：哈尼追蹤的六檔 + 常見權值/高股息股（盤中強弱排行與廣度用，明說非全市場）
WATCHLIST = ["0050", "00981A", "00992A", "00406A", "00929", "2330", "2317",
             "2454", "0056", "00878", "00919", "2603", "2881", "2882",
             "2308", "2382", "2412"]
_market_cache: dict = {}


def _cached(key: str, ttl: int, fn):
    hit = _market_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = fn()
    _market_cache[key] = (time.time(), value)
    return value


def session_for_time(now: datetime):
    """依台北時間判斷時段；回傳 (session, 是否週末)。"""
    if now.weekday() >= 5:
        return "post", True
    minutes = now.hour * 60 + now.minute
    if minutes < 9 * 60:
        return "pre", False
    if minutes <= 13 * 60 + 30:
        return "intra", False
    return "post", False


def _mis_float(m: dict, key: str):
    v = m.get(key)
    try:
        return float(v) if v not in (None, "", "-") else None
    except (TypeError, ValueError):
        return None


def fetch_mis_multi(codes: list) -> list:
    """MIS 一次抓多檔（含 t00 加權指數）；回傳整理後的 list。"""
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
            "price": price, "prev_close": prev,
            "open": _mis_float(m, "o"), "high": _mis_float(m, "h"),
            "low": _mis_float(m, "l"), "date": date, "time": m.get("t") or "",
            "pct": ((price / prev - 1) * 100 if price and prev else None),
        })
    return out


def fetch_index_and_watchlist() -> dict:
    return _cached("mis_watchlist", 45, _fetch_index_and_watchlist)


def _fetch_index_and_watchlist() -> dict:
    rows = fetch_mis_multi(["t00"] + WATCHLIST)
    index = next((r for r in rows if r["code"] == "t00"), None)
    watch = [r for r in rows if r["code"] != "t00" and r["pct"] is not None]
    return {"index": index, "watchlist": watch}


def _roc_to_iso(roc: str) -> str:
    """民國日期 1151211 -> 2026-12-11。"""
    roc = str(roc).strip()
    if len(roc) == 7 and roc.isdigit():
        return f"{int(roc[:3]) + 1911}-{roc[3:5]}-{roc[5:7]}"
    return roc


def fetch_stock_day_all() -> dict:
    """證交所 OpenAPI 全市場日行情（盤後公布；盤中為前一交易日）。"""
    def _fetch():
        rows = http_get_json(
            "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")
        date = _roc_to_iso(rows[0]["Date"]) if rows else ""
        return {"date": date, "rows": rows}
    return _cached("stock_day_all", 600, _fetch)


def fetch_index_close_day():
    """最近已公布交易日的加權指數收盤（OpenAPI MI_INDEX），盤前短評用。"""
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


def rank_day_all(rows: list, n: int = 5):
    """全市場強/弱勢股：只留 4 碼普通股（排除 ETF/權證/特別股），漲跌幅合理範圍內。"""
    cand = []
    for r in rows:
        code = str(r.get("Code", "")).strip()
        if not re.fullmatch(r"\d{4}", code) or code.startswith("00"):
            continue  # 00 開頭為 ETF；6 碼權證、含字母的特別股一併排除
        try:
            close = float(r["ClosingPrice"])
            change = float(r["Change"])
            volume = float(r.get("TradeVolume") or 0)
        except (TypeError, ValueError, KeyError):
            continue
        prev = close - change
        if close <= 0 or prev <= 0 or volume <= 0:
            continue
        pct = change / prev * 100
        if abs(pct) > 10.5:
            continue  # 超出漲跌停幅度多為除權息/特殊情況，避免假排行
        cand.append({"code": code, "name": r.get("Name", ""), "pct": pct,
                     "close": close})
    cand.sort(key=lambda x: x["pct"], reverse=True)
    return cand[:n], cand[-n:][::-1]


def fetch_bfi82u() -> dict:
    """三大法人買賣超金額（BFI82U，最近一個已公布交易日，單位：元）。"""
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
        foreign = (vals.get("外資及陸資(不含外資自營商)", 0)
                   + vals.get("外資自營商", 0))
        dealer = vals.get("自營商(自行買賣)", 0) + vals.get("自營商(避險)", 0)
        return {"date": date, "foreign": foreign, "trust": vals.get("投信", 0),
                "dealer": dealer, "total": vals.get("合計", 0)}
    return _cached("bfi82u", 600, _fetch)


def fetch_mi_index_ms(date_iso: str):
    """MI_INDEX 漲跌家數（股票）與總成交金額；未公布回 None。"""
    def _fetch():
        ymd = date_iso.replace("-", "")
        data = http_get_json(
            "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
            f"?date={ymd}&type=MS&response=json")
        if data.get("stat") != "OK":
            return None
        breadth = turnover = None
        for table in data.get("tables", []):
            title = table.get("title") or ""
            if title == "漲跌證券數合計":
                vals = {}
                for row in table.get("data", []):
                    # 股票欄格式如 "45(4)"（含漲停家數）
                    m = re.match(r"([\d,]+)", str(row[2]))
                    vals[row[0]] = int(m.group(1).replace(",", "")) if m else 0
                breadth = {"up": vals.get("上漲(漲停)", 0),
                           "down": vals.get("下跌(跌停)", 0),
                           "flat": vals.get("持平", 0)}
            if "大盤統計資訊" in title:
                for row in table.get("data", []):
                    if str(row[0]).startswith("總計"):
                        try:
                            turnover = int(str(row[1]).replace(",", ""))
                        except ValueError:
                            turnover = None
        if breadth is None:
            return None
        return {"date": date_iso, "breadth": breadth, "turnover": turnover}
    return _cached(f"mi_index_{date_iso}", 3600, _fetch)


def fetch_market_news(limit: int = 5) -> list:
    """當日台股要聞：近一日查詢、依發布時間新到舊；不足時放寬查詢。"""
    for q in ("台股 when:1d", "台股"):
        query = urllib.parse.quote(q)
        url = (f"https://news.google.com/rss/search?q={query}"
               "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
        root = ET.fromstring(http_get(url))
        items = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            source = (item.findtext("source") or "").strip()
            if source and title.endswith(f" - {source}"):
                title = title[: -len(source) - 3]
            when, stamp = "", 0
            pub = item.findtext("pubDate")
            if pub:
                try:
                    dt = parsedate_to_datetime(pub).astimezone(TAIPEI)
                    when, stamp = dt.strftime("%m/%d %H:%M"), dt.timestamp()
                except Exception:
                    when = pub
            items.append({"title": title, "source": source, "time": when,
                          "_stamp": stamp})
        items.sort(key=lambda x: x["_stamp"], reverse=True)
        if len(items) >= 3 or q == "台股":
            return items[:limit]
    return []


def score_market(index_pct, up, down, inst_total_yi, news_pos, news_neg,
                 breadth_date="", inst_date=""):
    """透明評分：回傳 (score, [(points, 說明), ...])，缺資料的因子傳 None 排除。"""
    factors = []

    def add(points, text):
        factors.append((points, text))

    if index_pct is not None:
        pts = (2 if index_pct >= 1 else 1 if index_pct >= 0.3 else
               -2 if index_pct <= -1 else -1 if index_pct <= -0.3 else 0)
        add(pts, f"指數 {index_pct:+.2f}%")
    if up is not None and down is not None and (up + down) > 0:
        ratio = up / (up + down)
        pts = (1.5 if ratio >= 0.65 else 0.75 if ratio >= 0.55 else
               -1.5 if ratio <= 0.35 else -0.75 if ratio <= 0.45 else 0)
        add(pts, f"漲跌家數 {up}／{down}（上漲占比 {ratio:.0%}"
                 + (f"，{breadth_date}" if breadth_date else "") + "）")
    if inst_total_yi is not None:
        pts = (1.5 if inst_total_yi >= 100 else 0.75 if inst_total_yi > 0 else
               -1.5 if inst_total_yi <= -100 else -0.75 if inst_total_yi < 0 else 0)
        add(pts, f"法人合計 {inst_total_yi:+,.0f} 億元"
                 + (f"（{inst_date}）" if inst_date else ""))
    if news_pos is not None and news_neg is not None:
        diff = news_pos - news_neg
        add(0.5 if diff >= 2 else -0.5 if diff <= -2 else 0,
            f"新聞情緒 偏多{news_pos}／偏空{news_neg} 則")
    return sum(p for p, _ in factors), factors


def market_verdict(score: float) -> str:
    if score >= 2.5:
        return "偏多"
    if score >= 1:
        return "中性偏多"
    if score > -1:
        return "震盪整理"
    if score > -2.5:
        return "中性偏空"
    return "偏空"


def _fmt_yi(yuan) -> str:
    """元 -> 億元，含買超/賣超措辭。"""
    if yuan is None:
        return "查無"
    yi = yuan / 1e8
    word = "買超" if yi > 0 else "賣超" if yi < 0 else "持平"
    return f"{word} {abs(yi):,.1f} 億"


def market_brief(session: str = "auto", now: datetime = None) -> str:
    """分析師盤前/盤中/盤後短評：結論先行、評分透明、數字標日期來源。"""
    from concurrent.futures import ThreadPoolExecutor

    now = now or now_taipei()
    weekend = False
    if session == "auto":
        session, weekend = session_for_time(now)
    elif now.weekday() >= 5:
        weekend = True
    today = now.strftime("%Y-%m-%d")

    def safe(fn):
        try:
            return fn()
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_mis = pool.submit(safe, fetch_index_and_watchlist)
        f_day = pool.submit(safe, fetch_stock_day_all)
        f_inst = pool.submit(safe, fetch_bfi82u)
        f_news = pool.submit(safe, lambda: fetch_market_news(5))
        f_close = pool.submit(safe, fetch_index_close_day)
        mis, day_all, inst, news, close_day = (
            f_mis.result(), f_day.result(), f_inst.result(),
            f_news.result(), f_close.result())
    index = (mis or {}).get("index")
    watch = (mis or {}).get("watchlist") or []
    day_date = (day_all or {}).get("date", "")
    mi = safe(lambda: fetch_mi_index_ms(day_date)) if day_date else None

    # 指數：盤前用前一交易日官方收盤；盤中用 MIS 即時；盤後今日已公布用官方收盤
    index_is_today = bool(index and index["date"] == today and not weekend)
    if session == "pre" and close_day:
        index_pct = close_day["pct"]
    elif session == "post" and close_day and close_day["date"] == today:
        index_pct = close_day["pct"]
    else:
        index_pct = index["pct"] if index else (
            close_day["pct"] if close_day else None)
    # 廣度與強弱：盤中用觀察清單（明說），盤前/盤後用全市場已公布日
    if session == "intra" and index_is_today and watch:
        up = sum(1 for r in watch if r["pct"] > 0)
        down = sum(1 for r in watch if r["pct"] < 0)
        breadth_note = f"觀察清單 {len(watch)} 檔中上漲 {up}、下跌 {down}（非全市場；全市場漲跌家數盤後公布）"
        ranked = sorted(watch, key=lambda r: r["pct"], reverse=True)
        strong, weak = ranked[:4], ranked[-4:][::-1]
        rank_note = "觀察清單即時排行（非全市場）"
    else:
        breadth = (mi or {}).get("breadth")
        up = breadth["up"] if breadth else None
        down = breadth["down"] if breadth else None
        breadth_note = (f"{day_date} 全市場股票上漲 {up}、下跌 {down}、持平 {breadth['flat']}"
                        if breadth else "漲跌家數待公布/查無")
        strong, weak = rank_day_all((day_all or {}).get("rows") or [], 4)
        rank_note = f"全市場 {day_date} 排行" if day_date else "全市場排行待公布"
        if session == "post" and day_date and day_date != today:
            rank_note += "（今日全市場資料尚未公布）"
    news_pos, news_neg = sentiment_counts(news) if news else (None, None)
    inst_yi = inst["total"] / 1e8 if inst else None
    breadth_date = "" if session == "intra" and index_is_today else day_date
    # 盤後若全市場廣度仍停在前一交易日（OpenAPI 尚未更新），只顯示並標日期，
    # 不計入今日評分，避免舊資料拉偏結論；盤前本來就以前一交易日為準，照常計分。
    score_up, score_down = up, down
    stale_breadth = (session == "post" and not weekend
                     and day_date and day_date != today)
    if stale_breadth:
        score_up = score_down = None
    score, factors = score_market(
        index_pct, score_up, score_down, inst_yi, news_pos, news_neg,
        breadth_date=breadth_date if breadth_date != today else "",
        inst_date=inst["date"] if inst and inst["date"] != today else "")
    verdict = market_verdict(score)

    lines = [f"🗞 分析師{SESSION_LABEL[session]}短評｜{today} {now.strftime('%H:%M')}（台北）"]
    if weekend:
        lines.append("（週末休市，以下以最後交易日資料為準）")
    basis = "前一交易日盤勢" if session == "pre" else "目前盤勢"
    lines.append(f"結論：{basis}{verdict}（評分 {score:+.2f}，因子如下）")
    lines.append("評分依據：" + "；".join(
        f"{'＋' if p > 0 else '－' if p < 0 else '・'}{abs(p):.2f} {t}"
        for p, t in factors) or "評分依據：資料不足")
    if session == "pre" and close_day:
        lines.append(
            f"大盤：前一交易日（{close_day['date']}）加權指數收 "
            f"{close_day['close']:,.2f}，{fmt_signed(close_day['change'])} 點"
            f"（{fmt_signed(close_day['pct'])}%）（證交所 MI_INDEX）")
    elif session == "post" and close_day and close_day["date"] == today:
        lines.append(
            f"大盤：今日加權指數收 {close_day['close']:,.2f}，"
            f"{fmt_signed(close_day['change'])} 點"
            f"（{fmt_signed(close_day['pct'])}%）（證交所 MI_INDEX）")
    elif index and index["price"] is not None:
        change = (index["price"] - index["prev_close"]
                  if index["prev_close"] else None)
        if session == "intra" and index_is_today:
            when = f"即時 {index['date']} {index['time']}"
        elif index_is_today and session == "post":
            when = f"{index['date']} {index['time']} 今日收盤（官方收盤資料待公布）"
        elif index_is_today:
            when = f"{index['date']} {index['time']}（尚未收盤或官方收盤待公布）"
        else:
            when = f"最後交易日 {index['date']} 收盤"
        lines.append(
            f"大盤：加權指數 {index['price']:,.2f}，"
            f"{fmt_signed(change)} 點（{fmt_signed(index_pct)}%），{when}（證交所 MIS）")
    elif close_day:
        lines.append(
            f"大盤：最後已公布交易日（{close_day['date']}）加權指數收 "
            f"{close_day['close']:,.2f}（{fmt_signed(close_day['pct'])}%）"
            "（證交所 MI_INDEX；即時指數連線失敗）")
    else:
        lines.append("大盤：指數資料查無（證交所連線失敗），待更新")
    turnover = (mi or {}).get("turnover")
    if turnover and day_date == today:
        lines.append(f"成交金額：今日總計 {turnover / 1e8:,.0f} 億元（證交所 MI_INDEX）")
    elif turnover:
        lines.append(f"成交金額：今日全市場資料尚未公布；前一交易日（{day_date}）總計 "
                     f"{turnover / 1e8:,.0f} 億元（證交所 MI_INDEX）")
    elif session == "intra":
        lines.append("成交金額：盤後公布，盤中先看量能變化")
    lines.append(f"市場廣度：{breadth_note}")
    if stale_breadth:
        lines.append(f"（今日全市場漲跌家數尚未公布，以上為 {day_date} 資料，"
                     "未計入今日評分）")
    if inst:
        note = ""
        if session == "intra" and inst["date"] != today:
            note = "（今日法人盤後公布，此為前一交易日）"
        lines.append(
            f"法人進出（{inst['date']}，證交所 BFI82U）{note}："
            f"外資{_fmt_yi(inst['foreign'])}、投信{_fmt_yi(inst['trust'])}、"
            f"自營商{_fmt_yi(inst['dealer'])}、合計{_fmt_yi(inst['total'])}")
    else:
        lines.append("法人進出：待公布/查無（證交所 BFI82U）")
    if strong:
        lines.append(f"強勢股（{rank_note}）：" + "、".join(
            f"{r['code']} {r['name']} {r['pct']:+.1f}%" for r in strong))
        lines.append("弱勢股（相對弱勢）：" + "、".join(
            f"{r['code']} {r['name']} {r['pct']:+.1f}%" for r in weak)
            + "（除權息可能造成假跌幅，僅供參考）")
    else:
        lines.append("強勢/弱勢股：排行資料待公布/查無")
    if news:
        lines.append(f"財經新聞（Google News，情緒為標題關鍵字計數，僅供參考）：")
        for it in news[:4]:
            title = it["title"][:30] + ("…" if len(it["title"]) > 30 else "")
            lines.append(f"・{title}（{it['source']} {it['time']}）")
    else:
        lines.append("財經新聞：查無/抓取失敗")
    if session == "pre":
        focus = ("觀察重點：開盤先看指數能否站穩前一日收盤與法人動向是否延續，"
                 "強勢股開高不追、弱勢股未止穩不接。")
    elif session == "intra":
        focus = ("觀察重點：看量能是否配合指數方向、強勢股漲幅能否延續、"
                 "弱勢股是否止跌；盤中波動大，避免情緒追殺。")
    else:
        focus = ("觀察重點：明日看法人買賣超是否延續、強勢股能否續強、"
                 "指數關鍵支撐/壓力是否守住。")
    lines.append(focus)
    lines.append("紀律提醒：哈尼你的輪廓是 R2 穩健、T4 超長期、每月現金流約 1.5–2 萬，"
                 "不因單日漲跌改變長期配置；要調整先確認風險與現金流，分批執行。")
    lines.append("※ 公開資料整理與指標評分，僅供參考，不構成投資建議；本機器人不下單。")
    return "\n".join(lines)


# ---------------------------------------------------------------- chart (matplotlib)
def make_chart(code: str, name: str, period: str, sym: dict = None) -> Path:
    sym = sym or _sym("TW", code, [f"{code}.TW", f"{code}.TWO"], name)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.font_manager as fm
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    # matplotlib 常把 Noto CJK 的 .ttc 註冊成 JP 名稱，字形仍涵蓋繁體漢字
    available = {f.name for f in fm.fontManager.ttflist}
    for candidate in ("Noto Sans CJK TC", "Noto Sans TC", "Microsoft JhengHei",
                      "Noto Sans CJK JP", "Noto Sans CJK SC"):
        if candidate in available:
            plt.rcParams["font.family"] = candidate
            break
    else:
        cjk = [n for n in available if "CJK" in n]
        if cjk:
            plt.rcParams["font.family"] = sorted(cjk)[0]
    plt.rcParams["axes.unicode_minus"] = False

    rows = resample(fetch_history_symbol(sym, PERIOD_RANGE[period]), period)
    closes = [r["close"] for r in rows]
    fig, (ax, axv) = plt.subplots(2, 1, figsize=(10, 6), sharex=True,
                                  gridspec_kw={"height_ratios": [3, 1], "hspace": 0.05})
    for i, r in enumerate(rows):
        up = r["close"] >= r["open"]
        color = "#d32f2f" if up else "#2e7d32"  # 台股慣例：紅漲綠跌
        ax.plot([i, i], [r["low"], r["high"]], color=color, linewidth=0.8)
        bottom, height = min(r["open"], r["close"]), abs(r["close"] - r["open"]) or 0.01
        ax.add_patch(Rectangle((i - 0.35, bottom), 0.7, height,
                               facecolor=color, edgecolor=color))
        axv.bar(i, r["volume"] / 1000 if sym["market"] == "TW" else r["volume"],
                color=color, width=0.7)  # 台股張、海外股
    for n, style in ((5, "-"), (20, "-"), (60, "--")):
        if len(closes) >= n:
            ma = [None] * (n - 1) + [sum(closes[i - n + 1:i + 1]) / n
                                     for i in range(n - 1, len(closes))]
            ax.plot(range(len(rows)), ma, linewidth=1, linestyle=style, label=f"MA{n}")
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
    ax.set_title(f"{code} {name}（{MARKET_LABEL.get(sym['market'], '')}）{PERIOD_LABEL[period]}線"
                 f"（{rows[0]['date']}～{last['date']}，收盤 {fmt_num(last['close'])}）"
                 "\n資料來源：Yahoo Finance 日線彙整", fontsize=11)
    CHART_DIR.mkdir(parents=True, exist_ok=True)
    safe_code = re.sub(r"[^A-Za-z0-9]+", "-", code)
    out = CHART_DIR / f"{safe_code}_{period}_{last['date'].strftime('%Y%m%d')}.png"
    fig.savefig(out, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return out


# ---------------------------------------------------------------- message handling
def text_msg(text: str) -> dict:
    return {"type": "text", "text": text[:4900]}  # LINE 單則上限 5000 字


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


def _do_action(action: str, sym: dict, cmd: dict) -> list:
    code, name = sym["code"], sym["name"]
    if action == "quote":
        return [text_msg(_quote_text(sym))]
    if action == "news":
        qname = _display_name(sym)
        return [text_msg(format_news(code, qname, fetch_news(code, qname)))]
    if action == "institutional":
        if sym["market"] != "TW":
            return [text_msg(
                f"🏦 {code} {name}（{MARKET_LABEL.get(sym['market'], '')}）法人\n"
                "三大法人買賣超是台股證交所資料，海外股不適用，無法查詢。"
                "海外可查股價、K 線、新聞與分析。")]
        return [text_msg(format_institutional(code, name, fetch_institutional(code)))]
    if action == "analysis":
        return [text_msg(analyze(code, _display_name(sym), sym))]
    if action == "chart":
        dname = _display_name(sym)
        path = make_chart(code, dname, cmd["period"], sym)
        base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        caption = (f"🕯 {code} {dname}（{MARKET_LABEL.get(sym['market'], '')}）"
                   f"{PERIOD_LABEL[cmd['period']]}線圖"
                   "（紅漲綠跌，含 MA5/20/60 與成交量）\n資料來源：Yahoo Finance（可能延遲）")
        if base:
            url = f"{base}/chart/{path.name}"
            return [text_msg(caption),
                    {"type": "image", "originalContentUrl": url,
                     "previewImageUrl": url}]
        return [text_msg(caption + f"\n圖檔已產生：{path.name}\n"
                         "（尚未設定 PUBLIC_BASE_URL，無法以圖片訊息傳送，請依 README 設定公開網址）")]
    # full：報價 + 分析結論
    return [text_msg(_quote_text(sym)),
            text_msg(analyze(code, _display_name(sym), sym))]


def handle_text(text: str) -> list:
    """回傳 LINE message dict list（最多 5 則）。"""
    cmd = parse_command(text)
    action, code = cmd["action"], cmd["code"]
    if action == "help":
        return [text_msg(HELP_TEXT)]
    if action == "market":
        try:
            return [text_msg(market_brief(cmd.get("session", "auto")))]
        except Exception as exc:  # noqa: BLE001 - 誠實回報，不捏造
            return [text_msg(f"哈尼，分析師短評暫時產生失敗：{exc}\n"
                             "可能是資料來源暫時無法連線，請稍後再試。")]
    if action == "unknown":
        return [text_msg("哈尼，我沒找到股票代號或名稱。\n"
                         "試試「2330」「台積電現在多少錢」「0050 週K」「2330 分析」"
                         "「AAPL」「美股 NVDA」「日股 7203」「韓股 005930」「陸股 600519」"
                         "「盤中」「分析師」，或輸入「說明」。")]
    sym = cmd["sym"]
    try:
        return _do_action(action, sym, cmd)
    except Exception as primary_exc:  # noqa: BLE001
        # 純數字代號台股查無 -> 依序嘗試海外候選，並標明市場（消歧 fallback）
        for fb in sym.get("fallbacks") or []:
            try:
                msgs = _do_action(action, fb, cmd)
            except Exception:
                continue
            note = (f"（台股查無 {code}，以下為{MARKET_LABEL[fb['market']]}資料；"
                    f"下次可直接說「{MARKET_LABEL[fb['market']]} {code}」）\n")
            if msgs and msgs[0].get("type") == "text":
                msgs[0] = text_msg(note + msgs[0]["text"])
            return msgs
        hint = ""
        if sym.get("fallbacks"):
            hint = ("\n純數字代號台股優先；要查海外請加前綴，"
                    "例如「日股 7203」「韓股 005930」「陸股 600519」。")
        return [text_msg(f"哈尼，查詢 {code} 時發生問題：{primary_exc}\n"
                         "可能是代號錯誤、資料來源暫時無法連線，或該資料待公布。"
                         f"請稍後再試。{hint}")]


WELCOME = ("哈尼，歡迎使用股票查詢機器人 📈（台股＋美股/日股/韓股/陸股）\n"
           "直接丟代號給我，例如「2330」「0050 週K」「台積電 新聞」「2330 法人」「2330 分析」，"
           "海外如「AAPL」「美股 NVDA」「日股 7203」「韓股 005930」「陸股 600519」。\n"
           "想看市場短評就說「盤前」「盤中」「盤後」或「分析師」。\n"
           "輸入「說明」看完整功能。分析僅供參考，不構成投資建議。")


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
        print("[dry-run] reply:", json.dumps(messages, ensure_ascii=False)[:2000])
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
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 安靜一點
        print(f"{self.address_string()} {fmt % args}")

    def _send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, json.dumps({"ok": True,
                                        "time": now_taipei().isoformat()}).encode())
        elif self.path.startswith("/chart/"):
            name = Path(urllib.parse.unquote(self.path[7:])).name  # 防路徑穿越
            file = CHART_DIR / name
            if file.is_file() and name.endswith(".png"):
                self._send(200, file.read_bytes(), "image/png")
            else:
                self._send(404, b'{"error":"not found"}')
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        if self.path != "/webhook":
            self._send(404, b'{"error":"not found"}')
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        secret = os.environ.get("LINE_CHANNEL_SECRET", "")
        signature = self.headers.get("X-Line-Signature", "")
        if secret and not verify_signature(body, signature, secret):
            self._send(403, b'{"error":"bad signature"}')
            return
        # 先回 200 讓 LINE 不重送，再處理事件
        self._send(200, b'{"ok":true}')
        try:
            events = json.loads(body or b"{}").get("events", [])
        except Exception:
            return
        for event in events:
            try:
                token = event.get("replyToken", "")
                if event.get("type") == "follow" and token:
                    line_reply(token, [text_msg(WELCOME)])
                elif (event.get("type") == "message"
                      and event.get("message", {}).get("type") == "text" and token):
                    line_reply(token, handle_text(event["message"]["text"]))
                # 其他事件（貼圖、加入群組等）忽略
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
    print()
    print(format_news(code, name, fetch_news(code, name)))
    print()
    if sym["market"] == "TW":
        print(format_institutional(code, name, fetch_institutional(code)))
    else:
        print(f"🏦 {code} {name}：三大法人為台股資料，海外股不適用。")
    print()
    print(analyze(code, name, sym))
    for period in ("day", "week", "month", "year"):
        path = make_chart(code, name, period, sym)
        print(f"chart {period}: {path} ({path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "brief":
        session = args[1] if len(args) >= 2 else "auto"
        session = {"盤前": "pre", "盤中": "intra", "盤後": "post"}.get(session, session)
        import time as _time
        _t0 = _time.time()
        print(market_brief(session))
        print(f"\n[brief 產生耗時 {_time.time() - _t0:.1f} 秒]")
    elif args and args[0] == "demo" and len(args) >= 2:
        demo(args[1])
    elif args and args[0] == "chart" and len(args) >= 3:
        _sym_cli = parse_symbol(args[1])
        p = make_chart(_sym_cli["code"], _display_name(_sym_cli), args[2], _sym_cli)
        print(p)
    elif args and args[0] == "ask" and len(args) >= 2:
        for msg in handle_text(" ".join(args[1:])):
            print(msg.get("text") or msg)
    else:
        serve()
