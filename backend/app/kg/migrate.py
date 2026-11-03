"""KG 迁移 CLI：关系表 ⇄ Neo4j（完全替换方案的一次性搬运 + 对账 + 回退）。

用法（在 backend/ 下）：

    python -m app.kg.migrate dump --out kg_dump.json      # RDB kg_* 四表 → JSON（兼作备份）
    python -m app.kg.migrate import --in kg_dump.json     # JSON → Neo4j（MERGE 幂等，可重跑）
    python -m app.kg.migrate import --in kg_dump.json --dry-run
    python -m app.kg.migrate verify                       # RDB 计数 vs Neo4j 计数对账
    python -m app.kg.migrate import --to-rdb              # 回退：Neo4j 全量 → kg_* 表
    python -m app.kg.migrate import --to-rdb --in kg_dump.json  # 回退也可用备份文件

关键事实（读旧库实测确认）：
- sa.Enum(native_enum=False) 落库存枚举 **name**（"ACTIVE"/"METRIC_DIM_ALLOWED"），
  Neo4j 侧统一存 **value**（"active"/"METRIC_DIM_ALLOWED"），dump 时做 name→value
  归一，回退时做 value→name 还原；
- SQLite 的 UUIDType 落 32 位无横线 hex，dump 统一归一为带横线 UUID 字符串；
- JSON 列 SQLite 读回是文本、PG JSONB 读回是已解析对象，dump 统一解析成对象。

dump 一律用 text() 原生 SQL：迁移完成后旧 ORM 模型（db/models/kg.py）会被删除。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import text

from app.db.models.metadata import SourceKind
from app.db.neo4j import close_driver, get_kg
from app.db.session import dispose_engine, get_engine
from app.kg.types import (DimensionType, EdgeType, EntityType, MetricStatus,
                          RuleSeverity, RuleType)

logger = logging.getLogger(__name__)

KG_TABLES = ("kg_metrics", "kg_dimensions", "kg_edges", "kg_validation_rules")

# 每张表的列形态（dump 归一 / 回退还原共用）
_TABLE_SPECS: dict[str, dict] = {
    "kg_metrics": {
        "uuid": {"id", "table_id", "column_id", "parent_metric_id", "merged_into_id"},
        "json": {"aliases", "value_range", "edited_fields"},
        "enum": {"status": MetricStatus, "source": SourceKind},
        "ts": {"created_at", "updated_at"},
    },
    "kg_dimensions": {
        "uuid": {"id"},
        "json": {"aliases", "value_examples", "related_columns"},
        "enum": {"dimension_type": DimensionType, "status": MetricStatus,
                 "source": SourceKind},
        "ts": {"created_at", "updated_at"},
    },
    "kg_edges": {
        "uuid": {"id", "src_id", "dst_id"},
        "json": {"properties"},
        "enum": {"src_type": EntityType, "dst_type": EntityType,
                 "edge_type": EdgeType, "source": SourceKind},
        "ts": {"created_at", "updated_at"},
    },
    "kg_validation_rules": {
        "uuid": {"id", "target_id"},
        "json": {"rule_config"},
        "enum": {"rule_type": RuleType, "severity": RuleSeverity,
                 "source": SourceKind},
        "bool": {"enabled"},
        "ts": {"created_at", "updated_at"},
    },
}

_JSON_DEFAULT = {"aliases": list, "value_examples": list, "edited_fields": list,
                 "related_columns": list, "properties": dict, "rule_config": dict,
                 "value_range": lambda: None}


# ==================== 序列化辅助 ====================

def _uuid_str(v) -> str | None:
    """归一为带横线 UUID 字符串（容忍 UUID 对象 / 32-hex / 已带横线）。"""
    if v is None or v == "":
        return None
    if isinstance(v, uuid.UUID):
        return str(v)
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, AttributeError, TypeError):
        return str(v)


def _json_val(v, col: str):
    if v is None:
        return _JSON_DEFAULT.get(col, dict)()
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return _JSON_DEFAULT.get(col, dict)()
    return v


def _ts_str(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _enum_value_of(cls, v) -> str | None:
    """枚举成员 / value / name → value 字符串（dump 方向）。"""
    if v is None:
        return None
    if isinstance(v, cls):
        return v.value
    s = str(v)
    try:
        return cls(s).value
    except ValueError:
        pass
    try:
        return cls[s].value
    except KeyError:
        return s


def _enum_name_of(cls, v) -> str | None:
    """枚举成员 / value / name → name 字符串（回退 RDB 方向，旧 sa.Enum 按 name 存取）。"""
    if v is None:
        return None
    if isinstance(v, cls):
        return v.name
    s = str(v)
    try:
        return cls(s).name
    except ValueError:
        pass
    try:
        return cls[s].name
    except KeyError:
        return s


def _norm_related_columns(v) -> list:
    """related_columns 嵌套的 table_id/column_id 也归一为带横线 UUID。"""
    out = []
    for rel in v or []:
        if not isinstance(rel, dict):
            continue
        out.append({**rel,
                    "table_id": _uuid_str(rel.get("table_id")),
                    "column_id": _uuid_str(rel.get("column_id"))})
    return out


# ==================== dump ====================

def _dump_row(table: str, row: dict) -> dict:
    spec = _TABLE_SPECS[table]
    out = {}
    for k, v in row.items():
        if k in spec["uuid"]:
            out[k] = _uuid_str(v)
        elif k in spec["json"]:
            out[k] = _json_val(v, k)
        elif k in spec["enum"]:
            out[k] = _enum_value_of(spec["enum"][k], v)
        elif k in spec.get("bool", ()):
            out[k] = bool(v)
        elif k in spec["ts"]:
            out[k] = _ts_str(v)
        else:
            out[k] = v
    if table == "kg_dimensions":
        out["related_columns"] = _norm_related_columns(out.get("related_columns"))
    return out


async def cmd_dump(out_path: str, source: str = "rdb") -> int:
    if source == "neo4j":
        # 迁移完成后的日常备份：直接从图库全量导出（与 import 输入同构）
        data = await get_kg().export_graph()
        payload = {"version": 1,
                   "dumped_at": datetime.now(timezone.utc).isoformat(),
                   "source": "neo4j", **data}
        Path(out_path).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"dump(neo4j) 完成 → {out_path}："
              + " ".join(f"{k}={len(v)}" for k, v in data.items()))
        return 0
    engine = get_engine()
    async with engine.connect() as conn:
        existing = set(await conn.run_sync(
            lambda sync_conn: sa.inspect(sync_conn).get_table_names()))
        data: dict[str, list] = {}
        missing: list[str] = []
        for table in KG_TABLES:
            if table not in existing:
                missing.append(table)
                data[table] = []
                continue
            result = await conn.execute(text(f"SELECT * FROM {table}"))
            data[table] = [_dump_row(table, dict(r)) for r in result.mappings()]
    payload = {
        "version": 1,
        "dumped_at": datetime.now(timezone.utc).isoformat(),
        "metrics": data["kg_metrics"],
        "dimensions": data["kg_dimensions"],
        "edges": data["kg_edges"],
        "rules": data["kg_validation_rules"],
        "missing_tables": missing,
    }
    Path(out_path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    for t in missing:
        print(f"警告：表 {t} 不存在（可能已执行 drop migration），按空集导出")
    print(f"dump 完成 → {out_path}："
          f"metrics={len(payload['metrics'])} dimensions={len(payload['dimensions'])} "
          f"edges={len(payload['edges'])} rules={len(payload['rules'])}")
    return 0


# ==================== import（→ Neo4j / 回退 → RDB） ====================

async def cmd_import(in_file: str, dry_run: bool, to_rdb: bool) -> int:
    if to_rdb:
        if in_file and Path(in_file).exists():
            data = json.loads(Path(in_file).read_text(encoding="utf-8"))
        else:
            # 默认从 Neo4j 全量导出（回退场景：先切回旧代码再执行 alembic downgrade）
            print("未提供有效 --in 文件，从 Neo4j export_graph 全量导出")
            data = await get_kg().export_graph()
        return await _import_to_rdb(data, dry_run)

    data = json.loads(Path(in_file).read_text(encoding="utf-8"))
    summary = {k: len(data.get(k) or [])
               for k in ("tables", "metrics", "dimensions", "edges", "rules")}
    if dry_run:
        print(f"dry-run：将导入 {summary}（未写入）")
        return 0
    # 先确保唯一约束/索引存在（独立使用本工具时不依赖应用 bootstrap）
    from app.db.neo4j import init_constraints
    await init_constraints()
    result = await get_kg().import_graph(data)
    print(f"import 完成（MERGE 幂等，可重跑）：{result}")
    return 0


# ---- 回退：写回 kg_* 关系表 ----

_RDB_COLS: dict[str, list[str]] = {
    "kg_metrics": ["id", "name", "aliases", "business_def", "formula", "agg_function",
                   "unit", "value_range", "period_grain", "business_domain",
                   "table_id", "column_id", "parent_metric_id", "status",
                   "merged_into_id", "confidence", "source", "edited_fields",
                   "lock_version", "created_at", "updated_at"],
    "kg_dimensions": ["id", "name", "aliases", "description", "dimension_type",
                      "value_examples", "related_columns", "status", "source",
                      "edited_fields", "created_at", "updated_at"],
    "kg_edges": ["id", "src_type", "src_id", "dst_type", "dst_id", "edge_type",
                 "properties", "source", "created_at", "updated_at"],
    "kg_validation_rules": ["id", "rule_type", "target_type", "target_id",
                            "rule_config", "severity", "message", "enabled",
                            "source", "created_at", "updated_at"],
}


def _insert_sql(table: str, pg: bool):
    spec = _TABLE_SPECS[table]
    cols = _RDB_COLS[table]
    exprs = []
    for c in cols:
        if pg and c in spec["json"]:
            exprs.append(f"CAST(:{c} AS JSONB)")
        elif pg and c in spec["ts"]:
            exprs.append(f"CAST(:{c} AS TIMESTAMPTZ)")
        else:
            exprs.append(f":{c}")
    return text(f"INSERT INTO {table} ({', '.join(cols)})"
                f" VALUES ({', '.join(exprs)})")


def _rdb_row(table: str, item: dict, now: str) -> dict:
    spec = _TABLE_SPECS[table]
    row = {}
    for c in _RDB_COLS[table]:
        v = item.get(c)
        if c in spec["enum"]:
            v = _enum_name_of(spec["enum"][c], v)
        elif c in spec["json"]:
            v = json.dumps(v if v is not None else _JSON_DEFAULT.get(c, dict)(),
                           ensure_ascii=False)
        elif c in spec["ts"]:
            v = v or now
        row[c] = v
    return row


def _synth_edges(data: dict, now: str) -> list[dict]:
    """旧 kg_edges 含 METRIC_ON_TABLE/DIM_ON_TABLE/METRIC_PARENT 行，
    回退时从实体字段重建（MERGED_INTO 是 Neo4j 新增类型，旧代码不认识，跳过）。
    按 uq_edge 五元组内存去重。"""
    rows: dict[tuple, dict] = {}

    def add(edge_type: str, src_type: str, src_id, dst_type: str, dst_id,
            props: dict, source) -> None:
        if not src_id or not dst_id:
            return
        key = (edge_type, src_type, str(src_id), dst_type, str(dst_id))
        if key in rows:
            return
        rows[key] = {
            "id": str(uuid.uuid4()), "src_type": src_type, "src_id": str(src_id),
            "dst_type": dst_type, "dst_id": str(dst_id), "edge_type": edge_type,
            "properties": props or {}, "source": source or SourceKind.AUTO.value,
            "created_at": now, "updated_at": now,
        }

    for e in data.get("edges") or []:
        et = e.get("edge_type")
        if et == EdgeType.MERGED_INTO.value:
            continue  # 旧库用 kg_metrics.merged_into_id 列表达
        add(str(et), str(e.get("src_type")), e.get("src_id"),
            str(e.get("dst_type")), e.get("dst_id"),
            e.get("properties"), e.get("source"))
    for m in data.get("metrics") or []:
        src = m.get("source")
        if m.get("table_id"):
            add(EdgeType.METRIC_ON_TABLE.value, EntityType.METRIC.value, m.get("id"),
                EntityType.TABLE.value, m.get("table_id"), {}, src)
        if m.get("parent_metric_id"):
            add(EdgeType.METRIC_PARENT.value, EntityType.METRIC.value, m.get("id"),
                EntityType.METRIC.value, m.get("parent_metric_id"), {}, src)
    for d in data.get("dimensions") or []:
        for rel in d.get("related_columns") or []:
            add(EdgeType.DIM_ON_TABLE.value, EntityType.DIMENSION.value, d.get("id"),
                EntityType.TABLE.value, rel.get("table_id"), {}, d.get("source"))
    return list(rows.values())


async def _import_to_rdb(data: dict, dry_run: bool) -> int:
    engine = get_engine()
    pg = engine.dialect.name == "postgresql"
    async with engine.connect() as conn:
        existing = set(await conn.run_sync(
            lambda sync_conn: sa.inspect(sync_conn).get_table_names()))
    missing = [t for t in KG_TABLES if t not in existing]
    if missing:
        print(f"错误：回退目标表不存在，先执行 alembic downgrade 重建: "
              f"{', '.join(missing)}")
        return 2

    now = datetime.now(timezone.utc).isoformat()
    batches = {
        "kg_metrics": [_rdb_row("kg_metrics", m, now)
                       for m in data.get("metrics") or []],
        "kg_dimensions": [_rdb_row("kg_dimensions", d, now)
                          for d in data.get("dimensions") or []],
        "kg_edges": [_rdb_row("kg_edges", e, now) for e in _synth_edges(data, now)],
        "kg_validation_rules": [_rdb_row("kg_validation_rules", r, now)
                                for r in data.get("rules") or []],
    }
    if dry_run:
        print(f"dry-run：将回写 { {k: len(v) for k, v in batches.items()} }（未写入）")
        return 0
    async with engine.begin() as conn:
        for table in KG_TABLES:
            rows = batches[table]
            stmt = _insert_sql(table, pg)
            for i in range(0, len(rows), 500):
                chunk = rows[i:i + 500]
                if chunk:
                    await conn.execute(stmt, chunk)
    print(f"回退写入完成：{ {k: len(v) for k, v in batches.items()} }")
    return 0


# ==================== verify ====================

async def cmd_verify() -> int:
    kg = get_kg()
    neo = await kg.counts()
    engine = get_engine()
    rdb: dict[str, int | None] = {}
    async with engine.connect() as conn:
        existing = set(await conn.run_sync(
            lambda sync_conn: sa.inspect(sync_conn).get_table_names()))
        for table in KG_TABLES:
            if table in existing:
                rdb[table] = int((await conn.execute(
                    text(f"SELECT count(*) FROM {table}"))).scalar() or 0)
            else:
                rdb[table] = None

    # 边对账口径：旧 kg_edges 不含 MERGED_INTO（那是 Neo4j 新增的列替边），
    # 其余类型（含 METRIC_ON_TABLE/DIM_ON_TABLE）两边一一对应
    neo_edges = neo.get("edges", 0) - neo.get(
        f"edges:{EdgeType.MERGED_INTO.value}", 0)
    pairs = [
        ("kg_metrics", rdb["kg_metrics"], neo.get("metrics", 0)),
        ("kg_dimensions", rdb["kg_dimensions"], neo.get("dimensions", 0)),
        ("kg_validation_rules", rdb["kg_validation_rules"], neo.get("rules", 0)),
        ("kg_edges", rdb["kg_edges"], neo_edges),
    ]
    bad = 0
    print(f"{'表':<24}{'RDB':>10}{'Neo4j':>10}{'差异':>8}")
    for name, rdb_n, neo_n in pairs:
        if rdb_n is None:
            print(f"{name:<24}{'（表不存在）':>10}{neo_n:>10}{neo_n:>8}")
            bad += neo_n
            continue
        diff = neo_n - rdb_n
        print(f"{name:<24}{rdb_n:>10}{neo_n:>10}{diff:>8}")
        bad += abs(diff)
    print("Neo4j 边明细："
          + ", ".join(f"{k}={v}" for k, v in sorted(neo.items())
                      if k.startswith("edges:")))
    if bad:
        print(f"对账失败：差异总量 {bad}")
        return 1
    print("对账通过")
    return 0


# ==================== 入口 ====================

async def _run_cmd(args) -> int:
    try:
        if args.cmd == "dump":
            return await cmd_dump(args.out, source=getattr(args, "source", "rdb"))
        if args.cmd == "import":
            return await cmd_import(args.in_file, args.dry_run, args.to_rdb)
        if args.cmd == "verify":
            return await cmd_verify()
        return 2
    finally:
        await close_driver()
        dispose_engine()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.kg.migrate",
        description="KG 迁移：RDB kg_* 四表 ⇄ Neo4j（dump / import / verify / --to-rdb 回退）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_dump = sub.add_parser("dump", help="图谱导出 JSON：默认读 RDB kg_* 四表（切换前备份）；"
                                         "--source neo4j 读图库（迁移完成后的日常备份）")
    p_dump.add_argument("--out", default="kg_dump.json", help="输出文件路径")
    p_dump.add_argument("--source", choices=["rdb", "neo4j"], default="rdb")

    p_import = sub.add_parser("import", help="JSON → Neo4j（MERGE 幂等可重跑）；"
                                             "--to-rdb 为回退方向")
    p_import.add_argument("--in", dest="in_file", default="kg_dump.json",
                          help="输入文件路径")
    p_import.add_argument("--dry-run", action="store_true", help="只打印计划，不写入")
    p_import.add_argument("--to-rdb", action="store_true",
                          help="回退：写回 kg_* 关系表（表需已由 alembic downgrade 重建）")

    sub.add_parser("verify", help="RDB 四表计数 vs Neo4j 计数对账（差异非零退出码）")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return asyncio.run(_run_cmd(args))


if __name__ == "__main__":
    sys.exit(main())
