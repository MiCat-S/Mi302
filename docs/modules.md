# 模組說明

程式碼裡比較長的行為說明集中在這裡；每個模組開頭只留一句摘要，指到這份文件的對應段落。
給改程式的人看：做了什麼、為什麼這樣做、哪些情況要特別小心。使用者看的說明在 [Wiki](wiki/Home.md)。

改了模組的行為時，這裡的說明一起改。

## embyserver/strm_sync.py

從 115 目錄產生 strm（以及下載 nfo／圖片／字幕）。

每次同步結束把結果摘要（數量、前 20 個錯誤，不含新檔清單）記進 meta（p115_sync_last_result），啟動時讀回，
重新啟動後網頁還看得到上次同步。把現有 strm 改成新網址（rewrite_strm）可以停（cancel_rewrite）：在兩個檔案之間停下，
改好的留著，再改一次會接著改（改過的算不用改）。

三種同步方式：
- 全量：比對任務目錄裡所有檔案；可以刪除 115 上已不存在的 strm。
  1. 用 115 的「導出目錄樹」一次拿到所有資料夾的路徑（只有名稱）；
  2. 一次列出任務目錄底下所有檔案（有 pickcode、大小、所在資料夾 id，每頁 1150 個）；
  3. 用資料夾裡的檔名對出「資料夾 id → 路徑」，對不上的少數資料夾再個別查詢。
  不必逐層列出每個資料夾，資料夾多時快很多。導出、列檔案或查路徑失敗（例如只用開放平台登入、
  目錄樹下載不了）時改回逐層列目錄；目錄樹裡有、115 卻沒列出來的影片不當成已刪除。115 一直說還有別的導出任務在跑
  （P115Busy，見 p115.py）時例外：那個任務這次不同步，不改逐層列目錄（幾千個資料夾一個一個列會被限流）。
  同時記下每個 115 檔案、資料夾對應到哪個本機路徑（資料表 p115_index），給增量同步用。
- 增量：
  1. 讀 115 生活事件（網盤的操作紀錄）：上傳、接收、複製、移動、改名、刪除。
     生活事件只給檔案 id，靠 p115_index 找到本機原本的位置；移動、改名時把 strm 連同
     同名的 nfo、海報（例如 MoviePilot 刮削的）一起搬過去，刪除時跟著刪（要開 delete_stale）。
  2. 再請 115 依修改時間列出任務目錄裡最近修改的檔案，補抓沒有產生事件的上傳
     （例如離線下載、第三方工具上傳）。
  生活事件需要掃碼或 cookie 登入，只用開放平台時只做第 2 步。任務還沒全量同步過、
  或事件超出 115 保留的範圍時，自動改跑全量；定期全量（預設每週）查漏補缺。

- 定向（targeted）只從通知指向的 115 子目錄逐層往下列。檔案路徑取它的所在目錄，同批有父子目錄就只列外層。
  照原本的檔案大小、副檔名與同名選片規則產生或更新 strm、下載中繼資料、更新 p115_index，取消已找回檔案的待刪狀態。
  不清理未列出的檔案、不搬走別處的檔案，也不推進整個任務的生活事件或修改時間。完成後同樣走 on_done，
  依設定局部掃描、刮削、探測與發送 Telegram 通知。

POST /p115/strm/notify 接受管理員登入或既有 API 金鑰。可同時給 path 和 paths，mode 預設 auto。
notify_paths 把路徑去重後暫存在記憶體，回傳 accepted、mode 和 queued_paths。從最後一筆起等 15 秒，
若同步鎖忙碌或 115 熔斷就繼續等，直到能開始才取走這批。沒有路徑、任務根目錄、無法唯一對應或指定 incremental，
整批改走增量。關閉程式時 Workers 會喚醒並取消等待中的工作，重新啟動後由例行同步補抓。

MoviePilot V3 的 Mi302Organizer 外掛可開啟 notify_enabled，預設關閉。notify_url 填 Mi302 根網址，
notify_api_key 以 X-Emby-Token 傳送。TransferComplete 取整理結果的 file_list_new 或目標項目路徑，
通知失敗只記警告。這三項設定只存於外掛。原有 POST /library/media/updated 一樣會將 Updates[].Path
轉回 Mi302 路徑並掃描，已登入 115 且屬於任務的本機缺檔或遠端路徑會另送通知，現有本機檔案只掃本機。

一般全量同步完成且未出錯、未停止、未熔斷時，check_missed 依任務的 115 父目錄去重，各用 list_dir(partial=True)
只看一層。排除任務本身、祖先和子孫。結果和檢查時間存 meta 的 p115_missed_sync，失敗時記下脫敏的 error，
保留前一次清單，不改同步結果。GET /web/api/115/missed-sync 只讀快取，可帶 show_ignored=true。
POST /check 立即重查，熔斷中回 409。POST /ignore 以 remote 和 ignored 修改 p115_missed_ignored，
回傳更新後的清單。ignored_count 只計算目前清單裡的忽略項目。

GET /p115/strm/status 的 held 每筆附 folder_count，原本的 folders 仍只給前 20 個資料夾。
GET /p115/strm/held/{held_id}/folders 以 q 不分大小寫搜尋相對路徑或檔名，依符合檔案數由多至少排序，
同數量按資料夾名稱排。offset 從 0 開始，limit 預設 50、範圍 1–200，每個資料夾最多給 3 個檔名範例。
清單已變或關閉 delete_stale 時回 404。

同一個資料夾裡只差副檔名的影片（X.mkv、X.mp4）都會對到 X.strm。每個 strm 只給一支（_one_per_strm）：strm 現在指著
哪支就留哪支（媒體資訊、觀看紀錄是它的），都不是就留最大的；其他的不產生 strm、不記進 p115_index，結果裡提醒。
以前兩支輪流寫，每次全量同步都把 strm 改寫兩次、媒體資訊刪掉重新探測；兩支都記成同一個 strm，刪掉沒在用的那支
（「重複和大檔案」或 115 上刪）會連另一支的 strm、刮削資料一起刪。增量同步遇到 strm 已經記成別支的：strm 指著這支就把多記的拿掉，
不然不產生；刪除時（_delete_gone、remove_local）p115_index 裡還有別支對到同一個 strm 的（舊版同步留下的），只刪自己那一列。

出錯時怎麼收手：
- 下載中繼資料（nfo、圖片、字幕）每個都要向 115 取一次直鏈：兩次之間至少隔 METADATA_PACE 秒（request_delay 比較大
  就照它，設成 0 就不隔），熔斷剛恢復時再放慢。被限流（115 或 CDN 回 405／429）之後，這一輪剩下的中繼資料都不再下載
  （metadata_skipped），strm 照常產生，下次全量同步再補；不會一個一個繼續去撞 115。
- 中繼資料超過 METADATA_MAX_BYTES 的不下載，下載時一段一段寫進暫存檔，不整個讀進記憶體。
- 115 上的名稱組出來的路徑有「..」這類會跑出本機任務資料夾的（safe_rel），那個檔案、資料夾略過並記在 errors。
- 定時同步的執行緒接住每一輪的例外：任務以外的錯（資料庫暫時讀不到、115 回了看不懂的事件）只影響那一輪。

跟著刪（delete_stale）怎麼避免誤刪：
- 沒列到不等於刪掉。逐層列目錄時有資料夾沒列完整（P115Incomplete，見 p115_common.py），或有資料夾查不到路徑
  （_Listing.deletable 是假）：這次不刪，沒列到的 p115_index 照舊留著，since 不前進（下次增量從原本的時間再找一次；
  第一次同步沒有原本的時間，照樣前進，不然下次要一個一個查幾千個資料夾的路徑）。full_at 照樣前進，免得 115 的總數
  一直對不上時每一輪都跑全量。有目錄樹比對時，檔案清單少幾個不影響刪除：目錄樹裡有的保留，兩邊都沒有的才刪。
- 增量處理一批事件（_apply_events）時，還在的先做（搬資料夾、列新資料夾、放檔案），最後才刪沒了的（_delete_gone）：
  刪掉舊資料夾的事件可能排在影片搬出去的前面，照順序邊看邊刪會先把影片刪掉。哪些沒了一開始就認好（_gone_ids，
  資料夾刪除連裡面的一起），所以刪掉重新上傳的同名檔案可以直接接手原本的 strm。搬進來卻沒有位置的（同名不同副檔名的
  另一支在用那個 strm），原本位置的 strm 照刪掉的算；115 沒給 pickcode 的不算，留著原本的。
- 一次要刪很多先按住（_too_many、_hold）：全量在刪之前算（_hold_stale），增量在 _delete_gone 算整批。同步紀錄裡有的只看自己多不多；
  紀錄裡沒有的一大批（目錄填錯、別的工具產生的）單獨按住，不拖累平常的跟著刪。按住時搬移、新增照做，p115_index 不動。
- 等確認的清單（HeldDeletes，存 meta 的 p115_held_deletes）：按住過的剩再少也不自己刪，只有確認過、115 上又有了、
  或使用者在 Mi302 裡刪掉才拿掉；所在的資料夾改名、搬走時清單裡的路徑跟著改。之後的刪除事件碰到它們（檔案本身、
  或裝著它們的資料夾）一樣不刪。確認時帶清單的 id（任務加上全部路徑的雜湊），只全量同步那個任務，刪「清單裡的、
  這次還是找不到的」；其餘的重新照規則判斷。按住期間同一個位置有了新檔案，strm 換成新的那支。
- 全量也會跟著搬（_follow_moved_dirs、_follow_moved_files）：p115_index 記的位置和 115 現在的不一樣，先在本機搬過去再產生
  strm，和生活事件一樣保住觀看紀錄。strm 指著的已經不是這支影片、或新位置已經有檔案的不搬。
- 事件和全量搬本機檔案、資料夾都走 _move_in_order：新位置還被另一個也要搬的佔著就等它先走（A 改成 B、B 改成 C，整季集數
  往後移一集），互換名字的先把一個挪到暫時的名字（SWAP_SUFFIX）。

本機的 strm 或資料夾跟著 115 搬的時候（_move_file、_move_dir），媒體庫裡的項目和媒體資訊一起改路徑（_repath），
項目的 id 不變：項目是用路徑認的，不改的話掃描會把舊路徑的項目刪掉、新路徑當成新項目，觀看紀錄就不見了。

## embyserver/play_errors.py、routes/web/play_errors.py

掃描讀取 strm 封裝格式時，同時把 pickcode 存入 items 並建立索引。舊資料庫在下一次掃描補上，
讓 /d/{pickcode} 取直鏈失敗時可以直接找到影片和劇名，不必逐一打開媒體庫的檔案。還沒入庫的短連結只記 pickcode。
/videos 串流按實際選中的版本記錄。play_errors 以 item_id 或 pickcode 合併，保留首次時間、累計次數和忽略狀態，
更新最近時間、原因與 logs.redact 處理過的訊息。成功 302 會清掉對應紀錄，Scanner._after_delete 清掉已移除的項目，
保留沒有 item_id 的短連結。

管理員以 GET /web/api/play-errors 查詢。counts 是未忽略總數、忽略總數及各原因的未忽略筆數，與搜尋和分頁無關。
reason 可選 not_found、throttled、auth、strm_invalid、other，q 搜尋片名、劇名、路徑與 pickcode，
show_ignored=true 會一併顯示忽略項目。group 預設 flat，series 先按劇分頁再取出該頁的 episodes，
電影和單獨短連結各自一組。每組沿用最新一筆的原因和訊息，count 合計失敗次數。episode_count 按主項目計算受影響的集數，
episodes 則逐檔保留明細和錯誤 id。同一集兩個版本都失敗時，集數為 1、明細有 2 筆，可分別重試或忽略。
offset 從 0 開始，limit 預設 30、最多 100。

POST /{error_id}/ignore 以 ignored 切換忽略。POST /{error_id}/retry 重讀目前的 strm，先檢查 Breaker，
再清掉該 pickcode 的失敗快取和 PLAIN_UA 直鏈快取，用 PLAIN_UA 重新取一次。成功清除，失敗更新原紀錄。
POST /clear 以 reason 清除指定原因或以 all=true 清空，包含已忽略的項目。

## embyserver/p115.py

115 的 cookie 通道、掃碼登入、取直鏈、熔斷。這裡只記和「出錯時怎麼辦」有關的：

- 熔斷（Breaker）分兩種：限流（throttled）是整個帳號的事，全部停；cookie 登入失效（login_bad）時授權了開放平台的背景工作
  照跑（tripped 是假），非用 cookie 不可的（導出目錄樹、刪除、建資料夾、轉存、秒傳）用 check_cookie／cookie_blocked 擋。
  cookie_usable 是「有 cookie 而且沒失效」：開放平台失敗時只有它是真才改用 cookie，不拿失效的 cookie 去撞 115。
- 列資料夾（list_dir）沒列完整時再列一次，還是不完整丟 P115Incomplete；只拿來顯示的（瀏覽、WebDAV）用 partial=True
  照給列到的。walk 給了 incomplete 清單就記下哪些資料夾沒列完整、繼續往下走。iter_changed_files 的 since 是 0
  （全部都要）時一樣檢查，先給完列到的才丟；重複檔案、空資料夾照用列到的，但沒列到的不當成已經不在。
- 生活事件（life_events）：上次讀到的事件在今天時只查今天；今天的清單裡找不到它，再不分日期查一次，還是沒有才丟
  LifeEventGap 改跑全量。
- 熔斷（Breaker）的狀態存在資料庫 meta（p115_breaker）：重新啟動（網頁更新、當掉後 systemd 重啟）之後冷卻期照算，
  不會一啟動背景工作又去打還在限流的 115。
- 取直鏈：115 明確說取不到的 pickcode 記 BAD_PICKCODE_SECONDS 秒，這段時間不再問 115；限流、連不上、開放平台
  token 的問題是暫時的，不記。
- 播放器的 User-Agent 照收到的位元組原樣送給 115（http_util.header_value）：直鏈綁 UA，UA 裡有中文也不能改。
- 導出目錄樹（export_tree）：115 同一個帳號同時只能跑一個導出任務，所以一次只導出一個（_export_lock），全量同步和
  找空資料夾同時要導出時，後來的等前一個做完。115 說還有別的導出任務在跑（例如上次逾時沒等完的；認 errno 990005
  和「类似任务」「正在处理」這類字，真的回什麼沒實測）時，每 30 秒再送一次，送 EXPORT_BUSY_TRIES 次還不行丟
  P115Busy，呼叫的人不要因此改逐層列目錄。
- /d/{pickcode}、/p115/redirect 不用登入（strm 裡的網址，播放器不帶 token）：同一個來源一分鐘取不到 10 次、
  所有來源加起來 60 次，就先回 429 不再替它問 115（ratelimit.FailureLimiter）；快取裡有的照給。
- make_dir（建一個資料夾，cookie 的 POST /files/add，沒實測）：新 id 找回應的 cid、file_id（也看 data 裡），都沒有就照給的
  路徑查一次；state 假（多半是同名的已經有了）丟 P115Error，要不要改名重試由呼叫的人決定（轉存分享加「(分享碼)」、
  秒傳加「 (2)」）。

## embyserver/p115_common.py

cookie 和開放平台兩個通道共用的錯誤類別，和 ListTally：翻頁列清單時數列到幾個（重複的 id 只算一個），最後和 115 說的
總數對一次。比總數少、總數中途變了（翻頁時有人增刪，後面的項目往前移、剛好漏掉一個）、沒給總數，都算沒列完整。

## embyserver/db.py

SQLite，WAL 模式。寫入和交易走一條連線（self.conn，拿 self.lock）；查詢（query、one、scalar、get_item）走另外
READERS 條唯讀連線，不必等寫入、也不必等別的查詢，一個慢查詢不會把整個伺服器卡住。

- 好幾筆寫入要一起成功或一起不算時用 `with db.transaction() as conn:`：正常結束 commit，丟例外 rollback。
  db.execute、db.executemany 本身也是一個交易（一批寫到一半失敗，前面的也不算，不會被下一個無關的寫入一起 commit）；
  在 transaction() 裡呼叫時併進外面那個交易。「讀出來、判斷、寫回去」（最後一個管理員、API 金鑰清單）要整段放在
  transaction() 裡、用拿到的 conn 讀，兩個請求同時做才不會都讀到舊值。
- 查詢看到的是已經 commit 的資料：transaction() 裡還沒 commit 的寫入，同一段程式用 db.query 也讀不到。
  要讀自己還沒 commit 的資料，用拿到的 conn 查。
- 拿整批結果的查詢（query）同時最多 BULK_READS 個：Python 把每一列轉成物件時搶同一把 GIL，太多個同時跑反而慢。
- 記憶體資料庫（測試用的 :memory:）只有一條連線，照舊全部走那把鎖。
- 資料庫、備份、設定檔建立時就是 0600（make_private）：裡面有 115 的 cookie、登入 token、密碼。

## embyserver/auth.py、embyserver/ratelimit.py

登入猜密碼的限制（播放器登入和 WebDAV 共用）：同一個來源對同一個帳號連續錯 5 次之後，每錯一次要等的時間加倍
（30 秒起，最多 15 分鐘），回 429 和 Retry-After；登入成功或 15 分鐘沒再錯就歸零。同時算密碼雜湊的請求最多
HASHING_SLOTS 個；帳號不存在時也算一次雜湊，回應時間看不出帳號存不存在。只記在記憶體，重新啟動就歸零。

改密碼（update_user，網頁和命令列的 reset-password 都走這裡）刪掉這個人其他的 token：播放器、網頁要用新密碼重新登入；
keep_token 是現在這個請求的（管理員改自己的密碼不會把自己登出）。token 沒有期限，靠登出、改密碼、刪帳號收回。

## embyserver/p115_open.py

115 開放平台（open.115.com）通道。

與 cookie 通道的差別：用 OAuth PKCE 裝置碼授權取得 access_token（約 2 小時）與 refresh_token，
呼叫 proapi.115.com/open/* 官方授權介面，比較不容易被風控或被其他登入踢下線。
需要先在 115 開放平台申請應用，取得 AppID（client_id）。

授權流程：
1. POST passportapi.115.com/open/authDeviceCode（client_id + code_challenge）→ uid、time、sign
2. 用 uid 顯示二維碼，輪詢 qrcodeapi.115.com/get/status/
3. 確認後 POST passportapi.115.com/open/deviceCodeToToken（uid + code_verifier）→ token
4. 過期前 POST passportapi.115.com/open/refreshToken 續期

## embyserver/webdav.py

/dav/ 的 WebDAV（只能讀）：Infuse、VidHub、Kodi 這類播放器直接瀏覽 115，播放時 302 到 115 直鏈，不必產生 strm。

- 路徑就是 115 上的完整路徑：/dav/影視/電影/xxx.mkv 是 115 的 /影視/電影/xxx.mkv。
- 只露出 webdav.root（空的 = 同步任務的 115 目錄）底下；它們的上層資料夾只列出通往它們的那一層（虛擬的）。
- 列目錄向 115 請求，每個資料夾的內容快取 2 分鐘；子資料夾的 id 從上一層的清單拿，不必每層都查路徑。
  記住的 id 也只算 2 分鐘，上一層重新列時不見了的子資料夾連同底下的 id 一起忘掉：在 115 上被移出露出範圍的資料夾，
  舊路徑最多 2 分鐘就找不到，不會靠記住的 id 繼續列它裡面的東西。
  同步索引沒有檔案大小和 pickcode，所以不能只查本機。
- 播放和 strm 一樣：用播放器自己的 User-Agent 向 115 取直鏈，302 過去（115 的直鏈綁 UA）。
- 登入用 HTTP Basic（Mi302 的帳號密碼）。密碼雜湊算一次要約 0.1 秒，播放器每個請求都帶，驗過的記 5 分鐘。

## embyserver/usage.py

同一個 app 的 Cookie、開放平台與背景工作共用 app.state.usage。播放串流、開始與進度回報、帶項目或
PlaySessionId 的 ping 會更新「使用者、主項目」的 180 秒視窗，停止回報立即移除。短連結以 pickcode 記 60 秒。
server.yield_to_playback 預設開啟。批次在下一支影片開始前和排隊取直鏈時讓路，播放結束後繼續，
取消批次立即喚醒，不增加失敗數。已在讀的影片和打開即探測照常進行。/web/api/mediainfo/status 的
result.yielding 表示批次正在等播放結束。

兩個 115 通道用 httpx 的請求掛鉤記實際送出的 API 次數，取直鏈同時計入 requests 和 direct_links。
重試算新的請求，快取命中不算。ContextVar 標示來源，背景工作和同時查詢帳號的執行緒也帶著這個值。
模組分為 playback、prober、disc、sync、webdav、tools、other。bytes_read 記 Mi302 讀到的 115 影片片段、
中繼資料和目錄樹檔案。沒有副檔名的短連結可能要讀過檔頭才認出 ISO，因此單支探測結束時才一起歸入 disc 或 prober。
播放器收到 302 後自行下載的流量和 ffprobe 直接讀網址的流量，Mi302 看不到。

p115_usage 以伺服器本機日期和模組為主鍵。先在記憶體累計，有新紀錄且距上次寫入滿 5 秒時合併寫入，
查用量和 stop_workers 也會寫入。每天首次寫入清掉超過 35 天的資料。
GET /web/api/115/usage?days=7 接受 1–35，days 從今天往前排，沒有用量的日期補零，today 就是第一筆。
每筆有 day、requests、direct_links、bytes_read、by_module，另外回傳 yield_enabled、yielding、active_playbacks。
hourly 沿用 MediaProber.usage 的近一小時探測額度。POST /web/api/115/usage/clear 清除日帳並回傳 removed 筆數，
不重設播放視窗和探測限額。

## embyserver/prober.py

用 ffprobe 探測 strm 指向的影片，寫出 X-mediainfo.json 並存進資料庫。

做法參考 xiao-vvv/emby-mediainfo（MIT）：
- 取直鏈用一般瀏覽器的 UA（115 的直鏈通常綁定取得時的 UA；115Browser 的 UA 會被 CDN 要 cookie）。
- 網路上的影片不讓 ffprobe 自己去讀：它會開好幾條連線來回跳著讀（mp4 的 moov 常在檔尾），115 的 CDN
  常常拒絕，結果是「moov atom not found」「Invalid data found」。改成 Mi302 用一條連線、一段一段讀
  需要的部分（檔頭幾 MB；mp4 照 box 找到 moov；其他格式讀檔尾一段），帶著取直鏈的 UA 和 cookie，
  寫進和原檔一樣大的稀疏暫存檔（沒讀的地方不佔空間），ffprobe 讀這個本機檔。
  115 回的不是影片（錯誤網頁、空的）時，錯誤訊息直接寫出 115 回了什麼。
- 一般影片的伺服器不支援分段讀取（Range）時，才照舊讓 ffprobe 直接讀網址。ISO 會停止並說明原因。
- 115 同時最多 3 條連線；取直鏈有全域間隔（用單調時鐘，系統時間往回跳也不會卡住）；
  被限流就熔斷（P115Service.breaker），剩下的這次先不做。
- 錯誤訊息裡的直鏈網址抹掉，不寫進日誌。

## embyserver/disc.py、discfs.py

本機 ISO 和 strm 指向的 ISO 共用同一套光碟目錄與片長分析。網路檔案沿用探測時的直鏈、UA、
Cookie 和 115 限流處理。從檔名或檔頭辨識 ISO，連同檔頭與影片樣本，每片上限為 32 MiB、48 次讀取。
只讀 UDF 或 ISO 9660 的指定目錄和檔案，不掛載映像。儲存的容器是 iso，大小是整張映像的大小，
片長是所選正片的長度。播放仍走原本的串流網址和 302。

- 藍光與 UHD 讀取 [播放清單](https://github.com/lw/BluRay/wiki/PlayItem)，排除重複相同區間及缺檔的清單，
  選最長的一份。累加各段的播放時間，把章節時間換算成從正片開頭算起，從最長一段取樣。
- DVD 從 [IFO](https://dvd.sourceforge.net/dvdinfo/ifo.html) 選最長的[節目鏈](https://dvd.sourceforge.net/dvdinfo/pgc.html)，
  依節目與播放單元換算章節，從該節目鏈起點所在的 VOB 取樣。
- 最多取 6 MiB 給 ffprobe，搭配光碟記錄的串流和語言。樣本無法辨識時，只採用可讀的光碟資訊。
  沒有可讀正片或超過上限會報錯。多集光碟只列最長一段正片，多角度取第一個角度，
  特殊播放順序或片段間切換音軌可能和實際播放不同。未解密或抽出正片供播放。
- 影片和媒體來源回傳的光碟類型遵循 [Emby 的 VideoType 和 IsoType](https://dev.emby.media/doc/restapi/Item-Information.html)。

## embyserver/mediainfo.py

媒體資訊（解析度、HDR、音軌、字幕軌、章節）：ffprobe 結果 → Emby 的 MediaSourceInfo。

存在影片旁邊的 X-mediainfo.json，格式和 Emby 神醫助手（StrmAssistant）「媒體資訊持久化」一樣：
[{"MediaSourceInfo": {...}, "Chapters": [...]}]。所以用過神醫、emby-mediainfo 產生的檔案可以直接讀，
Mi302 自己探測的結果 Emby 那邊也能共用。讀到的結果另外存一份在資料表 media_info，回給播放器時不必讀檔。

ffprobe → MediaSourceInfo 的對照改寫自 xiao-vvv/emby-mediainfo 的 app/mapper3.py，
規則來自大量神醫產出的統計，並逐欄位對過帳。原專案授權：

    MIT License

    Copyright (c) 2026 xiao-vvv

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.

## embyserver/deletelog.py

Mi302 送進 115 回收站的紀錄（資料表 deleted_log）。每一條刪除路徑都呼叫 record：播放器（player）、重複檔案（dupes，同時照舊寫 dup_deleted）、
空資料夾（empty）、瀏覽 115（browse，網頁帶目前資料夾的路徑時記完整路徑）、整理 115 網盤的刪除（organize：整部劇、幾集、
電影或資料夾）、整理後清掉的舊資料夾（cleanup）。只是紀錄，不能從這裡還原；網頁「115 網盤 → 回收站」的「Mi302 刪掉的」
照它列（GET /web/api/deleted），可以只看一種來源。最多留 KEEP 筆，每次寫入時刪掉更舊的。115 的檔案 id 回傳成字串
（19 位數超過 JavaScript 能精確表示的整數）。
離線下載的「刪檔案」是 115 自己刪下載好的檔案，不經過 Mi302 的刪除，不記。

## embyserver/dupes.py

115 上重複的影片：找出來、建議保留哪一份、刪掉多的。

兩種重複，一次「找重複」同時找：
- 完全相同（exact）：SHA1 和大小都一樣。115 列檔案時本來就附上 SHA1，四萬多個檔案大約四十次請求。
  建議保留本機有 strm 的那份（刮削資料、觀看紀錄都在它身上），其次檔名編號格式完整的，再來最早上傳的；
  其餘預先勾選。
- 不同版本（versions）：媒體庫裡同一部電影（tmdbid，沒有就片名＋年份）或同一部劇的同一集，檔案卻不同，
  例如 1080p 和 2160p。只看同步任務裡、有 strm 的檔案。不知道第幾集的、檔名集號和媒體庫對不上的不比；
  分段檔（CD1、Part 2）、一個檔案好幾集的不算；
  導演剪輯版、加長版這類版本名不同的分開算。建議保留哪一份看使用者選的偏好（預設 1080P 優先，沒有再 4K，
  再沒有就留剩下最高的），解析度一樣時保留檔名編號格式完整的，再來檔案小的（省空間）；預設不勾，由使用者挑。
  網頁的清單按「一部」列（version_shows：show_of 把同一部劇的每一集 ep:{劇}:季:集 合成 ep:{劇}，電影一組一部），
  展開一部劇才讀那部劇的每一組（groups 的 show）；刪除也可以只刪一部（plan 的 show）。完全相同一樣（shows 的 kind=exact）：
  每一組照本機 strm 在媒體庫裡屬於哪部劇（_exact_series）合成 ep:{劇}，對不到劇的一組一列（g:{sha1}:{大小}）。
  改偏好時已找到的結果當場重算。

檔名編號格式完整：劇集要有 S01E02（或 1x02）這種季和集都寫明的編號，電影要有年份。

大檔案（big）：同一次找重複順便記下 1 GB 以上的影片（115 列檔案時就有大小，不多花請求），可以照大小、
電影或劇集篩選，挑了才刪。不必留一份；同一部片還有別的版本（或完全相同的另一份）時，觀看紀錄轉過去。

刪除：送進 115 回收站（在 115 還原得回來），重複的每組至少留一份。清單是上次找重複時的樣子，所以刪之前向 115
重新列一次上次的範圍（_recheck）：同一組裡要保留的那幾份至少還有一份在（完全相同的還要 SHA1 沒變）才刪，
已經不在 115 上的從清單拿掉；列不出來就一個都不刪。本機的 strm 和同名的中繼資料跟著刪，
觀看紀錄轉到保留的那份，再重新掃描受影響的劇或電影。刪過的記在 dup_deleted，方便到回收站找回。

## embyserver/emptydirs.py

115 上的空資料夾：底下沒有影音檔的資料夾找出來，勾選後移到 115 回收站。

「空」是整個資料夾（含子資料夾）裡一支影片、一首音樂都沒有：完全是空的，或只剩 nfo、海報、字幕、文字檔這類東西
（常是整理後留下的舊資料夾）。只列最外面那一層：一部劇的資料夾整個是空的，就列劇的資料夾，不再列裡面的季。

掃描（每個範圍；範圍是整個網盤時，最上層的資料夾一個一個掃）：
1. 用 115 的「導出目錄樹」一次拿到所有資料夾和檔案的名稱，再列一次範圍裡的所有檔案（附所在資料夾 id 和大小）：
   目錄樹分不出最底層的是檔案還是空資料夾，115 列出的檔案裡有那個名稱的才是檔案。要用 cookie；導出失敗時那個範圍
   這次不掃，不改成逐層列目錄（幾千個資料夾一個一個列，會被 115 限流）。
2. 從名稱算出底下沒有影音檔的資料夾，只留最外層的；裡面有什麼、多大也從這兩份資料算，不必一個一個列。
3. 每個上一層列一次，拿到這些資料夾的 id 和修改時間。只有子資料夾裡也有檔案的，才把它整個列一遍算大小。
   一個一個列資料夾時至少間隔 PACE 秒：上一版每個都列一遍、一秒好幾次，碰上定時同步就被 115 回 405 熔斷。
不列：範圍本身、115 最上層的資料夾、同步任務的目錄、MoviePilot 目錄設定裡存儲是 115 的下載目錄和媒體庫目錄
（以及它們的上層）、藍光和 DVD 原盤裡的資料夾（路徑上有 BDMV、VIDEO_TS 這類，或和它們放在同一層）、
一小時內剛有變動的（可能還在整理或下載）。

刪除：勾的資料夾在背景照上一層一組一組處理。刪之前再到 115 上確認一次：每個上一層重新導出一次目錄樹、列一次，
還在原本的上一層、名稱沒變、一小時內沒有變動、裡面還是沒有影音檔，才送進 115 回收站（在 115 還原得回來）；
確認不過的不刪，記下原因。同步目錄裡的，本機對應的
資料夾裡 Mi302 下載的 nfo、圖片跟著拿掉，再重新掃描那些位置。和整理、刪除共用 Reorganizer 的鎖：MoviePilot 正在
整理時不刪，免得把它剛建好、影片還沒搬進去的資料夾刪掉。

## embyserver/organize115.py

整理 115 網盤：媒體庫裡命名不照 MoviePilot 格式、或集號不對的，整個資料夾交給 MoviePilot 整理；不要的直接刪。

Mi302 自己不判斷名稱對不對，也不猜 TMDB 編號、類型和季，全部問 MoviePilot：
- 檢查：每個劇集、電影資料夾問 MoviePilot「整理後叫什麼」（GET /api/v1/transfer/name；資料夾問一次，再挑一兩支影片
  問檔名），它用自己的辨識和重命名格式回答。和現在的名稱不一樣就列出來，附上 MoviePilot 給的名稱；旁邊已經有那個
  名稱的資料夾，就是會併進去。MoviePilot 的劇集格式有季資料夾、影片卻直接放在劇集資料夾裡的，也列出來。
  只差詞的順序不算不一樣：MoviePilot 解析檔名時會把「DV HQ」這類效果倒過來排，它自己取的名稱再問一次會變成「HQ DV」。
  問過的記在資料庫（organize_checks），資料夾名稱和裡面的影片沒變就不再問。幾千個資料夾第一次要問一陣子，在背景跑。
- 集號不對的劇：媒體庫掃描時集號是從檔名猜的、或認不出來的（items.ep_from），不用問 MoviePilot 也列出來。
- 瀏覽 115 裡挑的任何一個資料夾（folder_unit）：釘在清單最上面，一樣整理或刪除；不在同步目錄裡的（例如「待整理」）
  預設整理到 MoviePilot 目錄設定的媒體庫。釘上來的整個 Unit 存在 meta（organize_pinned），重新啟動時照存的樣子還原，
  不重新列 115、不重問 MoviePilot（讀不懂就不要了）。
- 預覽：整個資料夾交給 MoviePilot（有子資料夾的一個子資料夾一次，直接放著的影片一次），和它網頁「檔案管理 → 整理」
  一樣，影片、字幕、音軌一起整理。預設什麼都不指定，讓它自己認；它認錯的（例如名稱裡的「预计第二季度」會被認成
  第 2 季）再在那一部分指定類型、TMDB 編號、季或集數定位（可以請 MoviePilot 推薦）。
- 送給 MoviePilot 時，它網頁整理對話框的「按類型分類」「按類別分類」「刮削元數據」「複用歷史識別信息」都關掉：
  留在原本的分類資料夾裡，只改資料夾和檔名；本機的 nfo、海報跟著 strm 搬（增量同步處理搬移）。
- 「照 MoviePilot 的目錄設定」：MoviePilot 自己挑目錄時只看「下載目錄」（來源要在下載目錄底下，下載目錄的存儲也要是
  115），已經在媒體庫裡的資料夾對不上，預覽時它只說「整理任务处理失败」。已經在它的媒體庫目錄（存儲是 115）裡的，
  留在現在的分類資料夾（和「同一層」一樣）；不在任何媒體庫目錄裡的（例如下載目錄）才讓它自己挑
  （先問 /transfer/manual/target-path 挑不挑得出來），放在媒體庫目錄底下。
- MoviePilot 沒有擋「新位置和原本一樣」，也不知道同步目錄在哪，所以 Mi302 自己擋：已經照格式命名的檔案、會把同步目錄裡
  的檔案搬出同步目錄的，那幾個檔案不送；覆蓋模式是「保留最新」時，在同一個資料夾裡改名的也不送（它會先刪掉同一集的
  其他版本，連來源檔案一起刪）。它的預覽也不看目標是不是已經有同名檔案：Mi302 到 115 上看，覆蓋模式是「不覆蓋」時
  那幾個不送（它會失敗「媒体库存在同名文件」，多半是重複的檔案），會覆蓋的只提醒。
  一個資料夾裡有不送的檔案時，改成只送其他檔案（一個一個送）。
- 執行：MoviePilot 有成功整理過的紀錄時，和它的網頁一樣帶 reorganize（清掉舊紀錄重新整理）；不帶的話它會當成
  「已整理過」跳過，預覽卻看不出來。
執行、清掉搬空的舊資料夾、之後的增量同步、刪除沿用 reorganize.Reorganizer。

停止：檢查（stop_check）問完手上這幾個就停，還沒開始問的 future 取消；網頁的「刪除勾選的」（delete_many_in_background）
在背景一個一個呼叫 delete，兩個之間隔 DELETE_PACE 秒乘熔斷的 slowdown（每個都要問 115 資料夾還在不在），
stop_delete 做完手上這一個就停；清單上找不到、刪不掉的記進 deleting.errors，其他照刪。

全部整理有兩個入口，共用 _start_batch（呼叫的人拿著 _starting：看能不能開始、拿整理的鎖、建 BatchJob、開背景執行緒；
背景執行緒不拿 _starting，在鎖裡開沒關係）：網頁的 organize_all（清單上符合的加上釘選的，套「先不整理」和影片數上限），和轉存分享（share115）用的
organize_units_in_background（只整理給的這幾個釘選的 Unit，已經不在釘選清單上的略過，不套「先不整理」和影片數上限；
開始不了不丟錯，記日誌、回傳 None）。
釘選清單（_pinned）在 _starting 裡整個換一份新的、不就地改：轉存分享在背景執行緒釘上來時，網頁讀清單、全部整理
取清單都不會碰上改到一半的 dict。

## embyserver/share115.py

轉存 115 分享：讀出別人分享的內容，轉存到使用者指定的 115 資料夾底下（每個分享一個暫存子資料夾），加進「整理 115 網盤」；
選了「整理到」的再交給全部整理，在背景請 MoviePilot 整理。分享出來的命名五花八門，所以一定經過 MoviePilot，不直接轉存進媒體庫。

用的都是 115 網頁版沒有文件的 webapi，都走 P115Service._webapi_get／_webapi_post（要 cookie；限流、登入失效照樣熔斷；
state 假時丟 P115Error，訊息裡有 115 的 error 原文，照實顯示給使用者），每一步之前先 breaker.check()：
- GET /share/snap（share_code、receive_code、cid=0、offset、limit）：錯誤情況實測過（不存在的分享是 HTTP 200、state 假、
  errno 4100026）。成功時的欄位照 p115client、OpenList，**沒實測**：data.shareinfo 的 share_title、share_state（1 正常）、
  forbid_reason、file_size，data.count，data.list[]（有 fid 的是檔案，沒有的是資料夾、id 在 cid；名稱 n、大小 s）。
  缺欄位、型別不對都當成沒有；share_state 不是 1 只提醒、不擋（猜錯的話還能轉存看看，真的不行 115 會回錯誤）。
- POST /files/add（pid、cname）：**沒實測**。在 P115Service.make_dir（秒傳也用）：新資料夾的 id 找回應的 cid、file_id
  （也看 data 裡）；都沒有就照路徑用 files/getid 查一次。
- POST /share/receive（share_code、receive_code、file_id 逗號分隔、cid）：**沒實測**。
- GET /category/get（cid、aid=1）：實測過，count 是字串（底下含子資料夾的檔案數）；size 是格式化過的字串，不用。
  讀不到、沒有 count 都當成讀不到。

流程：
- read：一行一個連結（parse_links：網址的 /s/分享碼，訪問碼取 password= 或同一行「訪問碼／提取碼／密碼」後面的 4 個英數字，
  簡繁都認）。逐一 snap，分享之間隔 PACE 秒乘熔斷的 slowdown；最上層超過一頁用 offset 翻頁，最多 SNAP_MAX 項。
  限流、登入失效整批停下（丟 ShareError），其他錯誤寫在那個分享的 error。
- start：要 cookie；「存到」不能是根目錄、要已經存在（dir_id，不自動建立）；target 是 path（target_path 不能是根目錄，
  要設定好 MoviePilot）或空的（先不整理）；熔斷中不開始。在 _starting 鎖裡建 ShareJob 再開背景執行緒。ShareJob 每個分享的
  鍵一開始就建好，之後只改值：status() 用 asdict 複製時背景執行緒正在改，加新鍵會出錯。
- _run：一個分享一個分享做，之間隔 PACE 秒乘 slowdown，看停止旗標和熔斷（熔斷了後面的標 skipped、寫原因）：
  1. 建暫存子資料夾：分享標題去掉 115 不收的字元和控制字元、頭尾空白和點，最多 NAME_MAX 字（folder_name）；
     建不了（多半是同名的已經有了）改叫「名稱 (分享碼)」再建一次。限流不重試。
  2. 轉存勾的項目到暫存子資料夾。115 回錯誤就這個分享 failed，訊息照原文；建好的子資料夾留著（轉存不刪任何東西）。
  3. 等 115 轉存完：115 收到請求就回成功，實際在背景複製，大的分享要一陣子；沒做完就交給 MoviePilot 會只整理到一部分。
     每 POLL 秒列一次暫存資料夾，最上層的項目數到了勾的數量（新建的資料夾本來是空的，看數量就好，不比對名稱：
     115 可能改寫名稱）；之後隔 SETTLE 秒讀兩次 category/get 的 count，一樣才算完（讀不到 count 就多等那一次算完）。
     最多 WAIT_MAX 秒，超過就這個分享 failed，寫明檔案在哪、等 115 做完到瀏覽 115 加進整理。
  4. 加進整理：Organizer.folder_unit（列一次目錄、問 MoviePilot 叫什麼，釘在清單最上面），記下 unit_id。
  5. 都做完之後（_organize）：已經被擠出釘選清單（MAX_PINNED，一次轉存超過 20 個時前面的會被擠掉）的寫明檔案在哪；
     target 是 path 的交給 Organizer.organize_units_in_background(…, "path", target_path, cleanup=True)，開始了標 done，
     開始不了（已經在全部整理、刪除、檢查、整理的鎖被拿走）標 pinned 並說明。按了停止、程式要結束、熔斷時不交出去。
     cleanup=True：資料夾 Unit 的 cleanup_folders 是它自己，整理完搬空的暫存子資料夾移到 115 回收站，還有影片的不動。
- 停止：cancel（網頁的停止）設 job.stopping，只在兩個分享之間看：手上這一個照樣等 115 做完、加進整理（不然轉存一半的
  沒人管）。等 115 的時候用 workers.stop.wait，只有程式要結束才提早醒來，這時那個分享 failed，訊息寫檔案會在哪。
- 「整理到」沒有「照 MoviePilot 的目錄設定」（auto）：暫存資料夾不在任何下載目錄或媒體庫目錄裡，Organizer._target 找不到
  包含它的 115 媒體庫目錄，MoviePilot 的 transfer_target 也只認下載目錄，一定整理不了。網頁的選單是
  GET /web/api/moviepilot/library-dirs（MoviePilot.u115_library_dirs：存儲是 115 的媒體庫目錄）加上自己填的 115 資料夾。
- 存到同步目錄裡的（job.in_sync）：整理之前增量同步會先替原始檔名產生 strm，網頁提醒改用同步目錄外的資料夾。
- 轉存本身不拿整理的鎖，全部整理、刪除進行中照樣轉存、加進清單，只是最後交不出去。

## embyserver/aliyun.py

阿里雲盤開放平台（openapi.alipan.com），給「從阿里雲盤秒傳到 115」用。照 OpenList 的 aliyundrive_open 驅動（網頁版的
aliyundrive 驅動 OpenList 已經標成棄用，要 secp256k1 簽章，不用）。錯誤格式實測過（{code, message, requestId}），
**成功時的欄位都沒實測**，一律防禦式解析，錯誤照「code：message」原文顯示。

- 登入：使用者貼 refresh token，存在資料庫 meta（aliyun_refresh_token），不寫進設定檔。換 access token 兩種：
  設定裡 client_id、client_secret 都有就 POST /oauth/access_token；沒有就 GET 設定的 online_api（預設 OpenList 的
  https://api.oplist.org/alicloud/renewapi，參數 refresh_ui、server_use、driver_txt=alicloud_qr），**會把 refresh token
  送給那個服務**（網頁和 Wiki 都寫明；refresh_ui 在 logs.SECRET_RE 裡遮掉）。回來的 refresh token 會換新（舊的可能失效），
  每次都存回資料庫。access token 只在記憶體，記到期時間（沒給 expires_in 當 2 小時），提早 5 分鐘換。
- 換 token 在 _token_lock 裡，同時只換一次：_token(stale) 只在目前的 token 還是剛被說過期的那個時才換，兩個執行緒同時碰到
  過期不會換兩次。登入、登出也拿這把鎖。登入失敗時換回原本的 refresh token（原本沒登入就是清掉）。
- 請求：Authorization: Bearer，POST JSON。回 code 是 AccessTokenInvalid、AccessTokenExpired、I400JD 時換一次 token 再試一次；
  其他 code 丟 AliyunError。頻率限制照官方（OpenList 的註記）：列目錄每秒 4 次、取下載網址每秒 1 次、其他每秒 15 次，
  三個 _Pace（兩次之間至少隔 0.26、1.1、0.07 秒，先在鎖裡排好時間再在鎖外等）。
- getDriveInfo（user_id、name、resource_drive_id、default_drive_id）快取到換帳號；網頁上的路徑最上層是兩個虛擬資料夾
  「資源庫」（resource_drive_id）、「備份盤」（default_drive_id），帳號有的才列。
- openFile/list：items 的 file_id、name、type（folder／file）、size、content_hash（content_hash_name 是 sha1，或沒給時
  看是不是 40 位十六進位）；next_marker 空的就沒有下一頁，同一個 marker 又出現也停。
- 路徑解析一層一層列目錄找名稱（不用 get_by_path，沒實測過）；walk 是廣度優先，湊到 limit 支檔案就停，停止旗標在兩個
  資料夾之間看。
- 讀一段（read_range）：getDownloadUrl（expire_sec 900）拿到的網址加 Range，要 206 而且長度剛好（從 0 讀到最後一個位元組時
  200 也收）；用 stream 先看狀態再讀，伺服器不理 Range 時不會把整個檔案讀進記憶體。stream 不經過 GuardedClient.request，
  網路錯誤自己轉成 AliyunError。

## embyserver/rapid115.py

從阿里雲盤秒傳到 115：阿里雲盤的檔案清單直接給 SHA1，115 有同一個檔案就秒傳過來（不經過這台機器）；115 沒有的**不真的上傳**，
列出來。秒傳完的資料夾加進「整理 115 網盤」，選了「整理到」就交給 Organizer.organize_units_in_background（和轉存分享一樣）。

115 的上傳初始化（POST https://uplb.115.com/4.0/initupload.php）沒有文件，照 OpenList 的 drivers/115/util.go、p115client：
- 請求：p115cipher.make_upload_payload(payload) 給 params（k_ec）和加密的 data；它會在傳進去的 dict 加 t、sig、token，
  所以每次送都給它一份新的。User-Agent 一定要是「Mozilla/5.0 115Browser/<版本>」、payload 的 appversion 要是同一個版本，
  不然回 status 4「请升级到最新版本」（實測）；版本號讀 https://appversion.115.com/1/web/1.0/api/chrome 的
  data.win.version_code（實測），快取 6 小時，讀不到用上次的，再不行用 APPVER_FALLBACK。碰到 status 4 而且訊息有「升级」
  就不用快取重讀一次再送。userid、userkey 讀 https://proapi.115.com/app/uploadinfo（實測），快取 1 小時、換 cookie 就作廢；
  size_limit 是單檔上限（0 或沒有就不檢查）。
- 回應：ecdh_aes_decrypt（AES 再 lz4）解開是 JSON；解不開再當成一般 JSON。status 1 = 115 沒有這個檔案、要真的上傳（實測，
  這一步不會建立檔案）；**status 7（二次驗證）和 status 2（秒傳成功、有 pickcode）沒實測**：7 時 sign_check 是「起-迄」
  （迄含在內）、sign_key；讀原檔那一段算 SHA1（大寫十六進位）當 sign_val，帶 sign_key 再送一次。115 對秒傳有時限，
  拖太久會回 sig invalid，所以讀完馬上送、中間不等。欄位都先看最上層，沒有再看 data 裡。
- HTTP 405／429 照其他 115 請求一樣熔斷、丟 P115Throttled；state 假而且是登入失效、限流的寫法也熔斷。
- 測試裡的假 115 照真的解開請求（AES）、照真的加密回應（lz4 只放原文區塊），所以加解密、標頭、params 都有測到；
  只有真的 115 的回應內容沒驗證過。

整批（_run，背景執行緒）：
1. 列來源（資料夾遞迴，或一支檔案），最多 MAX_FILES 支，超過就不做；讀取（read）時列過、10 分鐘內開始的直接用那份清單。
   media_only 時只留影片（VIDEO_EXTS）和字幕（SUBTITLE_EXTS），其他的算 ignored。
2. 在「存到」底下建資料夾（來源名稱，一支檔案時去掉副檔名；同名就加「 (2)」…，先列一次挑沒用過的），子資料夾照相對路徑
   一層一層建（記在 dirs 不重建；去掉 115 不收的字元之後撞名就用已經有的那個）。
3. 一支一支：沒有 SHA1、超過 115 單檔上限的記 skipped；其他的秒傳，需要二次驗證時才向阿里雲盤取下載網址（同一支只取一次）
   讀那一段。每個 115 請求（建資料夾、每一支的上傳初始化）之前看熔斷、和上一次至少隔 PACE 秒乘 slowdown（同一支的二次驗證
   緊接著送，不等）。AliyunError、P115Error 記在那一支繼續；P115Throttled 整批停下，job.error 寫原因、note 寫秒傳好的在哪，
   不加進整理（那要列 115 的目錄）。
4. 做完：一支都沒成功 → 剛建的資料夾（含子資料夾）列一遍確認沒有檔案才移到 115 回收站，deletelog 記成 rapid；有成功的 →
   folder_unit 加進「整理 115 網盤」，target 是 path 而且沒按停止就 organize_units_in_background，開始不了在 note 說明。
   程式要結束時不加進整理，note 寫檔案在哪。
- 停止：cancel 設 job.stopping，在兩支之間、列阿里雲盤的兩個資料夾之間看；做完手上這一支就停，秒傳好的加進整理但不交給
  MoviePilot。等的地方用 workers.stop.wait，程式要結束才提早醒來。
- results 每一支記 path、size、state、message（最多 MAX_RESULTS 筆，數量照算）；網頁只列沒成功的前 200 筆。

## embyserver/player_delete.py

管理員從播放器或管理網頁刪除 115 原檔。server.allow_player_delete 預設關閉，只管播放器。兩者都不能用 API 金鑰。查詢項目時，
selections 依照同步任務的本機路徑和 p115_index 分批查 CanDelete，不連 115。電影和單集卡片展開全部版本，
劇和季直接按 series_id 或 season_id 取所有單集檔。明確指定 MediaSourceId 或 versionIds 時只核對選中的檔案。
整批按 115 檔案 id 去重，同時選一季和其中一集也只刪一次。
每支影片都必須有唯一對照。DeleteInfo 和實際刪除各自用 cookie 重新列原目錄，核對檔案 id、檔名和 strm 的 pickcode。

Reorganizer._delete_verified 在整理和同步的鎖內核對全部影片，再按 DELETE_BATCH 分批送出。每批都等 115 確認後才記錄來源 player 或 library、
移除本機 strm 和同名中繼資料。Scanner.remove_deleted 只移除這批影片和因此變空的季、劇，
避免刪掉最後一支時一般掃描把空目錄當成離線。清理影片目錄時再核對目錄 id 和內容，
從季往上最多清到劇，遇到其他檔案、子目錄或無法核對就保留。

## embyserver/reorganize.py

整理的執行和刪除（「整理 115 網盤」預覽過的交給這裡執行），以及集數定位模板的小工具。

- 執行（execute_in_background）：照一個或幾個預覽代碼送 MoviePilot 整理（每一批是一個資料夾或幾個檔案），
  結果照它回的每個檔案記；完成後刪掉本機寫著 -1 的舊 nfo（免得同步時它跟著 strm 搬到新名字），
  沒有影片留下的來源資料夾移到 115 回收站（cleanup，先確認資料夾 id 還在原本的路徑），再跑增量同步。
  cancel（網頁的停止）設 job.stopping：送出去的這一批做完，後面的不送，外掛改名的工作請它停，也不清舊資料夾；
  全部整理（organize115）每個資料夾用自己的 ReorgJob，停止看的是它的 BatchJob。
- 刪除：劇的任何一集（delete_episodes）、整部劇（delete_series）、一個資料夾或檔案（delete_item），
  都是送進 115 回收站（可以還原），本機 strm、nfo 和媒體庫跟著拿掉。
- 集數定位（episode_template）：MoviePilot 推薦不出來時的備用，依 Mi302 在檔名裡找到集號的位置產生模板
  （「10.潘玮柏…」是 {ep}.{a}、「03-比赛…」是 {ep}-{a}）。

## embyserver/moviepilot.py

刮削交給 MoviePilot：把需要刮削的 strm 路徑送到 MoviePilot 的刮削 API。

MoviePilot 的 POST /api/v1/media/scrape/local 會依路徑辨識影片、到 TMDB 等來源查資料，
在同一個資料夾寫入 nfo 與圖片；Mi302 之後重新掃描就讀得到。兩邊必須看得到同一批檔案，
路徑不同時用 path_mappings 轉換。

認證（_request／_send）：API 令牌只放 X-API-KEY 標頭（V3 每個端點都認，令牌不進網址、不留在存取日誌）；被拒（401／403）時
帶 ?token= 再送一次給只認查詢參數的舊端點，還是被拒而且有帳號密碼才登入（POST /api/v1/login/access-token），之後用登入的
token。登入失敗的 MoviePilotError 帶狀態碼，整批的工作（檢查缺集、取消訂閱）看到 401／403 就停。

Mi302 整理助手外掛（rename_plugin_ready）：GET /status 的 features 有 names 才請它算名字；1.2.0 起 self_test 列出這版 MoviePilot
少了的內部函式（外掛的 naming.INTERNALS），少了東西時它自己不列 names，Mi302 記在 plugin_problems，預覽說明寫原因。

送出的單位：
- 電影：strm 檔本身（MoviePilot 會寫 nfo 和同資料夾的海報）。
- 劇集：整部劇還沒有 tvshow.nfo 時送劇集資料夾（一次處理劇、季、集）；
  已經刮削過的劇只送新的那幾集。
已經有 nfo 的項目不送，避免覆蓋 115 上帶下來或之前刮好的資料；手動刮削時，有 nfo 卻沒有劇照的集也會再送。

加快速度：同時送好幾項（MoviePilot 的刮削 API 是同步的，一項要等 TMDB 搜尋、取資料、下載圖片）；
已經刮削過的劇，送單集時直接帶上 tmdbid，MoviePilot 不必再用檔名搜尋 TMDB。
MoviePilot 說完成之後再看一次有沒有真的寫出 nfo、劇照：認不出集數時它也會回報完成。

補全缺集：先向 MoviePilot 查 TMDB 上每一季的集和播出日期（GET /api/v1/tmdb/{tmdbid}/{季}），
對照媒體庫裡的集號，只替真的缺集的季建訂閱（POST /api/v1/subscribe/），再請它立刻搜尋
（POST /api/v1/subscribe/search/{訂閱 id}）。MoviePilot V3 建訂閱時不檢查媒體庫、不保證馬上搜尋，
所以這兩步 Mi302 自己做。V3 的這些 API（和整理用的）都接受 API 令牌；舊版（V2）只接受帳號登入，被拒時錯誤訊息會說要填帳號密碼。

查到的 TMDB 集和播出日期記在資料表 tmdb_seasons（TMDB_FRESH_SECONDS 以內查過的不再問）。清單（library_series）用它和
媒體庫裡的集號當場算每一季缺哪幾集（season_missing，和補全同一套判斷）；沒有空洞的季也可能缺前面、後面幾集，
只看集號的空洞看不出來。「檢查缺集」（fill 的 check=True）只查、只記，不建訂閱。
TMDB 上沒有的季（媒體庫的季號和 TMDB 對不上）：MoviePilot 對不存在的季也回成功和空清單，建訂閱時又查不到總集數而拒絕
（「未获取到第 N 季的总集数」）。空清單也可能是 TMDB 暫時出錯，所以再查一次這部劇有哪幾季（_season_absent，
GET /api/v1/tmdb/seasons/{tmdbid}），確定沒有才在 tmdb_seasons 記成空的 {}；tmdb_episodes 回傳 {}，補全、檢查都不建訂閱、
記一筆 absent。連不上、出錯（tmdb_episodes 回傳 None）時照舊交給 MoviePilot 判斷。

清單把每一部劇分成互不重疊的狀態，網頁照這個分頁（照「接下來要做什麼」）：missing 缺集又還沒交給 MoviePilot（要補）、
pending 缺集的季 MoviePilot 都在處理（等它下載、入庫）、unchecked 還有季沒對照、mismatch 都對照過了但有季在 TMDB 上不存在
（要先整理季號；還有季沒對照的先算 unchecked，檢查完還對不上才是 mismatch）、notmdb 沒有 tmdbid、complete 齊全、excluded 標了不補。
MoviePilot 在處理的季有兩種。還訂閱著的：讀它的訂閱清單（known_subscriptions）；新版不回 tmdbid，改成 media_source 加
media_id（_sub_tmdbid）。已送下載的：它找到資源、交給下載器就把訂閱記成完成、移到訂閱歷史，集還在下載、還沒入庫，
只看訂閱清單會以為沒人在處理、又訂閱一次；所以另外讀訂閱歷史（sent_seasons，GET /api/v1/subscribe/history/电视剧），
SENT_GRACE_SECONDS（3 天）以內完成的算已送下載，超過還沒入庫就回到 missing。那之後才播出的集不算（sent_covers）。
兩個都記 SUBS_CACHE_SECONDS 秒，補全、取消訂閱做完時清掉；讀不到時缺集的都算 missing。fill 自己也讀這兩個，
已經在處理的季不重複訂閱（全量同步後自動補全也一樣）；force=True（網頁的「再補一次」）照樣送。

清單的篩選（q 搜尋、year 年份、library 媒體庫）在算狀態之前套用，stats（各狀態幾部）是篩選後、不看分頁的數字；
POST /web/api/moviepilot/fill 帶同一組篩選加 view 時用同一個 library_series 挑劇，所以畫面上篩出哪些，
「補全這 N 部」「檢查這 N 部」就只處理哪些。重複檔案的刪除（dupes.plan 的 query）、整理 115 網盤的全部整理
（organize115 的 q、kind、root）也是同一個原則：批次操作的範圍等於目前清單的篩選。

取消所有訂閱（unsubscribe_all）：列出 MoviePilot 的訂閱（GET /api/v1/subscribe/）一個一個刪（DELETE /api/v1/subscribe/{id}），
和補全共用一把鎖。清單可能分頁，所以刪完一輪再列一次，直到沒有還沒試過的；刪不掉的記下來、不重試。
每一輪刪之前先把列出來的訂閱存進 meta（mp_unsubscribed，留最近 UNSUBSCRIBED_KEEP 次），取消錯了可以照它重建。

## embyserver/qbittorrent.py

qBittorrent：下載中的種子太久沒速度就刪掉，排在後面的接著開始。

用 WebUI API（/api/v2/…）。共用一個 httpx.Client，登入後的 cookie 存在裡面（qBittorrent 5.x 的 cookie 名稱不一定是 SID，
不自己拼）；網址或帳號密碼改了就換一個新的。請求被拒（403 = 沒登入或登入過期）時登入一次（POST /api/v2/auth/login）再送；
本機略過驗證的 qBittorrent 從來不會走到登入。登入失敗太多次 qBittorrent 會封鎖 IP（登入回 403），訊息分開講；
所以帳密不對時記下那組（網址, 帳號, 密碼），LOGIN_RETRY（30 分鐘）內不再登入，免得每 5 分鐘撞一次把 IP 撞到被封
（MoviePilot 從同一台連的話會一起被擋），改了帳密馬上再試。用主機名稱連被 Host 標頭驗證擋下是 401，提示改用 IP。

判斷沒速度（_track）：Mi302 自己記每個下載中種子的 (從什麼時候開始沒速度, 那時的 downloaded)，只在記憶體；
時間用 time.monotonic（_clock），時間被校正也不會多算，寫進紀錄、給網頁看的另外用 time.time()。
只看 DOWNLOADING 的狀態、progress < 1；不是下載中的（排隊、暫停、校驗、搬檔案、做種）不記，之後再開始下載時從頭算。
不用 qBittorrent 的 last_activity：排隊排了三天才輪到的種子，last_activity 也是三天前，一開始下載就會被當成三天沒速度。
從那時起下載的 bytes 超過 stalled_speed × 經過的秒數就算有速度、從現在重新算；downloaded 變小（重新校驗）也從頭算。
stalled_speed 是 0 時就是「完全沒下載到東西」。連不上 qBittorrent，或離上次讀到清單超過 CHECK_EVERY × 3（剛打開、
只是手動看一次、機器睡過），中間有沒有速度不知道，全部從頭算，免得一連上就刪。

no_seeds_only 時還要做種數（_seeds：tracker 回報的 num_complete 和連上的 num_seeds 取大的，沒回報的 -1 當成 0）是 0 才刪，
有人做種的只列出來等，計時照算。刪除（_remove）：沒速度滿 stalled_minutes 的一次刪掉（POST /api/v2/torrents/delete，deleteFiles 照 delete_files），
每個記一行日誌，紀錄存 meta 的 qb_removed（新的在前，留 REMOVED_KEEP 筆），網頁的「最近刪掉的」讀它；
寫不進去只記日誌，種子已經刪了，不能讓這一輪當成失敗。上一輪的結果是 CheckResult（網頁的 status 讀它）。
接著開始（_start_next）：刪幾個就挑排在後面的幾個（強制開始的 forcedDL 不佔佇列名額，刪了不會空出位子，不算；
WAITING 狀態、沒下載完，照佇列位置 priority，沒開佇列時 priority 是 0 或 -1，照 added_on）。queuedDL 的 qBittorrent 空出名額自己會開始，不必叫；停下來的（stoppedDL，5.0 以前 pausedDL）
POST /api/v2/torrents/start，回 404 就是 5.0 以前，改叫 resume。

隨時要有幾個在下載（keep_active > 0 時，_enforce 的後半）：有速度的（_moving：這一刻 dlspeed 超過門檻，或上一輪就看過、這一輪 _track 剛把計時歸零）
加上剛強制開始、還在等的不夠 keep_active 個，就照佇列順序挑排隊的強制開始（POST /api/v2/torrents/setForceStart value=true，
不受 qBittorrent 的佇列上限限制），記在 _forced；排隊的用完就不開。過了 force_seconds 還沒下載到東西（_judge_forced）：
tracker 有正常回應（GET /api/v2/torrents/trackers 的 status 2，DHT 這些 ** 開頭的不算）才算種子有問題、刪掉（rule=forced）；
tracker 沒回應是 tracker 或網路的問題、no_seeds_only 時還有人做種的，取消強制（value=false，回到佇列）、記在 _tried，
RETRY_AFTER（1 小時）內不再試它，免得 tracker 一斷就把整條佇列刪光。有速度了就從 _forced 拿掉，之後照一般的規則看。
背景迴圈剛強制開始了種子時，過 force_seconds 就回來看，不等 5 分鐘。

同一套規則的 MoviePilot V3 外掛：moviepilot-plugin/plugins.v3/mi302torrentcleaner/。keeper.py 是純邏輯（Keeper.check(client)，
client 要有 torrents／delete／start／set_force／tracker_working），__init__.py 接 MoviePilot 的下載器（DownloaderHelper 的
qBittorrent 服務，instance.qbc 是 qbittorrent-api 的 Client）、設定表單、排程（get_service 的 interval）、強制開始後的
threading.Timer、刪除紀錄（save_data 的 removed）和詳情頁。改規則時這裡和 keeper.py 要一起改，tests/test_qbittorrent.py 各有一個測試。

定時：開了 remove_stalled 才每 CHECK_EVERY（5 分鐘）看一次；設定改了（after_change）wake() 馬上看一次。網頁的「現在看一次」
直接呼叫 check()，沒開自動刪除時只記、只列，不刪。check 用一把鎖，一次一輪；程式結束時等手上這一輪做完。

## embyserver/intro.py

單集的片頭和片尾各自用同一套優先順序。手動設定（intro_manual）優先，其次是播放行為（intro_obs），
再來是影片旁 X-mediainfo.json 匯入 media_info 的章節，最後才用 intro_online 的線上快取。
manual 直接給指定的值，none 拿掉該種標記，auto 恢復自動判斷。server.intro_skip 是總開關，關掉後不學、不查也不送單集標記。
dto 在輸出前先拿掉單集原有的 IntroStart、IntroEnd、CreditsStart，再加入 marks_for 解析的結果。
一般章節和電影原有的章節保留。列表用 Prefetch.load_extras 整頁查好旁檔、同季紀錄、設定和線上快取。
同一集的播放回報、學習紀錄、線上查詢和快取都用主項目 id。匯入的片頭、片尾各自依畫質順序取第一個有效標記，
舊版本連結也能使用。學習或回傳片尾標記時，若該檔案沒有片長，可使用同組已知的片長。
首次合併或刪除主版本時，各使用者的片頭、片尾分別保留最新紀錄，線上命中優先於查無資料。

不碰 115、不讀影片：Mi302 本來就會收到播放器的進度回報（每幾秒一次的位置），從裡面看得出
「在開頭跳過了一段」和「片尾停下來、切下一集」。做法參考 Emby 神醫助手的「片頭探測 ‐ 播放行為」。

- 片頭：開頭 10 分鐘內（短的集是前 25%），位置往前跳了 15 秒到 3 分鐘、而且跳得比實際經過的時間多很多
  （不是倍速播放），就記下「從哪跳到哪」。只看跳的那一下，之後怎麼播不管。
  同一季的其他集沒有自己的紀錄時，套用這一季所有紀錄的中位數。
- 片尾：最後 5 分鐘（短的集是最後 25%）裡停下（切下一集、關掉）但沒播完，或往前跳了 60 秒以上、跳到結尾，
  記下位置；同一季套用「距離結尾多久」的中位數。
- 每個使用者對每一集只留最後一次紀錄，多人多集時取中位數，偶爾亂跳不會蓋掉。

也可以在網頁上手動設定某一季的片頭、片尾（或標成這一季沒有）；設了的部分不用學到的值，學的紀錄照留，
改回「自動」就恢復。

給播放器的格式（三種都給，播放器認哪種用哪種）：
- Emby：項目的 Chapters 裡加 MarkerType 為 IntroStart／IntroEnd／CreditsStart 的章節。
- Jellyfin Intro Skipper 外掛：GET /Episode/{id}/IntroTimestamps（/v1）、/Episode/{id}/Timestamps。
- Jellyfin 10.10 的媒體片段：GET /MediaSegments/{id}。

## embyserver/intro_online.py

intro_online.enabled 預設關閉。開啟後，單集詳情、PlaybackInfo、IntroTimestamps、Timestamps 和 MediaSegments
在沒有手動設定、學習結果、匯入標記或有效快取時才排隊。列表和掃描不會觸發。佇列最多 64 集，同一集只排一次，
請求立即使用現有資料，線上結果下次才看得到。關掉線上庫時不使用線上快取，重開後可再用。

依序查 [TheIntroDB](https://theintrodb.org/docs)、[IntroDB](https://api.introdb.app/) 和 [SkipDB](https://skipdb.tv/docs)，
第一個有可用片頭或片尾的來源就結束。三者都送季集號。第一家用劇的 Tmdb，加上毫秒片長，另兩家用劇的 Imdb，
最後一家另送秒數片長。缺編號時略過對應的來源，片長不明就省略片長。theintrodb_key、introdb_key 和 skipdb_key
各自選填，有填才帶 Bearer。intro_online.proxy 留空直連。

命中將時間點轉為 ticks 長期保存。查無資料記 miss_until，七天後再查。限流、拒絕存取、連線失敗不當成查無資料。
每個來源分開冷卻，依 Retry-After、X-RateLimit-Reset 和 X-UsageLimit-Reset 判斷恢復時間，重啟後重算。
GET /web/api/intro/status 的 online 有 enabled、cached（命中集數）、queue（含執行中）、cooldowns（來源名稱對應 Unix 秒）、
last_error。POST /web/api/intro/clear 接受 season_id 或 all=true，另給 include_online=true 才一起清除命中與未命中快取。
removed 是刪除的總筆數。掃描刪除項目後，intro.prune 一併清掉沒有對應項目的三種紀錄。

## embyserver/notify.py、routes/web/notify.py

telegram.enabled 預設關閉。bot_token 和 chat_id 都填好才能傳送。telegram.proxy 留空時沿用 server.update_proxy，
兩者都空就直連。網頁讀取設定時，已儲存的 bot_token、線上庫金鑰和這兩處含帳密的代理會顯示為 `********`，回傳遮罩或省略欄位會保留原值，
送空字串才清除。兩組設定都能立即套用。日誌會遮住 Bot API 網址裡的令牌和 Bearer 金鑰。

- notify_alerts 預設開啟。115 首次進入限流、Cookie 失效、開放平台續期確認授權失效才通知。
  大量刪除比對同一任務前後的待確認路徑集合（即 HeldDeletes.id 的內容），清單不變不再通知。
- notify_added 預設開啟。app._after_sync 等掃描和 MoviePilot 刮削完成後才排入新檔清單，用本機路徑查已入庫的項目。
  電影合併版本後每部一則，劇集每部劇一則，按季合併連續集號。added_favorites_only 預設關閉，
  開啟時只通知有任一使用者收藏整部劇的新集，電影照常。優先上傳本機海報、背景圖或縮圖，劇沒有圖也會找單集劇照。
  sendPhoto 的說明文字先截到 1024 字再跳脫 HTML，無圖或上傳失敗改用 sendMessage。
  同一批新片依 [Telegram 發送限制](https://core.telegram.org/bots/faq#my-bot-is-hitting-limits-how-do-i-avoid-this)
  間隔一秒傳送，負數 Chat ID 的群組間隔三秒。
- notify_sync_summary 預設關閉。同步有新檔或錯誤才發摘要，列出新增、移除和錯誤數。

通知用獨立佇列（最多 128 筆工作，一份入庫清單算一筆）。通知和線上片頭片尾各由一個 WorkQueue 依序處理，
有工作才開執行緒，清空後退出。關機時 stop_workers 會停止排隊並等待執行中的工作，未傳送的工作不寫入資料庫。
傳送失敗記警告，不影響同步或播放。

管理員可用 GET /web/api/notify/status 查看 enabled、configured、queue、sent、failed、last_sent_at（Unix 秒或 null）、
last_error。統計從啟動開始，含測試訊息。POST /web/api/notify/test 立即傳一則測試訊息，即使通知尚未開啟也可用。
JSON 可臨時指定 bot_token、chat_id、proxy，未傳的沿用設定，不寫回。回傳布林值 ok 和文字 message。

## embyserver/updater.py

網頁上的「檢查更新」「更新到最新版」「重新啟動」。

程式資料夾是 git clone 下來的（install.sh 裝的都是），更新的做法和 install.sh update 一樣：
1. 檢查：git fetch 遠端的同一個分支，比較 HEAD 和 origin/分支，新的提交標題就是更新內容。
   啟動一分鐘後查一次，之後每 6 小時一次（server.update_check 關掉就只在網頁上按了才查）。
2. 更新：自己改過的程式檔備份成 local-changes-*.patch 再還原，切到 origin/分支；requirements.txt 有變就用
   目前這個 Python（.venv 裡的）安裝相依套件；再用新程式試著 import 一次。任何一步失敗就退回原本的版本、
   不重新啟動，網頁照常可用。
3. 重新啟動：請 uvicorn 停下（進行中的請求最多等 5 秒），__main__ 再用同一個指令 exec 自己。程序編號不變，
   systemd、launchd、背景執行都不用另外處理。

install.sh 本身管的東西（服務設定、ffprobe、Python 版本）網頁更新不會動，那些要在終端機執行 mi302 update。

連不上 GitHub 時（國內網路），server.update_proxy 是 git 和安裝相依套件用的代理（http:// 或 socks5://），
server.update_github_proxy 是 GitHub 加速網址（例如 https://ghfast.top/），下載時接在 GitHub 網址前面；
和 MoviePilot 的「網路代理」「GitHub 加速代理」一樣的用法。pip 鏡像照 install.sh 記在 .env 的 PIP_MIRROR。

## embyserver/routes/web/__init__.py

網頁管理介面 /web 和它用的管理 API，照分頁分成幾個檔案，這裡組成一個 router 給 app 用。

- diagnostics：設定體檢、115 用量與清除按劇選軌記憶
- setup：網頁本身、首次設定、設定、使用者、選資料夾、API 金鑰、日誌、備份、中文化
- scan：媒體庫掃描、批量新增媒體庫的建議
- library：依片名、媒體庫和類別查詢，預覽和刪除 115 影片
- intro：片頭片尾
- notify：Telegram 通知狀態與測試
- moviepilot：刮削、補全缺集
- organize：整理 115 網盤（整理、集號不對的劇、刪除）
- play_errors：播放失敗清單、忽略、重試與清除
- p115：瀏覽 115、回收站、重複檔案、媒體資訊、漏同步提醒
- server：版本、檢查更新、更新、重新啟動

## embyserver/diagnostics.py、routes/web/diagnostics.py

這組管理 API 都需要管理員登入。GET /web/api/diagnostics 只讀本機設定、登入和熔斷狀態、同步提醒、
ffprobe 路徑、通知與片頭片尾庫的錯誤、代理格式及 socksio 相依套件、未忽略的播放失敗。
已設定的 MoviePilot 和 qBittorrent 會標明尚未測試連線。POST /web/api/diagnostics/check 另外同時測試這兩個服務，
各等最多 8 秒。MoviePilot 查 reachable 與整理助手即時狀態，qBittorrent 用唯讀連線測試確認登入和版本，
不執行種子清理。兩種模式都不向 115 驗證登入，也不傳送 Telegram 訊息。

回傳 checked_at（Unix 秒）、online_probed、summary（ok、warn、error、off 各幾項）和 items。
每項含 id、name、status、summary、detail、action_href、action_label，文字交給 logs.redact 遮掉憑證。

## embyserver/routes/web/library.py

管理網頁的媒體庫清單和刪除。GET /web/api/library/items 分頁查電影和劇，/items/{series_id} 列出各季和集。
劇的 episodes 是去除副本後的集數。展開後 seasons[].episodes[] 每集有 id、name、index、deletable、reason。
多版本的單集和電影另附 versions 陣列，按播放順序列出 id、name、file、size、deletable、reason。
id 是字串形式的媒體庫項目編號，file 是本機檔名，size 是位元組數，未知時為 null。只有一個版本就省略 versions。
清單只查本機。任一版本無法刪除時，整張卡片的 deletable 為 false，仍可展開選取能刪除的檔案。
POST /delete/preview 以 ids 選整張卡片或劇、季，以 versionIds 選單檔。兩者可混用，同時選中整張卡片時以整張為準。
預覽到 115 核對選取的影片，回傳 paths、count、size 和 preview 代碼。
Reorganizer 只在記憶體保留最後一份成功的預覽，重啟會失效。POST /delete 用一次性的代碼啟動背景工作，
再核對整批檔案的 id、路徑和大小。與預覽不同就不刪。GET /delete 查進度，POST /delete/stop 要求停止，
已送給 115 的一批等回覆後才停，回報的影片數量和大小只計算 115 確認已移到回收站的部分。

## embyserver/routes/items.py、routes/playback.py

Scanner 讀取 NFO 的 tag、studio 和 mpaa，前兩者各以 JSON 陣列存到 items.tags 和 items.studios。
重新掃描後，項目會帶 Tags、TagItems、Studios 和已有的 OfficialRating。
Tags、Studios、OfficialRatings 篩選用逗號或直線分開，同欄符合任一值，跨欄都要符合，按完整名稱比對。

POST /Users/{user_id}/Items/{item_id}/HideFromResume 的 Hide 預設 true，查詢參數優先，也接受 JSON 布林值。
只改目前使用者的 user_data.hide_from_resume，回傳 UserData，保留續播點。Resume 與 Filters=IsResumable
都排除隱藏項目。送 Hide=false、重新開始播放或回報進度就解除隱藏。多版本沿用主項目的紀錄。

server.auto_mark_previous_watched 預設關閉。停止播放時，正季正集播到已知片長的 auto_mark_previous_ratio
（預設 0.5，可設 0.1 到 0.95）就將同一使用者、同一劇同季前面的正集補標為已看，只改 played。
目前這一集仍按原有的九成門檻判定。播放進度和補標放在同一筆交易。

## embyserver/versions.py

同一個媒體庫的電影用 TMDb 或 IMDb 編號分組，兩者都沒有時只合併同一資料夾裡正規化片名和年份相同的影片。
單集按媒體庫、劇、季號、集號和剪輯版分組。劇和季號必須已知，集號必須大於 0，特別篇第 0 季可合併。
分段檔（CD1、Part 2）和一檔多集（S01E01-E02、S01E01E02、E01-02）各自獨立。不同剪輯版分開計算。
版本名、分段和多集判斷、畫質判斷與 dupes 共用。Scanner 啟動時重建分組，掃描後更新掃過的劇及有變動的電影，
保留各檔案原有的 id，以 items.version_of 指向 id 最小的主項目。清單、搜尋、計數和分頁只算主項目，搜尋也比對其他版本的片名。
播放器 SearchTerm 和管理網頁媒體庫的 q 共用 title_filter。正整數會同時搜尋片名與主項目、其他版本的完整 Tmdb 編號。

每個使用者的觀看紀錄和收藏歸到主項目。合併時取最近的續播點和隱藏狀態，累加播放次數，保留看過和收藏。
刪掉主項目時在同一筆交易把紀錄交給留下的版本，再清除已不存在的項目資料。重新掃描時若影片編號改了就重新分組。

dto.media_files 整頁查齊各版本和媒體資訊。MediaSources 先按解析度，再按 Dolby Vision、HDR10+、HDR10／HDR／HLG、SDR
排列，接著依碼率和檔案大小由高到低，同分時 id 小的在前。播放器用 MediaSources[].Id 作為 MediaSourceId 選檔，
MediaSources[].ItemId 則是該檔案的媒體庫編號。從卡片播放未指定來源或來源已失效時選第一個，舊連結直指副本時仍只播該檔。
刪除時無效的來源回 409，未指定來源則刪整張卡片的全部版本。

/Items 和 /Shows/{series_id}/Episodes 明確指定 Ids 才列出副本。劇和季的集數、未看集數、接著看、續播、
整季或整劇標為看過、補標前集與 MoviePilot 缺集檢查只用主項目。probe_select 按實體檔案排探測工作，
/web/api/mediainfo/titles 的 movies、episodes 是待探測的電影檔和單集檔數，同一集的兩支檔案都缺資料時需探測兩次。

## embyserver/tracks.py

PlaybackInfo 和播放開始、進度、停止回報，只有帶入有效 AudioStreamIndex 或 SubtitleStreamIndex 時才更新
user_track_prefs。每位使用者每部劇一筆，只改這次選過的項目。依 MediaSourceId 找該版本，未指定時用排序第一的版本。
記錄語言、標題、編碼、字幕是否外掛與簡繁雙語標記，下一集即使軌號不同也能選。SubtitleStreamIndex=-1 代表關閉字幕，
下次不給 DefaultSubtitleStreamIndex，並取消所有字幕的 IsDefault。刪除帳號或掃描移除整部劇時一併清理記憶。

媒體資訊只在回傳給播放器的副本套用偏好，沒有匹配的音軌沿用 default_audio_index。電影和未記住字幕的劇集
依 server.preferred_zh_subtitle 選擇，auto 沿用原值，chs、cht、bilingual 分別偏好簡體、繁體和雙語。
詳情和 PlaybackInfo 會納入當前版本的外掛字幕，列表沿用不列資料夾的做法，Prefetch 依使用者批次讀取整頁的劇集偏好。
POST /web/api/tracks/clear 清除全部使用者的按劇記憶，回傳 removed 筆數。

## embyserver/subtitles.py

項目詳情和 PlaybackInfo 按每支影片的檔名列出本機文字字幕，包含同層、Subs 和 Subtitles 目錄下的 srt、ass、ssa、vtt。
清單不列目錄。內嵌軌號不動，外掛從 1000 起，避免首次播放時背景探測完成造成外掛軌號改變。同步搬移、刪除時也依相同檔名規則判斷歸屬。

/Videos 和 /Items 的字幕請求要登入。依項目、MediaSourceId 和軌號重新找字幕檔。原格式直接傳送；
指定其他格式或 StartPositionTicks 時，將文字轉為 UTF-8 後送給 ffmpeg，不讀影片。找不到 ffmpeg 時仍可下載原格式。
