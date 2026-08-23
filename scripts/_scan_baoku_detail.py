"""Search baoku detail page for the canonical version location (Chinese labels)."""
import re

text = open("tmp/captures/_baoku_detail_100923.html", encoding="utf-8").read()
print("len:", len(text))

# Chinese version labels
for pat in [r"版本号", r"版本：", r"版本:", r"软件版本", r"当前版本", r"最新版本"]:
    for m in list(re.finditer(pat, text))[:3]:
        s = max(0, m.start() - 80)
        print(f"[{pat}] ...{text[s : m.end() + 120]}...".replace("\n", " ")[:260])
    print("---")

# '16.0.2415.0' context (the version we saw earlier)
for m in list(re.finditer(r"16\.0\.2415\.0", text))[:5]:
    s = max(0, m.start() - 150)
    print(f"[16.0.2415.0] ...{text[s : m.end() + 150]}...".replace("\n", " ")[:320])
print("---")
# common json keys with numbers
for m in list(re.finditer(r'"(\w*[Vv]er\w*)"\s*:\s*"([^"]+)"', text))[:20]:
    print("KEY:", m.group(1), "=", m.group(2))