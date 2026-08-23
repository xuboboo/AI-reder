"""Deep probe 360 bapi + Tencent luban soft search APIs."""
from __future__ import annotations

import json
from pathlib import Path

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
Q = "酷狗音乐"


def main() -> None:
    with httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": UA, "Accept": "application/json,text/plain,*/*", "Accept-Language": "zh-CN,zh;q=0.9", "Referer": "https://baoku.360.cn/"}) as client:
        r = client.get("https://bapi.safe.360.cn/soft/search", params={"kw": Q, "page": 1})
        print("360 bapi status", r.status_code)
        data = r.json()
        Path("tmp/captures/_360_bapi.json").write_text(json.dumps(data, ensure_ascii=False, indent=2)[:20000], encoding="utf-8")
        items = (((data or {}).get("data") or {}).get("list")) or []
        print("360 count", len(items))
        for item in items[:8]:
            print(json.dumps({k: item.get(k) for k in ("softid", "softname", "version", "soft_version", "ver", "download_version", "desc", "official", "download_url", "softurl", "logo") if k in item or True}, ensure_ascii=False)[:300])
            print(" keys", sorted(item.keys())[:30])

        # try more params
        for params in [
            {"keyword": Q},
            {"q": Q},
            {"kw": Q, "type": 1},
            {"kw": Q, "page": 1, "size": 20},
        ]:
            resp = client.get("https://bapi.safe.360.cn/soft/search", params=params)
            d = resp.json() if "json" in (resp.headers.get("content-type") or "") else {}
            lst = (((d or {}).get("data") or {}).get("list")) or []
            names = [x.get("softname") for x in lst[:5]]
            print("params", params, "n", len(lst), names)

    with httpx.Client(timeout=25, follow_redirects=True, headers={"User-Agent": UA, "Accept": "application/json,text/plain,*/*", "Origin": "https://pc.qq.com", "Referer": "https://pc.qq.com/"}) as client:
        # extract full luban path from homepage
        home = client.get("https://pc.qq.com/")
        import re
        apis = sorted(set(re.findall(r"https://luban\.m\.qq\.com/api/public/[^\"'\\s]+", home.text)))
        print("luban apis", apis)
        for api in apis:
            print(" try", api)
        candidates = [
            "https://luban.m.qq.com/api/public/softReportApi/getSoftList",
            "https://luban.m.qq.com/api/public/softReportApi/getSoftLi",
            "https://luban.m.qq.com/api/public/software-manager/search",
            "https://luban.m.qq.com/api/public/software-manager/soft/search",
            "https://luban.m.qq.com/api/public/software-manager/getSoftList",
        ]
        bodies = [
            {"keyword": Q},
            {"keyWord": Q},
            {"softName": Q},
            {"query": Q},
            {"searchKey": Q},
            {"pageSize": 20, "pageNumber": 1, "keyword": Q},
            {"page_size": 20, "page": 1, "keyword": Q},
        ]
        for url in candidates:
            for method in ("GET", "POST"):
                for body in bodies[:3]:
                    try:
                        if method == "GET":
                            resp = client.get(url, params=body)
                        else:
                            resp = client.post(url, json=body)
                        text = resp.text[:200].replace("\n", " ")
                        if resp.status_code < 500 and "Not Found" not in text and "404" not in text[:20]:
                            print(method, url, body, resp.status_code, text)
                    except Exception as exc:
                        print("fail", method, url, exc)


if __name__ == "__main__":
    main()