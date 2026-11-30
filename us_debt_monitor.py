#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
美債違約與降評風險即時監控系統 (US Debt Default & Downgrade Monitor)
基於市場波動率 (MOVE/VIX)、公債殖利率曲線、黃金避險流向及即時財經新聞情緒
"""

import os
import sys
import time
import math
import json
import argparse
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
import contextlib
import re
import socket
from datetime import datetime
import yfinance as yf

from corporate_credit import (
    CORP_RISK_KEYWORDS,
    _to_finite_float,
    analyze_corporate_news,
    build_watchlist,
    calculate_corporate_credit_risk,
    fetch_corporate_market_data,
    fetch_fred_credit_spreads,
    get_simulated_corporate_bundle,
    pad_display,
)

# 修正 Windows 控制台編碼問題 (解決 cp950 無法顯示 Unicode/Emoji 的錯誤)
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
if hasattr(sys.stderr, 'reconfigure'):
    try:
        sys.stderr.reconfigure(encoding='utf-8')
    except Exception:
        pass

# 設定全域連線超時時間為 3.0 秒，防止在無網路或限制存取的環境下抓取超時導致程式卡死
try:
    socket.setdefaulttimeout(3.0)
except Exception:
    pass

# ==============================================================================
# 1. 參數與全域配置
# ==============================================================================
TICKERS = {
    "10Y_Yield": "^TNX",      # 美國 10 年期公債殖利率
    "3M_Yield": "^IRX",       # 美國 13 週 (3個月) 國庫券殖利率
    "MOVE": "^MOVE",          # 美債市場恐慌指數 (MOVE Index)
    "VIX": "^VIX",            # 股市恐慌指數 (VIX Index)
    "Gold": "GC=F",           # 黃金期貨價格 (避險資產)
    "USD_Index": "DX-Y.NYB"   # 美元指數 (反映美元強弱度)
}

# 信用與降評風險關鍵字與加權分數
RISK_KEYWORDS = {
    # 核心降評與違約字詞
    "downgrade": 30,           # 降評
    "default": 35,             # 違約
    "technical default": 35,   # 技術性違約
    "credit rating": 25,       # 信用評等
    "debt ceiling": 20,        # 債務上限
    "x-date": 30,              # 債務上限截止日 (X-date)
    # 評等機構
    "fitch": 15,               # 惠譽
    "moody": 15,               # 穆迪
    "s&p": 15,                 # 標準普爾
    "standard & poor": 15,     # 標準普爾全稱
    # 財政危機字詞
    "fiscal deficit": 10,      # 財政赤字
    "government shutdown": 20, # 政府停擺
    "extraordinary measures": 25 # 非常規措施
}

# ANSI 顏色控制碼
COLOR_GREEN = "\033[92m"
COLOR_YELLOW = "\033[93m"
COLOR_ORANGE = "\033[91m"
COLOR_RED = "\033[31m"
COLOR_CYAN = "\033[96m"
COLOR_BOLD = "\033[1m"
COLOR_RESET = "\033[0m"

# ==============================================================================
# 2. RSS 新聞解析與情緒分析模組
# ==============================================================================
def parse_rss_feed(url):
    """
    使用內建 xml.etree.ElementTree 安全解析 RSS 訂閱源，排除對 feedparser 的依賴
    """
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            xml_data = response.read()
        root = ET.fromstring(xml_data)
        
        entries = []
        # RSS 2.0 格式解析
        for item in root.findall('.//item'):
            title = item.find('title')
            link = item.find('link')
            pub_date = item.find('pubDate')
            description = item.find('description')
            
            entries.append({
                'title': title.text if title is not None else "",
                'link': link.text if link is not None else "",
                'published': pub_date.text if pub_date is not None else "即時",
                'summary': description.text if description is not None else ""
            })
        return entries
    except Exception as e:
        # 若解析失敗，返回空列表，不干擾主程式執行
        return []

def analyze_news_sentiment():
    """
    抓取主流財經新聞及 Google News 定向搜尋 RSS，計算恐慌分數
    """
    # 建立 Google News 定向搜尋 URL (限制在過去 7 天內，確保情緒分析是即時的，不受歷史降評事件干擾)
    query = "US debt default OR US credit rating downgrade OR US debt ceiling when:7d"
    encoded_query = urllib.parse.quote(query)
    google_news_url = f"https://news.google.com/rss/search?q={encoded_query}&hl=en-US&gl=US&ceid=US:en"
    
    rss_urls = [
        google_news_url,
        "https://finance.yahoo.com/rss/topstories",
        "https://www.cnbc.com/id/100000311/device/rss/rss.html" # CNBC 國際經濟新聞
    ]
    
    news_score = 0
    matched_alerts = []
    seen_titles = set()
    rss_success_count = 0

    for url in rss_urls:
        entries = parse_rss_feed(url)
        if entries:
            rss_success_count += 1
        for entry in entries:
            title = entry['title']
            if not title or title in seen_titles:
                continue
            seen_titles.add(title)
            
            title_lower = title.lower()
            raw_summary = entry['summary'].lower() if entry['summary'] else ""
            summary_lower = re.sub(r"<[^>]+>", " ", raw_summary)
            
            # 檢查風險關鍵字 (限定主權債務相關，排除 Paramount 等公司降評干擾)
            weight_sum = 0
            matched_kws = []
            
            # 定義主權相關關鍵限定詞，已將 "debt" 與 "national" 移出，避免公司債券降評被誤計
            # "us", "u.s.", "government" 等短詞易誤判，我們在後面以 (?<!\w)...(?!\w) 詞邊界精準比對
            is_sovereign_relevant = False
            for q in ["usa", "united states", "treasury", "sovereign", "federal", "fiscal"]:
                if q in title_lower or q in summary_lower:
                    is_sovereign_relevant = True
                    break
            
            if not is_sovereign_relevant:
                # 針對 us, u.s., government 進行詞邊界檢查 (使用 (?<!\w) 確保 u.s. 能正確匹配)
                text_to_check = f"{title_lower} {summary_lower}"
                if re.search(r'(?<!\w)(?:us|u\.s\.|government)(?!\w)', text_to_check):
                    is_sovereign_relevant = True

            for kw, weight in RISK_KEYWORDS.items():
                if kw in title_lower or kw in summary_lower:
                    # 對於通用評級與違約詞彙，若不具備主權相關性，則略過此關鍵字
                    if kw in ["downgrade", "default", "technical default", "credit rating", "fitch", "moody", "s&p", "standard & poor"]:
                        if not is_sovereign_relevant:
                            continue
                    weight_sum += weight
                    matched_kws.append(kw)
            
            if weight_sum > 0:
                news_score += weight_sum
                # 簡化發布時間格式
                pub_time = entry['published']
                try:
                    # 嘗試簡化 RFC 822 時間格式
                    dt = datetime.strptime(pub_time[:25].strip(), "%a, %d %b %Y %H:%M:%S")
                    pub_time_str = dt.strftime("%m-%d %H:%M")
                except:
                    pub_time_str = "即時"
                
                matched_alerts.append({
                    "time": pub_time_str,
                    "title": title,
                    "kws": matched_kws,
                    "weight": weight_sum
                })

    # 標準化分數至 0 - 100
    # 累積權重達 150 時視為 100 分滿分恐慌
    normalized_news_score = min((news_score / 150.0) * 100.0, 100.0)
    
    # 根據權重由大到小排序警報新聞，取前 5 則
    matched_alerts.sort(key=lambda x: x['weight'], reverse=True)
    return round(normalized_news_score, 1), matched_alerts[:5], (rss_success_count > 0)

# ==============================================================================
# 3. 市場數據抓取模組
# ==============================================================================
@contextlib.contextmanager
def suppress_stdout_stderr():
    """暫時抑制 stdout 與 stderr 的輸出，防止 yfinance 內部警告干擾 UI（不吞掉異常）"""
    with open(os.devnull, 'w') as devnull:
        with contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull):
            yield

def fetch_market_data():
    """
    透過 yfinance 獲取市場指標。為了穩定度與相容性，統一抓取 5 日日 K 線，
    並使用 suppress_stdout_stderr 抑制 yfinance 內部偶發的 delisted 警告。
    """
    market_data = {}
    for name, ticker in TICKERS.items():
        try:
            stock = yf.Ticker(ticker)
            # 抓取 5 天日 K 資料，排除 NaN 並取最後一筆有效收盤價
            # 使用 context manager 抑制 stderr，以避免印出 "possibly delisted; no price data found"
            with suppress_stdout_stderr():
                hist = stock.history(period="5d")
            
            if hist is not None and not hist.empty:
                valid_close = hist['Close'].dropna()
                if not valid_close.empty:
                    val = _to_finite_float(valid_close.iloc[-1])
                    # 修正 ^TNX (10Y_Yield) 報價在 Yahoo Finance 上可能放大 10 倍的問題 (如 4.25% 報成 42.5)
                    if name == "10Y_Yield" and val is not None and val > 20.0:
                        val = val / 10.0
                    market_data[name] = val
                else:
                    market_data[name] = None
            else:
                market_data[name] = None
        except Exception as e:
            sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] 抓取 {name}({ticker}) 異常: {repr(e)}\n")
            market_data[name] = None
    return market_data

# ==============================================================================
# 4. 雙重風險評估數學模型
# ==============================================================================
def calculate_risk_probability(market_data, news_score):
    """
    雙重信用風險評估模型：
    1. 美債 1年期違約機率 (PD) - 基於估算 CDS 點差的 Wall Street 信用違約模型 (Hazard Rate Model)
    2. 美債 降評機率 - 基於綜合市場壓力指數 (MSI)
    """
    # 基準默認值，改用嚴格的 is None 檢查以避免 0.0 falsy 值判斷錯誤
    yield_10y = market_data.get("10Y_Yield")
    yield_10y = 4.2 if yield_10y is None else yield_10y
    
    yield_3m = market_data.get("3M_Yield")
    yield_3m = 5.2 if yield_3m is None else yield_3m
    
    move = market_data.get("MOVE")
    move = 85.0 if move is None else move
    
    vix = market_data.get("VIX")
    vix = 15.0 if vix is None else vix
    
    gold = market_data.get("Gold")
    gold = 2350.0 if gold is None else gold
    
    usd = market_data.get("USD_Index")
    usd = 104.5 if usd is None else usd

    # ---- [壓力計算] ----
    # 限制所有壓力因子的最大上限為 3.0，保持各指標變動的量級一致性
    # 1. 債市波動壓力 (MOVE Index): 基準 80, 超過 140 為極端壓力
    move_stress = min(3.0, max(0.0, (move - 80.0) / 60.0))
    
    # 2. 股市恐慌壓力 (VIX Index): 基準 15, 超過 35 為極端壓力
    vix_stress = min(3.0, max(0.0, (vix - 15.0) / 20.0))
    
    # 3. 債券殖利率壓力
    # 10年期公債殖利率過高 (代表市場拋售)
    yield_10y_stress = min(3.0, max(0.0, (yield_10y - 4.0) * 1.5))
    # 短端國庫券利率飆升 (代表 X-date 逼近)
    yield_3m_stress = min(3.0, max(0.0, (yield_3m - 5.0) * 1.5))
    # 利率曲線異常倒掛 (短端大幅超出長端)
    spread = yield_3m - yield_10y
    spread_stress = min(3.0, max(0.0, (spread - 0.5) * 2.0))
    
    yield_stress = (yield_10y_stress * 0.4) + (yield_3m_stress * 0.4) + (spread_stress * 0.2)

    # 4. 避險資產壓力 (黃金相較於美元走強度)
    gold_usd_ratio = gold / usd
    # 正常黃金/美元比率約在 20-22 左右。若大於 23 代表市場強烈拋棄美元轉向黃金
    safe_haven_stress = min(3.0, max(0.0, (gold_usd_ratio - 22.0) * 0.5))

    # ---- [1. 美債違約機率 (PD) 計算 - 採用 CDS Hazard Rate 模型] ----
    # 美國 CDS 歷史常態約為 30-35 基點 (bps)
    cds_baseline = 35.0
    # 依市場壓力因子放大 CDS 估值
    cds_est = cds_baseline * (
        1.0 + 
        (0.6 * move_stress) + 
        (0.4 * vix_stress) + 
        (0.8 * (news_score / 50.0)) + 
        (0.5 * yield_stress) +
        (0.3 * safe_haven_stress)
    )
    # 限制估算 CDS 在 10 - 450 bps 區間
    cds_est = min(max(cds_est, 10.0), 450.0)
    
    # 違約機率公式: PD = 1 - e^(-(CDS * T) / (10000 * (1 - R)))
    # 假設 sovereign recovery rate R = 40% (0.4), 時間範圍 T = 1 年
    # 分母為 10000 * (1 - 0.4) = 6000
    prob_default = (1.0 - math.exp(-cds_est / 6000.0)) * 100.0
    # 違約率通常極低 (即便垃圾債 1年違約率也極少超過 15%)，故限制在 0.1% 到 20%
    prob_default = min(max(prob_default, 0.1), 20.0)

    # ---- [2. 降評機率計算 - 基於綜合市場壓力指數 (MSI)] ----
    # 降評對市場變動更為敏感，權重：新聞 35%, 債市波動 25%, 利率壓力 20%, 股市恐慌 20%
    msi = (
        (news_score * 0.35) + 
        (min(100.0, move_stress * 100.0) * 0.25) + 
        (min(100.0, yield_stress * 100.0) * 0.20) + 
        (min(100.0, vix_stress * 100.0) * 0.20)
    )
    # 根據避險情緒稍微調升
    msi += min(10.0, safe_haven_stress * 5.0)
    
    prob_downgrade = min(max(msi, 1.0), 99.9)

    return round(prob_default, 3), round(prob_downgrade, 2), round(cds_est, 1)

# ==============================================================================
# 5. 模擬模式輔助器
# ==============================================================================
def get_simulated_data(risk_level):
    """
    模擬不同信用風險情境下的市場數據與新聞分數
    """
    if risk_level == "low":
        market_data = {
            "10Y_Yield": 3.82, "3M_Yield": 4.85, "MOVE": 74.5,
            "VIX": 13.2, "Gold": 2050.0, "USD_Index": 101.5
        }
        news_score = 4.2
        mock_alerts = [
            {"time": "05-22 10:15", "title": "Treasury auction sees robust demand amid fiscal stability", "kws": [], "weight": 0}
        ]
    elif risk_level == "moderate":
        market_data = {
            "10Y_Yield": 4.25, "3M_Yield": 5.25, "MOVE": 98.0,
            "VIX": 18.5, "Gold": 2250.0, "USD_Index": 103.2
        }
        news_score = 24.5
        mock_alerts = [
            {"time": "05-22 09:30", "title": "Fitch warns on medium-term US fiscal outlook", "kws": ["fitch", "fiscal deficit"], "weight": 25},
            {"time": "05-22 08:45", "title": "Debt ceiling debate begins to warm up in Congress", "kws": ["debt ceiling"], "weight": 20}
        ]
    elif risk_level == "high":
        market_data = {
            "10Y_Yield": 4.75, "3M_Yield": 5.65, "MOVE": 135.0,
            "VIX": 27.5, "Gold": 2480.0, "USD_Index": 105.8
        }
        news_score = 58.0
        mock_alerts = [
            {"time": "05-22 14:20", "title": "Moody's places US credit rating on downgrade watch", "kws": ["moody", "credit rating", "downgrade"], "weight": 70},
            {"time": "05-22 13:05", "title": "Treasury Department warns X-date could be hit next month", "kws": ["x-date", "extraordinary measures"], "weight": 55},
            {"time": "05-22 11:10", "title": "Yield curve deepens inversion as default anxieties rise", "kws": ["default"], "weight": 35}
        ]
    else:  # critical
        market_data = {
            "10Y_Yield": 5.45, "3M_Yield": 6.35, "MOVE": 185.0,
            "VIX": 42.0, "Gold": 2820.0, "USD_Index": 96.5 # 美元大跌，資金極端湧入黃金
        }
        news_score = 92.5
        mock_alerts = [
            {"time": "05-22 16:45", "title": "CRITICAL: Congress fails to pass debt ceiling bill; technical default imminent", "kws": ["technical default", "debt ceiling", "default"], "weight": 90},
            {"time": "05-22 16:10", "title": "S&P prepares immediate multi-notch downgrade for United States debt", "kws": ["s&p", "downgrade", "credit rating"], "weight": 70},
            {"time": "05-22 15:30", "title": "MOVE Index spikes to historic highs as Treasury market liquidity freezes", "kws": ["moody"], "weight": 15}
        ]
    return market_data, news_score, mock_alerts

# ==============================================================================
# 6. JSON 日誌寫入模組
# ==============================================================================
def write_log(filepath, record):
    """
    將每次監控結果寫入 JSON 檔案，建立歷史變動紀錄
    """
    data = []
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            data = []
            
    data.append(record)
    
    # 限制日誌長度在最新 1000 筆以內，避免容量暴增
    if len(data) > 1000:
        data = data[-1000:]
        
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] 寫入日誌 {filepath} 失敗: {repr(e)}\n")


def _highlight_keywords(text, keywords):
    """使用並行正則表達式一次性高亮關鍵字，避免 ANSI 控制碼互相干擾"""
    if not text or not keywords:
        return text
    sorted_kws = sorted(keywords, key=len, reverse=True)
    pattern = re.compile(
        r'(?<!\w)(' + '|'.join(re.escape(kw) for kw in sorted_kws) + r')(?!\w)',
        re.IGNORECASE,
    )
    return pattern.sub(
        lambda m: f"{COLOR_ORANGE}{COLOR_BOLD}{m.group(0)}{COLOR_RESET}",
        text,
    )


def _format_price_and_dd(price, dd_pct):
    """格式化股價與 60 日峰值回撤"""
    if price is None and dd_pct is None:
        return f"{COLOR_YELLOW}無數據{COLOR_RESET}"
    p_str = f"${price:.2f}" if price is not None else "N/A"
    dd_str = f"({dd_pct:+.1f}%)" if dd_pct is not None else "(N/A)"
    return f"{p_str} {dd_str}"


# ==============================================================================
# 7. 主程式控制循環與 UI 儀表板
# ==============================================================================
def monitor_loop(args):
    # 初始化控制台支援 ANSI 顏色碼 (特別是 Windows 環境)
    if os.name == 'nt':
        os.system('')

    enable_corporate = not args.no_corporate
    watchlist = build_watchlist(args.companies) if enable_corporate else []
    sep_width = 108

    if not args.no_clear:
        print("\033[H\033[2J", end="")
    print(f"{COLOR_BOLD}{COLOR_CYAN}" + "=" * sep_width)
    print("        【美債與重點企業債務 / CDS 違約風險即時監控系統】已成功啟動")
    print("=" * sep_width + f"{COLOR_RESET}")
    print(f" 重新整理頻率: {args.interval} 秒 | 日誌儲存路徑: {args.log}")
    if enable_corporate:
        tickers_disp = ", ".join(c["ticker"] for c in watchlist)
        print(f" 企業債務監控清單 ({len(watchlist)} 家): {tickers_disp}")
    else:
        print(" 企業債務監控: 已停用 (--no-corporate)")
    if args.simulate:
        print(f" {COLOR_ORANGE}⚠️ 模擬模式已開啟，模擬風險等級：[{args.simulate_risk.upper()}]{COLOR_RESET}")
    print("-" * sep_width)
    if not args.once:
        print(" 正在獲取首次監控數據，請稍候...")
        time.sleep(2)

    while True:
        now_dt = datetime.now()
        now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')

        # 獲取資料
        if args.simulate:
            market_data, news_score, alerts = get_simulated_data(args.simulate_risk)
            rss_healthy = True
            if enable_corporate:
                fred_spreads, corp_entries = get_simulated_corporate_bundle(args.simulate_risk, watchlist)
            else:
                fred_spreads, corp_entries = None, []
        else:
            market_data = fetch_market_data()
            news_score, alert_objs, rss_healthy = analyze_news_sentiment()
            alerts = []
            for a in alert_objs:
                kws_str = f" ({','.join(a['kws'])})" if a['kws'] else ""
                alerts.append({
                    "time": a['time'],
                    "title": f"{a['title']}{kws_str}"
                })
            fred_spreads = fetch_fred_credit_spreads()
            corp_entries = []
            if enable_corporate:
                for comp in watchlist:
                    c_market = fetch_corporate_market_data(comp, suppress_stdout_stderr)
                    c_news = analyze_corporate_news(comp, parse_rss_feed)
                    corp_entries.append({
                        "company": comp,
                        "market_data": c_market,
                        "news_result": c_news,
                    })

        # 計算美債風險機率
        prob_default, prob_downgrade, cds_est = calculate_risk_probability(market_data, news_score)

        # 決定美債風險燈號與等級
        if prob_downgrade < 15.0:
            status = f"{COLOR_GREEN}🟢 正常安全 (Low Risk) - AAA Stable{COLOR_RESET}"
        elif prob_downgrade < 40.0:
            status = f"{COLOR_YELLOW}🟡 溫和警戒 (Moderate Risk) - AA+ to AA{COLOR_RESET}"
        elif prob_downgrade < 70.0:
            status = f"{COLOR_ORANGE}🟠 高度警戒 (High Risk) - AA- to A+{COLOR_RESET}"
        else:
            status = f"{COLOR_RED}{COLOR_BOLD}🔴 嚴重危機 (Critical Risk) - BBB or Technical Default{COLOR_RESET}"

        # 計算企業信用與 CDS 風險
        y10 = _to_finite_float(market_data.get('10Y_Yield'))
        macro_ctx = {
            "yield_10y": y10,
            "ig_oas_bps": fred_spreads.get("ig_oas_bps") if fred_spreads else None,
            "hy_oas_bps": fred_spreads.get("hy_oas_bps") if fred_spreads else None,
        }
        corp_evaluated = []
        if enable_corporate:
            for entry in corp_entries:
                c_market = entry["market_data"]
                c_news = entry["news_result"]
                c_risk = calculate_corporate_credit_risk(c_market, c_news["news_score"], macro_ctx)
                corp_evaluated.append({
                    "company": entry["company"],
                    "market_data": c_market,
                    "news_result": c_news,
                    "risk": c_risk,
                })

        # 清除終端機畫面並重繪
        if not args.no_clear:
            print("\033[H\033[2J", end="")

        # ---- [1] 美國主權公債監控面板 ----
        print(f"{COLOR_BOLD}{COLOR_CYAN}" + "=" * sep_width + f"{COLOR_RESET}")
        print(f" 更新時間: {COLOR_BOLD}{now_str}{COLOR_RESET}")
        print(f" 美債降評預估機率: {COLOR_BOLD}{prob_downgrade}%{COLOR_RESET} (合理區間: < 15.0%) | 美債違約預估機率(1Y): {COLOR_BOLD}{prob_default}%{COLOR_RESET} (合理區間: < 1.0%)")
        print(f" 美債風險狀態燈號: {status}")
        print(f" 隱性美債 CDS 估值: {COLOR_BOLD}{cds_est} bps{COLOR_RESET} (合理基準: 10 - 50 bps)")
        print(f" {COLOR_YELLOW}* 提示：美債與企業 CDS 估值為啟發式 / Merton 混合風險模型，非市場實際 OTC CDS 報價。{COLOR_RESET}")
        print(f"{COLOR_CYAN}" + "-" * sep_width + f"{COLOR_RESET}")

        print(f" {COLOR_BOLD}📊 美國關鍵市場指標與 FRED 公司債基準利差：{COLOR_RESET}")

        y3m = _to_finite_float(market_data.get('3M_Yield'))
        move = _to_finite_float(market_data.get('MOVE'))
        vix = _to_finite_float(market_data.get('VIX'))
        gold = _to_finite_float(market_data.get('Gold'))
        usd = _to_finite_float(market_data.get('USD_Index'))

        def get_padded_val(val, fmt, suffix="", pad_len=14, default_val=""):
            if val is not None:
                s = f"{val:{fmt}}{suffix}"
                return f"{s:<{pad_len}}"
            lbl = f"無數據 (⚠️ 來源失效，套用預設值 {default_val})"
            return f"{COLOR_YELLOW}{lbl:<{pad_len}}{COLOR_RESET}"

        if y3m is not None and y10 is not None:
            spread = y3m - y10
            spread_raw = f"{spread:+.3f}%"
            spread_padded = f"{spread_raw:<14}"
            if spread > 0:
                spread_disp = f"{COLOR_YELLOW}{spread_padded}{COLOR_RESET}"
            else:
                spread_disp = f"{COLOR_GREEN}{spread_padded}{COLOR_RESET}"
        else:
            spread_disp = f"{COLOR_YELLOW}{'無法計算 (⚠️)':<14}{COLOR_RESET}"

        if move is not None:
            move_padded = f"{move:.1f}"
            status_label = f"[{COLOR_RED}波動極劇{COLOR_RESET}]" if move > 120 else f"[{COLOR_GREEN}平穩{COLOR_RESET}]"
            move_val_str = f"{move_padded:<14}"
        else:
            move_val_str = f"{COLOR_YELLOW}{'無數據 (⚠️ 來源失效，套用預設值 85.0)':<14}{COLOR_RESET}"
            status_label = ""

        print(f"   - 美國 10 年期公債殖利率 (長端)   : {get_padded_val(y10, '.3f', '%', default_val='4.2%')} (合理區間: 3.0% - 4.5%)")
        print(f"   - 美國 3 個月期國庫券利率 (短端)  : {get_padded_val(y3m, '.3f', '%', default_val='5.2%')} (合理區間: 3.0% - 5.0%)")
        print(f"   - 美債殖利率倒掛偏離 (3M - 10Y)   : {spread_disp} (合理區間: <= 0.0% 無倒掛)")
        print(f"   - 美債波動率恐慌指數 (MOVE Index) : {move_val_str} (合理區間: 50.0 - 100.0) {status_label}")
        print(f"   - 美股波動率恐慌指數 (VIX Index)  : {get_padded_val(vix, '.2f', default_val='15.0')} (合理區間: 12.0 - 20.0)")
        print(f"   - 避險資產價格 (Gold Futures)     : {get_padded_val(gold, '.1f', ' USD', default_val='2350.0 USD')} (合理基準: 2000 - 2600 USD)")
        print(f"   - 美元強弱指數 (USD Index)        : {get_padded_val(usd, '.2f', default_val='104.5')} (合理區間: 95.0 - 105.0)")

        if rss_healthy:
            sentiment_str = get_padded_val(news_score, '.1f', '/100', default_val='0.0')
        else:
            sentiment_str = f"{COLOR_YELLOW}{'無數據 (⚠️ 新聞源離線，重設為 0.0)':<14}{COLOR_RESET}"
        print(f"   - 主權媒體信用焦慮指數 (News)     : {sentiment_str} (合理區間: < 20.0)")

        if fred_spreads is not None:
            ig_oas = fred_spreads.get("ig_oas_bps")
            hy_oas = fred_spreads.get("hy_oas_bps")
            ig_date = fred_spreads.get("ig_date") or "-"
            hy_date = fred_spreads.get("hy_date") or "-"
            ig_disp = (
                f"{ig_oas:.1f} bps ({ig_date})"
                if ig_oas is not None
                else f"{COLOR_YELLOW}無數據 (⚠️ FRED離線，預設 95.0 bps){COLOR_RESET}"
            )
            hy_disp = (
                f"{hy_oas:.1f} bps ({hy_date})"
                if hy_oas is not None
                else f"{COLOR_YELLOW}無數據 (⚠️ FRED離線，預設 330.0 bps){COLOR_RESET}"
            )
            print(f"   - FRED 投資級公司債利差 (IG OAS)  : {pad_display(ig_disp, 26)} (合理區間: 60 - 130 bps)")
            print(f"   - FRED 高收益債利差 (HY OAS)      : {pad_display(hy_disp, 26)} (合理區間: 250 - 450 bps)")

        print(f"{COLOR_CYAN}" + "-" * sep_width + f"{COLOR_RESET}")

        # ---- [2] 重點企業債務與 5Y CDS 違約風險監控表 ----
        if enable_corporate and corp_evaluated:
            print(f" {COLOR_BOLD}🏢 重點企業債務與 5年期 CDS 違約風險監控 (Merton 結構模型 + 總體利差 + 市場/新聞情緒)：{COLOR_RESET}")
            header = (
                "  "
                + pad_display("代號", 7) + " "
                + pad_display("公司名稱", 16) + " "
                + pad_display("股價 / 60日回撤", 18) + " "
                + pad_display("負債/市值", 10) + " "
                + pad_display("年化波動", 9) + " "
                + pad_display("估算5Y CDS", 12) + " "
                + pad_display("新聞CDS參考", 12) + " "
                + pad_display("5Y違約率", 9) + " "
                + "狀態燈號"
            )
            print(f"{COLOR_BOLD}{header}{COLOR_RESET}")
            print("  " + "-" * (sep_width - 2))

            degraded_notes = []
            for item in corp_evaluated:
                cm = item["market_data"]
                cn = item["news_result"]
                cr = item["risk"]
                ticker = cm["ticker"]

                price_dd_str = _format_price_and_dd(cm.get("price"), cm.get("drawdown_60d_pct"))
                d_to_m = cm.get("debt_to_mcap")
                d_to_m_str = f"{d_to_m:.2f}x" if d_to_m is not None else f"{COLOR_YELLOW}N/A{COLOR_RESET}"
                vol = cm.get("vol_annualized")
                vol_str = f"{vol * 100.0:.1f}%" if vol is not None else f"{COLOR_YELLOW}N/A{COLOR_RESET}"

                cds_val = cr["cds_5y_est_bps"]
                cds_tag = "*" if cr["model_degraded"] else ""
                cds_str = f"{cr['risk_color']}{cds_val:.1f} bps{cds_tag}{COLOR_RESET}"

                rep_cds = cn.get("news_reported_cds_bps")
                rep_cds_str = f"{rep_cds:.1f} bps" if rep_cds is not None else "--"

                pd5_str = f"{cr['pd_5y_pct']:.2f}%"
                tier_str = f"{cr['risk_color']}{cr['risk_label']}{COLOR_RESET}"

                row_str = (
                    "  "
                    + pad_display(ticker, 7) + " "
                    + pad_display(cm["name"], 16) + " "
                    + pad_display(price_dd_str, 18) + " "
                    + pad_display(d_to_m_str, 10) + " "
                    + pad_display(vol_str, 9) + " "
                    + pad_display(cds_str, 12) + " "
                    + pad_display(rep_cds_str, 12) + " "
                    + pad_display(pd5_str, 9) + " "
                    + tier_str
                )
                print(row_str)

                if cm.get("missing_fields"):
                    fields_txt = ", ".join(cm["missing_fields"])
                    degraded_notes.append(f"{ticker} 缺少 [{fields_txt}]")

            print(f"  {COLOR_CYAN}參考門檻: < 100 bps 投資級穩健 | 150-400 bps 信用承壓 | > 400 bps 垃圾債警戒 | > 1000 bps 瀕危區間{COLOR_RESET}")
            if degraded_notes:
                print(
                    f"  {COLOR_YELLOW}⚠️ 欄位缺漏降級提示 (*): {'; '.join(degraded_notes)} "
                    f"(Merton 結構模型已降級為總體利差/新聞估算){COLOR_RESET}"
                )
            print(f"{COLOR_CYAN}" + "-" * sep_width + f"{COLOR_RESET}")

        # ---- [3] 美國主權新聞警報 ----
        print(f" {COLOR_BOLD}🚨 美債信用評等 / 財政新聞警報：{COLOR_RESET}")
        if alerts:
            for alert in alerts:
                title_disp = _highlight_keywords(alert['title'], RISK_KEYWORDS.keys())
                print(f"   ⚠️  [{alert['time']}] {title_disp}")
        elif not rss_healthy:
            print(f"   {COLOR_YELLOW}⚠️ 主權新聞連線異常：無法取得最新財經新聞，請檢查網路連線。{COLOR_RESET}")
        else:
            print(f"   {COLOR_GREEN}✓ 暫無相關異常主權信用評等或財政赤字危機新聞警報。{COLOR_RESET}")

        # ---- [4] 企業債務與 CDS 新聞警報 ----
        if enable_corporate and corp_evaluated:
            print(f" {COLOR_BOLD}📰 企業債務 / CDS 違約新聞警報：{COLOR_RESET}")
            all_corp_alerts = []
            any_corp_rss_ok = False
            for item in corp_evaluated:
                c_news = item["news_result"]
                if c_news.get("rss_healthy"):
                    any_corp_rss_ok = True
                all_corp_alerts.extend(c_news.get("alerts") or [])

            all_corp_alerts.sort(key=lambda x: x.get("weight", 0), reverse=True)
            if all_corp_alerts:
                for ca in all_corp_alerts[:6]:
                    kws_str = f" ({','.join(ca['kws'])})" if ca.get("kws") else ""
                    title_disp = _highlight_keywords(f"{ca['title']}{kws_str}", CORP_RISK_KEYWORDS.keys())
                    print(f"   ⚠️  [{ca['ticker']}][{ca['time']}] {title_disp}")
            elif not any_corp_rss_ok:
                print(f"   {COLOR_YELLOW}⚠️ 企業新聞連線異常：無法取得 Google News 企業債務新聞，請檢查網路連線。{COLOR_RESET}")
            else:
                print(f"   {COLOR_GREEN}✓ 近 7 天暫無重大企業債務降評或 CDS 飆升危機新聞。{COLOR_RESET}")

        print(f"{COLOR_CYAN}" + "=" * sep_width + f"{COLOR_RESET}")
        if args.once:
            print(" 單次監控完成 (--once)。歷史日誌已儲存。")
        else:
            print(f" 提示：每 {args.interval} 秒自動刷新... (按 Ctrl+C 可停止監控)")

        # 寫入 JSON 日誌 (維持原有欄位並擴充企業監控與 FRED 數據)
        log_record = {
            "timestamp": now_dt.isoformat(),
            "prob_downgrade": _to_finite_float(prob_downgrade),
            "prob_default": _to_finite_float(prob_default),
            "cds_estimated_bps": _to_finite_float(cds_est),
            "market_indicators": {
                "yield_10y": y10,
                "yield_3m": y3m,
                "move_index": move,
                "vix_index": vix,
                "gold_price": gold,
                "usd_index": usd,
            },
            "news_score": _to_finite_float(news_score),
            "alerts": alerts,
            "fred_credit_spreads": fred_spreads,
            "corporate_credit": [
                {
                    "ticker": item["company"]["ticker"],
                    "name": item["company"]["name"],
                    "price": item["market_data"].get("price"),
                    "drawdown_60d_pct": item["market_data"].get("drawdown_60d_pct"),
                    "vol_annualized": item["market_data"].get("vol_annualized"),
                    "market_cap": item["market_data"].get("market_cap"),
                    "total_debt": item["market_data"].get("total_debt"),
                    "debt_to_mcap": item["market_data"].get("debt_to_mcap"),
                    "cds_5y_est_bps": item["risk"].get("cds_5y_est_bps"),
                    "news_reported_cds_bps": item["news_result"].get("news_reported_cds_bps"),
                    "merton_dd_5y": item["risk"].get("merton_dd_5y"),
                    "pd_1y_pct": item["risk"].get("pd_1y_pct"),
                    "pd_5y_pct": item["risk"].get("pd_5y_pct"),
                    "risk_tier": item["risk"].get("risk_tier"),
                    "model_degraded": item["risk"].get("model_degraded"),
                    "missing_fields": item["market_data"].get("missing_fields"),
                    "news_score": item["news_result"].get("news_score"),
                }
                for item in corp_evaluated
            ],
        }
        write_log(args.log, log_record)

        if args.once:
            break

        # 暫停等待下一次更新
        time.sleep(args.interval)


# ==============================================================================
# 8. 程式進入點
# ==============================================================================
def check_positive(value):
    try:
        ivalue = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' 必須是正整數")
    if ivalue <= 0:
        raise argparse.ArgumentTypeError(f"'{value}' 必須是大於 0 的正整數")
    return ivalue

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="美債與重點企業違約及 CDS 風險即時監控系統")
    parser.add_argument(
        "--interval",
        type=check_positive,
        default=60,
        help="重新整理資料的間隔秒數 (預設: 60)"
    )
    parser.add_argument(
        "--log",
        type=str,
        default="us_debt_risk_log.json",
        help="JSON 歷史日誌路徑 (預設: us_debt_risk_log.json)"
    )
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="啟動模擬數據模式 (無須連網)"
    )
    parser.add_argument(
        "--simulate-risk",
        type=str,
        choices=["low", "moderate", "high", "critical"],
        default="low",
        help="模擬模式下的風險等級 (預設: low)"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="僅執行一次抓取、顯示與記錄後退出"
    )
    parser.add_argument(
        "--no-corporate",
        action="store_true",
        help="僅監控美債，停用企業債務與 CDS 監控模組"
    )
    parser.add_argument(
        "--companies",
        type=str,
        default=None,
        help="自訂企業監控清單（以逗號分隔美股代號，預設: CRWV,ORCL,NVDA,GOOGL,SPCX）"
    )
    parser.add_argument(
        "--no-clear",
        action="store_true",
        help="停用終端機清畫面控制碼，方便導出與檢視輸出"
    )

    args = parser.parse_args()

    try:
        monitor_loop(args)
    except KeyboardInterrupt:
        print(f"\n{COLOR_CYAN}✓ 監控系統已安全停止。歷史日誌已儲存。{COLOR_RESET}\n")
        sys.exit(0)
