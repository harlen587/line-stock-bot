# LINE 台股查詢機器人（哈尼專用）

用 LINE 對話查詢台股：即時股價、K 線圖（日線/週線/月線/年線）、新聞、
三大法人累積買賣超、透明評分的個股分析結論，以及依每日財經新聞、漲跌、
法人進出、強勢股與弱勢股整理的**分析師盤前/盤中/盤後市場短評**。

> ⚠️ 本機器人只整理公開資料與指標評分，**不構成投資建議、不下單**。
> 投資決定由哈尼自己做；調整部位前請先確認風險承受度（R2 穩健）、
> 投資期間（T4 超長期）與每月現金流需求。

## 功能與用法（在 LINE 裡這樣說）

| 你說 | 機器人回 |
|---|---|
| `2330` 或 `台積電現在多少錢` | 即時報價（成交價、漲跌、開高低、量、資料時間） |
| `2330 日K` / `0050 週線` / `00981A 月K` / `台積電 年線` | K 線圖圖片（含 MA5/20/60、成交量，紅漲綠跌） |
| `2330 新聞` | 最新 5 則新聞（標題、來源、時間、連結） |
| `2330 法人` | 三大法人近 5/10/20 個交易日累積買賣超 |
| `2330 分析`（或只丟代號） | 個股分析結論：偏多～偏空評分、依據、支撐壓力、風險提醒 |
| `盤前` / `盤中` / `盤後`（可加「短評」） | 分析師市場短評，指定時段 |
| `分析師` / `市場分析` / `大盤分析` / `今日短評` | 分析師市場短評，依台北時間自動判斷盤前（09:00 前）/盤中（09:00–13:30）/盤後（13:30 後）；週末以最後交易日資料為準並標示 |
| `說明` | 功能列表 |

支援代號與名稱，例如 0050、00981A、00992A、00406A、00929、2330 台積電、
2317 鴻海、2454 聯發科、0056、00878、00919、2603 長榮、2881 富邦金、2882 國泰金。

個股分析評分完全透明：MA 趨勢、RSI14、MACD、近 5/20 日報酬、量比、
法人累積方向、新聞標題情緒，每一項都列出實際數字與加減分，缺資料會明說並排除。

### 分析師市場短評內容

每則短評約 600–1,000 字，結論先行、評分透明（指數漲跌、漲跌家數、
法人買賣超、新聞情緒各因子加減分都列出），依序包含：

1. **市場定調**：偏多/中性偏多/震盪整理/中性偏空/偏空＋評分依據
2. **大盤**：加權指數點位、漲跌點/百分比、成交金額，標資料日期與時間
   （盤前用前一交易日收盤並標明）
3. **市場廣度**：漲跌家數（盤中為觀察清單 17 檔並明說非全市場，
   全市場漲跌家數盤後公布）
4. **法人進出**：三大法人最近一個已公布交易日的買賣超金額
   （外資/投信/自營商/合計，標實際日期；盤中用前一交易日並明說）
5. **強勢股/弱勢股**：各 4 檔（代號、名稱、漲跌幅）。盤前/盤後為全市場
   排行（只留普通股，排除 ETF/權證/特別股與異常漲跌幅）；盤中為觀察清單
   即時排行並明說。除權息可能造成假跌幅，僅供參考
6. **財經新聞**：當日台股要聞 4 則標題＋來源＋時間，附標題關鍵字情緒判讀（僅供參考）
7. **操作觀察重點**：依時段給盤前/盤中/盤後觀察事項，結合 R2 穩健、
   T4 超長期、每月現金流 1.5–2 萬的紀律提醒；不下單、不給個股買賣指令

## 資料來源與誠實原則

- 即時報價：台灣證交所 MIS。**盤中（週一至五 09:00–13:30）為即時成交價；
  盤後/假日顯示最後交易日資料並明確標示「非即時」**，不會冒充即時。
- 歷史行情：Yahoo Finance（上市 .TW、上櫃 .TWO），日線彙整成週/月/年線。
- 三大法人：證交所 T86（個股，盤後約 15:00 後公布，僅上市；上櫃股查無會明說）；
  市場短評的法人進出用證交所 BFI82U 三大法人買賣超金額（最近已公布交易日）。
- 全市場日行情/強弱排行：證交所 OpenAPI `STOCK_DAY_ALL`（盤後公布，盤中為前一交易日）；
  漲跌家數與成交金額：證交所 `MI_INDEX`（type=MS）；盤前指數收盤：OpenAPI `MI_INDEX`。
- 加權指數與觀察清單即時報價：證交所 MIS（t00 指數＋17 檔一次抓取，有短快取）。
- 新聞：Google News RSS（zh-TW）；市場短評取近一日台股要聞。
- 每則回覆都標示資料日期/時間與來源；查無資料就說查無/待公布，不捏造。

## 上線步驟（哈尼已有 LINE Messaging API channel，用 Render 部署，約 15 分鐘）

### 步驟 0：準備好你的 channel 金鑰（不要貼給任何人）
1. 到 [LINE Developers Console](https://developers.line.biz/console/) 登入，選你的 Provider 與 Messaging API channel。
2. **Basic settings** 頁：記下 **Channel secret**。
3. **Messaging API** 頁：若還沒有 **Channel access token（long-lived）**，按 **Issue** 產生並記下。
> 🔒 這兩組金鑰等同密碼：只填在 Render 後台的環境變數裡，**不要貼到聊天室、不要寫進 GitHub、不要截圖外流**。若曾外流，立刻在 Console 重新產生（Reissue）。

### 步驟 1：把程式上傳到 GitHub（不含金鑰）
1. 解壓縮 `line-stock-bot.zip`，到 [GitHub](https://github.com/new) 建立一個新的 repository（可設 Private）。
2. 把資料夾內所有檔案上傳（網頁拖放即可，或用 git push）。確認 `.env` 不在裡面——專案只有 `.env.example` 範例，沒有真實金鑰。
3. 確認 repo 根目錄有 `render.yaml`、`Dockerfile`、`bot.py`。

### 步驟 2：在 Render 建立服務（Blueprint）
1. 到 [Render](https://render.com) 註冊/登入（可用 GitHub 帳號）。
2. 右上角 **New +** → **Blueprint** → 連結你剛建立的 GitHub repo。
3. Render 會讀取 `render.yaml`，顯示將建立 web service「line-stock-bot」（Docker、Free 方案、健康檢查 `/health`）。
4. 建立過程中會要求輸入環境變數（因為 `sync: false`，金鑰不進 repo）：
   - `LINE_CHANNEL_SECRET`：貼上步驟 0 的 Channel secret
   - `LINE_CHANNEL_ACCESS_TOKEN`：貼上步驟 0 的 access token
   - `PUBLIC_BASE_URL`：先隨意填 `https://example.com`（下一步拿到正式網址再改）
5. 按 **Apply / Create**，等第一次部署完成（約數分鐘），服務頁面會顯示網址，格式為 `https://line-stock-bot-xxxx.onrender.com`。

### 步驟 3：設定 PUBLIC_BASE_URL 並重新部署
1. 複製你的 Render 網址（例如 `https://line-stock-bot-xxxx.onrender.com`，不要加結尾斜線）。
2. Render 服務頁 → **Environment** → 把 `PUBLIC_BASE_URL` 改成該網址 → **Save Changes**（會自動重新部署）。
   - 這一步很重要：K 線圖要用圖片訊息傳送，LINE 會來抓 `PUBLIC_BASE_URL/chart/xxx.png`，網址錯誤圖就出不來。
3. 部署完成後用瀏覽器開 `https://你的網址.onrender.com/health`，看到 `{"ok": true, ...}` 就是活著。

### 步驟 4：設定 LINE Webhook
1. 回 LINE Developers Console → 你的 channel → **Messaging API** 頁。
2. **Webhook URL** 填 `https://你的網址.onrender.com/webhook`，按 **Update**，再按 **Verify**，應顯示 Success。
   - 若 Verify 失敗：先開 `/health` 確認服務醒著（免費方案休眠時第一次連線要等約 30–60 秒），再 Verify 一次；也檢查網址沒有多打斜線或路徑錯誤。
3. **Use webhook** 開關打開（Enabled）。

### 步驟 5：關閉官方帳號自動回覆（讓機器人回話）
1. 到 [LINE Official Account Manager](https://manager.line.biz/) → 選你的官方帳號 → **設定** → **回應設定**。
2. **回應模式**：選「Bot」（或關閉「聊天」自動回應）。
3. **自動回應訊息**：關閉。**加入好友的歡迎訊息**：關閉（機器人會自己回歡迎訊息，避免重複）。
4. **Webhook**：開啟。

### 步驟 6：加好友並測試
1. LINE Developers Console → Messaging API 頁有 QR code，用手機 LINE 掃描把官方帳號加為好友，應收到歡迎訊息。
2. 依序測試：`2330`、`台積電現在多少錢`、`0050 週K`、`2330 新聞`、`2330 法人`、`2330 分析`、`盤中`、`分析師`、`說明`。
3. 若沒回應：看 Render 服務頁的 **Logs**，並檢查環境變數金鑰是否貼錯、Webhook Verify 是否成功、官方帳號自動回覆是否已關。

> 💤 **Render 免費方案休眠**：閒置約 15 分鐘後服務會睡著，下一則訊息要等約 30–60 秒喚醒，屬正常現象；K 線圖與法人快取在重啟後會重新產生，法人首次查詢較慢（逐日抓取），之後有快取。想要不休眠可升級 Render 付費方案。

## 更新部署（機器人已上線，要換新版程式時）

環境變數（`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`PUBLIC_BASE_URL`）
與 LINE Webhook URL **都不需要更改**，只要換程式：

1. 解壓縮新版 `line-stock-bot.zip`，把裡面的檔案覆蓋到你原本的 GitHub repo
   （至少 `bot.py`、`README.md`、`tests/test_bot.py`；網頁拖放上傳同名檔案即可覆蓋，
   或用 git commit + push）。確認沒有把任何金鑰放進 repo。
2. Render 若有開啟 Auto-Deploy，push 後會自動重新部署；若沒有，到 Render 服務頁
   右上角 **Manual Deploy → Deploy latest commit**。
3. 等部署顯示 **Live** 後，開 `https://你的網址.onrender.com/health` 確認
   `{"ok": true}`（免費方案休眠時先開這個喚醒服務）。
4. 回 LINE 依序測試新指令：`盤前`、`盤中`、`盤後`、`分析師`、`今日短評`，
   再回歸測試舊指令：`2330`、`0050 週K`、`2330 法人`、`2330 分析`、`說明`。
5. 若新指令沒回應：看 Render **Logs**，並確認部署的是最新 commit。

## 本機測試（不需要 LINE 金鑰）

```bash
pip install -r requirements.txt
python3 bot.py demo 2330        # 印出報價/新聞/法人/分析，並產生四種 K 線圖
python3 bot.py brief            # 分析師短評（依現在時間自動判斷時段）
python3 bot.py brief intra      # 指定盤中（pre=盤前、post=盤後，也可寫 盤中）
python3 bot.py ask 台積電現在多少錢
python3 bot.py ask 分析師
python3 -m unittest discover -s tests -v

# 本機跑 webhook（dry-run 不真的呼叫 LINE）
LINE_DRY_RUN=1 LINE_CHANNEL_SECRET=test python3 bot.py
curl http://localhost:8080/health
```

## 限制與注意事項

- **免費額度**：LINE Messaging API 的「回覆訊息（reply）」不計入免費訊息額度，
  本機器人只用 reply，所以一般用量不會超額；主動推播（push）才會計費，本專案沒有用。
- **Render 免費方案**閒置會休眠，第一則訊息可能要等約 30–60 秒喚醒；
  K 線圖與法人快取在休眠重啟後會重新產生（法人首次查詢需逐日抓取，較慢，之後有快取）。
- 即時報價來源為證交所 MIS，盤中接近即時但可能有數秒延遲；漲跌停、零股等特殊情況以證交所公告為準。
- 法人資料僅上市（T86）；上櫃股會回覆查無，不會用其他數字冒充。
- 新聞情緒為標題關鍵字計數，僅供參考，不代表新聞內容立場。
- 市場短評的盤中強弱排行與廣度來自觀察清單 17 檔（追蹤六檔＋常見權值/高股息股），
  不是全市場，訊息中會明說；全市場漲跌家數、法人金額與成交金額盤後才公布，
  盤中/盤前使用前一交易日資料並標日期。強弱排行已排除 ETF/權證/特別股與
  超出漲跌停幅度的異常值，但除權息仍可能造成假跌幅，僅供參考。
- 短評各因子資料日期可能不同（例如盤中指數即時、法人為前一交易日），
  評分依據中會標示日期，請勿把不同日期的因子誤讀為同一天。

## 檔案

- `bot.py`：全部邏輯（解析、資料抓取、個股分析、分析師市場短評、K 線圖、webhook server、CLI demo）
- `tests/test_bot.py`：單元測試（指令解析含盤前/盤中/盤後/分析師、簽章、K 線彙整、指標、市場評分、強弱排行過濾、新聞情緒）
- `Dockerfile` / `render.yaml` / `Procfile`：部署設定
- `.env.example`：環境變數範例（不要填真實金鑰進 repo）
