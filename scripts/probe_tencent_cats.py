"""Probe Tencent category endpoints systematically."""
from __future__ import annotations

import re
from pathlib import Path

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"


def main() -> None:
    with httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}) as client:
        # Tencent: scan c0..c50 to find valid categories
        valid_cats = []
        for i in range(0, 50):
            url = f"https://pc.qq.com/category/c{i}.html"
            try:
                r = client.get(url)
                if r.status_code == 200 and len(r.text) > 5000 and "category" in r.text:
                    valid_cats.append(i)
                    print("tx cat", url, "length", len(r.text))
                else:
                    pass
            except:
                pass
        print("valid tencent categories:", valid_cats)

        # Try newer search API
        for cat_id in valid_cats[:3]:
            url = f"https://pc.qq.com/category/c{cat_id}.html?p=2"
            r = client.get(url)
            print("tx cat p2", url, len(r.text))


if __name__ == "__main__":
    main()