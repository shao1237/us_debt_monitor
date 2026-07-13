# 美債信用與違約風險即時監控系統成果驗證

本專案已成功實作、修正並驗證了一款基於 Python 與 `yfinance` 的美債信用降評及違約風險即時監控程式 [us_debt_monitor.py](file:///d:/Antigravity/us_debt_monitor.py)。

---

## 🛠️ 主要完成項目與功能

1. **無第三方依賴的 RSS 解析與主權限定詞過濾**
   - 使用內建 `urllib.request` 與 `xml.etree.ElementTree` 解析 XML 新聞。
   - 將 `"debt"` 與 `"national"` 自通用 `sovereign_qualifiers` 中移出，並利用 Regex Word Boundary (`\b(us|u\.s\.|government)\b`) 進行檢查，成功排除 corporate 企業評級（如 Paramount 降評）的干擾。

2. **徹底根除 `possibly delisted` 警告**
   - 實作了 `suppress_stdout_stderr` 的 Context Manager，在抓取市場數據時主動屏障 `yfinance` 內部因 `^MOVE` 指數無 1 分鐘線所列印的 delisted 警告，確保畫面維持純淨。

3. **修正 `^TNX` 10 倍縮放與 0.0 Falsy 邏輯缺陷**
   - 針對 Yahoo Finance 上 `^TNX` 指數（10年期殖利率）大於 20.0 時主動除以 10.0，使長端殖利率重回 3% - 5% 的真實量級，避免 CDS 估值永久卡死於上限。
   - 將變數檢查改為嚴格的 `is None`，防範數值剛好為 `0.0` 時被 fallback 預設值覆蓋。

4. **防止「靜默失敗」與 UI 對齊優化**
   - 若 `MOVE`、`Gold` 等指標或新聞源連線失效，UI 將不再默默以預設值替代，而是以黃色顯示 `無數據 (⚠️ 來源失效，套用預設值 ...)`，大幅提升透明度。
   - 實作了 `get_padded_val` 將各項數據統一左對齊（寬度為 12 字符），使得所有 `(合理區間: ...)` 說明完美對齊在同一列。
   - 限制全球連線超時 `socket.setdefaulttimeout(3.0)` 秒，防止無網路環境下請求無限卡死。

5. **修復高亮邏輯 Bug**
   - 關鍵字採長度降冪排序，使用並行 Regex `re.compile` 組成一次性替換正則，透過 `re.sub` 一次性完成高亮，徹底解決 ANSI 控制碼被重疊替換二度破壞的問題。

---

## 🧪 驗證過程與結果

### 1. 參數極值驗證 (Argparse positive check)
- **執行命令**：
  ```powershell
  .venv\Scripts\python us_debt_monitor.py --interval 0
  ```
- **測試結果**：系統正確攔截並在啟動時拋出友善的錯誤提示：
  `us_debt_monitor.py: error: argument --interval: '0' 必須是大於 0 的正整數`

### 2. 模擬模式測試 (Simulation Mode)
- **執行命令**：
  ```powershell
  .venv\Scripts\python us_debt_monitor.py --simulate --simulate-risk critical --interval 5
  ```
- **測試結果**：
  - 更新時間、降評機率等皆顯示正常。
  - **CDS 估值限制**：在限制壓力上限為 3.0 的情況下，CDS 估值為合理的 `206.2 bps` (先前未限制上限時會爆表至 450 bps)。
  - **新聞高亮**：`CRITICAL: Congress fails to pass debt ceiling bill; technical default imminent` 中的關鍵字被完美高亮，`technical default` 的高亮 ANSI 控制碼未被破壞。

### 3. 實戰聯網監控測試 (Live Monitoring Mode)
- **執行命令**：
  ```powershell
  .venv\Scripts\python us_debt_monitor.py --interval 60
  ```
- **實測指標與縮放校對**：
  - **美國 10 年期公債殖利率 (長端)**：`4.569%` (實測已成功縮放！未修正前 Yahoo Finance 回傳值為 45.69%)。
  - **美國 3 個月期國庫券利率 (短端)**：`3.695%`。
  - **美債殖利率倒掛偏離 (3M - 10Y)**：`-0.874%`。
  - **美債波動率恐慌指數 (MOVE Index)**：`69.6` [平穩] (證明 `suppress_stdout_stderr` 成功阻擋了 delisted 警告)。
  - **媒體信用焦慮指數**：`0.0/100`。
- **排版對齊**：所有指標數值與合理區間完美縱向對齊，沒有任何偏移，畫面乾淨。
