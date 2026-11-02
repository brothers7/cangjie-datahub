"""知识图谱 DTO：属性名与原 SQLAlchemy ORM 实体一一对应。

「换引擎不换接口」的载体：service/builder/merger/API 层原本直接操作 ORM 对象，
迁移后操作这些 DTO。所有 id 一律为 UUID 字符串（Neo4j 属性存字符串）；
merger.py 的 setattr 保护逻辑要求 DTO 可变（不用 frozen dataclass）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.db.models.metadata import SourceKind
from app.kg.types import DimensionType, MetricStatus, RuleSeverity, RuleType


@dataclass
class KgMetricDTO:
    id: str
    name: str
    aliases: list = field(default_factory=list)
    business_def: str = ""
    formula: str = ""
    agg_function: str | None = None
    unit: str = ""
    value_range: list | None = None          # [min, max]
    period_grain: str = "day"
    business_domain: str = "general"
    table_id: str | None = None              # meta_tables.id 字符串
    column_id: str | None = None             # meta_columns.id 字符串
    parent_metric_id: str | None = None      # 由 METRIC_PARENT 边回填
    status: MetricStatus = MetricStatus.ACTIVE
    merged_into_id: str | None = None        # 由 MERGED_INTO 边回填
    confidence: float = 0.0
    source: SourceKind = SourceKind.AUTO
    edited_fields: list = field(default_factory=list)
    lock_version: int = 0
    created_at: str | None = None
    updated_at: str | None = None


@dataclass
class KgDimensionDTO:
    id: str
    name: str
    aliases: list = field(default_factory=list)
    description: str = ""
    dimension_type: DimensionType = DimensionType.OTHER
    value_examples: list = field(default_factory=list)
    # 由 DIM_ON_TABLE 边回填：[{table_id, table_name, column_id, column_name}]
    related_columns: list = field(default_factory=list)
    status: MetricStatus = MetricStatus.ACTIVE
    source: SourceKind = SourceKind.AUTO
    edited_fields: list = field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


@dataclass
class KgTableDTO:
    """表镜像节点：id 复用 meta_tables.id，跨库对齐无需映射表。"""
    id: str
    table_name: str
    datasource_id: str | None = None
    schema_name: str = ""
    layer: str = "unknown"
    comment: str = ""


@dataclass
class KgEdgeDTO:
    src_type: str          # EntityType value
    src_id: str
    dst_type: str
    dst_id: str
    edge_type: str         # EdgeType value
    properties: dict = field(default_factory=dict)
    source: SourceKind = SourceKind.AUTO


@dataclass
class KgRuleDTO:
    id: str
    rule_type: RuleType
    target_type: str = "global"              # metric / global
    target_id: str | None = None
    rule_config: dict = field(default_factory=dict)  # Neo4j 侧 JSON 字符串存储，store 层解码
    severity: RuleSeverity = RuleSeverity.BLOCK
    message: str = ""
    enabled: bool = True
    source: SourceKind = SourceKind.AUTO
    created_at: str | None = None
    updated_at: str | None = None
