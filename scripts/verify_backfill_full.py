"""Post-backfill verification suite.

1. Retry the 2 failed fetches (sid 59865, 38268).
2. Audit every backup JSONL row: new must be a precision extension or
   strictly newer than old (violations = real errors).
3. 100-row spot check: re-fetch detail pages, compare against DB.
4. Same/skip sampling + final distribution + duplicate listing check.
"""
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx

from app.algorithms.versions import clean_version, version_is_newer
from app.collectors.base import CollectedItem
from app.collectors.tencent import TencentCollector

RETRY_SIDS = ["59865", "38268"]
SPOT_N = 100

BACKUP_DIR = ROOT / "data" / "backups"
DB = ROOT / "data" / "radar.db"


def upgrade_ok(old: str, new: str) -> bool:
    if not old or not new or old == new:
        return False
    try:
        from packaging.version import Version

        old_rel = Version(old).release
        new_rel = Version(new).release
    except Exception:
        return False
    if len(new_rel) > len(old_rel) and new_rel[: len(old_rel)] == old_rel:
        return True
    return version_is_newer(new, old)


def audit_backup() -> tuple[int, list[dict]]:
    violations = []
    total = 0
    for f in sorted(BACKUP_DIR.glob("backfill_tencent_versions_*.jsonl")):
        if "spot" in f.name:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            total += 1
            if not upgrade_ok(row["old_version"], row["new_version"]):
                violations.append(row)
    return total, violations


def db_stats(cur: sqlite3.Cursor) -> dict:
    segs = {}
    for (seg, n) in cur.execute(
        "SELECT (length(version_claimed)-length(replace(version_claimed,'.',''))+1) AS seg, count(*) "
        "FROM store_listings WHERE source='tencent' AND version_claimed IS NOT NULL AND version_claimed != '' "
        "GROUP BY seg"
    ):
        segs[seg] = n
    total = list(cur.execute("SELECT count(*) FROM store_listings WHERE source='tencent'"))[0][0]
    dup_sids = list(
        cur.execute(
            "SELECT store_item_id, count(*) FROM store_listings WHERE source='tencent' "
            "GROUP BY store_item_id HAVING count(*) > 1 LIMIT 5"
        )
    )
    null_ver = list(
        cur.execute("SELECT count(*) FROM store_listings WHERE source='tencent' AND (version_claimed IS NULL OR version_claimed='')")
    )[0][0]
    return {"total": total, "segs": segs, "dup_sids": dup_sids, "null_ver": null_ver}


async def main() -> None:
    con = sqlite3.connect(str(DB), timeout=30)
    cur = con.cursor()

    # 1) retry failed
    print("=== 1. 重试失败的 2 条 ===")
    collector = TencentCollector()
    client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=30,
        headers={
            "User-Agent": collector.settings.user_agent,
            "From": collector.settings.contact_email,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )
    retry_backup = BACKUP_DIR / "backfill_tencent_versions_retry.jsonl"
    rbh = open(retry_backup, "a", encoding="utf-8")
    for sid in RETRY_SIDS:
        row = cur.execute(
            "SELECT id, name, version_claimed, detail_url FROM store_listings "
            "WHERE source='tencent' AND store_item_id=?",
            (sid,),
        ).fetchone()
        if not row:
            print(f"  sid={sid}: 库中不存在")
            continue
        lid, name, old_ver, url = row
        print(f"  sid={sid} {name}: 库中={old_ver}")
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                print(f"    重试仍失败: HTTP {resp.status_code}")
                continue
            base = CollectedItem(source="tencent", store_item_id=sid, name=name, version_claimed=old_ver)
            parsed = collector.parse_detail_page(resp.text, str(resp.url), base)
            new_ver = parsed.version_claimed
            print(f"    详情页={new_ver}")
            if new_ver and upgrade_ok(old_ver, new_ver):
                rbh.write(json.dumps({"id": lid, "sid": sid, "name": name, "old_version": old_ver, "new_version": new_ver}, ensure_ascii=False) + "\n")
                con.execute("UPDATE store_listings SET version_claimed=? WHERE id=?", (new_ver, lid))
                con.commit()
                print(f"    -> 已写入 {new_ver}")
            else:
                print("    -> 跳过(不满足升级条件)")
        except Exception as exc:
            print(f"    重试异常: {exc}")
    rbh.close()
    await client.aclose()

    # 2) backup audit
    print("\n=== 2. 备份全量审计 ===")
    total, violations = audit_backup()
    print(f"  备份行数: {total}, 违规(old->new 不满足规则): {len(violations)}")
    for v in violations[:10]:
        print(f"    VIOLATION {v}")

    # 3) spot check 100
    print(f"\n=== 3. {SPOT_N} 条随机抽检 ===")
    rows = cur.execute(
        "SELECT store_item_id, name, version_claimed, detail_url FROM store_listings "
        "WHERE source='tencent' AND detail_url IS NOT NULL AND detail_url != '' "
        "AND version_claimed IS NOT NULL AND version_claimed != '' "
        "AND (length(version_claimed)-length(replace(version_claimed,'.',''))+1) >= 3 "
        "ORDER BY RANDOM() LIMIT ?",
        (SPOT_N,),
    ).fetchall()
    client2 = httpx.AsyncClient(
        follow_redirects=True,
        timeout=30,
        headers={
            "User-Agent": collector.settings.user_agent,
            "From": collector.settings.contact_email,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        },
    )
    match = newer = mismatch = nover = fail = 0
    mismatch_rows = []
    for sid, name, db_ver, url in rows:
        try:
            resp = await client2.get(url)
            if resp.status_code != 200:
                fail += 1
                continue
            base = CollectedItem(source="tencent", store_item_id=sid, name=name, version_claimed=db_ver)
            parsed = collector.parse_detail_page(resp.text, str(resp.url), base)
            page_ver = clean_version(parsed.version_claimed)
        except Exception:
            fail += 1
            continue
        if not page_ver:
            nover += 1
            continue
        if page_ver == db_ver:
            match += 1
        elif upgrade_ok(db_ver, page_ver):
            newer += 1  # store updated since backfill, normal
        else:
            mismatch += 1
            mismatch_rows.append((sid, name, db_ver, page_ver))
    await client2.aclose()
    print(f"  一致={match}, 源已更新(正常)={newer}, 不一致={mismatch}, 页面无版本={nover}, 抓取失败={fail}")
    for r in mismatch_rows:
        print(f"    MISMATCH sid={r[0]} {r[1]}: 库={r[2]} vs 详情页={r[3]}")

    # 4) final stats
    print("\n=== 4. 最终统计 ===")
    stats = db_stats(cur)
    print(f"  腾讯源 listing 总数: {stats['total']}")
    print(f"  版本段数分布: {dict(sorted(stats['segs'].items()))}")
    print(f"  无版本条目: {stats['null_ver']}")
    print(f"  重复 store_item_id(前5): {stats['dup_sids'] or '无'}")
    # same/skip 抽样
    same_rows = cur.execute(
        "SELECT store_item_id, name, version_claimed FROM store_listings "
        "WHERE source='tencent' AND (length(version_claimed)-length(replace(version_claimed,'.',''))+1) <= 2 "
        "LIMIT 5"
    ).fetchall()
    print(f"  仍为简写(<=2段)的条目示例(应为 same/skip 类): {same_rows}")
    con.close()


asyncio.run(main())