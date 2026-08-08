"""Verify luban getSoftList API: pagination beyond page 562, sort variants."""
import asyncio
import json

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
URL = "https://luban.m.qq.com/api/public/softReportApi/getSoftList"


async def main() -> None:
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for params in [
            {"c": 0, "sort": 0, "offset": 0, "limit": 28, "noplugin": 0},
            {"c": 0, "sort": 0, "offset": 15736, "limit": 28, "noplugin": 0},   # past page-562 boundary
            {"c": 0, "sort": 0, "offset": 20000, "limit": 28, "noplugin": 0},
            {"c": 0, "sort": 0, "offset": 36300, "limit": 28, "noplugin": 0},
            {"c": 0, "sort": 2, "offset": 0, "limit": 28, "noplugin": 0},
        ]:
            r = await c.get(URL, params=params, headers={"Referer": "https://pc.qq.com/"})
            text = r.text
            # JSONP: loadList({...})
            m = r.text.find("loadList(")
            if m >= 0:
                body = r.text[m + len("loadList(") : r.text.rfind(")")]
                try:
                    data = json.loads(body)
                except Exception as e:
                    print(params, "JSON ERR", e, r.text[:200])
                    continue
                lst = data.get("list") or []
                total = data.get("total")
                ids = [x.get("id") or x.get("softid") for x in lst][:5]
                print(f"c={params['c']} sort={params['sort']} offset={params['offset']} -> code={data.get('code')} total={total} items={len(lst)} sample={ids}")
            else:
                print(params, "NO JSONP:", r.text[:150])


if __name__ == "__main__":
    asyncio.run(main())