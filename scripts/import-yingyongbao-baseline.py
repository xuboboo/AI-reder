"""Import a validated operator workbook without any HTTP requests."""
import asyncio
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.yingyongbao_baseline import load_baselines, import_baselines
from app.db import SessionLocal


async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("workbook",type=Path)
    args=parser.parse_args()
    apps,versions,digest=load_baselines(args.workbook)
    async with SessionLocal() as session:
        result=await import_baselines(session,apps,versions,digest)
    print(json.dumps({**result,"source_sha256":digest}))

if __name__=="__main__":
    asyncio.run(main())
