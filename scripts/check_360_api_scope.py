"""Check bapi search API total count and pagination."""
from __future__ import annotations

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

with httpx.Client(timeout=20, headers={"User-Agent": UA, "Referer": "https://baoku.360.cn/"}) as c:
    # Check search with different sizes
    for size in [20, 50, 100, 200]:
        r = c.get("https://bapi.safe.360.cn/soft/search", params={"keyword": "QQ", "page": 1, "size": size})
        data = r.json()
        lst = ((data or {}).get("data") or {}).get("list") or []
        print(f"size={size}: items={len(lst)}")

    # Search QQ with page up to 20
    for page in [1, 2, 3, 5, 10, 50]:
        r = c.get("https://bapi.safe.360.cn/soft/search", params={"keyword": "QQ", "page": page, "size": 20})
        data = r.json()
        lst = ((data or {}).get("data") or {}).get("list") or []
        print(f"QQ page={page}: {len(lst)} items")
        if lst:
            print(f"  first: {lst[0].get('softname')} v{lst[0].get('version')}")
            print(f"  last: {lst[-1].get('softname')} v{lst[-1].get('version')}")

    # Keyword coverage: single ascii characters
    import string
    all_seen = set()
    for kw in string.ascii_lowercase + string.digits:
        r = c.get("https://bapi.safe.360.cn/soft/search", params={"keyword": kw, "size": 50})
        data = r.json()
        lst = ((data or {}).get("data") or {}).get("list") or []
        all_seen.update(item.get("softname") for item in lst)
        print(f"kw={kw}: {len(lst)} items, total unique across all: {len(all_seen)}")
    print(f"Total unique names from a-z+0-9: {len(all_seen)}")