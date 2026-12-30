"""115 兩個通道（cookie、開放平台）共用的：錯誤類別、列清單時確認有沒有列完整。

詳細說明見 docs/modules.md 的「embyserver/p115_common.py」。
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Set


class P115Error(Exception):
    pass


class P115NotFound(P115Error):
    """目錄或檔案已經不在 115 上（被刪除，或 id 不存在）。"""


class P115Incomplete(P115Error):
    """115 沒把清單列完整。沒列到的不能當成已經刪掉；entries 是列到的那些，只拿來顯示的地方可以照用。"""

    def __init__(self, message: str, entries: Optional[List[dict]] = None):
        super().__init__(message)
        self.entries = entries or []


class LifeEventGap(P115Error):
    """上次讀到的生活事件已經不在 115 給的範圍內，中間可能有漏掉的事件。"""


class P115Throttled(P115Error):
    """115 限流或登入失效：背景工作（同步、探測）先停下，免得越打越久。"""


class P115Busy(P115Error):
    """115 還在跑別的導出目錄樹任務（同一個帳號同時只能有一個），等了一陣子還是不讓導出。"""


def state_ok(value) -> bool:
    """115 回應裡的 state：有的介面是 true／false，有的是 1／0，有的是字串；沒給算成功。"""
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return False


def error_code(body: dict) -> int:
    """錯誤碼：有的介面放在 code，有的放在 errno（這時 code 是 0 或沒有），雲下載的每個連結放在 errcode。沒有是 0。"""
    for key in ("code", "errno", "errcode"):
        try:
            code = int(body.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if code:
            return code
    return 0


class ListTally:
    """翻頁列 115 的清單：記著翻到哪、列到幾個，最後和 115 說的總數對一次。

    115 會提早回空的一頁；翻頁途中有人增刪時，後面的項目往前移一格，剛好漏掉一個。照單全收的話，
    沒列到的會被當成已經刪掉，本機的 strm 跟著刪。
    """

    def __init__(self) -> None:
        self.offset = 0
        self._ids: Set[str] = set()
        self._totals: Set[Optional[int]] = set()

    def page(self, ids: Iterable, total) -> bool:
        """記下一頁：這一頁每個項目的 id、115 說的總數。回傳後面還有沒有。"""
        listed = [str(i) for i in ids]
        self.offset += len(listed)
        self._ids.update(listed)
        try:
            count: Optional[int] = int(total)
        except (TypeError, ValueError):
            count = None
        self._totals.add(count)
        return bool(listed) and count is not None and self.offset < count

    def check(self, cid: int, entries: Optional[List[dict]] = None) -> None:
        """翻完之後呼叫：列到的比總數少（重複的只算一個）、總數中途變了、115 沒給總數，丟 P115Incomplete。"""
        if len(self._totals) == 1 and None not in self._totals and len(self._ids) >= max(self._totals):
            return
        totals = "、".join("沒給" if t is None else str(t) for t in sorted(self._totals, key=lambda t: (t is None, t or 0)))
        raise P115Incomplete(f"115 沒把資料夾 {cid} 列完整（列到 {len(self._ids)} 個，115 說的總數：{totals}）", entries)
