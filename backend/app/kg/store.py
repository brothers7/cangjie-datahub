"""图谱领域存取层（Neo4j）：对上层只暴露领域 API，不暴露裸 Cypher。

设计约定（全库统一，改动前先读这里）：

1. **ID 全部是 UUID 字符串**：KgTable 镜像节点复用 meta_tables.id，
   指标/维度/规则沿用迁移前 kg_* 表的主键字符串，跨库 join 零映射。
2. **属性编解码集中在 codec 区**：Neo4j 不支持嵌套 JSON——
   aliases/value_examples/edited_fields 存原生字符串数组，
   value_range 存原生数值数组，TABLE_JOIN 的 join_keys 拍平为 left_key/right_key，
   rule_config 序列化为 JSON 字符串（属性名 rule_config_json）。
3. **关系去重**：社区版无关系唯一约束，所有建边走 MERGE；
   批量场景由调用方先取 known-set（table_edge_keys / edge_keys）做内存差集，
   再 UNWIND 一批 MERGE，禁止逐边单条 MERGE（性能红线，见 test_perf_batch）。
4. **墓碑保护**：builder 重建实体必须先按 (table_id, column_id) / name 查到 DTO、
   过 merger.is_tombstoned / is_fully_protected 判断后再决定写不写；
   绝不用 MERGE 按 name 盲建——那会把人工废弃的指标复活。
5. **DTO 可变**：返回的 DTO 会被 merger.apply_auto_merge / mark_edited 原地改，
   改完由 update_* 持久化；store 自身不做保护语义判断。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from app.db.models.metadata import SourceKind
from app.kg.dto import (KgDimensionDTO, KgEdgeDTO, KgMetricDTO, KgRuleDTO, KgTableDTO)
from app.kg.types import (DimensionType, EdgeType, EntityType, MetricStatus,
                          RuleSeverity, RuleType)

__all__ = [
    "KgStore", "KgDuplicateError", "KgConflictError",
    "metric_to_props", "metric_from_node", "dimension_to_props", "dimension_from_node",
    "edge_to_rel_props", "edge_from_rel", "rule_to_props", "rule_from_node",
    # 实现所需类型在此 re-export，实现者勿改动本导入区
    "uuid", "datetime", "timezone", "SourceKind", "DimensionType", "EntityType",
    "RuleSeverity",
]

logger = logging.getLogger(__name__)


class KgDuplicateError(Exception):
    """唯一约束冲突（如指标名重复），API 层映射为 409/400。"""


class KgStore:
    """图谱存取入口。构造轻量（只持有 driver 引用），按需创建即可。"""

    def __init__(self, driver, database: str | None = None) -> None:
        self._driver = driver
        self._database = database

    # ==================== 指标：读 ====================

    async def get_metric(self, metric_id: str) -> KgMetricDTO | None:
        """按 id 取指标（含 parent_metric_id / merged_into_id 边回填）。"""
        raise NotImplementedError

    async def get_metrics_by_ids(self, ids: list[str]) -> list[KgMetricDTO]:
        """批量按 id 取指标；不保证顺序（调用方需要排序自行处理）。"""
        raise NotImplementedError

    async def get_metric_by_name(self, name: str) -> KgMetricDTO | None:
        raise NotImplementedError

    async def metric_name_exists(self, name: str, exclude_id: str | None = None) -> bool:
        """改名/新建前的重名检查。"""
        raise NotImplementedError

    async def find_metric_by_column(self, table_id: str, column_id: str) -> KgMetricDTO | None:
        """builder 幂等锚点：同表同物理列的已有指标（墓碑判定先于一切）。"""
        raise NotImplementedError

    async def list_metrics(self, *, status: MetricStatus | None = None,
                           datasource_id: str | None = None,
                           table_ids: list[str] | None = None,
                           domain: str | None = None,
                           limit: int | None = None,
                           order_by_name: bool = False) -> list[KgMetricDTO]:
        """指标列表。datasource_id 经 METRIC_ON_TABLE → KgTable 过滤；
        table_ids 直接按 table_id 属性过滤（权限收窄由调用方传入可见表集合）。
        """
        raise NotImplementedError

    async def metrics_on_table(self, table_id: str) -> list[KgMetricDTO]:
        """本表全部指标（不限状态，builder 建 ALLOWED 边前要过墓碑判定）。"""
        raise NotImplementedError

    # ==================== 维度：读 ====================

    async def get_dimension(self, dim_id: str) -> KgDimensionDTO | None:
        """按 id 取维度（related_columns 由 DIM_ON_TABLE 边回填）。"""
        raise NotImplementedError

    async def get_dimensions_by_ids(self, ids: list[str]) -> list[KgDimensionDTO]:
        raise NotImplementedError

    async def get_dimension_by_name(self, name: str) -> KgDimensionDTO | None:
        raise NotImplementedError

    async def list_dimensions(self, *, status: MetricStatus | None = None,
                              datasource_id: str | None = None,
                              limit: int | None = None,
                              order_by_name: bool = False) -> list[KgDimensionDTO]:
        """维度列表（related_columns 回填）。datasource_id 经 DIM_ON_TABLE → KgTable 过滤。"""
        raise NotImplementedError

    # ==================== 表镜像 ====================

    async def mirror_table(self, *, table_id: str, table_name: str,
                           datasource_id: str, schema_name: str = "",
                           layer: str = "unknown", comment: str = "") -> None:
        """scanner 写完 meta_tables 后同步镜像（MERGE 幂等）。"""
        raise NotImplementedError

    async def get_tables_by_ids(self, ids: list[str]) -> dict[str, KgTableDTO]:
        raise NotImplementedError

    async def delete_mirror_by_datasource(self, datasource_id: str) -> int:
        """删数据源时清理镜像表节点（DETACH DELETE），返回删除节点数。
        指标/维度节点保留——沿用原关系表语义（图谱实体独立于元数据生命周期）。
        """
        raise NotImplementedError

    # ==================== 指标/维度：写 ====================

    async def create_metric(self, props: dict) -> KgMetricDTO:
        """CREATE 新指标；name 撞唯一约束抛 KgDuplicateError。
        props 键与 KgMetricDTO 字段同名（id 缺省自动生成）。
        """
        raise NotImplementedError

    async def update_metric(self, metric_id: str, fields: dict,
                            expected_version: int | None = None) -> KgMetricDTO | None:
        """局部更新指标属性，返回更新后的 DTO；id 不存在返回 None。
        fields 值为 None 的键表示清空该属性（REMOVE）。
        expected_version 非 None 时做乐观锁 CAS：lock_version 不匹配抛 KgConflictError；
        None 时保持原「盲增」语义（兼容现状）。
        """
        raise NotImplementedError

    async def create_dimension(self, props: dict) -> KgDimensionDTO:
        """CREATE 新维度；name 撞唯一约束抛 KgDuplicateError。"""
        raise NotImplementedError

    async def update_dimension(self, dim_id: str, fields: dict) -> KgDimensionDTO | None:
        """局部更新维度属性（related_columns 不在此列——走 DIM_ON_TABLE 边）。"""
        raise NotImplementedError

    async def merge_metrics(self, src_id: str, dst_id: str,
                            merged_aliases: list[str]) -> None:
        """指标合并：dst 别名并入（merged_aliases 为合并后的完整列表），
        src 置 status=merged 并建 MERGED_INTO 边指向 dst。单事务完成。
        """
        raise NotImplementedError

    # ==================== 边 ====================

    async def merge_edge(self, edge: KgEdgeDTO) -> bool:
        """幂等建边（MERGE），返回是否新建。properties 按 codec 拍平。"""
        raise NotImplementedError

    async def merge_edges(self, edges: list[KgEdgeDTO]) -> int:
        """UNWIND 批量 MERGE（builder 的 ALLOWED 共现边必须走这里），返回新建数。"""
        raise NotImplementedError

    async def delete_edges_between(self, src_id: str, dst_id: str,
                                   edge_types: list[EdgeType]) -> int:
        """删除指定两端点之间指定类型的边（指标×维度矩阵编辑的换边操作）。"""
        raise NotImplementedError

    async def edges_by_type(self, edge_type: EdgeType, *,
                            src_ids: list[str] | None = None,
                            dst_ids: list[str] | None = None,
                            limit: int | None = None) -> list[KgEdgeDTO]:
        """按类型取边（可选按端点过滤）。properties 由 codec 还原。"""
        raise NotImplementedError

    async def edges_between_nodes(self, node_ids: list[str],
                                  limit: int = 2000) -> list[KgEdgeDTO]:
        """两端都在 node_ids 集合内的边（图谱可视化：权限收窄后的可见子图）。"""
        raise NotImplementedError

    async def edge_keys(self, edge_type: EdgeType | None = None) -> set[tuple]:
        """全量边 key 集合 {(edge_type, src_type, src_id, dst_type, dst_id)}，
        builder/infer_table_joins 的 known-set 预取。"""
        raise NotImplementedError

    async def table_edge_keys(self, table_id: str) -> set[tuple]:
        """与本表相关的边 key 集合：本表指标发出的边 + 指向本表的边 + 本表发出的边。"""
        raise NotImplementedError

    # ---------- 图遍历（读路径高频，Cypher 下推） ----------

    async def allowed_map(self) -> dict[str, set[str]]:
        """METRIC_DIM_ALLOWED：{指标id: 白名单维度id集合}。"""
        raise NotImplementedError

    async def forbidden_map(self, metric_ids: list[str]) -> dict[str, list[str]]:
        """METRIC_DIM_FORBIDDEN：{指标id: [维度id]}，只查给定指标。"""
        raise NotImplementedError

    async def allowed_pairs(self) -> set[tuple[str, str]]:
        """METRIC_DIM_ALLOWED 全量 (指标id, 维度id) 对（validator 冲突检测用）。"""
        raise NotImplementedError

    async def join_adjacency(self) -> dict[str, set[str]]:
        """TABLE_JOIN 双向邻接：{表id: 一跳可达表id集合}。"""
        raise NotImplementedError

    async def join_edges_from(self, src_ids: list[str]) -> list[KgEdgeDTO]:
        """src 在给定集合内的 TABLE_JOIN 边（含 join 属性，供 JoinHint 装配）。"""
        raise NotImplementedError

    async def join_edges_touching(self, table_ids: list[str]) -> list[KgEdgeDTO]:
        """任一端点在给定集合内的 TABLE_JOIN 边。"""
        raise NotImplementedError

    async def has_table_join_touching(self, table_ids: list[str]) -> bool:
        """集合内是否存在任何 TABLE_JOIN 边（一条即返回，区分「图谱缺关系」）。"""
        raise NotImplementedError

    async def connected_table_ids(self, table_ids: list[str]) -> set[str]:
        """TABLE_JOIN 无向连通集：从给定表出发可达的全部表 id（含自身）。
        治理/建模的「RDB 实体 × KG 边」两段式联查的图侧入口。
        """
        raise NotImplementedError

    # ==================== 校验规则 ====================

    async def get_rule(self, rule_id: str) -> KgRuleDTO | None:
        raise NotImplementedError

    async def list_rules(self, *, enabled: bool | None = None,
                         rule_type: RuleType | None = None) -> list[KgRuleDTO]:
        raise NotImplementedError

    async def create_rule(self, props: dict) -> KgRuleDTO:
        raise NotImplementedError

    async def update_rule(self, rule_id: str, fields: dict) -> KgRuleDTO | None:
        raise NotImplementedError

    async def delete_rule(self, rule_id: str) -> bool:
        raise NotImplementedError

    async def ensure_default_rules(self) -> None:
        """初始化默认全局规则（MERGE 幂等，可重复调用）。"""
        raise NotImplementedError

    # ==================== 迁移 / 对账（migrate.py 的存储原语） ====================

    async def export_graph(self) -> dict:
        """全量导出 {metrics, dimensions, tables, edges, rules}（DTO dict 形态），
        供 dump 命令与回退备份使用。数据量大时分批流式由 migrate.py 负责。"""
        raise NotImplementedError

    async def import_graph(self, data: dict, *, batch_size: int = 500) -> dict:
        """UNWIND 分批幂等导入（MERGE 语义，可重跑），返回各类型写入计数。"""
        raise NotImplementedError

    async def counts(self) -> dict[str, int]:
        """{label_or_reltype: count}，verify 命令与 RDB 计数对账用。"""
        raise NotImplementedError

    async def clear_all(self) -> None:
        """清空全图（MATCH (n) DETACH DELETE n）。仅测试夹具与迁移 --force 使用。"""
        raise NotImplementedError


class KgConflictError(Exception):
    """乐观锁 CAS 冲突（lock_version 不匹配），API 层映射为 409。"""


# ==================== codec：Neo4j 属性 ⇄ DTO ====================
# 集中在此处的理由：Neo4j 属性限制（无嵌套 JSON/无 null）是存储层细节，
# 泄漏到任何调用方都会埋下序列化 bug。

def metric_to_props(d: dict) -> dict:
    """dict → Neo4j 节点属性：枚举取 value、None 剔除（Neo4j 不允许 null 属性）。"""
    raise NotImplementedError


def metric_from_node(node: Any, parent_id: str | None = None,
                     merged_into_id: str | None = None) -> KgMetricDTO:
    raise NotImplementedError


def dimension_to_props(d: dict) -> dict:
    raise NotImplementedError


def dimension_from_node(node: Any, related_columns: list | None = None) -> KgDimensionDTO:
    raise NotImplementedError


def edge_to_rel_props(edge: KgEdgeDTO) -> dict:
    """边属性拍平：join_keys → left_key/right_key 已有标量属性，其余标量直存。"""
    raise NotImplementedError


def edge_from_rel(rel: Any, src: Any, dst: Any) -> KgEdgeDTO:
    raise NotImplementedError


def rule_to_props(d: dict) -> dict:
    """rule_config → rule_config_json（JSON 字符串）。"""
    raise NotImplementedError


def rule_from_node(node: Any) -> KgRuleDTO:
    raise NotImplementedError


def _enum_value(v: Any) -> Any:
    """枚举取 value，其余原样。"""
    return v.value if hasattr(v, "value") else v


def _clean(props: dict) -> dict:
    """剔除 None 值属性（Neo4j 用 REMOVE 表达 null，不允许 SET  null）。"""
    return {k: v for k, v in props.items() if v is not None}


def _json_loads(s: str | None) -> dict:
    if not s:
        return {}
    try:
        return json.loads(s)
    except Exception:
        logger.warning("KG rule_config_json 解析失败，按空配置处理: %.80s", s)
        return {}
