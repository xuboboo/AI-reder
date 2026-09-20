"""决策守卫：software_heat_snapshots.software_id 刻意不建 FK。

热榜快照是史实时间序列：software_entities 的身份合并/清理不应级联清除
快照（史实一旦清除不可恢复）；且生产 PG 里存量快照的 software_id 本就
可能无主，未来的 ALTER TABLE ADD CONSTRAINT 会因存量孤儿直接失败。
若有人“顺手”在模型里补 FK，这里第一时间红，避免带病迁移上线。
（盘点现状用 scripts/check_heat_orphans.py。）
"""
from __future__ import annotations

from app.models import Base


def test_heat_snapshot_declares_no_fk_to_software_entities() -> None:
    """metadata 里不得存在任何指向 software_entities 的外键约束。"""
    table = Base.metadata.tables["software_heat_snapshots"]
    offenders = [
        fk
        for fk in table.foreign_keys
        # ForeignKey.referred_table 在未解析的 metadata 上不可用；
        # target_fullname 形如 "software_entities.id"（或 schema 限定），
        # 倒数第二段恒为表名。
        if fk.target_fullname.split(".")[-2] == "software_entities"
    ]
    assert offenders == []


def test_heat_snapshot_software_id_is_plain_column() -> None:
    """software_id 仍是普通 String 列，列级未挂任何 ForeignKey。"""
    table = Base.metadata.tables["software_heat_snapshots"]
    column = table.c.software_id
    assert column.nullable is False
    assert not column.foreign_keys
