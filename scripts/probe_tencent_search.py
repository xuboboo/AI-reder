"""Probe Tencent soft search parameter variants."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
Q = "酷狗音乐"


def main() -> None:
    with httpx.Client(
        timeout=25,
        follow_redirects=True,
        headers={
            "User-Agent": UA,
            "Accept": "application/json,text/plain,*/*",
            "Origin": "https://pc.qq.com",
            "Referer": "https://pc.qq.com/",
        },
    ) as client:
        home = client.get("https://pc.qq.com/")
        Path("tmp/captures/_tx_home.html").write_text(home.text, encoding="utf-8")
        apis = sorted(set(re.findall(r"https://luban\.m\.qq\.com[^\"'\\s]+", home.text)))
        print("apis from home", len(apis))
        for a in apis:
            print(a)
        # JS bundles may contain endpoints
        for m in re.findall(r"//pc[0-9]?\.gtimg\.com/[^\"']+\.js", home.text)[:20]:
            url = "https:" + m if m.startswith("//") else m
            try:
                js = client.get(url)
                found = sorted(set(re.findall(r"luban\.m\.qq\.com/api/public/[A-Za-z0-9_./-]+", js.text)))
                if found:
                    print("js", url, found[:20])
            except Exception as exc:
                print("js fail", url, exc)

        # try search-ish endpoints
        for path in [
            "/api/public/softReportApi/searchSoft",
            "/api/public/softReportApi/search",
            "/api/public/softReportApi/getSoftByKeyword",
            "/api/public/softReportApi/getSoftListByKeyword",
            "/api/public/software-manager/searchSoft",
            "/api/public/software-manager/getSearchList",
            "/api/public/software-manager/adtag",
        ]:
            url = "https://luban.m.qq.com" + path
            for params in ({"keyword": Q}, {"key": Q}, {"word": Q}, {"q": Q}):
                try:
                    r = client.get(url, params=params)
                    if r.status_code == 404:
                        continue
                    print("GET", path, params, r.status_code, r.text[:160].replace("\n", " "))
                except Exception as exc:
                    print("fail", path, exc)

        # 360 keyword response dump first item with 酷狗
        r = client.get(
            "https://bapi.safe.360.cn/soft/search",
            params={"keyword": Q, "page": 1, "size": 20},
            headers={"Referer": "https://baoku.360.cn/"},
        )
        data = r.json()
        items = (((data or {}).get("data") or {}).get("list")) or []
        Path("tmp/captures/_360_keyword.json").write_text(json.dumps(items[:10], ensure_ascii=False, indent=2), encoding="utf-8")
        for item in items[:10]:
            print("360", item.get("softname"), item.get("version"), item.get("softid"), item.get("date"))


if __name__ == "__main__":
    main()