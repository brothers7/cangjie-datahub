"""知识图谱领域枚举（Neo4j 迁移后从 db/models/kg.py 外迁）。

枚举序列化值与原关系表完全一致（str 枚举的 value），
保证迁移工具与历史数据导出文件无需转换。
"""
from __future__ import annotations

import enum


class MetricStatus(str, enum.Enum):
    ACTIVE = "active"
    DEPRECATED = "deprecated"
    MERGED = "merged"


class DimensionType(str, enum.Enum):
    TIME = "time"
    GEO = "geo"
    CHANNEL = "channel"
    PRODUCT = "product"
    USER_SEGMENT = "user_segment"
    DEPT = "dept"
    OTHER = "other"


class EdgeType(str, enum.Enum):
    METRIC_ON_TABLE = "METRIC_ON_TABLE"
    DIM_ON_TABLE = "DIM_ON_TABLE"
    METRIC_DIM_ALLOWED = "METRIC_DIM_ALLOWED"
    METRIC_DIM_FORBIDDEN = "METRIC_DIM_FORBIDDEN"
    METRIC_PARENT = "METRIC_PARENT"
    TABLE_JOIN = "TABLE_JOIN"
    # Neo4j 迁移新增：替代原 kg_metrics.merged_into_id 自引用列
    MERGED_INTO = "MERGED_INTO"


class EntityType(str, enum.Enum):
    METRIC = "metric"
    DIMENSION = "dimension"
    TABLE = "table"


class RuleType(str, enum.Enum):
    FORBIDDEN_DIM_COMBO = "forbidden_dim_combo"
    METRIC_VALUE_RANGE = "metric_value_range"
    METRIC_AGG_REQUIRED = "metric_agg_required"
    METRIC_DEF_REQUIRED = "metric_def_required"


class RuleSeverity(str, enum.Enum):
    BLOCK = "block"
    WARN = "warn"
