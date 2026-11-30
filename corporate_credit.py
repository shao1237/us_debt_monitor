#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
企業債務與 5年期信用違約交換 (CDS) 風險監控模組
整合：
1. FRED 免費總體企業債利差基準 (BAMLC0A0CM 投資級 OAS, BAMLH0A0HYM2 高收益債 OAS)
2. Yahoo Finance 企業股價波動、60日回撤與資產負債表指標
3. Bharath-Shumway (2008) Merton 結構性違約距離模型 + 利差/新聞混合風險估算
4. Google News 企業信用新聞情緒與報導 CDS 數值擷取
"""

import csv
import io
import logging
import math
import re
import statistics
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
import yfinance as yf

# 抑制 yfinance 內部 logger 雜訊
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

# ==============================================================================
# 1. 常數、監控企業清單與關鍵字設定
# ==============================================================================
FRED_SERIES = {
    "IG_OAS": "BAMLC0A0CM",     # ICE BofA US Corporate Index Option-Adjusted Spread
    "HY_OAS": "BAMLH0A0HYM2",   # ICE BofA US High Yield Index Option-Adjusted Spread
}

# 預設監控企業清單（對應鉅亨網文章 https://hao.cnyes.com/post/280336 之 5 家 AI/科技企業）
DEFAULT_CORPORATE_WATCHLIST = [
    {
        "ticker": "CRWV",
        "name": "CoreWeave",
        "query_terms": ["CoreWeave", "CRWV"],
        "aliases": ["coreweave", "crwv"],
    },
    {
        "ticker": "ORCL",
        "name": "甲骨文 Oracle",
        "query_terms": ["Oracle", "ORCL"],
        "aliases": ["oracle", "orcl"],
    },
    {
        "ticker": "NVDA",
        "name": "輝達 NVIDIA",
        "query_terms": ["Nvidia", "NVDA"],
        "aliases": ["nvidia", "nvda"],
    },
    {
        "ticker": "GOOGL",
        "name": "Alphabet Google",
        "query_terms": ["Alphabet", "Google"],
        "aliases": ["alphabet", "google", "googl"],
    },
    {
        "ticker": "SPCX",
        "name": "SpaceX",
        "query_terms": ["SpaceX", "SPCX"],
        "aliases": ["spacex", "spcx"],
    },
]

# 企業信用與違約新聞關鍵字與權重
CORP_RISK_KEYWORDS = {
    "chapter 11": 45,
    "bankruptcy": 45,
    "insolvency": 40,
    "technical default": 40,
    "distressed": 35,
    "credit default swap": 30,
    "downgrade": 30,
    "negative watch": 28,
    "default": 28,
    "credit watch": 25,
    "liquidity crunch": 25,
    "cds": 25,
    "junk": 25,
    "credit rating": 20,
    "refinancing": 15,
    "moody": 15,
    "s&p": 15,
    "fitch": 15,
    "record high": 15,
    "leverage": 12,
    "debt": 8,
}

# 排除科技軟體新聞中常見的 "default" 誤判詞組
NON_CREDIT_DEFAULT_PATTERNS = re.compile(
    r"(?<!\w)(?:default browser|default search|default settings?|by default|default app|"
    r"default option|default password|default value|default mode|default engine)(?!\w)",
    re.IGNORECASE,
)

# 判斷是否屬於真實信用風險脈絡的必要詞彙
STRONG_CREDIT_CONTEXT_TERMS = (
    "cds",
    "credit default swap",
    "credit default swaps",
    "credit rating",
    "downgrade",
    "negative watch",
    "credit watch",
    "distressed",
    "bankruptcy",
    "chapter 11",
    "insolvency",
    "bond",
    "bonds",
    "refinancing",
    "moody",
    "fitch",
    "s&p",
    "basis points",
    "bps",
    "default probability",
    "default risk",
    "solvency",
    "debt",
)

# 須具備信用上下文才計分的模糊關鍵字
CONTEXT_REQUIRED_KEYWORDS = {"default", "record high", "leverage", "debt"}

# ANSI 顏色代碼
COLOR_GREEN = "\033[92m"
COLOR_YELLOW = "\033[93m"
COLOR_ORANGE = "\033[91m"
COLOR_RED = "\033[31m"
COLOR_CYAN = "\033[96m"
COLOR_BOLD = "\033[1m"
COLOR_RESET = "\033[0m"

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
HTML_TAG_RE = re.compile(r"<[^>]+>")


# ==============================================================================
# 2. 基礎數值與 CJK 終端機排版工具
# ==============================================================================
def _to_finite_float(val):
    """安全轉換為有限浮點數；若為 None、NaN、Inf 或無法轉換則回傳 None"""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return f


def strip_ansi(text):
    """移除字串中的 ANSI 顏色控制碼"""
    return ANSI_ESCAPE_RE.sub("", text)


def display_width(text):
    """計算字串在終端機的實際顯示寬度 (考慮中文字寬度為 2、ANSI 控制碼寬度為 0)"""
    clean = strip_ansi(text)
    width = 0
    for ch in clean:
        if ch == "\ufe0f" or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("F", "W") else 1
    return width


def pad_display(text, target_width, align="left"):
    """依據實際顯示寬度補齊空格，確保中英文與 Emoji 混排表格對齊"""
    cur = display_width(text)
    pad = max(0, target_width - cur)
    if align == "right":
        return (" " * pad) + text
    return text + (" " * pad)


def normal_cdf(x):
    """標準常態分配累積機率函數 (無需 scipy)"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def build_watchlist(tickers_csv=None):
    """依據使用者輸入建立企業監控清單，未指定時回傳預設 5 家企業"""
    if tickers_csv is None or not str(tickers_csv).strip():
        return [dict(item) for item in DEFAULT_CORPORATE_WATCHLIST]

    preset_map = {item["ticker"].upper(): item for item in DEFAULT_CORPORATE_WATCHLIST}
    watchlist = []
    seen = set()
    for raw in str(tickers_csv).split(","):
        ticker = raw.strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        if ticker in preset_map:
            watchlist.append(dict(preset_map[ticker]))
        else:
            watchlist.append(
                {
                    "ticker": ticker,
                    "name": ticker,
                    "query_terms": [ticker],
                    "aliases": [ticker.lower()],
                }
            )
    return watchlist if watchlist else [dict(item) for item in DEFAULT_CORPORATE_WATCHLIST]


# ==============================================================================
# 3. FRED 免費企業債信用利差抓取 (免 API Key)
# ==============================================================================
def parse_fred_csv(csv_text):
    """
    解析 FRED fredgraph.csv 內容，忽略缺失值 '.'，
    並將百分比單位轉換為基點 (bps)，回傳 (bps, date_str)。
    """
    if not csv_text or not csv_text.strip():
        return None, None

    rows = list(csv.reader(io.StringIO(csv_text)))
    if len(rows) <= 1:
        return None, None

    for row in reversed(rows[1:]):
        if len(row) < 2:
            continue
        date_str = row[0].strip()
        val_str = row[1].strip()
        if not val_str or val_str == ".":
            continue
        val_pct = _to_finite_float(val_str)
        if val_pct is not None:
            return round(val_pct * 100.0, 1), date_str

    return None, None


def fetch_fred_credit_spreads(timeout=8):
    """
    直接從 FRED 公開圖表 CSV 端點抓取最近 60 天的 IG OAS 與 HY OAS（免 API Key）
    """
    cosd = (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d")
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        )
    }

    result = {
        "ig_oas_bps": None,
        "ig_date": None,
        "hy_oas_bps": None,
        "hy_date": None,
        "healthy": False,
        "errors": [],
    }

    for key, series_id in FRED_SERIES.items():
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={cosd}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                csv_text = resp.read().decode("utf-8", errors="replace")
            bps, obs_date = parse_fred_csv(csv_text)
            if bps is not None:
                if key == "IG_OAS":
                    result["ig_oas_bps"] = bps
                    result["ig_date"] = obs_date
                else:
                    result["hy_oas_bps"] = bps
                    result["hy_date"] = obs_date
            else:
                result["errors"].append(f"{series_id}: CSV 無有效數值")
        except Exception as exc:
            result["errors"].append(f"{series_id}: {repr(exc)}")

    result["healthy"] = (
        result["ig_oas_bps"] is not None or result["hy_oas_bps"] is not None
    )
    return result


# ==============================================================================
# 4. Yahoo Finance 企業股價與資產負債表抓取
# ==============================================================================
def _extract_bs_value(df, candidate_rows):
    """從 yfinance 資產負債表 DataFrame 中依候選列名稱萃取最新一期的有限數值"""
    if df is None or getattr(df, "empty", True):
        return None
    try:
        index_lookup = {str(idx).strip().lower(): idx for idx in df.index}
        for candidate in candidate_rows:
            matched_idx = index_lookup.get(candidate.strip().lower())
            if matched_idx is None:
                continue
            series = df.loc[matched_idx]
            if hasattr(series, "iloc") and getattr(series, "ndim", 1) > 1:
                series = series.iloc[0]
            for col in df.columns:
                val = _to_finite_float(series[col])
                if val is not None:
                    return val
    except Exception:
        return None
    return None


def fetch_corporate_market_data(company_cfg, suppress_ctx=None):
    """
    循序抓取單一企業的股價歷史、60日回撤、年化波動率及資產負債表關鍵指標。
    所有錯誤皆記錄至 errors 清單，不在終端機產生靜默失敗。
    """
    ticker = company_cfg["ticker"]
    name = company_cfg.get("name", ticker)
    ctx_mgr = suppress_ctx if suppress_ctx is not None else _null_context

    data = {
        "ticker": ticker,
        "name": name,
        "price": None,
        "change_1d_pct": None,
        "drawdown_60d_pct": None,
        "vol_annualized": None,
        "market_cap": None,
        "total_debt": None,
        "short_term_debt": None,
        "long_term_debt": None,
        "total_cash": None,
        "free_cash_flow": None,
        "ebitda": None,
        "debt_to_mcap": None,
        "net_debt": None,
        "net_debt_to_ebitda": None,
        "missing_fields": [],
        "errors": [],
    }

    stock = yf.Ticker(ticker)

    # 1. 抓取 6 個月日 K 價格與波動率
    try:
        with ctx_mgr():
            hist = stock.history(period="6mo")
        if hist is not None and not hist.empty and "Close" in hist:
            closes = hist["Close"].dropna()
            if not closes.empty:
                price = _to_finite_float(closes.iloc[-1])
                data["price"] = price

                if len(closes) >= 2:
                    prev = _to_finite_float(closes.iloc[-2])
                    if price is not None and prev is not None and prev > 0:
                        data["change_1d_pct"] = round(((price / prev) - 1.0) * 100.0, 2)

                window = closes.iloc[-60:] if len(closes) > 60 else closes
                peak = _to_finite_float(window.max())
                if price is not None and peak is not None and peak > 0:
                    data["drawdown_60d_pct"] = round(((price / peak) - 1.0) * 100.0, 2)

                # 計算近 60 個交易日對數報酬率之年化波動度
                vals = [_to_finite_float(v) for v in window.tolist()]
                log_rets = [
                    math.log(vals[i] / vals[i - 1])
                    for i in range(1, len(vals))
                    if vals[i] is not None and vals[i - 1] is not None and vals[i] > 0 and vals[i - 1] > 0
                ]
                if len(log_rets) >= 10:
                    mean_r = sum(log_rets) / len(log_rets)
                    var_r = sum((r - mean_r) ** 2 for r in log_rets) / (len(log_rets) - 1)
                    data["vol_annualized"] = round(math.sqrt(var_r * 252.0), 4)
    except Exception as exc:
        data["errors"].append(f"history: {repr(exc)}")

    # 2. fast_info 快速取得市值備援
    try:
        with ctx_mgr():
            fi = stock.fast_info
        if fi is not None:
            mc = _to_finite_float(
                fi.get("marketCap") if hasattr(fi, "get") else getattr(fi, "market_cap", None)
            )
            if mc is not None and mc > 0:
                data["market_cap"] = mc
    except Exception as exc:
        data["errors"].append(f"fast_info: {repr(exc)}")

    # 3. info 取得財務摘要指標
    try:
        with ctx_mgr():
            info = stock.info
        if isinstance(info, dict) and info:
            if data["market_cap"] is None:
                mc = _to_finite_float(info.get("marketCap"))
                if mc is not None and mc > 0:
                    data["market_cap"] = mc
            td = _to_finite_float(info.get("totalDebt"))
            if td is not None and td >= 0:
                data["total_debt"] = td
            tc = _to_finite_float(info.get("totalCash"))
            if tc is not None and tc >= 0:
                data["total_cash"] = tc
            fcf = _to_finite_float(info.get("freeCashflow"))
            if fcf is not None:
                data["free_cash_flow"] = fcf
            ebitda = _to_finite_float(info.get("ebitda"))
            if ebitda is not None:
                data["ebitda"] = ebitda
    except Exception as exc:
        data["errors"].append(f"info: {repr(exc)}")

    # 4. 若總負債、短/長債或現金仍缺漏，以 quarterly_balance_sheet / balance_sheet 補齊
    if (
        data["total_debt"] is None
        or data["short_term_debt"] is None
        or data["long_term_debt"] is None
        or data["total_cash"] is None
    ):
        for attr_name in ("quarterly_balance_sheet", "balance_sheet"):
            try:
                with ctx_mgr():
                    bs = getattr(stock, attr_name, None)
                if bs is None or getattr(bs, "empty", True):
                    continue

                if data["short_term_debt"] is None:
                    data["short_term_debt"] = _extract_bs_value(
                        bs,
                        [
                            "Current Debt",
                            "Current Debt And Capital Lease Obligation",
                            "Other Short Term Borrowings",
                        ],
                    )
                if data["long_term_debt"] is None:
                    data["long_term_debt"] = _extract_bs_value(
                        bs,
                        [
                            "Long Term Debt",
                            "Long Term Debt And Capital Lease Obligation",
                        ],
                    )
                if data["total_debt"] is None:
                    td_bs = _extract_bs_value(bs, ["Total Debt"])
                    if td_bs is not None:
                        data["total_debt"] = td_bs
                    elif data["short_term_debt"] is not None or data["long_term_debt"] is not None:
                        st_val = 0.0 if data["short_term_debt"] is None else data["short_term_debt"]
                        lt_val = 0.0 if data["long_term_debt"] is None else data["long_term_debt"]
                        data["total_debt"] = st_val + lt_val
                if data["total_cash"] is None:
                    data["total_cash"] = _extract_bs_value(
                        bs,
                        [
                            "Cash Cash Equivalents And Short Term Investments",
                            "Cash And Cash Equivalents",
                        ],
                    )
                if data["total_debt"] is not None and data["total_cash"] is not None:
                    break
            except Exception as exc:
                data["errors"].append(f"{attr_name}: {repr(exc)}")

    # 5. 衍生槓桿比率計算 (嚴格使用 is not None 避免 0.0 falsy 問題)
    if data["total_debt"] is not None and data["market_cap"] is not None and data["market_cap"] > 0:
        data["debt_to_mcap"] = round(data["total_debt"] / data["market_cap"], 4)

    if data["total_debt"] is not None and data["total_cash"] is not None:
        data["net_debt"] = data["total_debt"] - data["total_cash"]
        if data["ebitda"] is not None and data["ebitda"] > 0:
            data["net_debt_to_ebitda"] = round(data["net_debt"] / data["ebitda"], 2)

    for req_field in ("price", "vol_annualized", "market_cap", "total_debt"):
        if data[req_field] is None:
            data["missing_fields"].append(req_field)

    return data


class _null_context:
    """無操作 context manager 備援"""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


# ==============================================================================
# 5. 企業信用新聞情緒與報導 CDS 數值擷取
# ==============================================================================
_SENTENCE_SPAN = r"(?:[^.;!\n]|\.(?=\d)){0,90}?"
_SHORT_SENTENCE_SPAN = r"(?:[^.;!\n]|\.(?=\d)){0,60}?"

_CDS_BPS_PATTERNS = [
    re.compile(
        r"(?:cds|credit default swaps?|信用違約交換|信用違約互換)"
        + _SENTENCE_SPAN
        + r"(\d{1,2},?\d{2,3}(?:\.\d+)?|\d{2,4}(?:\.\d+)?)\s*(?:bps|basis points?|個?基點)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d{1,2},?\d{2,3}(?:\.\d+)?|\d{2,4}(?:\.\d+)?)\s*(?:bps|basis points?|個?基點)"
        + _SHORT_SENTENCE_SPAN
        + r"(?:cds|credit default swaps?|信用違約)",
        re.IGNORECASE,
    ),
]

_CDS_PCT_PATTERN = re.compile(
    r"(?:cds|credit default swaps?|default protection|信用違約(?:交換|互換)?)"
    + _SENTENCE_SPAN
    + r"(?:to|at|hit|hits|reached|reach|至|達)\s*"
    r"(\d{1,2}(?:\.\d+)?)\s*(?:%|percent|percentage points?|個?百分點)",
    re.IGNORECASE,
)


def extract_reported_cds_bps(text):
    """從新聞標題或摘要中萃取明確提及的 5年期 CDS 報價 (轉換為基點 bps)"""
    if not text:
        return None
    clean = HTML_TAG_RE.sub(" ", text)

    for pattern in _CDS_BPS_PATTERNS:
        match = pattern.search(clean)
        if match:
            raw_num = match.group(1).replace(",", "")
            bps = _to_finite_float(raw_num)
            if bps is not None and 15.0 <= bps <= 5000.0:
                return round(bps, 1)

    pct_match = _CDS_PCT_PATTERN.search(clean)
    if pct_match:
        pct = _to_finite_float(pct_match.group(1))
        if pct is not None and 0.2 <= pct <= 50.0:
            bps = pct * 100.0
            if 15.0 <= bps <= 5000.0:
                return round(bps, 1)

    return None


def _build_kw_regex(kw):
    """為關鍵字建立詞邊界正則表達式，支援常見英文動詞與複數變化"""
    if kw in ("downgrade", "default"):
        return re.compile(r"(?<!\w)" + re.escape(kw) + r"(?:s|ed|ing)?(?!\w)", re.IGNORECASE)
    return re.compile(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", re.IGNORECASE)


_COMPILED_CORP_KWS = [(kw, weight, _build_kw_regex(kw)) for kw, weight in CORP_RISK_KEYWORDS.items()]
_STRONG_CONTEXT_REGEX = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(t) for t in STRONG_CREDIT_CONTEXT_TERMS) + r")(?:s|ed|ing)?(?!\w)",
    re.IGNORECASE,
)


def score_corporate_article_text(title, summary="", aliases=None):
    """
    對單一企業新聞標題與摘要進行信用風險評分與 CDS 數值萃取。
    回傳 (weight_sum, matched_kws, reported_cds_bps)。
    """
    clean_summary = HTML_TAG_RE.sub(" ", summary or "")
    raw_text = f"{title or ''} {clean_summary}".strip()
    if not raw_text:
        return 0, [], None

    if aliases:
        alias_re = re.compile(
            r"(?<!\w)(?:" + "|".join(re.escape(a) for a in aliases) + r")(?!\w)",
            re.IGNORECASE,
        )
        if not alias_re.search(raw_text):
            return 0, [], None

    # 先剝除軟體常見的 "default browser / default settings" 等無關用語
    sanitized = NON_CREDIT_DEFAULT_PATTERNS.sub(" ", raw_text)
    has_credit_context = bool(_STRONG_CONTEXT_REGEX.search(sanitized))

    weight_sum = 0
    matched_kws = []
    for kw, weight, kw_re in _COMPILED_CORP_KWS:
        if kw in CONTEXT_REQUIRED_KEYWORDS and not has_credit_context:
            continue
        if kw_re.search(sanitized):
            weight_sum += weight
            matched_kws.append(kw)

    # 單純出現 "debt" (權重 8) 而不帶任何其他風險詞時，不視為有效警報
    if weight_sum < 15:
        return 0, [], None

    reported_cds = extract_reported_cds_bps(raw_text)
    return weight_sum, matched_kws, reported_cds


def analyze_corporate_news(company_cfg, parse_rss_fn):
    """
    透過 Google News RSS 抓取單一企業近 7 天內的債務、評等與 CDS 風險新聞。
    """
    ticker = company_cfg["ticker"]
    query_terms = company_cfg.get("query_terms") or [ticker]
    aliases = company_cfg.get("aliases") or [ticker.lower()]

    terms_expr = " OR ".join(query_terms)
    query = (
        f'({terms_expr}) '
        f'(CDS OR "credit default swap" OR downgrade OR default OR '
        f'"credit rating" OR "negative watch" OR distressed OR debt) when:7d'
    )
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en"

    entries = parse_rss_fn(url)
    rss_healthy = len(entries) > 0

    total_weight = 0
    alerts = []
    reported_cds_list = []
    seen_titles = set()

    for entry in entries:
        title = (entry.get("title") or "").strip()
        if not title or title in seen_titles:
            continue
        seen_titles.add(title)

        summary = entry.get("summary") or ""
        weight_sum, matched_kws, reported_cds = score_corporate_article_text(
            title, summary=summary, aliases=aliases
        )
        if weight_sum <= 0:
            continue

        total_weight += weight_sum
        if reported_cds is not None:
            reported_cds_list.append(reported_cds)

        pub_time = entry.get("published") or "即時"
        try:
            dt = datetime.strptime(pub_time[:25].strip(), "%a, %d %b %Y %H:%M:%S")
            pub_time_str = dt.strftime("%m-%d %H:%M")
        except Exception:
            pub_time_str = "即時"

        alerts.append(
            {
                "ticker": ticker,
                "time": pub_time_str,
                "title": title,
                "kws": matched_kws,
                "weight": weight_sum,
                "reported_cds_bps": reported_cds,
            }
        )

    news_score = min((total_weight / 120.0) * 100.0, 100.0)
    alerts.sort(key=lambda x: x["weight"], reverse=True)
    median_cds = (
        round(statistics.median(reported_cds_list), 1) if reported_cds_list else None
    )

    return {
        "ticker": ticker,
        "news_score": round(news_score, 1),
        "alerts": alerts[:3],
        "news_reported_cds_bps": median_cds,
        "rss_healthy": rss_healthy,
    }


# ==============================================================================
# 6. Merton 結構性違約距離 + 總體利差/市場/新聞混合 CDS 估算模型
# ==============================================================================
def get_corporate_risk_tier(cds_bps):
    """依估算 5年期 CDS 水準分類風險等級與顯示燈號"""
    if cds_bps < 60.0:
        return "low", "🟢 低風險 (AA/A)", COLOR_GREEN
    if cds_bps < 150.0:
        return "moderate", "🟡 溫和警戒 (BBB)", COLOR_YELLOW
    if cds_bps < 400.0:
        return "high", "🟠 高度警戒 (BB/B)", COLOR_ORANGE
    if cds_bps < 1000.0:
        return "critical", "🔴 嚴重警戒 (CCC)", COLOR_RED
    return "distressed", "🚨 瀕危區間 (Distressed)", COLOR_RED + COLOR_BOLD


def calculate_corporate_credit_risk(corp_data, news_score, macro_ctx):
    """
    計算單一企業之：
    - Merton 5Y 違約距離 (DD) 與結構性違約率
    - 混合估算 5年期 CDS (bps)
    - 1年期與 5年期隱含違約機率 (Hazard Rate Model, R = 40%)
    """
    macro_ctx = macro_ctx if macro_ctx is not None else {}
    yield_10y = _to_finite_float(macro_ctx.get("yield_10y"))
    r = (yield_10y / 100.0) if yield_10y is not None else 0.042

    ig_oas = _to_finite_float(macro_ctx.get("ig_oas_bps"))
    ig_oas = 95.0 if ig_oas is None else ig_oas

    hy_oas = _to_finite_float(macro_ctx.get("hy_oas_bps"))
    hy_oas = 330.0 if hy_oas is None else hy_oas

    E = _to_finite_float(corp_data.get("market_cap"))
    D = _to_finite_float(corp_data.get("total_debt"))
    sigma_e = _to_finite_float(corp_data.get("vol_annualized"))

    # ---- A. Bharath-Shumway (2008) 簡化版 Merton 5年期違約距離 ----
    model_degraded = False
    if E is None or E <= 0.0 or D is None or D < 0.0 or sigma_e is None:
        model_degraded = True
        merton_dd_5y = None
        merton_pd_5y_pct = None
        merton_cds_bps = 0.0
    elif D == 0.0:
        merton_dd_5y = 10.0
        merton_pd_5y_pct = 0.0
        merton_cds_bps = 0.0
    else:
        st = _to_finite_float(corp_data.get("short_term_debt"))
        lt = _to_finite_float(corp_data.get("long_term_debt"))
        if st is not None and lt is not None and (st + lt) > 0.0:
            F = max(0.75 * D, st + 0.75 * lt)
        else:
            F = 0.80 * D

        sigma_e_clamped = min(2.50, max(0.10, sigma_e))
        sigma_d = 0.05 + 0.25 * sigma_e_clamped
        V = E + F
        sigma_v = (E / V) * sigma_e_clamped + (F / V) * sigma_d
        T = 5.0

        merton_dd_5y = (
            math.log(V / F) + (r - 0.5 * sigma_v * sigma_v) * T
        ) / (sigma_v * math.sqrt(T))
        pd_5y_merton = min(0.98, max(1e-6, normal_cdf(-merton_dd_5y)))
        merton_pd_5y_pct = round(pd_5y_merton * 100.0, 2)
        lam_merton = -math.log(1.0 - pd_5y_merton) / T
        merton_cds_bps = min(2500.0, max(0.0, lam_merton * 6000.0))

    # ---- B. 總體 FRED OAS 與基本面槓桿基準利差 ----
    d_to_e = _to_finite_float(corp_data.get("debt_to_mcap"))
    if d_to_e is None and E is not None and E > 0.0 and D is not None and D >= 0.0:
        d_to_e = D / E

    net_debt = _to_finite_float(corp_data.get("net_debt"))
    if net_debt is None:
        tc = _to_finite_float(corp_data.get("total_cash"))
        if D is not None and tc is not None:
            net_debt = D - tc

    ebitda = _to_finite_float(corp_data.get("ebitda"))
    fcf = _to_finite_float(corp_data.get("free_cash_flow"))

    if d_to_e is None:
        fund_stress = 0.35
        macro_base_bps = 0.85 * ig_oas
    else:
        lev_score = min(1.0, max(0.0, (d_to_e - 0.10) / 0.90))
        if net_debt is not None and net_debt <= 0.0:
            # 現金大於總負債 (淨現金部位)，大幅壓低財務槓桿風險
            fund_stress = min(0.35, 0.35 * lev_score)
        else:
            ebitda_score = 0.0
            if net_debt is not None and net_debt > 0.0:
                if ebitda is not None and ebitda > 0.0:
                    ebitda_score = min(1.0, max(0.0, ((net_debt / ebitda) - 1.5) / 4.5))
                elif ebitda is not None and ebitda <= 0.0:
                    ebitda_score = 1.0
                else:
                    ebitda_score = lev_score
            fcf_penalty = 0.25 if (fcf is not None and fcf < 0.0) else 0.0
            fund_stress = min(1.0, 0.55 * lev_score + 0.45 * ebitda_score + fcf_penalty)

        macro_base_bps = (0.45 * ig_oas) * (1.0 - fund_stress) + (1.0 * hy_oas) * fund_stress

    # ---- C. 股市 60日回撤與高波動貼水 ----
    dd_pct = _to_finite_float(corp_data.get("drawdown_60d_pct"))
    dd_stress = min(1.5, max(0.0, (-dd_pct - 10.0) / 30.0)) if dd_pct is not None else 0.0
    vol_stress = min(1.5, max(0.0, (sigma_e - 0.30) / 0.50)) if sigma_e is not None else 0.0
    equity_stress_bps = (35.0 * dd_stress + 30.0 * vol_stress) * (0.5 + 1.5 * fund_stress)

    # ---- D. 企業信用新聞恐慌貼水 ----
    ns = _to_finite_float(news_score)
    ns = min(100.0, max(0.0, 0.0 if ns is None else ns))
    news_stress_bps = (ns / 100.0) * 100.0 * (0.8 + 1.4 * fund_stress)

    # ---- E. 綜合估算 5年期 CDS 與 Hazard Rate 違約機率 (R = 40%) ----
    cds_5y_est_bps = min(
        2500.0,
        max(15.0, merton_cds_bps + macro_base_bps + equity_stress_bps + news_stress_bps),
    )
    lam = cds_5y_est_bps / 6000.0
    pd_1y_pct = (1.0 - math.exp(-lam * 1.0)) * 100.0
    pd_5y_pct = (1.0 - math.exp(-lam * 5.0)) * 100.0

    tier_key, tier_label, tier_color = get_corporate_risk_tier(cds_5y_est_bps)

    return {
        "merton_dd_5y": round(merton_dd_5y, 2) if merton_dd_5y is not None else None,
        "merton_pd_5y_pct": merton_pd_5y_pct,
        "cds_5y_est_bps": round(cds_5y_est_bps, 1),
        "pd_1y_pct": round(pd_1y_pct, 2),
        "pd_5y_pct": round(pd_5y_pct, 2),
        "risk_tier": tier_key,
        "risk_label": tier_label,
        "risk_color": tier_color,
        "model_degraded": model_degraded,
        "components": {
            "merton_cds_bps": round(merton_cds_bps, 1),
            "macro_base_bps": round(macro_base_bps, 1),
            "equity_stress_bps": round(equity_stress_bps, 1),
            "news_stress_bps": round(news_stress_bps, 1),
        },
    }


# ==============================================================================
# 7. 模擬情境資料集 (無需連網)
# ==============================================================================
_SIMULATED_PROFILES = {
    "low": {
        "fred": {"ig_oas_bps": 78.0, "hy_oas_bps": 285.0},
        "companies": {
            "CRWV": {
                "price": 62.4, "change_1d_pct": 1.8, "drawdown_60d_pct": -4.5,
                "vol_annualized": 0.42, "market_cap": 42e9, "total_debt": 18e9,
                "total_cash": 4.5e9, "ebitda": 4.8e9, "free_cash_flow": 0.6e9,
                "news_score": 5.0, "reported_cds": None, "alerts": [],
            },
            "ORCL": {
                "price": 188.5, "change_1d_pct": 0.6, "drawdown_60d_pct": -3.1,
                "vol_annualized": 0.24, "market_cap": 520e9, "total_debt": 85e9,
                "total_cash": 11e9, "ebitda": 26e9, "free_cash_flow": 11e9,
                "news_score": 0.0, "reported_cds": None, "alerts": [],
            },
            "NVDA": {
                "price": 152.0, "change_1d_pct": 1.2, "drawdown_60d_pct": -2.4,
                "vol_annualized": 0.34, "market_cap": 3700e9, "total_debt": 10e9,
                "total_cash": 38e9, "ebitda": 85e9, "free_cash_flow": 62e9,
                "news_score": 0.0, "reported_cds": None, "alerts": [],
            },
            "GOOGL": {
                "price": 195.2, "change_1d_pct": 0.4, "drawdown_60d_pct": -2.0,
                "vol_annualized": 0.23, "market_cap": 2400e9, "total_debt": 28e9,
                "total_cash": 95e9, "ebitda": 128e9, "free_cash_flow": 70e9,
                "news_score": 0.0, "reported_cds": None, "alerts": [],
            },
            "SPCX": {
                "price": 245.0, "change_1d_pct": 0.9, "drawdown_60d_pct": -5.0,
                "vol_annualized": 0.35, "market_cap": 360e9, "total_debt": 12e9,
                "total_cash": 18e9, "ebitda": 14e9, "free_cash_flow": 4.2e9,
                "news_score": 0.0, "reported_cds": None, "alerts": [],
            },
        },
    },
    "moderate": {
        "fred": {"ig_oas_bps": 105.0, "hy_oas_bps": 360.0},
        "companies": {
            "CRWV": {
                "price": 51.0, "change_1d_pct": -2.1, "drawdown_60d_pct": -18.5,
                "vol_annualized": 0.58, "market_cap": 33e9, "total_debt": 32e9,
                "total_cash": 3.2e9, "ebitda": 4.1e9, "free_cash_flow": -1.8e9,
                "news_score": 32.0, "reported_cds": 480.0,
                "alerts": [
                    {
                        "ticker": "CRWV", "time": "11-26 09:20",
                        "title": "CoreWeave debt load draws scrutiny as 5Y CDS widens to 480 bps",
                        "kws": ["debt", "cds"], "weight": 33, "reported_cds_bps": 480.0,
                    }
                ],
            },
            "ORCL": {
                "price": 162.0, "change_1d_pct": -1.2, "drawdown_60d_pct": -12.4,
                "vol_annualized": 0.33, "market_cap": 450e9, "total_debt": 96e9,
                "total_cash": 10e9, "ebitda": 25e9, "free_cash_flow": 7.5e9,
                "news_score": 18.0, "reported_cds": 115.0,
                "alerts": [
                    {
                        "ticker": "ORCL", "time": "11-26 08:40",
                        "title": "Oracle bond issuance lifts 5-year CDS spread to 115 bps",
                        "kws": ["cds"], "weight": 25, "reported_cds_bps": 115.0,
                    }
                ],
            },
            "NVDA": {
                "price": 141.5, "change_1d_pct": -0.8, "drawdown_60d_pct": -9.5,
                "vol_annualized": 0.40, "market_cap": 3450e9, "total_debt": 11e9,
                "total_cash": 39e9, "ebitda": 86e9, "free_cash_flow": 64e9,
                "news_score": 10.0, "reported_cds": None, "alerts": [],
            },
            "GOOGL": {
                "price": 184.0, "change_1d_pct": -0.5, "drawdown_60d_pct": -7.2,
                "vol_annualized": 0.27, "market_cap": 2250e9, "total_debt": 30e9,
                "total_cash": 93e9, "ebitda": 126e9, "free_cash_flow": 68e9,
                "news_score": 0.0, "reported_cds": None, "alerts": [],
            },
            "SPCX": {
                "price": 222.0, "change_1d_pct": -1.4, "drawdown_60d_pct": -11.0,
                "vol_annualized": 0.44, "market_cap": 325e9, "total_debt": 18e9,
                "total_cash": 14e9, "ebitda": 13e9, "free_cash_flow": 1.5e9,
                "news_score": 12.0, "reported_cds": None, "alerts": [],
            },
        },
    },
    "high": {
        "fred": {"ig_oas_bps": 138.0, "hy_oas_bps": 465.0},
        "companies": {
            "CRWV": {
                "price": 39.8, "change_1d_pct": -7.4, "drawdown_60d_pct": -41.2,
                "vol_annualized": 0.90, "market_cap": 24.5e9, "total_debt": 46.9e9,
                "total_cash": 2.8e9, "ebitda": 3.5e9, "free_cash_flow": -4.2e9,
                "news_score": 88.0, "reported_cds": 1314.0,
                "alerts": [
                    {
                        "ticker": "CRWV", "time": "11-26 14:15",
                        "title": "CoreWeave 5-year CDS hits record 1,314 bps on AI capex debt fears",
                        "kws": ["cds", "record high", "debt"], "weight": 48, "reported_cds_bps": 1314.0,
                    }
                ],
            },
            "ORCL": {
                "price": 126.4, "change_1d_pct": -3.8, "drawdown_60d_pct": -24.5,
                "vol_annualized": 0.48, "market_cap": 345e9, "total_debt": 110e9,
                "total_cash": 10.5e9, "ebitda": 25e9, "free_cash_flow": -2.1e9,
                "news_score": 62.0, "reported_cds": 356.0,
                "alerts": [
                    {
                        "ticker": "ORCL", "time": "11-26 13:50",
                        "title": "Oracle 5-year CDS hits record 356 bps amid data center borrowing surge",
                        "kws": ["cds", "record high"], "weight": 40, "reported_cds_bps": 356.0,
                    }
                ],
            },
            "NVDA": {
                "price": 124.2, "change_1d_pct": -2.9, "drawdown_60d_pct": -18.0,
                "vol_annualized": 0.49, "market_cap": 3020e9, "total_debt": 14e9,
                "total_cash": 38e9, "ebitda": 85e9, "free_cash_flow": 58e9,
                "news_score": 55.0, "reported_cds": 142.0,
                "alerts": [
                    {
                        "ticker": "NVDA", "time": "11-26 12:30",
                        "title": "S&P puts Nvidia AA credit rating on negative watch as CDS hits 142 bps",
                        "kws": ["s&p", "credit rating", "negative watch", "cds"], "weight": 88, "reported_cds_bps": 142.0,
                    }
                ],
            },
            "GOOGL": {
                "price": 168.5, "change_1d_pct": -1.6, "drawdown_60d_pct": -13.2,
                "vol_annualized": 0.34, "market_cap": 2080e9, "total_debt": 34e9,
                "total_cash": 90e9, "ebitda": 124e9, "free_cash_flow": 60e9,
                "news_score": 25.0, "reported_cds": 68.0,
                "alerts": [
                    {
                        "ticker": "GOOGL", "time": "11-26 11:45",
                        "title": "Alphabet 5-year CDS reaches record high on AI infrastructure debt wave",
                        "kws": ["cds", "record high", "debt"], "weight": 48, "reported_cds_bps": None,
                    }
                ],
            },
            "SPCX": {
                "price": 192.0, "change_1d_pct": -3.1, "drawdown_60d_pct": -21.5,
                "vol_annualized": 0.56, "market_cap": 285e9, "total_debt": 28e9,
                "total_cash": 11e9, "ebitda": 12e9, "free_cash_flow": -1.2e9,
                "news_score": 40.0, "reported_cds": None,
                "alerts": [
                    {
                        "ticker": "SPCX", "time": "11-26 10:10",
                        "title": "SpaceX CDS rises to record high alongside AI and satellite debt concerns",
                        "kws": ["cds", "record high", "debt"], "weight": 48, "reported_cds_bps": None,
                    }
                ],
            },
        },
    },
    "critical": {
        "fred": {"ig_oas_bps": 185.0, "hy_oas_bps": 640.0},
        "companies": {
            "CRWV": {
                "price": 27.5, "change_1d_pct": -14.2, "drawdown_60d_pct": -58.0,
                "vol_annualized": 1.15, "market_cap": 17.5e9, "total_debt": 46.9e9,
                "total_cash": 1.9e9, "ebitda": 2.8e9, "free_cash_flow": -5.8e9,
                "news_score": 100.0, "reported_cds": 1534.0,
                "alerts": [
                    {
                        "ticker": "CRWV", "time": "11-26 15:40",
                        "title": "CoreWeave 5-year CDS surges 2.09 percentage points to 15.34%, distressed default odds top 70%",
                        "kws": ["cds", "distressed", "default"], "weight": 88, "reported_cds_bps": 1534.0,
                    }
                ],
            },
            "ORCL": {
                "price": 108.0, "change_1d_pct": -6.5, "drawdown_60d_pct": -35.0,
                "vol_annualized": 0.58, "market_cap": 295e9, "total_debt": 115e9,
                "total_cash": 9.0e9, "ebitda": 24e9, "free_cash_flow": -3.5e9,
                "news_score": 80.0, "reported_cds": 356.0,
                "alerts": [
                    {
                        "ticker": "ORCL", "time": "11-26 15:20",
                        "title": "Oracle 5-year CDS climbs to 356 bps as credit downgrade fears intensify",
                        "kws": ["cds", "downgrade"], "weight": 55, "reported_cds_bps": 356.0,
                    }
                ],
            },
            "NVDA": {
                "price": 109.5, "change_1d_pct": -5.4, "drawdown_60d_pct": -28.0,
                "vol_annualized": 0.62, "market_cap": 2680e9, "total_debt": 16e9,
                "total_cash": 35e9, "ebitda": 82e9, "free_cash_flow": 52e9,
                "news_score": 72.0, "reported_cds": 145.0,
                "alerts": [
                    {
                        "ticker": "NVDA", "time": "11-26 14:55",
                        "title": "Nvidia CDS climbs to 145 bps after S&P negative watch on customer financing risks",
                        "kws": ["cds", "s&p", "negative watch"], "weight": 68, "reported_cds_bps": 145.0,
                    }
                ],
            },
            "GOOGL": {
                "price": 152.0, "change_1d_pct": -3.9, "drawdown_60d_pct": -21.0,
                "vol_annualized": 0.42, "market_cap": 1880e9, "total_debt": 36e9,
                "total_cash": 88e9, "ebitda": 120e9, "free_cash_flow": 54e9,
                "news_score": 45.0, "reported_cds": 82.0,
                "alerts": [
                    {
                        "ticker": "GOOGL", "time": "11-26 14:30",
                        "title": "Alphabet 5Y CDS hits record 82 bps amid broader tech AI credit selloff",
                        "kws": ["cds", "record high"], "weight": 40, "reported_cds_bps": 82.0,
                    }
                ],
            },
            "SPCX": {
                "price": 165.0, "change_1d_pct": -6.2, "drawdown_60d_pct": -32.0,
                "vol_annualized": 0.72, "market_cap": 245e9, "total_debt": 32e9,
                "total_cash": 9.5e9, "ebitda": 11e9, "free_cash_flow": -2.4e9,
                "news_score": 60.0, "reported_cds": None,
                "alerts": [
                    {
                        "ticker": "SPCX", "time": "11-26 14:05",
                        "title": "SpaceX debt refinancing costs jump as 5-year CDS reaches record high",
                        "kws": ["debt", "refinancing", "cds", "record high"], "weight": 63, "reported_cds_bps": None,
                    }
                ],
            },
        },
    },
}


def get_simulated_corporate_bundle(risk_level, watchlist):
    """
    依指定風險等級產生模擬的 FRED 公司債利差與企業市場/新聞數據
    """
    profile = _SIMULATED_PROFILES.get(risk_level, _SIMULATED_PROFILES["low"])
    today_str = datetime.now().strftime("%Y-%m-%d")

    fred_spreads = {
        "ig_oas_bps": profile["fred"]["ig_oas_bps"],
        "ig_date": today_str,
        "hy_oas_bps": profile["fred"]["hy_oas_bps"],
        "hy_date": today_str,
        "healthy": True,
        "errors": [],
    }

    corp_entries = []
    for comp in watchlist:
        ticker = comp["ticker"]
        fix = profile["companies"].get(ticker)
        if fix is None:
            fix = {
                "price": 100.0, "change_1d_pct": -1.0, "drawdown_60d_pct": -12.0,
                "vol_annualized": 0.40, "market_cap": 80e9, "total_debt": 20e9,
                "total_cash": 8e9, "ebitda": 9e9, "free_cash_flow": 1e9,
                "news_score": 15.0, "reported_cds": None, "alerts": [],
            }

        td = fix["total_debt"]
        mc = fix["market_cap"]
        tc = fix["total_cash"]
        eb = fix["ebitda"]
        net_debt = td - tc

        market_data = {
            "ticker": ticker,
            "name": comp.get("name", ticker),
            "price": fix["price"],
            "change_1d_pct": fix["change_1d_pct"],
            "drawdown_60d_pct": fix["drawdown_60d_pct"],
            "vol_annualized": fix["vol_annualized"],
            "market_cap": mc,
            "total_debt": td,
            "short_term_debt": round(td * 0.20, 1),
            "long_term_debt": round(td * 0.80, 1),
            "total_cash": tc,
            "free_cash_flow": fix["free_cash_flow"],
            "ebitda": eb,
            "debt_to_mcap": round(td / mc, 4) if mc > 0 else None,
            "net_debt": net_debt,
            "net_debt_to_ebitda": round(net_debt / eb, 2) if eb > 0 else None,
            "missing_fields": [],
            "errors": [],
        }

        news_result = {
            "ticker": ticker,
            "news_score": fix["news_score"],
            "alerts": list(fix["alerts"]),
            "news_reported_cds_bps": fix["reported_cds"],
            "rss_healthy": True,
        }

        corp_entries.append(
            {
                "company": comp,
                "market_data": market_data,
                "news_result": news_result,
            }
        )

    return fred_spreads, corp_entries
