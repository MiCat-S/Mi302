# 全倉庫審閱：待辦清單

2026-09-26 對整個倉庫做了一次審閱（115、同步與掃描、背景服務、API 層、管理網頁與安裝腳本五塊分開看），
每一條都對照程式碼確認過。下面「已完成」的已經推到 main；「待辦」是還沒做的，依嚴重程度排。
行號會隨修改變動，所以都用檔案和函式名稱標位置。

## 接手須知

- 直接在 main 上提交，提交訊息用繁體中文，結尾加 `Co-Authored-By` 那一行；做完就推送，不用等使用者說。
- 每一批修改都要有回歸測試；`pytest -q` 要全過，`ruff check embyserver tests` 要乾淨。
- 管理網頁的 `node --check`、Wiki 連結和設定鍵的檢查都在測試裡（`tests/test_admin_page.py`、`tests/test_docs.py`）。
- 不要加回任何 Docker 相關檔案或說明（已經整個移除；install.sh 裡的 docker 字樣只是拒絕舊參數和搬遷舊安裝用的）。
- 使用者用 MoviePilot V3（看 V3 分支的原始碼），播放器是 SenPlayer。
- 安裝依賴：雲端工作階段由 `.claude/hooks/session-start.sh` 自動裝進 `.venv`（用 uv 照 uv.lock），並設好 PATH、PYTHONPATH，直接 `pytest -q` 就能跑。
  手動裝：`uv sync --extra test --no-install-project`，或在 venv 裡 `pip install -r requirements.txt pytest`（需要 Python 3.10 以上）。
  雲端容器的系統 pip（Debian 版）建不起 zhconv，不要用它；venv 裡的 pip 沒問題，所以使用者用 install.sh 不受影響。

## 2026-09-29 審閱

審閱結果在另一份（`review-2026-09-29.md`，不在這個倉庫）。六項都對照程式碼確認屬實，已修：
啟動時檢查設定檔；`/Users/{id}/…` 讀寫路徑上那個人的資料（管理員代標記不再寫到自己身上）；
p115.timeout、redirect.resolve_timeout 熱套用；網頁上刪掉的設定檔帳號從設定檔拿掉；程式結束時關資料庫和連線池；
StartIndex、Limit 的負數當成沒給。另外測試加了管理網頁 node --check 和 Wiki 檢查；在 Python 3.10 上跑測試時
發現 p115cipher 取直鏈會丟 TypeError，已在 `p115.py` 補上。審閱建議的 GitHub Actions 使用者覺得多餘，加了又拿掉。

沒做的：審閱建議把 strm_sync.py、p115.py、scanner.py、admin.html 照職責拆開，也說了還沒到必須重構的程度，先不動。

## 已完成

| 提交 | 內容 |
|---|---|
| eb88e94 | 115：錯誤回應帶空 data 不再當成空清單（開了 delete_stale 會把本機 strm 全刪）；JSON 限流、CDN 405 也停手不改逐層列目錄；cookie 有非 ASCII 字元直接拒絕；開放平台二維碼過期、目錄不存在；自己的 strm 取不到直鏈直接 502；任務 API 送錯格式回 400 |
| 5a612d5 | 同步與掃描：只改大小寫不誤刪；「刪舊集再上傳新集」不清刮削資料；115 一支都沒列出時不刪；壞掉的檔案不中斷掃描；nfo 只寫年份不產生假日期；拿掉演員時跟著清；任務資料夾要絕對路徑、不能互相包含；副檔名集中到 filetypes.py |
| 9312bf1 | API 層第一批：API 金鑰不能進 /web/api、/p115；路徑只轉英文小寫（/Persons/Émilie）；500 訊息遮 token；關閉時停同步和探測執行緒；設定檔不認得的鍵只警告；設定依宣告型別轉換（0.5 不再變 0）；探測狀態不再搶 deque 而 500；探測執行緒不會因意外錯誤死掉 |
| 18764a8 | 雲端工作階段啟動時用 `.claude/hooks/session-start.sh` 自動安裝依賴 |
| 6f8fe17 | 背景服務：從片尾直接跳到結尾學得到片尾；備份路徑跳脫（資料夾名稱有 # 或 ? 時不再開到空資料庫），空備份不保存；中文名只查數字 id，MoviePilot 對單一 id 回 400／422 記成查過沒有，不再整批卡住；MoviePilotError 帶 HTTP 狀態碼 |
| 3e0cbca | API 層第二批：/Items/{id}/Download、/File 要登入；表單登入不再 500；播放回報沒帶位置時不清續播點、不拿去學片頭；/Items?UserId=、/Users/{id}/Items 非管理員查別人 403、管理員代查用那個人的播放紀錄；/Users/{id} 非管理員讀別人 403 |
| f658b66 | 下載功能加開關 server.allow_download（預設開；關掉後 CanDownload、EnableContentDownloading 回 false，下載網址 403） |
| 05e4ed1 | 播放網址預設要求登入（redirect.require_auth 預設 true）。查證過：Emby 官方文件標明串流要登入、4.7 起不分內外網都擋；Emby Web、Kodi 把 token 放查詢參數，Infuse 放 X-Emby-Authorization 標頭，兩種都認。「很多播放器不帶 token」是第一版沒依據的假設，已從程式和說明拿掉 |
| f2b3743 | MoviePilot 刮削：媒體庫底下有分類資料夾（电视剧/国产剧/庆余年 (2019)）時送對那一部劇，不再把整個分類當成一部劇；和掃描器共用 `scanner.series_folder` |
| （本次） | 白屏：片頭片尾的季清單在四萬多集的媒體庫要 18 秒、期間佔住資料庫，整個網頁和播放器都卡住；改成只查有紀錄的季、加上 items(season_id) 索引後不到 0.01 秒。網頁打開時先顯示「載入中」，連不上或 15 秒沒回應時顯示原因並自動重試 |
| 506e2af | 媒體資訊可以挑著提取：搜尋片名、媒體庫、電影或劇集、年份範圍篩選；先做哪些（最近加入、年份新舊、評分、片名）；這次最多幾支；每一部可以單獨提取。「整庫探測」開關改名「批次探測」 |
| b3697ab | README 改成繁中、简中、English 三份概覽；詳細說明拆成 12 頁 × 3 語的 wiki，原始檔在 `docs/wiki`，用 `docs/publish-wiki.sh` 發布 |
| 73cf045 | 片頭片尾範圍照查證資料改：片頭起點前 10 分鐘內、一次跳 15 秒–3 分鐘；片尾最後 5 分鐘，片尾區裡往前跳 60 秒以上也算；短的集用前後 25%（24 分鐘動畫＝前 6 分鐘、後 5 分鐘），不用判斷是不是動畫。依據：AniSkip 27 部動畫統計、TheIntroDB 影集統計、廣電《電視劇母版製作規範》、Emby／Intro Skipper／神醫助手的預設 |
| 35b4de4…5865cb2 | 照 review-2026-10-02 修：補全缺集不替 TMDB 沒有的季建訂閱；/Users/Query、RemoteImages；忙碌清單；刪媒體庫提示觀看紀錄；V3 只要 API 令牌；檢查、執行、strm 改寫可停，刪除勾選的改伺服器端；掃描停止與結果保留；改密碼收回登入；刪除紀錄；P3 小項。經 Opus 子代理兩輪複審 |
| 130349c | 補全缺集：年份篩選、每頁 20–200 部可選、上一頁／下一頁；搜尋或換篩選回到第 1 頁，回應帶序號不被舊回應蓋掉（管理網頁第 4 項）。用 Chromium 實際跑過 |
| 6a606fd…fbb9911 | 照 review-2026-10-12（不在這個倉庫）修 R01–R16，每項先在舊程式碼上重現：清片頭紀錄要指明範圍；資料庫寫入改成交易（失敗 rollback、最後一個管理員和 API 金鑰的讀改寫不再競態）；設定檔同時儲存排隊、暫存檔不共用；登入／帳號／設定的型別檢查；People、媒體資訊、章節整頁一起查，集列表 SQL 分頁，NextUp 一個查詢，整季標記一個交易；管理網頁選資料夾競態、草稿、登入狀態、DeviceId、輪詢重試、長網址、鍵盤分頁。審閱另外列的安全強化建議（token 期限、500 訊息、請求大小上限、SSRF、CORS、schema 版本）還沒做 |
| （2026-12-30） | 跟著刪的保護：115 沒列完整時不刪；一次要刪很多先按住、在網頁上確認；增量先處理搬移再刪；全量也跟著搬，觀看紀錄不丟。115：cookie 失效不連累開放平台、開放平台 token 續期（errno、失效碼、同時重新掃碼）、同一天的生活事件斷檔、離線下載狀態照實際通道看。每一條先在舊程式碼或審閱時重現過，經 Codex 複審 |

## 待辦

### 一、API 層（routes/、auth.py、dto.py）

1. ~~**async 函式裡做阻塞 I/O。** `routes/web.py` 的 `intro_clear`、`create_api_key`，`routes/items.py` 的 `upload_image`。改成一般 def 或包 `run_in_threadpool`。~~（見 review-2026-09-28）
2. ~~**非物件 JSON 造成 500。** `routes/web.py` 的 `_body` 收到 `[1]` 這種內容時，後面 `.get` 會炸。不是 dict 就回 400。~~（見 review-2026-09-28）
3. ~~**圖片路由的 `{index}` 宣告成 int。** `/Items/1/Images/Primary/abc` 回 422 JSON，Emby 是純文字 404。改成 str，或拿掉沒用到的參數。~~（見 review-2026-09-28）
4. **可讀性。**
   - ~~`routes/items.py` 的 genres 裡 `import json as _json`（檔頭已經 import json），`_background` 裡臨時 import threading；`routes/system.py` 的 `library_refresh` 也是。~~（見 review-2026-09-28）
   - ~~`routes/playback.py` 從 items.py 匯入私有的 `_set_user_data`，應搬到共用模組。~~（見 review-2026-09-28）
   - ~~魔術數字：看完門檻 0.9（playback），季×100000+集（items.py 兩處）。~~（見 review-2026-09-28）
   - ~~`routes/system.py` 的 `OperatingSystem` 寫死 Linux；dto 的劇集 `Status` 寫死 Continuing。~~（見 review-2026-09-28）
   - `auth._is_api_key` 每個請求都讀資料庫、解析 JSON；~~`tokens.last_used` 從不更新~~（見 review-2026-09-28）。
   - ~~settings 的 `*_FIELDS`、config 的 dataclass、`config_file.render` 三處手動列欄位，新欄位要改三處，漏改不會有測試發現。~~（見 review-2026-09-28）

### 二、背景服務（intro、backup、people、moviepilot、prober）

1. **JWT 過期時一起重登。** `moviepilot.py` 的 `_request`：最多 8 條刮削執行緒同時拿到 401、同時重新登入。加鎖，「token 還是舊的才重登」。
2. ~~**MoviePilot 連不上時網頁卡住。** `moviepilot.py` 的 `_request` 沒接 httpx 錯誤，網址填錯時「測試連線」回 500；搭配 admin.html 的 `testMP` 沒有 try/catch，網頁一直顯示「測試中…」。兩邊都要改。~~（見 review-2026-09-28）
3. ~~**已快取的直鏈也占探測名額。** `prober.py` 的 `_source` 在取直鏈前就 `_wait_turn()`，剛播過（直鏈在快取裡）的也占掉間隔和每小時名額。先查快取，沒命中才排隊。~~（見 review-2026-09-28）
4. **TMDB 沒這一季時的誤導訊息。** `moviepilot.py` 的 `tmdb_episodes` 遇到 404 時日誌說「MoviePilot 沒有這個 API，請升級」。404 另外處理成「TMDB 沒有第 N 季」。
5. **可讀性。**
   - `moviepilot.py`：~~登入迴圈最後的 `raise MoviePilotError("MoviePilot 登入失敗")` 走不到~~（見 review-2026-09-28）；`library_series` 先 ORDER BY sort_name 又用 `name.lower()` 重排，中文變成按字碼排，應該用 sort_name；`ScrapeResult.errors` 沒上限；~~`mp_no_image` 從不清~~（見 review-2026-09-28）；`_fill_season` 對 `info["first"]` 硬取。
   - ~~`intro.status` 在 SQL 裡算了沒用到的 first_at、intros、credits。~~（見 review-2026-09-28）
   - ~~`people.py` 和 `intro.py` 各有一個相同的 `one = lambda`，應放到 `Database.scalar()`。~~（見 review-2026-09-28）
   - `people.py`：~~`TOP_ACTORS + 10` 註解說演員，實際也算導演、編劇~~（見 review-2026-09-28）；`PersonNames` 呼叫 MoviePilot 的私有 `_request`；~~UA 寫死 "Mi302/0.1"~~（見 review-2026-09-28）；`parse_people` 迴圈裡定義 closure（ruff B023，行為沒錯，改成傳參數）。
   - `mediainfo.py`：壞掉的 X-mediainfo.json 每次重掃都重新解析、重新警告。寫到一半留下的 `.part` 檔沒清（backup 也是）。
   - `prober.py`：到每小時上限時每分鐘印一次同樣的 INFO。

### 三、115 層（p115.py、p115_open.py、redirect.py）

1. ~~**舊 cookie 失效會連累開放平台。** 全量同步的導出目錄樹只能用 cookie；cookie 失效時熔斷變成「登入失效」，連開放平台正常可用的背景工作也全停，直到重新設定 cookie。開放平台有授權時，cookie 失效應該只停用 cookie 通道，並在網頁提示。~~（2026-12-30：`Breaker.has_open`、`check_cookie`）
2. **cookie 用 http 明文送出。** `DOWNLOAD_API` 是 `http://proapi.115.com/...`。試試 https 能不能用。
3. ~~**不用登入的轉址端點可能打出限流。** `/d/{code}`、`/p115/redirect` 每個亂打的 pickcode 都會向 115 請求一次，打出限流會讓背景同步停 45 分鐘。考慮負面快取或每個 IP 限速。~~（2026-10-02：取不到的 pickcode 記 60 秒，取不到的次數有上限）
4. **可讀性。**
   - `Breaker.tripped` 是有副作用的 property（會改狀態、寫日誌）。
   - 魔術數字：`LIST_PAGE_SIZE = 1150`、`life_events` 的 64 和 1000、`_snippet` 的 2000 和 120。
   - `p115_open.py` 的 `iter_changed_files`、`list_dir` 各自整理欄位，fallback 不一致，抽一個 `_normalize`。
   - UA 空字串時，cookie 通道送空 UA，開放平台換成 OPEN_UA；應在 `download_url` 統一決定。`user_info` 沒帶 UA、`_cookie_profile` 帶 BROWSER_UA。
   - 資料庫已經有 cookie 後，設定檔的 `p115.cookies` 就被忽略，沒有註解說明。
   - `p115_open.py`：~~`_call` 最後的 raise 走不到~~（見 review-2026-09-28）；放棄的二維碼 `_sessions` 不清；`qrcode_status` 換 token 前就 pop 了會話，網路錯一次就要重新掃碼。
   - `redirect.apply_path_rules`：規則 from 是 "/" 時只會比對到 "/" 本身。

### 四、同步與掃描（strm_sync.py、scanner.py）

1. ~~**大量刪除沒有上限。** 已加「115 一支都沒列出時不刪」，但 115 目錄填到另一個只有幾支影片的資料夾時，還是會刪掉本機大部分 strm。考慮刪除數超過本機 strm 的一半且多於 20 支時不刪、留說明。~~（2026-12-30：先按住，在網頁上確認才刪；增量也算）
2. ~~**路徑逃逸的保險。** 115 檔名若有 `..`（沒確認 115 允許）會組出任務資料夾外的路徑。在 `_target` 或 `_handle_file` 加一道「結果要在 local 底下」的檢查。~~（2026-10-02：`strm_sync.safe_rel`）
3. **可讀性。** ~~`_run_full` 自己組 local 和 `_TaskIndex`，其他地方都用 `_Ctx`~~（已統一用 `_Ctx`）；`_handle_file` 和 `_place_file` 名稱太像；~~「列出來的少於九成就改逐層列目錄」的 0.9 沒命名~~（見 review-2026-09-28）；~~`parse_nfo` 每個欄位 `text()` 叫兩次~~（見 review-2026-09-28）；~~`scanner.image_ext` 夾在常數中間~~（見 review-2026-09-28）。

### 五、管理網頁、安裝腳本、README

1. **舊 Docker 安裝搬遷會弄丟埠號和媒體路徑。** `install.sh` 的 `load_env` 讀了 `MI302_PORT` 卻沒用，`MI302_MEDIA` 沒讀；改用 Python 後埠號變 8096，媒體庫和任務路徑還是容器裡的 `/media/...`，全部顯示資料夾不存在，而 `save_env` 又把這兩個值寫掉。沿用舊埠號；`MI302_MEDIA` 不是 `/media` 時改寫設定檔裡的 `/media` 前綴，至少要醒目提醒。（文件部分已處理：wiki「安裝」照實際情況寫了搬遷步驟。）
2. ~~**115 裝置類型下拉選單會把設定清空。** admin.html 進階設定的 `p115.app` 只有 7 個選項，設定值不在其中時，儲存會送空字串，之後掃碼登入失敗。未知的值補一個 option，或 `selectedIndex === -1` 時不送。~~（見 review-2026-09-28）
3. ~~**卡片上的開關會還原同頁沒存的輸入。** `putSettings` 之後 `fillFields()` 重填整頁，只應刷新這次送出的欄位。~~（見 review-2026-09-28）
4. ~~**伺服器重啟中打開網頁一片空白。**~~ 已修（見下方已完成）。
5. **macOS 找不到 brew 裝的 ffprobe。** launchd plist 沒設 PATH，`/opt/homebrew/bin` 不在預設路徑裡。在 plist 加 PATH，或安裝時把 `command -v ffprobe` 寫進 `mediainfo.ffprobe`。
6. **macOS 上 `mi302` 指令建不起來時 README 沒說怎麼辦。** `/usr/local/bin` 是 root 擁有時會失敗；可以改試 `/opt/homebrew/bin`、`~/.local/bin`。（wiki「安裝」已寫替代方式。）
7. ~~**日誌頁說「最近 3000 筆」，實際 `LOG_MAX = 1000`。**~~（見 review-2026-09-28）
8. **低優先。** ~~`startQr` 連點兩下會有兩個輪詢互相覆蓋；`loadUsers`、`logoutOpen`、`logout115`、`loadKeys`、`addKey` 沒有 try/catch；`qrcode_image` 用 innerHTML 沒 `esc`~~（見 review-2026-09-28）；~~非管理員登入網頁時已發的 token 沒登出~~（見 review-2026-10-02）；`install.sh -y` 遇到埠被占用直接結束、沒說明；舊版目錄 chown 後 git 擁有者不一致，更新時會誤報連不上 GitHub。
9. **可讀性。** install.sh 的 `TZ`、`TZ_NAME`、`host_tz` 算了沒用，`set_conf` 重複呼叫，`current_port` 是多餘的別名；admin.html 的 ~~`pollQr` 的 img 參數沒用、`.steps{counter-reset}` 沒用~~（見 review-2026-09-28）、AppID 有兩個輸入框、~~`syncWatch` 宣告在使用之後~~（見 review-2026-09-28）。（README 那幾點已隨 README 改寫和 wiki 處理掉。）

### 六、寫 wiki 時發現程式和說明對不上的地方（2026-09-27）

wiki 已經照程式實際行為寫；下面是程式本身值得改、或註解要跟著改的。

1. ~~**設定檔的 `users` 每次啟動都會建立。** `app.create_app` 每次啟動都對 `users` 裡的每個帳號呼叫 `auth.ensure_user`，在網頁上刪掉的帳號，只要還寫在設定檔裡，下次啟動又會出現。但 `config_file.render` 的註解、config.example.yaml 都說「只在第一次啟動時用」。二選一：真的只在資料庫還沒有任何帳號時建立，或改註解。~~（見 review-2026-09-29：網頁上刪掉的帳號一起從設定檔拿掉）
2. ~~**手改設定檔啟動時不做檢查。** `settings.apply_settings` 的檢查和範圍限制（任務資料夾要絕對路徑、不能互相包含，各數值的上下限）只在網頁儲存或執行中重讀檔案時跑，啟動時讀到的值原樣使用。啟動時跑同一套檢查，有問題寫警告。~~（見 review-2026-09-29：啟動時照網頁的規則檢查，有錯的同步任務先不用）
3. ~~**`moviepilot.timeout` 沒有範圍限制。**~~（見 review-2026-10-02：限制在 10–3600 秒）
4. ~~**要重新啟動才生效的設定不只 host、port、data_dir。** `users`、`p115.cookies`、`p115.timeout`、`redirect.resolve_timeout` 也只在啟動時讀。改成執行中也能套用，或更新 `config_file.render` 開頭的註解（config.example.yaml 同步）。~~（見 review-2026-09-29：p115.timeout、redirect.resolve_timeout 改成不用重新啟動，註解和 wiki 跟著改）
5. ~~**過時的說明文字。** admin.html `fillAll()` 的確認框和 `app.py` `after_sync` 的註解說「已經齊全的季 MoviePilot 會拒絕」；現在 Mi302 自己先查 TMDB，齊全的不建訂閱。~~（見 review-2026-09-28）
6. **熔斷恢復後放慢只作用在探測。** `p115.Breaker` 的說明寫「背景工作先放慢」，實際只有 `prober.pace` 用到，同步不會放慢。二選一：同步也放慢，或改說明。
7. **`request_delay` 的註解不完整。** 除了列每個目錄前，查資料夾路徑（`strm_sync._remote_ancestors`）前也會等。
8. **`mi302` 指令沒裝成時印的替代指令會重新安裝。** install.sh 的 `manage_cmd` 印出 `bash <資料夾>/install.sh`，不帶子指令執行等於重裝兼更新；應該印成 `bash <資料夾>/install.sh status` 這種帶子指令的寫法。
9. **沒有 `/Users` 前綴的 `/Items/Latest`、`/Items/Resume`。** 只有 `/Users/{id}/Items/Latest`、`/Users/{id}/Items/Resume`。確認有沒有播放器會打沒有前綴的版本，有的話補別名。
10. **一般影片檔的 Range 支援看 Starlette 版本。** requirements.txt 只寫 `fastapi>=0.110`，可能裝到 FileResponse 不支援 Range 的舊 Starlette。查出最低版本後寫進 requirements.txt。
11. **批次探測被熔斷中止後不會自己接著做。** 冷卻期過後要再按一次「開始提取」。可以考慮熔斷恢復後自動續跑剩下的。

### 七、測試檔

- ~~沒用到的 import：`tests/test_incremental.py` 的 json、`tests/test_moviepilot.py` 的 MoviePilotConfig 和 PathRule、`tests/test_people.py` 的 json、`tests/test_web.py` 的 pytest。~~（見 review-2026-09-28）

## 建議順序

1. 管理網頁第 1–4 項，和背景服務第 2 項一起做（MoviePilot 測試連線）。
2. 寫 wiki 時發現的第 1、2 項（設定檔帳號每次啟動都建立、手改設定檔啟動時不檢查）。
3. 115 第 1 項。
4. API 層第 1–3 項（阻塞 I/O、非物件 JSON、圖片路由）和其餘可讀性項目。

## 還沒實機驗證的

- 片頭片尾跳過：等使用者用 SenPlayer 試（第一集手動跳過片頭，第二集看有沒有跳過按鈕）。
