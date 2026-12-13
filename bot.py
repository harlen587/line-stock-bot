#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LINE 台股查詢機器人（哈尼專用）

功能：對話查詢即時股價、K 線圖（日/週/月/年）、新聞、三大法人累積買賣超，
以及透明評分的股市分析結論。

資料來源（皆為公開資料，只用真實數據）：
- 即時報價：台灣證交所 MIS（mis.twse.com.tw），盤中即時、盤後為最後成交價
- 歷史 OHLC：Yahoo Finance chart API（.TW 上市、.TWO 上櫃）
- 三大法人：台灣證交所 T86 三大法人買賣超日報（僅上市；上櫃查無時會明說）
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


def parse_command(text: str) -> dict:
    """把自然語言/指令解析成 {action, code, name, period}。"""
    t = (text or "").strip()
    low = t.lower()
    if low in ("help", "說明", "功能", "選單", "menu", "?", "？") or "怎麼用" in t:
        return {"action": "help", "code": None, "name": "", "period": None}
    code, name = extract_code(t)
    if not code:
        return {"action": "unknown", "code": None, "name": "", "period": None}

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
        return {"action": "chart", "code": code, "name": name, "period": period}
    if "新聞" in t or "消息" in t:
        return {"action": "news", "code": code, "name": name, "period": None}
    if "法人" in t or "籌碼" in t or "外資" in t or "投信" in t:
        return {"action": "institutional", "code": code, "name": name, "period": None}
    if any(k in t for k in ("分析", "結論", "怎麼看", "看法", "評估", "多空")):
        return {"action": "analysis", "code": code, "name": name, "period": None}
    if any(k in t for k in ("多少錢", "股價", "報價", "現在", "即時", "價格", "多少", "幾元")):
        return {"action": "quote", "code": code, "name": name, "period": None}
    # 只丟代號/名稱，或其他問法 -> 完整查詢（報價 + 分析結論）
    return {"action": "full", "code": code, "name": name, "period": None}


HELP_TEXT = """哈尼，我是台股查詢機器人，這樣跟我說話就可以：

📈 即時股價
「2330」或「台積電現在多少錢」

🕯 K 線圖（日/週/月/年）
「2330 日K」「0050 週線」「00981A 月K」「台積電 年線」

📰 新聞
「2330 新聞」

🏦 三大法人累積買賣超（近 5/10/20 日）
「2330 法人」

🧭 分析結論（指標評分：趨勢/RSI/MACD/量能/法人/新聞）
「2330 分析」或直接丟代號給完整查詢

支援代號與名稱，例如 0050、00981A、00992A、00406A、00929、2330 台積電、2317 鴻海、2454 聯發科。

※ 資料來自證交所 MIS、Yahoo Finance、證交所 T86、Google News；非交易時段顯示最後交易日資料並會標示。分析僅供參考，不構成投資建議，我不下單。"""


# ---------------------------------------------------------------- quote (TWSE MIS)
def fetch_quote(code: str) -> dict:
    """證交所 MIS 即時報價；上市 tse_、上櫃 otc_ 依序嘗試。"""
    for ex in ("tse", "otc"):
        url = ("https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
               f"?ex_ch={ex}_{code.lower()}.tw&json=1&delay=0")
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

        price = f("z") or f("pz")  # z=最近成交價，pz=試撮/前值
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


# ---------------------------------------------------------------- history (Yahoo)
def fetch_history(code: str, range_: str = "1y") -> list:
    """日線 OHLCV list[{date,open,high,low,close,volume}]，.TW 後 .TWO。"""
    key = (code, range_)
    cached = _history_cache.get(key)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    for suffix in (".TW", ".TWO"):
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{suffix}"
               f"?range={range_}&interval=1d")
        try:
            data = http_get_json(url)
            result = data["chart"]["result"][0]
            ts = result["timestamp"]
            quote = result["indicators"]["quote"][0]
        except Exception:
            continue
        rows = []
        for i, t in enumerate(ts):
            o, h, l, c, v = (quote["open"][i], quote["high"][i], quote["low"][i],
                             quote["close"][i], quote["volume"][i])
            if None in (o, h, l, c):
                continue
            d = datetime.fromtimestamp(t, TAIPEI).date()
            rows.append({"date": d, "open": o, "high": h, "low": l,
                         "close": c, "volume": v or 0})
        if rows:
            _history_cache[key] = (time.time(), rows)
            return rows
    raise RuntimeError(f"查無 {code} 的歷史行情（Yahoo Finance 無此代號）")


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


def analyze(code: str, name: str) -> str:
    """透明評分分析：每個分項都列出實際數字，缺資料就明說並排除。"""
    rows = fetch_history(code, "1y")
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
    # 法人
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
    else:
        reasons.append("・法人資料查無（可能為上櫃股），排除評分")
    # 新聞情緒（關鍵字計數，僅供參考）
    try:
        items = fetch_news(code, name or CODE_TO_NAME.get(code, ""), 10)
        pos = sum(any(w in it["title"] for w in POS_WORDS) for it in items)
        neg = sum(any(w in it["title"] for w in NEG_WORDS) for it in items)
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
        f"🧭 {code} {name} 分析結論：{verdict}（評分 {score:+.1f}）",
        f"資料日期：{last_date} 收盤 {fmt_num(last)}（Yahoo Finance 日線；法人/新聞日期見下）",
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


# ---------------------------------------------------------------- chart (matplotlib)
def make_chart(code: str, name: str, period: str) -> Path:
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

    rows = resample(fetch_history(code, PERIOD_RANGE[period]), period)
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
        axv.bar(i, r["volume"] / 1000, color=color, width=0.7)  # 張
    for n, style in ((5, "-"), (20, "-"), (60, "--")):
        if len(closes) >= n:
            ma = [None] * (n - 1) + [sum(closes[i - n + 1:i + 1]) / n
                                     for i in range(n - 1, len(closes))]
            ax.plot(range(len(rows)), ma, linewidth=1, linestyle=style, label=f"MA{n}")
    ax.legend(loc="upper left", fontsize=8, framealpha=0.8)
    ax.grid(alpha=0.25)
    axv.grid(alpha=0.25)
    axv.set_ylabel("量（張）", fontsize=9)
    step = max(1, len(rows) // 8)
    ticks = list(range(0, len(rows), step))
    axv.set_xticks(ticks)
    fmt = "%Y" if period == "year" else "%Y/%m" if period in ("month", "week") else "%m/%d"
    axv.set_xticklabels([rows[i]["date"].strftime(fmt) for i in ticks], fontsize=8)
    last = rows[-1]
    ax.set_title(f"{code} {name} {PERIOD_LABEL[period]}線"
                 f"（{rows[0]['date']}～{last['date']}，收盤 {fmt_num(last['close'])}）"
                 "\n資料來源：Yahoo Finance 日線彙整", fontsize=11)
    CHART_DIR.mkdir(parents=True, exist_ok=True)
    out = CHART_DIR / f"{code}_{period}_{last['date'].strftime('%Y%m%d')}.png"
    fig.savefig(out, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return out


# ---------------------------------------------------------------- message handling
def text_msg(text: str) -> dict:
    return {"type": "text", "text": text[:4900]}  # LINE 單則上限 5000 字


def handle_text(text: str) -> list:
    """回傳 LINE message dict list（最多 5 則）。"""
    cmd = parse_command(text)
    action, code, name = cmd["action"], cmd["code"], cmd["name"]
    if action == "help":
        return [text_msg(HELP_TEXT)]
    if action == "unknown":
        return [text_msg("哈尼，我沒找到股票代號或名稱。\n"
                         "試試「2330」「台積電現在多少錢」「0050 週K」「2330 分析」，或輸入「說明」。")]
    try:
        if action == "quote":
            return [text_msg(format_quote(fetch_quote(code)))]
        if action == "news":
            qname = name or CODE_TO_NAME.get(code, "")
            return [text_msg(format_news(code, qname, fetch_news(code, qname)))]
        if action == "institutional":
            return [text_msg(format_institutional(code, name, fetch_institutional(code)))]
        if action == "analysis":
            return [text_msg(analyze(code, name))]
        if action == "chart":
            path = make_chart(code, name, cmd["period"])
            base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
            caption = (f"🕯 {code} {name} {PERIOD_LABEL[cmd['period']]}線圖"
                       "（紅漲綠跌，含 MA5/20/60 與成交量）\n資料來源：Yahoo Finance")
            if base:
                url = f"{base}/chart/{path.name}"
                return [text_msg(caption),
                        {"type": "image", "originalContentUrl": url,
                         "previewImageUrl": url}]
            return [text_msg(caption + f"\n圖檔已產生：{path.name}\n"
                             "（尚未設定 PUBLIC_BASE_URL，無法以圖片訊息傳送，請依 README 設定公開網址）")]
        # full：報價 + 分析結論
        return [text_msg(format_quote(fetch_quote(code))),
                text_msg(analyze(code, name))]
    except Exception as exc:  # noqa: BLE001 - 誠實回報失敗，不捏造
        return [text_msg(f"哈尼，查詢 {code} 時發生問題：{exc}\n"
                         "可能是代號錯誤、資料來源暫時無法連線，或該資料待公布。請稍後再試。")]


WELCOME = ("哈尼，歡迎使用台股查詢機器人 📈\n"
           "直接丟代號給我，例如「2330」「0050 週K」「台積電 新聞」「2330 法人」「2330 分析」。\n"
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
def demo(code: str):
    code = code.upper()
    name = CODE_TO_NAME.get(code, "")
    print(format_quote(fetch_quote(code)))
    print()
    print(format_news(code, name, fetch_news(code, name)))
    print()
    print(format_institutional(code, name, fetch_institutional(code)))
    print()
    print(analyze(code, name))
    for period in ("day", "week", "month", "year"):
        path = make_chart(code, name, period)
        print(f"chart {period}: {path} ({path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "demo" and len(args) >= 2:
        demo(args[1])
    elif args and args[0] == "chart" and len(args) >= 3:
        p = make_chart(args[1].upper(), CODE_TO_NAME.get(args[1].upper(), ""), args[2])
        print(p)
    elif args and args[0] == "ask" and len(args) >= 2:
        for msg in handle_text(" ".join(args[1:])):
            print(msg.get("text") or msg)
    else:
        serve()
