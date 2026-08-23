"""Regenerate baoku list fixture from saved real page."""
import re

src = open("tests/fixtures/raw/baoku_list_cat1.html", encoding="utf-8").read()
m = re.search(r'<ul class="mainList indexNormalList">[\s\S]*?</ul>', src)
assert m, "list markup not found"
with open("tests/fixtures/qihoo360_baoku_list.html", "w", encoding="utf-8") as f:
    f.write(m.group(0))
print("written", len(m.group(0)))