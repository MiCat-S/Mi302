"""管理網頁（單一檔案）的腳本語法：用 node --check 檢查，沒有 node 的環境略過。"""

import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parent.parent / "embyserver" / "web" / "admin.html"


@pytest.mark.skipif(not shutil.which("node"), reason="沒有 node")
def test_admin_page_script_parses(tmp_path: Path):
    scripts = re.findall(r"<script>(.*?)</script>", PAGE.read_text(encoding="utf-8"), re.S)
    assert scripts
    js = tmp_path / "admin.js"
    js.write_text("\n".join(scripts), encoding="utf-8")
    r = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_admin_page_names_are_unique():
    """整頁在同一個檔案裡：id 重複時改到別的對話框，函式同名時後面的蓋掉前面的，兩種都不會報錯。"""
    text = PAGE.read_text(encoding="utf-8")
    script = "\n".join(re.findall(r"<script>(.*?)</script>", text, re.S))
    html = re.sub(r"<script>.*?</script>", "", text, flags=re.S)
    ids = Counter(re.findall(r'\bid="([^"]+)"', html))
    names = Counter(re.findall(r"^(?:async )?function (\w+)", script, re.M))
    assert not [name for counts in (ids, names) for name, n in counts.items() if n > 1]
