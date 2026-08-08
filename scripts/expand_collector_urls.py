"""Expand .env collector URLs for maximum catalog coverage."""
from __future__ import annotations

import re
from pathlib import Path

env = Path(".env")
text = env.read_text(encoding="utf-8")

# ---- 1) Tencent: all 18 categories instead of just c0 ----
# c0=全部(36438) c1=聊天(180) c2=输入法(75) c3=音频(221) c4=下载(109)
# c5=视频(214) c6=桌面(192) c7=图片(507) c8=安全(92) c9=压缩(114)
# c10=系统(820) c11=驱动(105) c12=办公(2200) c13=编程(286)
# c14=股票理财(259) c15=阅读(556) c16=游戏(28895) c17=网络(1457) c18=输入(156)
# c99=腾讯专属(87)
tencent_cats = ",".join(
    f'"https://pc.qq.com/category/c{n}.html"'
    for n in [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 99]
)
new_tencent = f"TENCENT_LIST_URLS=[{tencent_cats}]"

text = re.sub(
    r'TENCENT_LIST_URLS=\[.*?\]',
    new_tencent,
    text,
    count=1,
    flags=re.DOTALL,
)
print("tencent categories: 20")

# ---- 2) 360: newest.php + category pages ----
# 360 baoku has category pages like newest.php?cat=1, and also sorting variants
qihoo_cats = ",".join(
    f'"https://open.soft.360.cn/newest.php?cat={n}"'
    for n in range(1, 15)  # cat 1-14 covers main categories
)
qihoo_with_main = f'"https://open.soft.360.cn/newest.php",{qihoo_cats}'
new_qihoo = f"QIHOO360_LIST_URLS=[{qihoo_with_main}]"

text = re.sub(
    r'QIHOO360_LIST_URLS=\[.*?\]',
    new_qihoo,
    text,
    count=1,
    flags=re.DOTALL,
)
print("360 categories: 15")

# ---- 3) Increase page limits and concurrency ----
text = re.sub(r'TENCENT_MAX_LIST_PAGES=\d+', 'TENCENT_MAX_LIST_PAGES=50', text)
text = re.sub(r'TENCENT_DETAIL_CONCURRENCY=\d+', 'TENCENT_DETAIL_CONCURRENCY=4', text)
text = re.sub(r'TENCENT_REQUEST_DELAY_SECONDS=\d+\.?\d*', 'TENCENT_REQUEST_DELAY_SECONDS=1.0', text)
text = re.sub(r'TENCENT_INTERVAL_MINUTES=\d+', 'TENCENT_INTERVAL_MINUTES=120', text)

text = re.sub(r'QIHOO360_MAX_LIST_PAGES=\d+', 'QIHOO360_MAX_LIST_PAGES=50', text)
text = re.sub(r'QIHOO360_DETAIL_CONCURRENCY=\d+', 'QIHOO360_DETAIL_CONCURRENCY=4', text)
text = re.sub(r'QIHOO360_REQUEST_DELAY_SECONDS=\d+\.?\d*', 'QIHOO360_REQUEST_DELAY_SECONDS=1.0', text)
text = re.sub(r'QIHOO360_INTERVAL_MINUTES=\d+', 'QIHOO360_INTERVAL_MINUTES=120', text)

print("page limits and concurrency increased")

env.write_text(text, encoding="utf-8")

# verify
for line in text.splitlines():
    if any(k in line for k in ["TENCENT_LIST_URLS", "QIHOO360_LIST_URLS", "MAX_LIST_PAGES", "DETAIL_CONCURRENCY", "INTERVAL_MINUTES=120"]):
        if "SCHEDULER" not in line and "MONITOR" not in line:
            print(line)