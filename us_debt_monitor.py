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
            summary_lower = entry['summary'].lower() if entry['summary'] else ""
            
            # 檢查風險關鍵字 (限定主權債務相關，排除 Paramount 等公司降評干擾)
            weight_sum = 0
            matched_kws = []
            
            # 定義主權相關關鍵限定詞，已將 "debt" 與 "national" 移出，避免公司債券降評被誤計
            # "us", "u.s.", "government" 等短詞易誤判，我們在後面以 \b 正則詞邊界精準比對
            is_sovereign_relevant = False
            for q in ["usa", "united states", "treasury", "sovereign", "federal", "fiscal"]:
                if q in title_lower or q in summary_lower:
                    is_sovereign_relevant = True
                    break
            
            if not is_sovereign_relevant:
                # 針對 us, u.s., government 進行詞邊界檢查
                text_to_check = f"{title_lower} {summary_lower}"
                if re.search(r'\b(us|u\.s\.|government)\b', text_to_check):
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
    """暫時抑制 stdout 與 stderr 的輸出，防止 yfinance 內部警告干擾 UI"""
    with open(os.devnull, 'w') as devnull:
        with contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull):
            try:
                yield
            except Exception:
                pass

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
                    val = valid_close.iloc[-1]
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
        pass

# ==============================================================================
# 7. 主程式控制循環與 UI 儀表板
# ==============================================================================
def monitor_loop(args):
    # 初始化控制台支援 ANSI 顏色碼 (特別是 Windows 環境)
    if os.name == 'nt':
        os.system('')

    # 清除畫面，迎接啟動畫面
    print("\033[H\033[2J", end="")
    print(f"{COLOR_BOLD}{COLOR_CYAN}" + "="*70)
    print("        【美債降評與信用違約風險即時監控系統】已成功啟動")
    print("="*70 + f"{COLOR_RESET}")
    print(f" 重新整理頻率: {args.interval} 秒")
    print(f" 日誌儲存路徑: {args.log}")
    if args.simulate:
        print(f" {COLOR_ORANGE}⚠️ 模擬模式已開啟，模擬風險等級：[{args.simulate_risk.upper()}]{COLOR_RESET}")
    print("-"*70)
    print(" 正在獲取首次監控數據，請稍候...")
    time.sleep(2)

    while True:
        now_dt = datetime.now()
        now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')

        # 獲取資料
        if args.simulate:
            market_data, news_score, alerts = get_simulated_data(args.simulate_risk)
            rss_healthy = True
        else:
            market_data = fetch_market_data()
            news_score, alert_objs, rss_healthy = analyze_news_sentiment()
            # 轉換 alert 物件格式以便顯示
            alerts = []
            for a in alert_objs:
                kws_str = f" ({','.join(a['kws'])})" if a['kws'] else ""
                alerts.append({
                    "time": a['time'],
                    "title": f"{a['title']}{kws_str}"
                })

        # 計算風險機率
        prob_default, prob_downgrade, cds_est = calculate_risk_probability(market_data, news_score)

        # 決定風險燈號與等級
        if prob_downgrade < 15.0:
            status = f"{COLOR_GREEN}🟢 正常安全 (Low Risk) - AAA Stable{COLOR_RESET}"
        elif prob_downgrade < 40.0:
            status = f"{COLOR_YELLOW}🟡 溫和警戒 (Moderate Risk) - AA+ to AA{COLOR_RESET}"
        elif prob_downgrade < 70.0:
            status = f"{COLOR_ORANGE}🟠 高度警戒 (High Risk) - AA- to A+{COLOR_RESET}"
        else:
            status = f"{COLOR_RED}{COLOR_BOLD}🔴 嚴重危機 (Critical Risk) - BBB or Technical Default{COLOR_RESET}"

        # 平滑清除終端機畫面並重繪
        print("\033[H\033[2J", end="")
        
        # 繪製儀表板
        print(f"{COLOR_BOLD}{COLOR_CYAN}" + "="*70 + f"{COLOR_RESET}")
        print(f" 更新時間: {COLOR_BOLD}{now_str}{COLOR_RESET}")
        print(f" 降評預估機率: {COLOR_BOLD}{prob_downgrade}%{COLOR_RESET} (合理區間: < 15.0%) | 違約預估機率(1Y): {COLOR_BOLD}{prob_default}%{COLOR_RESET} (合理區間: < 1.0%)")
        print(f" 風險狀態燈號: {status}")
        print(f" 隱性美債 CDS 估值: {COLOR_BOLD}{cds_est} bps{COLOR_RESET} (合理基準: 10 - 50 bps)")
        print(f" {COLOR_YELLOW}* 提示：本估算值為啟發式加權風險模型，非市場實際 CDS 報價。{COLOR_RESET}")
        print(f"{COLOR_CYAN}" + "-"*70 + f"{COLOR_RESET}")
        
        # 顯示市場即時指標與合理區間
        print(f" {COLOR_BOLD}📊 美國關鍵市場指標：{COLOR_RESET}")
        
        y10 = market_data.get('10Y_Yield')
        y3m = market_data.get('3M_Yield')
        move = market_data.get('MOVE')
        vix = market_data.get('VIX')
        gold = market_data.get('Gold')
        usd = market_data.get('USD_Index')

        # 格式化數值使其具有固定長度，方便排版對齊
        # 若資料源失效，輸出黃色警告，避免靜默失敗
        def get_padded_val(val, fmt, suffix="", pad_len=12, default_val=""):
            if val is not None:
                s = f"{val:{fmt}}{suffix}"
                return f"{s:<{pad_len}}"
            else:
                lbl = f"無數據 (⚠️ 來源失效，套用預設值 {default_val})"
                return f"{COLOR_YELLOW}{lbl:<{pad_len}}{COLOR_RESET}"

        # 計算殖利率差 (Spread = 3M - 10Y)
        if y3m is not None and y10 is not None:
            spread = y3m - y10
            spread_raw = f"{spread:+.3f}%"
            spread_padded = f"{spread_raw:<12}"
            if spread > 0:
                spread_disp = f"{COLOR_YELLOW}{spread_padded}{COLOR_RESET}"
            else:
                spread_disp = f"{COLOR_GREEN}{spread_padded}{COLOR_RESET}"
        else:
            spread_disp = f"{COLOR_YELLOW}{'無法計算 (⚠️)':<12}{COLOR_RESET}"

        # 處理 MOVE 指數的狀態標籤
        if move is not None:
            move_padded = f"{move:.1f}"
            status_label = f"[{COLOR_RED}波動極劇{COLOR_RESET}]" if move > 120 else f"[{COLOR_GREEN}平穩{COLOR_RESET}]"
            move_val_str = f"{move_padded:<12}"
        else:
            move_val_str = f"{COLOR_YELLOW}{'無數據 (⚠️ 來源失效，套用預設值 85.0)':<12}{COLOR_RESET}"
            status_label = ""

        print(f"   - 美國 10 年期公債殖利率 (長端): {get_padded_val(y10, '.3f', '%', default_val='4.2%')} (合理區間: 3.0% - 4.5%)")
        print(f"   - 美國 3 個月期國庫券利率 (短端): {get_padded_val(y3m, '.3f', '%', default_val='5.2%')} (合理區間: 3.0% - 5.0%)")
        print(f"   - 美債殖利率倒掛偏離 (3M - 10Y) : {spread_disp} (合理區間: <= 0.0% 無倒掛)")
        print(f"   - 美債波動率恐慌指數 (MOVE Index): {move_val_str} (合理區間: 50.0 - 100.0) {status_label}")
        print(f"   - 美股波動率恐慌指數 (VIX Index) : {get_padded_val(vix, '.2f', default_val='15.0')} (合理區間: 12.0 - 20.0)")
        print(f"   - 避險資產價格 (Gold Futures)   : {get_padded_val(gold, '.1f', ' USD', default_val='2350.0 USD')} (合理基準: 2000 - 2600 USD)")
        print(f"   - 美元強弱指數 (USD Index)     : {get_padded_val(usd, '.2f', default_val='104.5')} (合理區間: 95.0 - 105.0)")
        
        # 顯示媒體新聞情緒指標與健康檢查
        if rss_healthy:
            sentiment_str = get_padded_val(news_score, '.1f', '/100', default_val='0.0')
        else:
            sentiment_str = f"{COLOR_YELLOW}{'無數據 (⚠️ 新聞源全數離線，重設為 0.0)':<12}{COLOR_RESET}"
            
        print(f"   - 媒體信用焦慮指數 (News Sentiment): {sentiment_str} (合理區間: < 20.0)")
        print(f"{COLOR_CYAN}" + "-"*70 + f"{COLOR_RESET}")

        # 顯示新聞警報
        print(f" {COLOR_BOLD}🚨 相關信用評等 / 財政新聞警報：{COLOR_RESET}")
        if alerts:
            # 依字串長度由長到短排序關鍵字，防止短詞破壞長詞
            sorted_kws = sorted(RISK_KEYWORDS.keys(), key=len, reverse=True)
            # 組成一次性替換的並行正則表達式，徹底解決控制碼重疊覆蓋 Bug
            highlight_pattern = re.compile(
                r'\b(' + '|'.join(re.escape(kw) for kw in sorted_kws) + r')\b', 
                re.IGNORECASE
            )
            
            def replace_highlight(match):
                matched_text = match.group(0)
                return f"{COLOR_ORANGE}{COLOR_BOLD}{matched_text}{COLOR_RESET}"

            for alert in alerts:
                title_disp = highlight_pattern.sub(replace_highlight, alert['title'])
                print(f"   ⚠️  [{alert['time']}] {title_disp}")
        elif not rss_healthy:
            print(f"   {COLOR_YELLOW}⚠️ 新聞連線異常：無法取得最新財經新聞，請檢查網路連線。{COLOR_RESET}")
        else:
            print(f"   {COLOR_GREEN}✓ 暫無相關異常信用評等或財政赤字危機新聞警報。{COLOR_RESET}")
            
        print(f"{COLOR_CYAN}" + "="*70 + f"{COLOR_RESET}")
        print(f" 提示：每 {args.interval} 秒自動刷新... (按 Ctrl+C 可停止監控)")

        # 寫入 JSON 日誌
        log_record = {
            "timestamp": now_dt.isoformat(),
            "prob_downgrade": prob_downgrade,
            "prob_default": prob_default,
            "cds_estimated_bps": cds_est,
            "market_indicators": {
                "yield_10y": y10,
                "yield_3m": y3m,
                "move_index": move,
                "vix_index": vix,
                "gold_price": gold,
                "usd_index": usd
            },
            "news_score": news_score,
            "alerts": alerts
        }
        write_log(args.log, log_record)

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
    parser = argparse.ArgumentParser(description="美債違約與降評風險即時監控系統")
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

    args = parser.parse_args()

    try:
        monitor_loop(args)
    except KeyboardInterrupt:
        print(f"\n{COLOR_CYAN}✓ 監控系統已安全停止。歷史日誌已儲存。{COLOR_RESET}\n")
        sys.exit(0)
