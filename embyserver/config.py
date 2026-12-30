"""設定檔載入。"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import List, Optional

import yaml

log = logging.getLogger(__name__)


@dataclass
class LibraryConfig:
    name: str
    type: str  # movies | tvshows
    paths: List[str]


@dataclass
class UserConfig:
    name: str
    password: str = ""
    admin: bool = False


@dataclass
class PathRule:
    """strm 內容的前綴替換規則：命中 from 前綴時改寫為 to。設定檔和網頁上的鍵是 from／to。"""

    source: str
    target: str

    @classmethod
    def from_dict(cls, raw: dict) -> "PathRule":
        return cls(source=raw["from"], target=raw["to"])

    def to_dict(self) -> dict:
        return {"from": self.source, "to": self.target}


@dataclass
class RedirectConfig:
    path_rules: List[PathRule] = field(default_factory=list)
    # 302 前先跟隨一次重導向鏈，把最終網址直接交給播放器
    resolve_redirects: bool = False
    resolve_timeout: float = 10.0
    cache_ttl: int = 90
    # 串流和官方 Emby 一樣要求登入（4.7 起不分內外網都擋沒登入的串流請求）。已確認 Emby 系列、Kodi 把 token 放查詢參數，
    # Infuse 放 X-Emby-Authorization 標頭，兩種都認。某個播放器播不了時再關。
    require_auth: bool = True
    default_container: str = "mkv"


@dataclass
class StrmTask:
    remote: str  # 115 上的目錄路徑
    local: str  # 產生 strm 的本機資料夾


@dataclass
class P115StrmConfig:
    tasks: List[StrmTask] = field(default_factory=list)
    # strm 內容為 {base_url}/d/{pickcode}.mkv；留空時自動使用管理員開 /web/115 的網址
    base_url: str = ""
    include_name: bool = False  # 在網址後附上 ?/原檔名，方便人工辨識
    download_metadata: bool = True  # 一併下載 nfo、圖片、字幕
    delete_stale: bool = False  # 刪除 115 上已不存在的 strm
    min_size_mb: float = 0  # 小於此大小的影片不產生 strm（例如預告片）
    interval: int = 0  # 自動增量同步間隔（分鐘），0 表示不自動
    full_interval: int = 168  # 自動全量同步間隔（小時），預設每週一次查漏補缺；0 表示不自動
    request_delay: float = 0.2  # 每列一個目錄前的等待秒數，避免被 115 風控
    scan_after_sync: bool = True  # 同步完自動重新掃描媒體庫


@dataclass
class P115Config:
    # 可直接填 cookie，也可以之後在 /web/115 掃碼登入
    cookies: str = ""
    # 掃碼後綁定的 115 裝置類型；同類型的舊登入會被踢下線
    app: str = "alipaymini"
    timeout: float = 15.0
    # 進階：115 開放平台 AppID，只有自己在 open.115.com 申請到應用的人才需要
    open_app_id: str = ""
    strm: P115StrmConfig = field(default_factory=P115StrmConfig)


@dataclass
class MoviePilotConfig:
    """刮削交給 MoviePilot：Mi302 產生新的 strm 後，呼叫 MoviePilot 的刮削 API。"""

    url: str = ""  # MoviePilot 網址，例如 http://192.168.1.10:3000
    api_token: str = ""  # MoviePilot 設定 → 系統 → API 令牌
    # 舊版（V2）MoviePilot 有些 API 只接受登入後的 token，這時改用帳號密碼；V3 用 API 令牌就夠
    username: str = ""
    password: str = ""
    # Mi302 看到的路徑 → MoviePilot 看到的路徑（兩邊容器掛載點不同時才需要）
    path_mappings: List[PathRule] = field(default_factory=list)
    scrape_after_sync: bool = True  # 同步產生新 strm 後自動送去刮削
    fill_after_full_sync: bool = False  # 全量同步後把所有有 tmdbid 的劇送給 MoviePilot 訂閱，補齊缺集
    # 補全缺集：兩個新訂閱之間隔幾秒。每個新訂閱都會讓 MoviePilot 把所有站點搜一遍，一次建太多站點會被 Cloudflare 擋
    fill_interval: float = 60
    # 補全缺集：對照 TMDB 一季缺的集數超過這麼多就不建訂閱（例如只收了幾集的長篇動畫），0 = 不限
    fill_max_missing: int = 0
    # 整理 115 網盤：預覽時請 MoviePilot 的「Mi302 整理助手」外掛照它的規則算名字，資料夾結構已經對、只是名字不對的交給它直接改名
    # （要先在 MoviePilot 裝好、啟用；算名字要 1.1.0 起）
    rename_plugin: bool = True
    timeout: float = 300  # MoviePilot 刮削是同步完成才回應，一部片可能要幾十秒
    concurrency: int = 3  # 同時送幾項給 MoviePilot 刮削（1–8）；太多可能被 TMDB 限速


@dataclass
class QBittorrentConfig:
    """qBittorrent：下載中的種子太久沒速度就刪掉，排在後面的接著開始。"""

    url: str = ""  # WebUI 網址，例如 http://127.0.0.1:8080
    username: str = ""  # WebUI 帳號密碼；qBittorrent 設了本機（或這個網段）略過驗證就不用填
    password: str = ""
    remove_stalled: bool = False  # 下載中的種子太久沒速度就刪掉，排在後面的接著開始
    stalled_minutes: int = 60  # 連續幾分鐘沒速度算太久（10–10080）
    stalled_speed: float = 0  # 平均速度不超過幾 KB/s 算沒速度；0 = 完全沒下載到東西才算
    delete_files: bool = True  # 連同下載到一半的檔案一起刪
    no_seeds_only: bool = False  # 只刪做種數為 0 的：tracker 回報還有人做種就先不刪，只列出來等
    # 隨時要有幾個種子真的在下載（有速度）：不夠就照佇列順序強制開始（不受 qBittorrent 的佇列上限限制），排隊的用完就不開；
    # 0 = 不管。強制開始後 force_seconds 秒還沒速度、tracker 又有正常回應，就是種子有問題，刪掉
    keep_active: int = 0
    force_seconds: int = 30


@dataclass
class WebDAVConfig:
    """/dav/ 的 WebDAV（只能讀）：播放器直接瀏覽 115，播放時 302 到 115 直鏈；用 Mi302 的帳號密碼登入。"""

    enabled: bool = False
    root: str = ""  # 露出哪個 115 資料夾；空的 = 同步任務的 115 目錄
    admin_only: bool = False  # 只讓管理員登入（root 設成整個 115 時建議打開）


ALIYUN_ONLINE_API = "https://api.oplist.org/alicloud/renewapi"


@dataclass
class AliyunConfig:
    """阿里雲盤開放平台（從阿里雲盤秒傳到 115 用）。refresh token 存在資料庫，不在這裡。"""

    client_id: str = ""  # 自己申請的開放平台應用；和 client_secret 都填了就自己換 access token
    client_secret: str = ""
    # 沒填自己的 client id 時，用這個線上 API 換 access token（會把 refresh token 送給它）；空的 = 不用
    online_api: str = ALIYUN_ONLINE_API


@dataclass
class MediaInfoConfig:
    """用 ffprobe 探測 strm 指向的影片，產生 X-mediainfo.json（解析度、HDR、音軌、字幕軌、章節）。"""

    enabled: bool = False  # 批次探測（網頁上挑影片提取、同步後自動）；預設關：每一項要向 115 取一次直鏈、讀幾 MB 檔頭
    after_sync: bool = True  # 同步產生新的 strm 後自動探測（要開批次探測）
    on_demand: bool = True  # 播放器打開某部片或某一集時，在背景探測它（不擋請求，下次打開就有）
    concurrency: int = 2  # 同時探測幾項（1–3）；115 同時最多 3 條連線
    interval: float = 1.0  # 每次向 115 取直鏈至少間隔幾秒（0.5–60）
    hourly_limit: int = 300  # 每小時最多向 115 取幾次直鏈（0 = 不限），一次提取很多支時保護帳號
    timeout: int = 300  # 每一項最多等幾秒
    ffprobe: str = "ffprobe"  # ffprobe 的路徑


@dataclass
class IntroOnlineConfig:
    enabled: bool = False
    theintrodb_key: str = ""
    introdb_key: str = ""
    skipdb_key: str = ""
    proxy: str = ""  # 留空直連


@dataclass
class TelegramConfig:
    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""
    proxy: str = ""  # 留空沿用 server.update_proxy
    notify_alerts: bool = True
    notify_added: bool = True
    added_favorites_only: bool = False
    notify_sync_summary: bool = False


@dataclass
class ServerConfig:
    name: str = "Emby Server"
    host: str = "0.0.0.0"
    port: int = 8096
    data_dir: str = "./data"
    public_users: bool = True
    log_level: str = "info"  # info = 一般；debug = 詳細（另外記錄每個播放器請求）
    backup_keep: int = 7  # 每天自動備份資料庫和設定檔，留最新幾份；0 = 不自動備份
    chinese_people: bool = True  # 演職人員顯示中文名（經 MoviePilot 查 TMDB 別名，沒有再問 Wikidata）
    chinese_genres: bool = True  # 類型顯示中文（Action → 动作），繁體換成簡體
    yield_to_playback: bool = True  # 播放期間暫停批次探測
    preferred_zh_subtitle: str = "auto"  # auto / chs / cht / bilingual
    intro_skip: bool = True  # 從播放行為學片頭片尾，給播放器「跳過片頭」用（不碰 115）
    auto_mark_previous_watched: bool = False
    auto_mark_previous_ratio: float = 0.5
    allow_download: bool = True  # 播放器的「下載」（/Items/{id}/Download）；關掉後播放器不顯示下載，直接打網址回 403
    allow_player_delete: bool = False  # 管理員在播放器刪除項目時，把對應的 115 原檔移到回收站
    update_check: bool = True  # 每 6 小時向 GitHub 查一次有沒有新版，有的話網頁上提示
    update_proxy: str = ""  # 檢查更新、更新（git、安裝相依套件）用的代理，例如 http://127.0.0.1:7890；空的 = 直連
    update_github_proxy: str = ""  # GitHub 加速網址，例如 https://ghfast.top/：接在 GitHub 網址前面下載新版


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    users: List[UserConfig] = field(default_factory=list)
    libraries: List[LibraryConfig] = field(default_factory=list)
    redirect: RedirectConfig = field(default_factory=RedirectConfig)
    api_keys: List[str] = field(default_factory=list)
    p115: P115Config = field(default_factory=P115Config)
    moviepilot: MoviePilotConfig = field(default_factory=MoviePilotConfig)
    qbittorrent: QBittorrentConfig = field(default_factory=QBittorrentConfig)
    mediainfo: MediaInfoConfig = field(default_factory=MediaInfoConfig)
    intro_online: IntroOnlineConfig = field(default_factory=IntroOnlineConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    webdav: WebDAVConfig = field(default_factory=WebDAVConfig)
    aliyun: AliyunConfig = field(default_factory=AliyunConfig)
    # 設定檔的位置與讀取時的修改時間；網頁儲存時寫回這個檔案，檔案被手動改過時重新讀取
    path: Optional[str] = field(default=None, repr=False, compare=False)
    file_mtime: float = field(default=0.0, repr=False, compare=False)
    # 設定檔裡照網頁的規則檢查不過的地方（手動改的不會經過網頁），網頁上方提示；見 settings.check_loaded
    problems: List[str] = field(default_factory=list, repr=False, compare=False)

    @property
    def data_path(self) -> Path:
        return Path(self.server.data_dir).expanduser().resolve()


def _make(cls, raw, section: str, **extra):
    """用設定檔的一段建 dataclass；不認得的鍵（打錯字、舊版留下的）警告後略過，不讓程式起不來。"""
    raw = dict(raw or {})
    names = {f.name for f in fields(cls)}
    unknown = sorted(k for k in raw if k not in names)
    for key in unknown:
        log.warning("設定檔 %s 底下不認得 %s，已略過", section, key)
        raw.pop(key)
    return cls(**raw, **extra)


def _build(raw: dict) -> Config:
    raw = raw or {}
    server = _make(ServerConfig, raw.get("server"), "server")
    users = [_make(UserConfig, u, "users") for u in raw.get("users") or []]
    libraries = []
    for lib in raw.get("libraries") or []:
        paths = lib.get("paths") or ([lib["path"]] if lib.get("path") else [])
        libraries.append(
            LibraryConfig(name=lib["name"], type=lib.get("type", "movies"), paths=paths)
        )
    rraw = dict(raw.get("redirect") or {})
    rules = [PathRule.from_dict(r) for r in rraw.pop("path_rules", []) or []]
    redirect = _make(RedirectConfig, rraw, "redirect", path_rules=rules)
    return Config(
        server=server,
        users=users,
        libraries=libraries,
        redirect=redirect,
        api_keys=list(raw.get("api_keys") or []),
        p115=_build_p115(raw.get("p115") or {}),
        moviepilot=_build_moviepilot(raw.get("moviepilot") or {}),
        qbittorrent=_make(QBittorrentConfig, raw.get("qbittorrent"), "qbittorrent"),
        mediainfo=_make(MediaInfoConfig, raw.get("mediainfo"), "mediainfo"),
        intro_online=_make(IntroOnlineConfig, raw.get("intro_online"), "intro_online"),
        telegram=_make(TelegramConfig, raw.get("telegram"), "telegram"),
        webdav=_make(WebDAVConfig, raw.get("webdav"), "webdav"),
        aliyun=_make(AliyunConfig, raw.get("aliyun"), "aliyun"),
    )


def _build_moviepilot(raw: dict) -> MoviePilotConfig:
    raw = dict(raw)
    rules = [PathRule.from_dict(r) for r in raw.pop("path_mappings", None) or []]
    return _make(MoviePilotConfig, raw, "moviepilot", path_mappings=rules)


def _build_p115(raw: dict) -> P115Config:
    raw = dict(raw)
    sraw = dict(raw.pop("strm", None) or {})
    tasks = [StrmTask(remote=t["remote"], local=t["local"]) for t in sraw.pop("tasks", None) or []]
    strm = _make(P115StrmConfig, sraw, "p115.strm", tasks=tasks)
    return _make(P115Config, raw, "p115", strm=strm)


def load_config(path: Optional[str] = None) -> Config:
    path = path or os.environ.get("EMBYSERVER_CONFIG", "config.yaml")
    p = Path(path)
    if not p.exists():
        # 設定檔可有可無：沒有時用預設值啟動，網頁上第一次儲存設定時建立
        log.info("沒有設定檔 %s，使用預設值；請到 http://<主機>:<埠>/web 完成設定", p)
        config = _build({})
    else:
        config = read_file(p)
        config.file_mtime = p.stat().st_mtime
    config.path = str(p)
    return config


def read_file(path: Path) -> Config:
    try:
        with Path(path).open(encoding="utf-8") as f:
            return _build(yaml.safe_load(f))
    except (yaml.YAMLError, TypeError, KeyError) as exc:
        raise ValueError(f"設定檔 {path} 格式錯誤：{exc}") from exc


def config_from_dict(raw: dict) -> Config:
    return _build(raw)
