"""依實際播放版本尋找外掛文字字幕，提供 Emby 的字幕軌與格式轉換。

詳細說明見 docs/modules.md 的「embyserver/subtitles.py」。
"""

from __future__ import annotations

import codecs
import logging
import re
import subprocess
from pathlib import Path

from .filetypes import LIBRARY_VIDEO_EXTS

log = logging.getLogger(__name__)
FOLDERS = {"subs", "subtitles"}
FORMATS = {"srt": "srt", "ass": "ass", "ssa": "ass", "vtt": "webvtt"}
MIME = {"srt": "application/x-subrip", "ass": "text/x-ssa", "ssa": "text/x-ssa", "vtt": "text/vtt"}
LANGUAGES = {
    "chs": ("chi", "简体中文"), "cht": ("chi", "繁體中文"), "zh": ("chi", "中文"),
    "en": ("eng", "English"), "ja": ("jpn", "日本語"), "ko": ("kor", "한국어"),
    "fr": ("fre", "Français"), "de": ("ger", "Deutsch"), "es": ("spa", "Español"),
    "it": ("ita", "Italiano"), "ru": ("rus", "Русский"), "pt": ("por", "Português"),
}
ALIASES = {
    "chs": "zh-cn zh-sg zh-hans zh-hans-cn sc 简 简中 简体 简体中文 簡 簡中 簡體 簡體中文",
    "cht": "zh-tw zh-hk zh-mo zh-hant zh-hant-tw tc 繁 繁中 繁体 繁体中文 繁體 繁體中文",
    "zh": "zho chi 中文 chinese", "en": "eng english 英文", "ja": "jp jpn 日文", "ko": "kor kr 韩文 韓文",
    "fr": "fre fra", "de": "ger deu", "es": "spa", "it": "ita", "ru": "rus", "pt": "por",
}
LANGUAGES.update({alias: LANGUAGES[code] for code, aliases in ALIASES.items() for alias in aliases.split()})


def internal(info) -> list:
    """只沿用影片裡的軌道。舊媒體資訊裡的外掛字幕可能已經搬走，改用目前的檔案。"""
    streams = info["source"].get("MediaStreams") if info else None
    return [s for s in streams or [] if not (s.get("Type") == "Subtitle" and s.get("IsExternal"))]


def _belongs(stem: str, name: str) -> bool:
    return name == stem or (name.startswith(stem) and name[len(stem):len(stem) + 1] in ".-_ ")


def _files(video: Path) -> list[Path]:
    """同資料夾有 X 和 X.4K 時，X.4K.zh.srt 只給後者。只在詳情和播放時列資料夾。"""
    try:
        return matching(list(video.parent.iterdir()), video.stem)
    except OSError as exc:
        log.warning("無法列出 %s 的字幕：%s", video, exc)
        return []


def matching(entries: list[Path], stem: str) -> list[Path]:
    """同步時搬移、刪除字幕與播放時使用相同的歸屬規則。"""
    stem = stem.casefold()
    longer = [p.stem.casefold() for p in entries if p.suffix.lower() in LIBRARY_VIDEO_EXTS
              and len(p.stem) > len(stem) and p.stem.casefold().startswith(stem)]
    candidates = list(entries)
    for folder in entries:
        if folder.name.lower() in FOLDERS and folder.is_dir() and not folder.is_symlink():
            candidates.extend(folder.iterdir())
    return sorted((p for p in candidates if p.suffix[1:].lower() in FORMATS and _belongs(stem, p.stem.casefold())
                   and not any(_belongs(other, p.stem.casefold()) for other in longer) and p.is_file()),
                  key=lambda p: (p.name.casefold(), str(p)))


def tracks(video: Path, streams: list):
    # 首次播放時探測可能尚未完成。外掛軌號從 1000 起，不因稍後讀到內嵌軌道而改變。
    last = max((s["Index"] for s in streams if s.get("Index") is not None), default=-1)
    return enumerate(_files(video), max(1000, last + 1))


def _tags(suffix: str) -> list[str]:
    return re.findall(r"zh-(?:hans-cn|hant-tw|hans|hant|cn|sg|hk|mo|tw)|[^.\s-]+", suffix.lower().replace("_", "-"))


def _utf8(path: Path) -> bytes:
    """ffmpeg 的文字字幕解碼器需要 UTF-8。舊中文字幕依檔名上的繁體標記選 Big5，其他用 GB18030。"""
    raw = path.read_bytes()
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16").encode()
    try:
        return raw.decode("utf-8-sig").encode()
    except UnicodeDecodeError:
        traditional = any(LANGUAGES.get(t) == LANGUAGES["cht"] for t in _tags(path.stem))
        return raw.decode("big5" if traditional else "gb18030").encode()


def external(video: Path, item_id: int, source_id: str, streams: list, token: str | None) -> list:
    result = []
    for index, path in tracks(video, streams):
        suffix = path.stem[len(video.stem):].strip(".-_ ")
        tags = _tags(suffix)
        language, name = next((LANGUAGES[t] for t in tags if t in LANGUAGES), (None, suffix or path.name))
        codec = path.suffix[1:].lower()
        forced = "forced" in tags or "force" in tags
        hearing = "sdh" in tags or "hi" in tags
        title = name + (" · Forced" if forced else "") + (" · SDH" if hearing else "") + f" ({codec.upper()})"
        url = f"/Videos/{item_id}/{source_id}/Subtitles/{index}/Stream.{codec}"
        if token:
            url += "?api_key=" + token
        result.append({
            "Type": "Subtitle", "Index": index, "Codec": codec, "Language": language, "Title": title,
            "DisplayTitle": title, "IsDefault": "default" in tags, "IsForced": forced, "IsHearingImpaired": hearing,
            "IsExternal": True, "IsTextSubtitleStream": True, "SupportsExternalStream": True,
            "DeliveryMethod": "External", "DeliveryUrl": url, "Protocol": "File", "Path": path.name,
        })
    return result


def convert(path: Path, fmt: str, start_ticks: int, cfg) -> bytes:
    """轉格式和從中途開始時才用 ffmpeg。輸入格式由實際字幕檔決定，只傳文字字幕，不讀取影片。"""
    exe = Path(cfg.ffprobe).with_name("ffmpeg") if cfg.ffprobe else "ffmpeg"
    command = [str(exe), "-v", "error", "-f", FORMATS[path.suffix[1:].lower()], "-i", "pipe:0"]
    if start_ticks:
        command.extend(["-ss", f"{start_ticks / 10_000_000:.7f}"])
    command.extend(["-f", FORMATS[fmt], "pipe:1"])
    proc = subprocess.run(command, input=_utf8(path), capture_output=True, timeout=cfg.timeout)
    if proc.returncode or proc.stderr:
        raise ValueError(proc.stderr.decode("utf-8", "replace").strip() or f"ffmpeg 結束碼 {proc.returncode}")
    return proc.stdout
