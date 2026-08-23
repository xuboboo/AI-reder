"""Probe store search endpoints for name-only resolution."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
Q = "酷狗音乐"


def dump(name: str, text: str) -> None:
    Path(f"tmp/captures/_probe_{name}.html").write_text(text, encoding="utf-8")


def main() -> None:
    with httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}) as client:
        # 360 baoku
        r = client.get("https://baoku.360.cn/soft/search", params={"kw": Q})
        dump("360_baoku", r.text)
        print("360 status", r.status_code, "len", len(r.text), "酷狗 count", r.text.count("酷狗"))
        soup = BeautifulSoup(r.text, "lxml")
        for a in soup.find_all("a", href=True)[:30]:
            href = a.get("href") or ""
            text = a.get_text(" ", strip=True)
            if "soft" in href or "酷狗" in text:
                print("360 a", text[:40], href[:100])
        # raw around first 酷狗
        idx = r.text.find("酷狗")
        if idx >= 0:
            print("360 snip", repr(r.text[idx - 60 : idx + 160]))

        # try 360 interface APIs commonly used by soft manager
        candidates = [
            ("https://data.soft.360.cn/index.php", {"c": "search", "a": "search", "k": Q}),
            ("https://open.soft.360.cn/ajaxsoft.php", {"softword": Q}),
            ("https://softapi.soft.360.cn/interface.php", {"c": "search", "m": "search", "kw": Q}),
            ("https://bapi.safe.360.cn/soft/search", {"kw": Q}),
            ("https://baoku.360.cn/soft/search", {"kw": Q, "type": "json"}),
        ]
        for url, params in candidates:
            try:
                resp = client.get(url, params=params)
                body = resp.text[:300].replace("\n", " ")
                print("API", url, resp.status_code, resp.headers.get("content-type"), body)
            except Exception as exc:
                print("API fail", url, exc)

        # tencent
        for url in [
            f"https://pc.qq.com/search.html?keyword={Q}",
            f"https://pc.qq.com/?#/search?keyword={Q}",
        ]:
            resp = client.get(url)
            dump("tencent_search", resp.text)
            print("tx", url, resp.status_code, len(resp.text), "酷狗", resp.text.count("酷狗"))
            # look for ajax endpoints in page
            for m in re.findall(r"https?://[^\"'\\s]+(?:search|soft|detail)[^\"'\\s]*", resp.text)[:15]:
                print(" tx url", m[:120])
            for m in re.findall(r"[\"'](/[^\"']*(?:search|list|soft)[^\"']*)[\"']", resp.text)[:20]:
                print(" tx path", m[:120])


if __name__ == "__main__":
    main()