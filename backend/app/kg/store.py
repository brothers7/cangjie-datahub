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
        rows = await self._metric_rows("MATCH (m:KgMetric {id: $id})", id=metric_id)
        return rows[0] if rows else None

    async def get_metrics_by_ids(self, ids: list[str]) -> list[KgMetricDTO]:
        """批量按 id 取指标；不保证顺序（调用方需要排序自行处理）。"""
        if not ids:
            return []
        return await self._metric_rows("MATCH (m:KgMetric) WHERE m.id IN $ids", ids=list(ids))

    async def get_metric_by_name(self, name: str) -> KgMetricDTO | None:
        rows = await self._metric_rows("MATCH (m:KgMetric {name: $name})", name=name)
        return rows[0] if rows else None

    async def metric_name_exists(self, name: str, exclude_id: str | None = None) -> bool:
        """改名/新建前的重名检查。"""
        query = "MATCH (m:KgMetric {name: $name})"
        params: dict = {"name": name}
        if exclude_id is not None:
            query += " WHERE m.id <> $ex"
            params["ex"] = exclude_id
        query += " RETURN m.id LIMIT 1"
        return bool(await self._run(query, **params))

    async def find_metric_by_column(self, table_id: str, column_id: str) -> KgMetricDTO | None:
        """builder 幂等锚点：同表同物理列的已有指标（墓碑判定先于一切）。"""
        rows = await self._metric_rows(
            "MATCH (m:KgMetric {table_id: $tid, column_id: $cid})",
            tid=table_id, cid=column_id)
        return rows[0] if rows else None

    async def list_metrics(self, *, status: MetricStatus | None = None,
                           datasource_id: str | None = None,
                           table_ids: list[str] | None = None,
                           domain: str | None = None,
                           limit: int | None = None,
                           order_by_name: bool = False) -> list[KgMetricDTO]:
        """指标列表。datasource_id 经 METRIC_ON_TABLE → KgTable 过滤；
        table_ids 直接按 table_id 属性过滤（权限收窄由调用方传入可见表集合）。
        列表性能考虑：不回填 parent_metric_id / merged_into_id（单取接口才回填）。
        """
        where: list[str] = []
        params: dict = {}
        if datasource_id is not None:
            match = "MATCH (m:KgMetric)-[:METRIC_ON_TABLE]->(t:KgTable)"
            where.append("t.datasource_id = $ds")
            params["ds"] = datasource_id
        else:
            match = "MATCH (m:KgMetric)"
        if status is not None:
            where.append("m.status = $st")
            params["st"] = _enum_value(status)
        if table_ids is not None:
            where.append("m.table_id IN $tids")
            params["tids"] = list(table_ids)
        if domain is not None:
            where.append("m.business_domain = $dom")
            params["dom"] = domain
        query = match
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " RETURN m"
        if order_by_name:
            query += " ORDER BY m.name"
        if limit is not None:
            query += " LIMIT $limit"
            params["limit"] = int(limit)
        return [metric_from_node(r["m"]) for r in await self._run(query, **params)]

    async def metrics_on_table(self, table_id: str) -> list[KgMetricDTO]:
        """本表全部指标（不限状态，builder 建 ALLOWED 边前要过墓碑判定）。
        列表性能考虑：不回填 parent_metric_id / merged_into_id（单取接口才回填）。
        """
        return [metric_from_node(r["m"]) for r in await self._run(
            "MATCH (m:KgMetric {table_id: $tid}) RETURN m", tid=table_id)]

    # ==================== 维度：读 ====================

    async def get_dimension(self, dim_id: str) -> KgDimensionDTO | None:
        """按 id 取维度（related_columns 由 DIM_ON_TABLE 边回填）。"""
        rows = await self._dimension_rows("MATCH (d:KgDimension {id: $id})", id=dim_id)
        return rows[0] if rows else None

    async def get_dimensions_by_ids(self, ids: list[str]) -> list[KgDimensionDTO]:
        if not ids:
            return []
        return await self._dimension_rows(
            "MATCH (d:KgDimension) WHERE d.id IN $ids", ids=list(ids))

    async def get_dimension_by_name(self, name: str) -> KgDimensionDTO | None:
        rows = await self._dimension_rows("MATCH (d:KgDimension {name: $name})", name=name)
        return rows[0] if rows else None

    async def list_dimensions(self, *, status: MetricStatus | None = None,
                              datasource_id: str | None = None,
                              limit: int | None = None,
                              order_by_name: bool = False) -> list[KgDimensionDTO]:
        """维度列表（related_columns 回填）。datasource_id 经 DIM_ON_TABLE → KgTable 过滤。"""
        where: list[str] = []
        params: dict = {}
        if status is not None:
            where.append("d.status = $st")
            params["st"] = _enum_value(status)
        if datasource_id is not None:
            # 语义对照旧 SQL：维度 id IN (DIM_ON_TABLE 边 src)，即「任一关联表属于该数据源」
            where.append(
                "EXISTS { (d)-[:DIM_ON_TABLE]->(:KgTable {datasource_id: $ds}) }")
            params["ds"] = datasource_id
        query = "MATCH (d:KgDimension)"
        if where:
            query += " WHERE " + " AND ".join(where)
        order_limit = ""
        if order_by_name:
            order_limit += " ORDER BY d.name"
        if limit is not None:
            order_limit += " LIMIT $limit"
            params["limit"] = int(limit)
        return await self._dimension_rows(query, order_limit=order_limit, **params)

    # ==================== 表镜像 ====================

    async def mirror_table(self, *, table_id: str, table_name: str,
                           datasource_id: str, schema_name: str = "",
                           layer: str = "unknown", comment: str = "") -> None:
        """scanner 写完 meta_tables 后同步镜像（MERGE 幂等）。"""
        await self._run(
            "MERGE (t:KgTable {id: $table_id}) SET t += $props",
            table_id=table_id,
            props=_clean({
                "table_name": table_name, "datasource_id": datasource_id,
                "schema_name": schema_name, "layer": layer, "comment": comment,
            }),
        )

    async def get_tables_by_ids(self, ids: list[str]) -> dict[str, KgTableDTO]:
        if not ids:
            return {}
        out: dict[str, KgTableDTO] = {}
        for r in await self._run("MATCH (t:KgTable) WHERE t.id IN $ids RETURN t",
                                 ids=list(ids)):
            t = r["t"]
            dto = KgTableDTO(
                id=t["id"], table_name=t.get("table_name", ""),
                datasource_id=t.get("datasource_id"),
                schema_name=t.get("schema_name", ""),
                layer=t.get("layer", "unknown"), comment=t.get("comment", ""))
            out[dto.id] = dto
        return out

    async def delete_mirror_by_datasource(self, datasource_id: str) -> int:
        """删数据源时清理镜像表节点（DETACH DELETE），返回删除节点数。
        指标/维度节点保留——沿用原关系表语义（图谱实体独立于元数据生命周期）。
        """
        rows = await self._run(
            "MATCH (t:KgTable {datasource_id: $ds}) DETACH DELETE t"
            " RETURN count(t) AS n",
            ds=datasource_id)
        return int(rows[0]["n"]) if rows else 0

    # ==================== 指标/维度：写 ====================

    async def create_metric(self, props: dict) -> KgMetricDTO:
        """CREATE 新指标；name 撞唯一约束抛 KgDuplicateError。
        props 键与 KgMetricDTO 字段同名（id 缺省自动生成）。
        """
        base = {
            "aliases": [], "business_def": "", "formula": "", "unit": "",
            "period_grain": "day", "business_domain": "general",
            "status": MetricStatus.ACTIVE, "confidence": 0.0,
            "source": SourceKind.AUTO, "edited_fields": [], "lock_version": 0,
        }
        base.update(props or {})
        p = metric_to_props(base)
        p.pop("id", None)
        p["id"] = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        p["created_at"] = now
        p["updated_at"] = now
        name = p.get("name")
        # name 唯一性：社区版只对 id 建了唯一约束（见 db/neo4j.py），
        # name 沿用旧 RDB unique 语义由写入前检查 + CREATE 兜底保证
        if name and await self._run(
                "MATCH (m:KgMetric {name: $name}) RETURN m.id AS id LIMIT 1",
                name=name):
            raise KgDuplicateError(f"指标名已存在: {name}")
        try:
            rows = await self._run(
                "CREATE (m:KgMetric) SET m = $props RETURN m", props=p)
        except Exception as exc:
            raise _map_constraint_error(exc, f"指标 {name}") from exc
        return metric_from_node(rows[0]["m"])

    async def update_metric(self, metric_id: str, fields: dict,
                            expected_version: int | None = None) -> KgMetricDTO | None:
        """局部更新指标属性，返回更新后的 DTO；id 不存在返回 None。
        fields 值为 None 的键表示清空该属性（REMOVE）。
        expected_version 非 None 时做乐观锁 CAS：lock_version 不匹配抛 KgConflictError；
        None 时保持原「盲增」语义（兼容现状）。
        """
        fields = dict(fields or {})
        props = metric_to_props(
            {k: v for k, v in fields.items() if v is not None and k in _METRIC_FIELDS})
        removes = [k for k, v in fields.items() if v is None and k in _METRIC_FIELDS]
        now = datetime.now(timezone.utc).isoformat()
        query = "MATCH (m:KgMetric {id: $id})"
        if expected_version is not None:
            query += " WHERE m.lock_version = $ev"
        query += (" SET m += $props,"
                  " m.lock_version = m.lock_version + 1, m.updated_at = $now")
        if removes:
            query += " REMOVE " + ", ".join(f"m.`{k}`" for k in removes)
        # Cypher 要求 SET/REMOVE 与后续 MATCH 之间必须有 WITH 传递变量
        query += " WITH m" + self._METRIC_EDGE_BACKFILL
        rows = await self._run(query, id=metric_id, props=props,
                               now=now, ev=expected_version)
        if not rows:
            if expected_version is None:
                return None
            # CAS 0 行命中：区分「不存在」与「版本冲突」
            exists = await self._run(
                "MATCH (m:KgMetric {id: $id}) RETURN m.id AS id", id=metric_id)
            if not exists:
                return None
            raise KgConflictError(
                f"指标 {metric_id} lock_version 冲突（expected={expected_version}）")
        r = rows[0]
        return metric_from_node(r["m"], r["parent_id"], r["merged_id"])

    async def create_dimension(self, props: dict) -> KgDimensionDTO:
        """CREATE 新维度；name 撞唯一约束抛 KgDuplicateError。"""
        base = {
            "aliases": [], "description": "", "dimension_type": DimensionType.OTHER,
            "value_examples": [], "status": MetricStatus.ACTIVE,
            "source": SourceKind.AUTO, "edited_fields": [],
        }
        base.update(props or {})
        p = dimension_to_props(base)
        p.pop("id", None)
        p["id"] = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        p["created_at"] = now
        p["updated_at"] = now
        name = p.get("name")
        if name and await self._run(
                "MATCH (d:KgDimension {name: $name}) RETURN d.id AS id LIMIT 1",
                name=name):
            raise KgDuplicateError(f"维度名已存在: {name}")
        try:
            rows = await self._run(
                "CREATE (d:KgDimension) SET d = $props RETURN d", props=p)
        except Exception as exc:
            raise _map_constraint_error(exc, f"维度 {name}") from exc
        return dimension_from_node(rows[0]["d"])

    async def update_dimension(self, dim_id: str, fields: dict) -> KgDimensionDTO | None:
        """局部更新维度属性（related_columns 不在此列——走 DIM_ON_TABLE 边）。"""
        fields = dict(fields or {})
        props = dimension_to_props(
            {k: v for k, v in fields.items() if v is not None and k in _DIM_FIELDS})
        removes = [k for k, v in fields.items() if v is None and k in _DIM_FIELDS]
        now = datetime.now(timezone.utc).isoformat()
        query = ("MATCH (d:KgDimension {id: $id})"
                 " SET d += $props, d.updated_at = $now")
        if removes:
            query += " REMOVE " + ", ".join(f"d.`{k}`" for k in removes)
        # Cypher 要求 SET/REMOVE 与后续 MATCH 之间必须有 WITH 传递变量
        query += " WITH d" + self._DIM_RELS_COLLECT
        rows = await self._run(query, id=dim_id, props=props, now=now)
        if not rows:
            return None
        return dimension_from_node(rows[0]["d"], rows[0]["rels"])

    async def merge_metrics(self, src_id: str, dst_id: str,
                            merged_aliases: list[str]) -> None:
        """指标合并：dst 别名并入（merged_aliases 为合并后的完整列表），
        src 置 status=merged 并建 MERGED_INTO 边指向 dst。单事务完成。
        """
        now = datetime.now(timezone.utc).isoformat()
        rows = await self._run(
            "MATCH (src:KgMetric {id: $src}), (dst:KgMetric {id: $dst})"
            " SET dst.aliases = $aliases, dst.updated_at = $now,"
            " dst.lock_version = dst.lock_version + 1,"
            " src.status = $merged, src.updated_at = $now,"
            " src.lock_version = src.lock_version + 1"
            " MERGE (src)-[r:MERGED_INTO]->(dst)"
            " RETURN count(r) AS n",
            src=src_id, dst=dst_id, aliases=list(merged_aliases),
            merged=MetricStatus.MERGED.value, now=now)
        if not rows or not rows[0]["n"]:
            logger.warning("merge_metrics 未命中：src=%s dst=%s", src_id, dst_id)

    # ==================== 边 ====================

    async def merge_edge(self, edge: KgEdgeDTO) -> bool:
        """幂等建边（MERGE），返回是否新建。properties 按 codec 拍平。"""
        la, lb, et = _edge_endpoints(edge)
        # 先 OPTIONAL MATCH 探测是否已存在，MERGE 后比对得出「是否新建」；
        # ON MATCH SET 让重跑也能刷新属性（迁移 import 的幂等语义）
        rows = await self._run(
            f"MATCH (a:{la} {{id: $src}}), (b:{lb} {{id: $dst}})"
            f" OPTIONAL MATCH (a)-[e:{et}]->(b)"
            f" WITH a, b, e"
            f" MERGE (a)-[r:{et}]->(b)"
            " ON CREATE SET r += $props ON MATCH SET r += $props"
            " RETURN e IS NULL AS created",
            src=edge.src_id, dst=edge.dst_id, props=edge_to_rel_props(edge))
        return bool(rows and rows[0]["created"])

    async def merge_edges(self, edges: list[KgEdgeDTO]) -> int:
        """UNWIND 批量 MERGE（builder 的 ALLOWED 共现边必须走这里），返回新建数。"""
        if not edges:
            return 0
        # Cypher 关系类型不能参数化：按 (edge_type, src_label, dst_label) 分组，
        # 每组一条 UNWIND Cypher（批次数 ≤ 边类型数，见 test_perf_batch 红线）
        groups: dict[tuple, list[KgEdgeDTO]] = {}
        for e in edges:
            la, lb, et = _edge_endpoints(e)
            groups.setdefault((la, lb, et), []).append(e)
        created = 0
        for (la, lb, et), grp in groups.items():
            rows = [{"src": e.src_id, "dst": e.dst_id, "props": edge_to_rel_props(e)}
                    for e in grp]
            res = await self._run(
                f"UNWIND $rows AS row"
                f" MATCH (a:{la} {{id: row.src}}), (b:{lb} {{id: row.dst}})"
                f" OPTIONAL MATCH (a)-[e:{et}]->(b)"
                f" WITH a, b, e, row"
                f" MERGE (a)-[r:{et}]->(b)"
                " ON CREATE SET r += row.props ON MATCH SET r += row.props"
                " RETURN sum(CASE WHEN e IS NULL THEN 1 ELSE 0 END) AS n",
                rows=rows)
            created += int(res[0]["n"] or 0) if res else 0
        return created

    async def delete_edges_between(self, src_id: str, dst_id: str,
                                   edge_types: list[EdgeType]) -> int:
        """删除指定两端点之间指定类型的边（指标×维度矩阵编辑的换边操作）。"""
        if not edge_types:
            return 0
        rows = await self._run(
            "MATCH (a {id: $src})-[r]->(b {id: $dst})"
            " WHERE type(r) IN $types DELETE r RETURN count(r) AS n",
            src=src_id, dst=dst_id,
            types=[EdgeType(t).value for t in edge_types])
        return int(rows[0]["n"]) if rows else 0

    async def edges_by_type(self, edge_type: EdgeType, *,
                            src_ids: list[str] | None = None,
                            dst_ids: list[str] | None = None,
                            limit: int | None = None) -> list[KgEdgeDTO]:
        """按类型取边（可选按端点过滤）。properties 由 codec 还原。"""
        # Cypher 关系类型不能参数化：枚举白名单取值后拼接（枚举外输入直接 ValueError）
        rel_type = EdgeType(edge_type).value
        query = (f"MATCH (a)-[r:{rel_type}]->(b)"
                 " WHERE (size($src) = 0 OR a.id IN $src)"
                 " AND (size($dst) = 0 OR b.id IN $dst)"
                 " RETURN " + self._EDGE_ROW_COLS)
        params: dict = {"src": list(src_ids or []), "dst": list(dst_ids or [])}
        if limit is not None:
            query += " LIMIT $limit"
            params["limit"] = int(limit)
        return [self._edge_row_dto(r) for r in await self._run(query, **params)]

    async def edges_between_nodes(self, node_ids: list[str],
                                  limit: int = 2000) -> list[KgEdgeDTO]:
        """两端都在 node_ids 集合内的边（图谱可视化：权限收窄后的可见子图）。"""
        if not node_ids:
            return []
        return [self._edge_row_dto(r) for r in await self._run(
            "MATCH (a)-[r]->(b) WHERE a.id IN $ids AND b.id IN $ids"
            " RETURN " + self._EDGE_ROW_COLS + " LIMIT $limit",
            ids=list(node_ids), limit=int(limit))]

    async def edge_keys(self, edge_type: EdgeType | None = None) -> set[tuple]:
        """全量边 key 集合 {(edge_type, src_type, src_id, dst_type, dst_id)}，
        builder/infer_table_joins 的 known-set 预取。"""
        query = ("MATCH (a)-[r]->(b)"
                 " RETURN type(r) AS et, labels(a) AS sl, a.id AS sid,"
                 " labels(b) AS dl, b.id AS did")
        params: dict = {}
        if edge_type is not None:
            query = ("MATCH (a)-[r]->(b) WHERE type(r) = $et"
                     " RETURN type(r) AS et, labels(a) AS sl, a.id AS sid,"
                     " labels(b) AS dl, b.id AS did")
            params["et"] = EdgeType(edge_type).value
        return self._keys_from_rows(await self._run(query, **params))

    async def table_edge_keys(self, table_id: str) -> set[tuple]:
        """与本表相关的边 key 集合：本表指标发出的边 + 指向本表的边 + 本表发出的边。"""
        # 三段语义对照旧 builder._table_edge_keys：
        # src_id IN 本表指标 ∪ dst_id = 本表 ∪ src_id = 本表（UNION 天然去重）
        rows = await self._run(
            "MATCH (m:KgMetric {table_id: $tid})-[r]->(x)"
            " RETURN type(r) AS et, labels(m) AS sl, m.id AS sid,"
            " labels(x) AS dl, x.id AS did"
            " UNION"
            " MATCH (x)-[r]->(t:KgTable {id: $tid})"
            " RETURN type(r) AS et, labels(x) AS sl, x.id AS sid,"
            " labels(t) AS dl, t.id AS did"
            " UNION"
            " MATCH (t:KgTable {id: $tid})-[r]->(x)"
            " RETURN type(r) AS et, labels(t) AS sl, t.id AS sid,"
            " labels(x) AS dl, x.id AS did",
            tid=table_id)
        return self._keys_from_rows(rows)

    # ---------- 图遍历（读路径高频，Cypher 下推） ----------

    async def allowed_map(self) -> dict[str, set[str]]:
        """METRIC_DIM_ALLOWED：{指标id: 白名单维度id集合}。"""
        m: dict[str, set[str]] = {}
        for r in await self._run(
                "MATCH (m:KgMetric)-[:METRIC_DIM_ALLOWED]->(d:KgDimension)"
                " RETURN m.id AS src, d.id AS dst"):
            m.setdefault(r["src"], set()).add(r["dst"])
        return m

    async def forbidden_map(self, metric_ids: list[str]) -> dict[str, list[str]]:
        """METRIC_DIM_FORBIDDEN：{指标id: [维度id]}，只查给定指标。"""
        if not metric_ids:
            return {}
        m: dict[str, list[str]] = {}
        for r in await self._run(
                "MATCH (m:KgMetric)-[:METRIC_DIM_FORBIDDEN]->(d:KgDimension)"
                " WHERE m.id IN $ids RETURN m.id AS src, d.id AS dst",
                ids=list(metric_ids)):
            m.setdefault(r["src"], []).append(r["dst"])
        return m

    async def allowed_pairs(self) -> set[tuple[str, str]]:
        """METRIC_DIM_ALLOWED 全量 (指标id, 维度id) 对（validator 冲突检测用）。"""
        return {(r["src"], r["dst"]) for r in await self._run(
            "MATCH (m:KgMetric)-[:METRIC_DIM_ALLOWED]->(d:KgDimension)"
            " RETURN m.id AS src, d.id AS dst")}

    async def join_adjacency(self) -> dict[str, set[str]]:
        """TABLE_JOIN 双向邻接：{表id: 一跳可达表id集合}。"""
        adj: dict[str, set[str]] = {}
        for r in await self._run(
                "MATCH (a)-[:TABLE_JOIN]->(b) RETURN a.id AS src, b.id AS dst"):
            adj.setdefault(r["src"], set()).add(r["dst"])
            adj.setdefault(r["dst"], set()).add(r["src"])
        return adj

    async def join_edges_from(self, src_ids: list[str]) -> list[KgEdgeDTO]:
        """src 在给定集合内的 TABLE_JOIN 边（含 join 属性，供 JoinHint 装配）。"""
        if not src_ids:
            return []
        return [self._edge_row_dto(r) for r in await self._run(
            "MATCH (a)-[r:TABLE_JOIN]->(b) WHERE a.id IN $ids"
            " RETURN " + self._EDGE_ROW_COLS,
            ids=list(src_ids))]

    async def join_edges_touching(self, table_ids: list[str]) -> list[KgEdgeDTO]:
        """任一端点在给定集合内的 TABLE_JOIN 边。"""
        if not table_ids:
            return []
        return [self._edge_row_dto(r) for r in await self._run(
            "MATCH (a)-[r:TABLE_JOIN]->(b) WHERE a.id IN $ids OR b.id IN $ids"
            " RETURN " + self._EDGE_ROW_COLS,
            ids=list(table_ids))]

    async def has_table_join_touching(self, table_ids: list[str]) -> bool:
        """集合内是否存在任何 TABLE_JOIN 边（一条即返回，区分「图谱缺关系」）。"""
        if not table_ids:
            return False
        return bool(await self._run(
            "MATCH (a)-[r:TABLE_JOIN]->(b) WHERE a.id IN $ids OR b.id IN $ids"
            " RETURN r LIMIT 1",
            ids=list(table_ids)))

    async def connected_table_ids(self, table_ids: list[str]) -> set[str]:
        """TABLE_JOIN 无向连通集：从给定表出发可达的全部表 id（含自身）。
        治理/建模的「RDB 实体 × KG 边」两段式联查的图侧入口。
        """
        if not table_ids:
            return set()
        rows = await self._run(
            "MATCH (t:KgTable)-[:TABLE_JOIN*..6]-(o) WHERE t.id IN $ids"
            " RETURN collect(DISTINCT o.id) + collect(DISTINCT t.id) AS ids",
            ids=list(table_ids))
        return set(rows[0]["ids"]) if rows else set()

    # ==================== 校验规则 ====================

    async def get_rule(self, rule_id: str) -> KgRuleDTO | None:
        rows = await self._run("MATCH (r:KgValidationRule {id: $id}) RETURN r", id=rule_id)
        return rule_from_node(rows[0]["r"]) if rows else None

    async def list_rules(self, *, enabled: bool | None = None,
                         rule_type: RuleType | None = None) -> list[KgRuleDTO]:
        where: list[str] = []
        params: dict = {}
        if enabled is not None:
            where.append("r.enabled = $en")
            params["en"] = bool(enabled)
        if rule_type is not None:
            where.append("r.rule_type = $rt")
            params["rt"] = RuleType(rule_type).value
        query = "MATCH (r:KgValidationRule)"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " RETURN r"
        return [rule_from_node(r["r"]) for r in await self._run(query, **params)]

    async def create_rule(self, props: dict) -> KgRuleDTO:
        base = {
            "target_type": "global", "rule_config": {},
            "severity": RuleSeverity.BLOCK, "message": "",
            "enabled": True, "source": SourceKind.AUTO,
        }
        base.update(props or {})
        p = rule_to_props(base)
        p.pop("id", None)
        p["id"] = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        p["created_at"] = now
        p["updated_at"] = now
        rows = await self._run(
            "CREATE (r:KgValidationRule) SET r = $props RETURN r", props=p)
        return rule_from_node(rows[0]["r"])

    async def update_rule(self, rule_id: str, fields: dict) -> KgRuleDTO | None:
        fields = dict(fields or {})
        props = rule_to_props(
            {k: v for k, v in fields.items() if v is not None and k in _RULE_FIELDS})
        # rule_config 的清空映射到存储列 rule_config_json
        removes = ["rule_config_json" if k == "rule_config" else k
                   for k, v in fields.items() if v is None and k in _RULE_FIELDS]
        now = datetime.now(timezone.utc).isoformat()
        query = ("MATCH (r:KgValidationRule {id: $id})"
                 " SET r += $props, r.updated_at = $now")
        if removes:
            query += " REMOVE " + ", ".join(f"r.`{k}`" for k in removes)
        query += " RETURN r"
        rows = await self._run(query, id=rule_id, props=props, now=now)
        return rule_from_node(rows[0]["r"]) if rows else None

    async def delete_rule(self, rule_id: str) -> bool:
        rows = await self._run(
            "MATCH (r:KgValidationRule {id: $id}) DETACH DELETE r"
            " RETURN count(r) AS n",
            id=rule_id)
        return bool(rows and rows[0]["n"])

    async def ensure_default_rules(self) -> None:
        """初始化默认全局规则（MERGE 幂等，可重复调用）。"""
        if await self._run(
                "MATCH (r:KgValidationRule {target_type: 'global'})"
                " RETURN r.id AS id LIMIT 1"):
            return
        await self.create_rule({
            "rule_type": RuleType.METRIC_AGG_REQUIRED, "target_type": "global",
            "severity": RuleSeverity.WARN, "message": "所有指标必须配置聚合规则",
            "source": SourceKind.MANUAL,
        })
        await self.create_rule({
            "rule_type": RuleType.METRIC_DEF_REQUIRED, "target_type": "global",
            "severity": RuleSeverity.WARN, "message": "所有指标必须具备业务口径定义",
            "source": SourceKind.MANUAL,
        })

    # ==================== 迁移 / 对账（migrate.py 的存储原语） ====================

    async def export_graph(self) -> dict:
        """全量导出 {metrics, dimensions, tables, edges, rules}（DTO dict 形态），
        供 dump 命令与回退备份使用。数据量大时分批流式由 migrate.py 负责。

        导出形态与 migrate dump（旧 RDB 四表）对齐，保证 dump/export 可互换：
        - metrics 含 table_id/column_id/parent_metric_id/merged_into_id（由边回填）
        - dimensions 含 related_columns（由 DIM_ON_TABLE 边回填）
        - edges 只含 ALLOWED/FORBIDDEN/TABLE_JOIN 三类（其余边由上面字段派生，
          旧 kg_edges 表中的 METRIC_ON_TABLE/DIM_ON_TABLE 行在 import 时重建）
        """
        metrics = []
        for r in await self._run(
                "MATCH (m:KgMetric)"
                " OPTIONAL MATCH (m)-[:METRIC_PARENT]->(p:KgMetric)"
                " OPTIONAL MATCH (m)-[:MERGED_INTO]->(x:KgMetric)"
                " RETURN m, p.id AS parent_id, x.id AS merged_id"):
            props = dict(r["m"])
            props["parent_metric_id"] = r["parent_id"]
            props["merged_into_id"] = r["merged_id"]
            metrics.append(props)
        dimensions = []
        for r in await self._run(
                "MATCH (d:KgDimension)"
                " OPTIONAL MATCH (d)-[x:DIM_ON_TABLE]->(t:KgTable)"
                " WITH d, collect({table_id: t.id, table_name: t.table_name,"
                " column_id: x.column_id, column_name: x.column_name}) AS rels"
                " RETURN d, [c IN rels WHERE c.table_id IS NOT NULL] AS rels"):
            props = dict(r["d"])
            props["related_columns"] = r["rels"]
            dimensions.append(props)
        tables = [dict(r["t"]) for r in
                  await self._run("MATCH (t:KgTable) RETURN t")]
        edges = []
        for r in await self._run(
                "MATCH (a)-[e]->(b) WHERE type(e) IN $types"
                " RETURN type(e) AS edge_type, labels(a) AS la, a.id AS src,"
                " labels(b) AS lb, b.id AS dst, properties(e) AS props",
                types=[EdgeType.METRIC_DIM_ALLOWED.value,
                       EdgeType.METRIC_DIM_FORBIDDEN.value,
                       EdgeType.TABLE_JOIN.value]):
            props = dict(r["props"] or {})
            source = props.pop("source", SourceKind.AUTO.value)
            edges.append({
                "src_type": _label_to_entity(r["la"]), "src_id": r["src"],
                "dst_type": _label_to_entity(r["lb"]), "dst_id": r["dst"],
                "edge_type": r["edge_type"], "properties": props, "source": source,
            })
        rules = []
        for r in await self._run("MATCH (r:KgValidationRule) RETURN r"):
            props = dict(r["r"])
            props["rule_config"] = _json_loads(props.pop("rule_config_json", None))
            rules.append(props)
        return {"metrics": metrics, "dimensions": dimensions, "tables": tables,
                "edges": edges, "rules": rules}

    async def import_graph(self, data: dict, *, batch_size: int = 500) -> dict:
        """UNWIND 分批幂等导入（MERGE 语义，可重跑），返回各类型写入计数。

        端点策略：KgTable 端点一律 MERGE（镜像可能尚未由 scanner 同步，
        先建 id-only 存根，下次扫描 mirror_table 补齐属性）；
        指标/维度端点用 MATCH（引用不存在实体 = 数据损坏，跳过并记日志）。
        """
        out = {"tables": 0, "metrics": 0, "dimensions": 0, "rules": 0, "edges": 0}

        # ---- 表镜像 ----
        for chunk in _chunks(data.get("tables") or [], batch_size):
            rows = []
            for t in chunk:
                tid = _norm_id(t.get("id"))
                if not tid:
                    continue
                rows.append({"id": tid, "props": _clean({
                    "table_name": t.get("table_name"),
                    "datasource_id": _norm_id(t.get("datasource_id")),
                    "schema_name": t.get("schema_name"),
                    "layer": t.get("layer"), "comment": t.get("comment")})})
            if rows:
                await self._run(
                    "UNWIND $rows AS row MERGE (t:KgTable {id: row.id})"
                    " SET t += row.props", rows=rows)
                out["tables"] += len(rows)

        # ---- 指标节点 + 派生边（METRIC_ON_TABLE / METRIC_PARENT / MERGED_INTO）----
        for chunk in _chunks(data.get("metrics") or [], batch_size):
            rows, on_table, parents, merged = [], [], [], []
            for m in chunk:
                mid = _norm_id(m.get("id")) or str(uuid.uuid4())
                props = metric_to_props(
                    {k: m.get(k) for k in _METRIC_NODE_FIELDS if k in m})
                props["id"] = mid
                rows.append({"id": mid, "props": props})
                tid = _norm_id(m.get("table_id"))
                if tid:
                    on_table.append({"m": mid, "t": tid})
                pid = _norm_id(m.get("parent_metric_id"))
                if pid:
                    parents.append({"m": mid, "p": pid})
                gid = _norm_id(m.get("merged_into_id"))
                if gid:
                    merged.append({"m": mid, "g": gid})
            if rows:
                await self._run(
                    "UNWIND $rows AS row MERGE (m:KgMetric {id: row.id})"
                    " SET m += row.props", rows=rows)
                out["metrics"] += len(rows)
            if on_table:
                await self._run(
                    "UNWIND $rows AS row MERGE (t:KgTable {id: row.t})"
                    " WITH row, t MATCH (m:KgMetric {id: row.m})"
                    " MERGE (m)-[:METRIC_ON_TABLE]->(t)", rows=on_table)
                out["edges"] += len(on_table)
            if parents:
                await self._run(
                    "UNWIND $rows AS row"
                    " MATCH (c:KgMetric {id: row.m}), (p:KgMetric {id: row.p})"
                    " MERGE (c)-[:METRIC_PARENT]->(p)", rows=parents)
                out["edges"] += len(parents)
            if merged:
                await self._run(
                    "UNWIND $rows AS row"
                    " MATCH (c:KgMetric {id: row.m}), (g:KgMetric {id: row.g})"
                    " MERGE (c)-[:MERGED_INTO]->(g)", rows=merged)
                out["edges"] += len(merged)

        # ---- 维度节点 + DIM_ON_TABLE 边（related_columns 的真身）----
        for chunk in _chunks(data.get("dimensions") or [], batch_size):
            rows, rels = [], []
            for d in chunk:
                did = _norm_id(d.get("id")) or str(uuid.uuid4())
                props = dimension_to_props(
                    {k: d.get(k) for k in _DIM_NODE_FIELDS if k in d})
                props["id"] = did
                rows.append({"id": did, "props": props})
                for rel in d.get("related_columns") or []:
                    tid = _norm_id(rel.get("table_id"))
                    if not tid:
                        continue
                    rels.append({"d": did, "t": tid, "props": _clean({
                        "column_id": _norm_id(rel.get("column_id")),
                        "column_name": rel.get("column_name"),
                        "table_name": rel.get("table_name")})})
            if rows:
                await self._run(
                    "UNWIND $rows AS row MERGE (d:KgDimension {id: row.id})"
                    " SET d += row.props", rows=rows)
                out["dimensions"] += len(rows)
            for sub in _chunks(rels, batch_size):
                await self._run(
                    "UNWIND $rows AS row MERGE (t:KgTable {id: row.t})"
                    " WITH row, t MATCH (d:KgDimension {id: row.d})"
                    " MERGE (d)-[r:DIM_ON_TABLE]->(t)"
                    " ON CREATE SET r += row.props ON MATCH SET r += row.props",
                    rows=sub)
                out["edges"] += len(sub)

        # ---- 校验规则 ----
        for chunk in _chunks(data.get("rules") or [], batch_size):
            rows = []
            for rule in chunk:
                rid = _norm_id(rule.get("id")) or str(uuid.uuid4())
                props = rule_to_props(
                    {k: rule.get(k) for k in _RULE_NODE_FIELDS if k in rule})
                props["id"] = rid
                rows.append({"id": rid, "props": props})
            if rows:
                await self._run(
                    "UNWIND $rows AS row MERGE (r:KgValidationRule {id: row.id})"
                    " SET r += row.props", rows=rows)
                out["rules"] += len(rows)

        # ---- 显式边（kg_edges 行：ALLOWED / FORBIDDEN / TABLE_JOIN 等）----
        groups: dict[tuple, list[dict]] = {}
        skipped = 0
        for e in data.get("edges") or []:
            try:
                et = EdgeType(_enum_value(e.get("edge_type"))).value
                la = _ENTITY_LABEL[_enum_value(e.get("src_type"))]
                lb = _ENTITY_LABEL[_enum_value(e.get("dst_type"))]
            except (ValueError, KeyError):
                skipped += 1
                continue
            src, dst = _norm_id(e.get("src_id")), _norm_id(e.get("dst_id"))
            if not src or not dst:
                skipped += 1
                continue
            props = _clean({k: _enum_value(v)
                            for k, v in (e.get("properties") or {}).items()
                            if not isinstance(v, dict)})
            props["source"] = _enum_str(
                SourceKind, e.get("source"), SourceKind.AUTO)
            groups.setdefault((la, lb, et), []).append(
                {"src": src, "dst": dst, "props": props})
        for (la, lb, et), grp in groups.items():
            a_clause = (f"MERGE (a:{la} {{id: row.src}})" if la == "KgTable"
                        else f"MATCH (a:{la} {{id: row.src}})")
            b_clause = (f"MERGE (b:{lb} {{id: row.dst}})" if lb == "KgTable"
                        else f"MATCH (b:{lb} {{id: row.dst}})")
            for sub in _chunks(grp, batch_size):
                res = await self._run(
                    f"UNWIND $rows AS row {a_clause} WITH row, a"
                    f" {b_clause} WITH row, a, b"
                    f" MERGE (a)-[r:{et}]->(b)"
                    " ON CREATE SET r += row.props ON MATCH SET r += row.props"
                    " RETURN count(r) AS n", rows=sub)
                out["edges"] += int(res[0]["n"]) if res else 0
        if skipped:
            logger.warning("import_graph 跳过 %d 条损坏边（类型/端点非法）", skipped)
        return out

    async def counts(self) -> dict[str, int]:
        """{label_or_reltype: count}，verify 命令与 RDB 计数对账用。"""
        out: dict[str, int] = {}
        async with self._driver.session(database=self._database) as s:
            for label, key in (("KgMetric", "metrics"), ("KgDimension", "dimensions"),
                               ("KgTable", "tables"), ("KgValidationRule", "rules")):
                result = await s.run(f"MATCH (n:{label}) RETURN count(n) AS c")
                rec = await result.single()
                out[key] = int(rec["c"]) if rec else 0
            result = await s.run("MATCH ()-[r]->() RETURN type(r) AS t, count(r) AS c")
            total = 0
            async for rec in result:
                out[f"edges:{rec['t']}"] = int(rec["c"])
                total += int(rec["c"])
            out["edges"] = total
        return out

    async def clear_all(self) -> None:
        """清空全图（MATCH (n) DETACH DELETE n）。仅测试夹具与迁移 --force 使用。"""
        await self._run("MATCH (n) DETACH DELETE n")

    # ==================== 读路径私有辅助（实现细节，不属于对外契约） ====================

    # 单取指标时的边回填片段：parent_metric_id（METRIC_PARENT）与 merged_into_id（MERGED_INTO）
    _METRIC_EDGE_BACKFILL = (
        " OPTIONAL MATCH (m)-[:METRIC_PARENT]->(p:KgMetric)"
        " OPTIONAL MATCH (m)-[:MERGED_INTO]->(x:KgMetric)"
        " RETURN m, p.id AS parent_id, x.id AS merged_id"
    )
    # 维度 related_columns 回填：DIM_ON_TABLE 边聚合成 [{table_id, table_name, column_id, column_name}]
    _DIM_RELS_COLLECT = (
        " OPTIONAL MATCH (d)-[r:DIM_ON_TABLE]->(t:KgTable)"
        " WITH d, collect({table_id: t.id, table_name: t.table_name,"
        " column_id: r.column_id, column_name: r.column_name}) AS rels"
        " RETURN d, [c IN rels WHERE c.table_id IS NOT NULL] AS rels"
    )
    # 节点 label → EntityType value（edge_keys 的 src_type/dst_type 还原）
    _LABEL_ENTITY = {
        "KgMetric": EntityType.METRIC.value,
        "KgDimension": EntityType.DIMENSION.value,
        "KgTable": EntityType.TABLE.value,
    }

    async def _run(self, query: str, **params) -> list[dict]:
        """执行只读 Cypher，返回 record dict 列表。

        注意 record.data() 的水合行为：Node → 属性 dict（可用）；Relationship →
        (start_props, type, end_props) 三元组（**关系属性丢失**）。因此凡需要边属性的
        查询一律用 _EDGE_ROW_COLS 标量投影，禁止 RETURN 关系对象本身。"""
        async with self._driver.session(database=self._database) as s:
            result = await s.run(query, params)
            return [rec.data() async for rec in result]

    async def _metric_rows(self, match: str, order_limit: str = "",
                           **params) -> list[KgMetricDTO]:
        """单取类指标查询：统一回填 parent_metric_id / merged_into_id。"""
        rows = await self._run(match + self._METRIC_EDGE_BACKFILL + order_limit, **params)
        return [metric_from_node(r["m"], r["parent_id"], r["merged_id"]) for r in rows]

    async def _dimension_rows(self, match: str, order_limit: str = "",
                              **params) -> list[KgDimensionDTO]:
        """维度查询：统一经 DIM_ON_TABLE 边回填 related_columns。"""
        rows = await self._run(match + self._DIM_RELS_COLLECT + order_limit, **params)
        return [dimension_from_node(r["d"], r["rels"]) for r in rows]

    # 边读查询统一用标量投影：record.data() 会把 Relationship 水合成
    # (start_props, type, end_props) 三元组、关系属性全丢——join_keys 会凭空消失。
    _EDGE_ROW_COLS = ("a.id AS sid, labels(a) AS sl, type(r) AS et,"
                      " properties(r) AS rp, b.id AS did, labels(b) AS dl")

    def _edge_row_dto(self, r: dict) -> KgEdgeDTO:
        """标量投影行 → KgEdgeDTO；还原 join_keys（与旧 KgEdge.properties 结构一致：
        {join_keys, left_key, right_key, join_type, inferred}）。"""
        props = dict(r["rp"] or {})
        source = _enum_from(SourceKind, props.pop("source", None), SourceKind.AUTO)
        if "join_keys" not in props:
            left_key, right_key = props.get("left_key"), props.get("right_key")
            if left_key and right_key:
                props["join_keys"] = [left_key, right_key]
        return KgEdgeDTO(
            src_type=self._LABEL_ENTITY.get((r["sl"] or [""])[0], ""),
            src_id=str(r["sid"]),
            dst_type=self._LABEL_ENTITY.get((r["dl"] or [""])[0], ""),
            dst_id=str(r["did"]),
            edge_type=str(r["et"]),
            properties=props,
            source=source,
        )

    def _keys_from_rows(self, rows: list[dict]) -> set[tuple]:
        """(et, sl, sid, dl, did) 行 → {(edge_type, src_type, src_id, dst_type, dst_id)}。

        元素均为枚举 value 字符串：EdgeType/EntityType 是 str 枚举，
        与调用方用枚举成员构造的比对 key 相等且同哈希，新老 key 可混用。
        """
        out: set[tuple] = set()
        for r in rows:
            st = self._LABEL_ENTITY.get(r["sl"][0]) if r["sl"] else None
            dt = self._LABEL_ENTITY.get(r["dl"][0]) if r["dl"] else None
            if st is None or dt is None:
                continue
            out.add((r["et"], st, str(r["sid"]), dt, str(r["did"])))
        return out


class KgConflictError(Exception):
    """乐观锁 CAS 冲突（lock_version 不匹配），API 层映射为 409。"""


# ==================== codec：Neo4j 属性 ⇄ DTO ====================
# 集中在此处的理由：Neo4j 属性限制（无嵌套 JSON/无 null）是存储层细节，
# 泄漏到任何调用方都会埋下序列化 bug。

def metric_to_props(d: dict) -> dict:
    """dict → Neo4j 节点属性：枚举取 value、None 剔除（Neo4j 不允许 null 属性）。

    parent_metric_id / merged_into_id 不落属性——由 METRIC_PARENT / MERGED_INTO 边表达。
    枚举字段容忍 value（"active"）与 name（"ACTIVE"）两种输入，统一存 value。
    """
    out: dict = {}
    for k, v in (d or {}).items():
        if k in ("parent_metric_id", "merged_into_id"):
            continue
        if k == "status":
            v = _enum_str(MetricStatus, v, MetricStatus.ACTIVE)
        elif k == "source":
            v = _enum_str(SourceKind, v, SourceKind.AUTO)
        else:
            v = _enum_value(v)
            if isinstance(v, (list, tuple)):
                v = list(v)
        out[k] = v
    return _clean(out)


def metric_from_node(node: Any, parent_id: str | None = None,
                     merged_into_id: str | None = None) -> KgMetricDTO:
    p = dict(node)
    return KgMetricDTO(
        id=p.get("id"),
        name=p.get("name", ""),
        aliases=list(p.get("aliases") or []),
        business_def=p.get("business_def", ""),
        formula=p.get("formula", ""),
        agg_function=p.get("agg_function"),
        unit=p.get("unit", ""),
        value_range=(list(p["value_range"])
                     if p.get("value_range") is not None else None),
        period_grain=p.get("period_grain", "day"),
        business_domain=p.get("business_domain", "general"),
        table_id=p.get("table_id"),
        column_id=p.get("column_id"),
        parent_metric_id=parent_id,
        status=_enum_from(MetricStatus, p.get("status"), MetricStatus.ACTIVE),
        merged_into_id=merged_into_id,
        confidence=float(p.get("confidence") or 0.0),
        source=_enum_from(SourceKind, p.get("source"), SourceKind.AUTO),
        edited_fields=list(p.get("edited_fields") or []),
        lock_version=int(p.get("lock_version") or 0),
        created_at=p.get("created_at"),
        updated_at=p.get("updated_at"),
    )


def dimension_to_props(d: dict) -> dict:
    """related_columns 不落属性——由 DIM_ON_TABLE 边表达。"""
    out: dict = {}
    for k, v in (d or {}).items():
        if k == "related_columns":
            continue
        if k == "dimension_type":
            v = _enum_str(DimensionType, v, DimensionType.OTHER)
        elif k == "status":
            v = _enum_str(MetricStatus, v, MetricStatus.ACTIVE)
        elif k == "source":
            v = _enum_str(SourceKind, v, SourceKind.AUTO)
        else:
            v = _enum_value(v)
            if isinstance(v, (list, tuple)):
                v = list(v)
        out[k] = v
    return _clean(out)


def dimension_from_node(node: Any, related_columns: list | None = None) -> KgDimensionDTO:
    p = dict(node)
    return KgDimensionDTO(
        id=p.get("id"),
        name=p.get("name", ""),
        aliases=list(p.get("aliases") or []),
        description=p.get("description", ""),
        dimension_type=_enum_from(DimensionType, p.get("dimension_type"),
                                  DimensionType.OTHER),
        value_examples=list(p.get("value_examples") or []),
        related_columns=list(related_columns or []),
        status=_enum_from(MetricStatus, p.get("status"), MetricStatus.ACTIVE),
        source=_enum_from(SourceKind, p.get("source"), SourceKind.AUTO),
        edited_fields=list(p.get("edited_fields") or []),
        created_at=p.get("created_at"),
        updated_at=p.get("updated_at"),
    )


def edge_to_rel_props(edge: KgEdgeDTO) -> dict:
    """边属性拍平：join_keys → left_key/right_key 已有标量属性，其余标量直存。

    TABLE_JOIN 只存标量（join_keys/left_key/right_key/join_type/inferred），
    嵌套 dict 按约定丢弃并告警（Neo4j 属性不支持嵌套 JSON）。
    """
    props: dict = {}
    for k, v in (edge.properties or {}).items():
        if isinstance(v, dict):
            logger.warning("KG 边属性含嵌套 dict，按约定丢弃: edge=%s key=%s",
                           _enum_value(edge.edge_type), k)
            continue
        if isinstance(v, tuple):
            v = list(v)
        props[k] = _enum_value(v)
    props["source"] = _enum_value(edge.source)
    return _clean(props)


def edge_from_rel(rel: Any, src: Any, dst: Any) -> KgEdgeDTO:
    """关系 → DTO。兼容两种入参形态：
    - 驱动原生 Relationship/Node（有 .type / .labels / 属性）
    - record.data() 水合形态：rel 为 (start_props, type, end_props) 三元组
      （注意：该形态丢失关系属性，只能还原端点 id 与类型，读路径慎用）
    """
    if isinstance(rel, tuple) and len(rel) == 3:
        rel_type, props = str(rel[1]), {}
    else:
        props = dict(rel)
        rel_type = str(getattr(rel, "type", None) or props.pop("edge_type", ""))
    source = _enum_from(SourceKind, props.pop("source", None), SourceKind.AUTO)
    return KgEdgeDTO(
        src_type=_entity_of_node(src),
        src_id=str(src.get("id")) if hasattr(src, "get") else str(src),
        dst_type=_entity_of_node(dst),
        dst_id=str(dst.get("id")) if hasattr(dst, "get") else str(dst),
        edge_type=rel_type,
        properties=props,
        source=source,
    )


def rule_to_props(d: dict) -> dict:
    """rule_config → rule_config_json（JSON 字符串）。"""
    out: dict = {}
    for k, v in (d or {}).items():
        if k == "rule_config":
            out["rule_config_json"] = json.dumps(v or {}, ensure_ascii=False)
        elif k == "rule_type":
            out[k] = _enum_str(RuleType, v, None)
        elif k == "severity":
            out[k] = _enum_str(RuleSeverity, v, RuleSeverity.BLOCK)
        elif k == "source":
            out[k] = _enum_str(SourceKind, v, SourceKind.AUTO)
        else:
            out[k] = _enum_value(v)
    return _clean(out)


def rule_from_node(node: Any) -> KgRuleDTO:
    p = dict(node)
    return KgRuleDTO(
        id=p.get("id"),
        rule_type=(_enum_from(RuleType, p.get("rule_type"), None)
                   or p.get("rule_type")),
        target_type=p.get("target_type", "global"),
        target_id=p.get("target_id"),
        rule_config=_json_loads(p.get("rule_config_json")),
        severity=_enum_from(RuleSeverity, p.get("severity"), RuleSeverity.BLOCK),
        message=p.get("message", ""),
        enabled=bool(p.get("enabled", True)),
        source=_enum_from(SourceKind, p.get("source"), SourceKind.AUTO),
        created_at=p.get("created_at"),
        updated_at=p.get("updated_at"),
    )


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


# ==================== 实现私有辅助（写路径 + codec 支撑，非对外契约） ====================

# EntityType value → 节点标签（Cypher 标签不能参数化，只能白名单拼接）
_ENTITY_LABEL = {
    EntityType.METRIC.value: "KgMetric",
    EntityType.DIMENSION.value: "KgDimension",
    EntityType.TABLE.value: "KgTable",
}
_LABEL_TO_ENTITY = {v: k for k, v in _ENTITY_LABEL.items()}

# 允许 SET/REMOVE 的属性键白名单：防 Cypher 拼接注入 + 防 id/锁字段被误改。
# parent_metric_id / merged_into_id / related_columns 由边表达，不在此列。
_METRIC_FIELDS = frozenset({
    "name", "aliases", "business_def", "formula", "agg_function", "unit",
    "value_range", "period_grain", "business_domain", "table_id", "column_id",
    "status", "confidence", "source", "edited_fields",
})
_METRIC_NODE_FIELDS = _METRIC_FIELDS | {"id", "lock_version", "created_at", "updated_at"}
_DIM_FIELDS = frozenset({
    "name", "aliases", "description", "dimension_type", "value_examples",
    "status", "source", "edited_fields",
})
_DIM_NODE_FIELDS = _DIM_FIELDS | {"id", "created_at", "updated_at"}
_RULE_FIELDS = frozenset({
    "rule_type", "target_type", "target_id", "rule_config",
    "severity", "message", "enabled", "source",
})
_RULE_NODE_FIELDS = _RULE_FIELDS | {"id", "created_at", "updated_at"}


def _enum_from(cls, v: Any, default):
    """宽松还原枚举：接受枚举成员 / value / name（旧 RDB 存的是 name）。"""
    if v is None:
        return default
    if isinstance(v, cls):
        return v
    s = str(v)
    try:
        return cls(s)
    except ValueError:
        pass
    try:
        return cls[s]
    except KeyError:
        return default


def _enum_str(cls, v: Any, default) -> str | None:
    """宽松转枚举后取 value 字符串（存储形态统一为 value）。"""
    m = _enum_from(cls, v, default)
    return m.value if m is not None else None


def _edge_endpoints(edge: KgEdgeDTO) -> tuple[str, str, str]:
    """KgEdgeDTO → (src_label, dst_label, rel_type)，非法输入直接抛错。"""
    et = EdgeType(_enum_value(edge.edge_type)).value
    la = _ENTITY_LABEL[_enum_value(edge.src_type)]
    lb = _ENTITY_LABEL[_enum_value(edge.dst_type)]
    return la, lb, et


def _label_to_entity(labels) -> str:
    for lb in labels or ():
        et = _LABEL_TO_ENTITY.get(lb)
        if et:
            return et
    return EntityType.TABLE.value


def _entity_of_node(node: Any) -> str:
    """节点 → EntityType value：优先 labels，record.data() 水合 dict 用字段启发式。"""
    labels = getattr(node, "labels", None)
    if labels:
        return _label_to_entity(labels)
    try:
        keys = set(node.keys())
    except AttributeError:
        return EntityType.TABLE.value
    if "table_name" in keys:
        return EntityType.TABLE.value
    if "business_def" in keys or "formula" in keys:
        return EntityType.METRIC.value
    return EntityType.DIMENSION.value


def _norm_id(v: Any) -> str | None:
    """id 归一化为带横线 UUID 字符串（容忍 32-hex / UUID 对象 / 已带横线）。"""
    if v is None or v == "":
        return None
    if isinstance(v, uuid.UUID):
        return str(v)
    try:
        return str(uuid.UUID(str(v)))
    except (ValueError, AttributeError, TypeError):
        return str(v)


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _map_constraint_error(exc: Exception, what: str) -> Exception:
    """唯一约束冲突 → KgDuplicateError，其余异常原样抛出。"""
    from neo4j.exceptions import ClientError, ConstraintError

    if isinstance(exc, ConstraintError):
        return KgDuplicateError(f"{what}：唯一约束冲突")
    if isinstance(exc, ClientError) and "Constraint" in (getattr(exc, "code", "") or ""):
        return KgDuplicateError(f"{what}：唯一约束冲突")
    return exc
