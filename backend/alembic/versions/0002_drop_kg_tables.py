"""drop kg 四表：知识图谱迁移 Neo4j（完全替换）。

Revision ID: 0002_drop_kg_tables
Revises: 0001_baseline
Create Date: 2026-11-03

说明：
- upgrade：按 kg_edges → kg_validation_rules → kg_dimensions → kg_metrics 顺序
  DROP TABLE IF EXISTS（kg_edges/kg_metrics 间无外键依赖 kg 以外表，顺序仅为
  防御性约定）。切换前务必先 `python -m app.kg.migrate dump` 备份。
- downgrade：重建四表结构（字段类型对照旧 ORM db/models/kg.py），
  UUID 列用 String(36) 以兼容 SQLite/PG 双方言（与 0001 基线的
  create_all 产物在 SQLite 上同为文本存储；PG 上回退后由旧代码的
  UUIDType 读写兼容 str）。数据靠 `python -m app.kg.migrate import --to-rdb` 恢复。
  注意：table_id/column_id 到 meta_* 的外键不重建（String(36) 与 meta 表
  UUID 列类型不一致，PG 上无法建 FK），旧代码对该 FK 无运行时依赖。
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_drop_kg_tables"
down_revision: str | Sequence[str] | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DROP_ORDER = ("kg_edges", "kg_validation_rules", "kg_dimensions", "kg_metrics")


def upgrade() -> None:
    for table in _DROP_ORDER:
        op.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))


def _ts_cols() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def downgrade() -> None:
    from app.db.models.base import JSONType

    op.create_table(
        "kg_metrics",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False, unique=True, index=True),
        sa.Column("aliases", JSONType, nullable=False),
        sa.Column("business_def", sa.Text, nullable=False),
        sa.Column("formula", sa.Text, nullable=False),
        sa.Column("agg_function", sa.String(32), nullable=True),
        sa.Column("unit", sa.String(32), nullable=False),
        sa.Column("value_range", JSONType, nullable=True),
        sa.Column("period_grain", sa.String(16), nullable=False),
        sa.Column("business_domain", sa.String(64), nullable=False),
        sa.Column("table_id", sa.String(36), nullable=True, index=True),
        sa.Column("column_id", sa.String(36), nullable=True),
        sa.Column("parent_metric_id", sa.String(36),
                  sa.ForeignKey("kg_metrics.id"), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("merged_into_id", sa.String(36),
                  sa.ForeignKey("kg_metrics.id"), nullable=True),
        sa.Column("confidence", sa.Float, nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("edited_fields", JSONType, nullable=False),
        sa.Column("lock_version", sa.Integer, nullable=False),
        *_ts_cols(),
    )

    op.create_table(
        "kg_dimensions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False, unique=True, index=True),
        sa.Column("aliases", JSONType, nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("dimension_type", sa.String(16), nullable=False),
        sa.Column("value_examples", JSONType, nullable=False),
        sa.Column("related_columns", JSONType, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("edited_fields", JSONType, nullable=False),
        *_ts_cols(),
    )

    op.create_table(
        "kg_edges",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("src_type", sa.String(16), nullable=False),
        sa.Column("src_id", sa.String(36), nullable=False, index=True),
        sa.Column("dst_type", sa.String(16), nullable=False),
        sa.Column("dst_id", sa.String(36), nullable=False, index=True),
        sa.Column("edge_type", sa.String(32), nullable=False, index=True),
        sa.Column("properties", JSONType, nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        *_ts_cols(),
        sa.UniqueConstraint("edge_type", "src_type", "src_id", "dst_type", "dst_id",
                            name="uq_edge"),
    )

    op.create_table(
        "kg_validation_rules",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("rule_type", sa.String(32), nullable=False),
        sa.Column("target_type", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=True),
        sa.Column("rule_config", JSONType, nullable=False),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("message", sa.String(255), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        *_ts_cols(),
    )
