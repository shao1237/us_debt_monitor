# 美債與重點企業債務 / CDS 違約風險即時監控系統

本專案基於 Python、`yfinance`、FRED 免費公開 CSV 與 Google News RSS，提供**美國主權公債（降評 / 違約風險）**與**重點 AI / 科技企業債務及 5年期 CDS 違約風險**的即時終端機監控儀表板。

---

## 🎯 企業債務與 CDS 監控標的

參考鉅亨網報導（[AI債務風險加劇！CoreWeave、輝達、甲骨文等頭部企業信用違約風險指標集體刷新紀錄](https://hao.cnyes.com/post/280336)），預設監控清單涵蓋以下 5 家核心企業（亦可透過 `--companies` 自訂美股代號）：

| 代號 | 公司名稱 | 監控焦點 |
| :--- | :--- | :--- |
| `CRWV` | **CoreWeave** | 高槓桿 AI 算力租賃負債比與現金流壓力 |
| `ORCL` | **甲骨文 Oracle** | AI 資料中心擴張發債與 5Y CDS 利差變化 |
| `NVDA` | **輝達 NVIDIA** | 客戶循環融資與信評負面觀察新聞風險 |
| `GOOGL` | **Alphabet Google** | 大型科技資本支出對淨現金與信用利差影響 |
| `SPCX` | **SpaceX** | 上市後債務槓桿、資本支出與股價波動風險 |

---

## 🛠️ 核心功能與架構

1. **美國主權公債風險評估 (`us_debt_monitor.py`)**
   - 追蹤 `^TNX`（10 年期殖利率，含 10 倍縮放自動修正）、`^IRX`（3 個月國庫券）、`^MOVE`、`^VIX`、`GC=F`、`DX-Y.NYB`。
   - 整合 Google News、Yahoo Finance 與 CNBC RSS 主權信用警報，過濾企業評級雜訊（修正 `\b` 對 `U.S.` 縮寫之詞邊界檢查）。

2. **FRED 免費總體企業債利差整合（免 API Key）**
   - 直接透過 `fredgraph.csv` 端點抓取近 60 天基準利差：
     - **投資級公司債利差 (IG OAS)**：`BAMLC0A0CM`
     - **高收益債利差 (HY OAS)**：`BAMLH0A0HYM2`

3. **企業債務與 5年期 CDS 估算引擎 (`corporate_credit.py`)**
   - **Bharath-Shumway (2008) 簡化版 Merton 結構性違約距離模型 (5Y DD)**：結合公司市值 $E$、資產負債表總債務/長短債門檻 $F$、近 60 日年化股價波動度 $\sigma_E$ 與無風險利率 $r$，計算結構性違約機率與隱含利差。
   - **混合風險定價模型**：結合上述 Merton 結構性利差、FRED IG/HY 總體基準利差（依淨負債/EBITDA 與自由現金流動態調整）、股市 60 日峰值回撤貼水與企業信用新聞焦慮指數，推算估算 5Y CDS（`bps`）及 Hazard Rate 1Y/5Y 違約機率（標準回收率假設 $R = 40\%$）。
   - **新聞報導真實 CDS 報價擷取**：自動從最近 7 天財經新聞中萃取明確提及的 5Y CDS 數值（例如 `1,314 bps`、`15.34%`、`356 bps`）作為實盤參考值。

4. **透明的模型與資料限制聲明**
   - **單一公司真實 CDS 報價屬機構付費 OTC 衍生品資料**（如 ICE Data Services / S&P Global Market Intelligence / Markit），目前並無免費公開即時 API。本系統之「估算 5Y CDS」為基於公開財報、股市波動、FRED 總體企業債利差與新聞情緒之 **Merton + 市場混合估算模型**，並搭配新聞實報 CDS 參考欄位輔助判斷。
   - 若 Yahoo Finance 某項欄位（如上市初期公司之資產負債表債務）、FRED 或新聞源離線，儀表板會以黃色明確標示缺漏與降級狀態，**絕不靜默以預設值取代**。

---

## 🚀 使用方式

```powershell
# 1. 啟動完整即時監控（美債 + FRED 基準 + 5家企業債務/CDS，每 60 秒刷新）
D:\Antigravity\.venv\Scripts\python us_debt_monitor.py --interval 60

# 2. 僅執行一次抓取、顯示與 JSON 記錄後退出（適合排程或快速查看）
D:\Antigravity\.venv\Scripts\python us_debt_monitor.py --once --no-clear

# 3. 僅監控美債（停用企業債務模組）
D:\Antigravity\.venv\Scripts\python us_debt_monitor.py --no-corporate --once

# 4. 自訂監控企業清單
D:\Antigravity\.venv\Scripts\python us_debt_monitor.py --companies CRWV,ORCL,NVDA,MSFT,META --once

# 5. 離線模擬模式測試 (可選 low / moderate / high / critical)
D:\Antigravity\.venv\Scripts\python us_debt_monitor.py --simulate --simulate-risk high --once --no-clear

# 6. 執行單元與整合測試
D:\Antigravity\.venv\Scripts\python -m unittest test_monitor.py -v
```
