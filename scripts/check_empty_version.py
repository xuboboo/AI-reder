"""Check exact version value for a live-but-versionless qihoo360 item."""
import asyncio

import httpx

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


async def main() -> None:
    async with httpx.AsyncClient(timeout=12, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for sid in ["2000000862", "2000002889"]:
            r = await c.get("https://bapi.safe.360.cn/soft/info", params={"softid": sid},
                            headers={"Referer": "https://baoku.360.cn/"})
            info = ((r.json() or {}).get("data") or {}).get("info") or {}
            print(f"sid={sid} version={info.get('version')!r} date={info.get('date')!r} name={info.get('softname')!r}")
            # maybe version is nested or in another field
            for k, v in info.items():
                if v and str(v) not in ("", "None"):
                    print(f"    {k}={v}")


if __name__ == "__main__":
    asyncio.run(main())