"""按使用者、劇集記住軌道特徵。不同集、不同版本的軌號可以完全不同。"""

from __future__ import annotations

import re
import time

from . import subtitles
from .db import Database


def _tags(text: str) -> set[str]:
    words = set(re.findall("[a-z]+", text.casefold()))
    tags = set()
    if words & {"chs", "sc", "hans"} or re.search(r"简|簡|zh[-_](?:cn|sg)", text, re.I):
        tags.add("chs")
    if words & {"cht", "tc", "hant"} or re.search(r"繁|zh[-_](?:tw|hk|mo)", text, re.I):
        tags.add("cht")
    if ("bilingual" in words or re.search(r"双语|雙語|[中简簡繁]英|英[中简簡繁]", text)
            or (tags or words & {"zh", "chi", "zho"}) and words & {"eng", "en", "english"}):
        tags.add("bilingual")
    return tags


def _language(value: str) -> str:
    code = (value or "").casefold().replace("_", "-")
    return subtitles.LANGUAGES.get(code, (code,))[0]


def _title(stream: dict) -> str:
    title = stream.get("Title") or stream.get("DisplayTitle") or ""
    if stream["Type"] == "Subtitle":
        # 外掛檔名有時才有「雙語」，而顯示名稱只有「中文」。保留缺少的標記，不存每集不同的檔名。
        labels = " ".join(stream.get(k) or "" for k in ("Language", "DisplayTitle", "Path"))
        extra = _tags(labels + " " + title) - _tags(title)
        title = " ".join([title, *sorted(extra)]).strip()
    return title


def preference(db: Database, user_id: str, item):
    if user_id and item["type"] == "Episode" and item["series_id"]:
        return db.one("SELECT * FROM user_track_prefs WHERE user_id=? AND series_id=?", (user_id, item["series_id"]))


def remember(db: Database, user_id: str, item, streams: list, audio: int | None, sub: int | None) -> None:
    if item["type"] != "Episode" or not item["series_id"]:
        return
    fields = {}
    for kind, index, prefix in (("Audio", audio, "audio"), ("Subtitle", sub, "sub")):
        if index is None or index < 0:
            continue
        track = next((s for s in streams if s.get("Type") == kind and s.get("Index") == index), None)
        if track:
            fields[prefix + "_lang"] = track.get("Language") or ""
            fields[prefix + "_title"] = _title(track)
            fields[prefix + "_codec"] = track.get("Codec") or ""
            if kind == "Subtitle":
                fields.update(sub_external=int(bool(track.get("IsExternal"))), sub_off=0)
    if sub == -1:
        fields.update(sub_off=1, sub_lang=None, sub_title=None, sub_codec=None, sub_external=None)
    if not fields:
        return
    # 只覆蓋本次明確選過的項目，進度回報常常只帶其中一種。
    fields["updated_at"] = int(time.time())
    changes = ",".join(f"{k}=excluded.{k}" for k in fields)
    db.execute(f"INSERT INTO user_track_prefs(user_id,series_id,{','.join(fields)}) "
               f"VALUES(?,?,{','.join('?' for _ in fields)}) ON CONFLICT(user_id,series_id) DO UPDATE SET {changes}",
               (user_id, item["series_id"], *fields.values()))


def _score(stream: dict, pref, prefix: str) -> int:
    lang = _language(pref[prefix + "_lang"])
    title = (pref[prefix + "_title"] or "").casefold()
    codec = (pref[prefix + "_codec"] or "").casefold()
    other = _language(stream.get("Language"))
    label = _title(stream).casefold()
    score = 8 if lang and lang == other else 0
    if title and title == label:
        score += 6
    if prefix == "sub":
        tags = _tags(title)
        candidate = _tags(label)
        if tags & candidate:
            score += 12 if tags == candidate else 9
        if score and bool(stream.get("IsExternal")) == pref["sub_external"]:
            score += 2
    # 只有編碼吻合不能讓另一種語言取代原本的預設軌。
    if codec and codec == (stream.get("Codec") or "").casefold() and (score or not (lang or title)):
        score += 1
    return score


def _zh_score(stream: dict, preferred: str) -> int:
    title = _title(stream)
    tags = _tags(title)
    if preferred in tags:
        return 4 if preferred == "bilingual" or "bilingual" not in tags else 3
    if tags or _language(stream.get("Language")) == "chi" or "中文" in title:
        return 1
    return 0


def _best(streams, score):
    ranked = [(score(s), s) for s in streams if s.get("Index") is not None]
    points, track = max(ranked, key=lambda pair: pair[0], default=(0, None))
    return track if points else None


def apply_preferences(source: dict, pref, preferred: str) -> None:
    """只改回傳給這位使用者的 MediaSourceInfo，不改媒體資訊。"""
    streams = source["MediaStreams"]
    if pref and pref["audio_lang"] is not None:
        audio = _best((s for s in streams if s.get("Type") == "Audio"), lambda s: _score(s, pref, "audio"))
        if audio:
            source["DefaultAudioStreamIndex"] = audio["Index"]
    subs = [s for s in streams if s.get("Type") == "Subtitle"]
    if pref and pref["sub_off"]:
        source.pop("DefaultSubtitleStreamIndex", None)
        selected = None
    else:
        if pref and pref["sub_external"] is not None:
            selected = _best(subs, lambda s: _score(s, pref, "sub"))
        elif preferred != "auto":
            selected = _best(subs, lambda s: _zh_score(s, preferred))
        else:
            return
        if not selected:
            return
        source["DefaultSubtitleStreamIndex"] = selected["Index"]
    for sub in subs:
        sub["IsDefault"] = sub is selected
