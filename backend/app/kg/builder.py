"""知识图谱自动构建：元数据 → 指标/维度/边 实体（PRD 3.2.4）。

Neo4j 迁移后：物理元数据（meta_tables/meta_columns）仍写 RDB，
图谱实体与边全部经 KgStore 写 Neo4j。关键不变量：
- 墓碑不复活：column 匹配先行 + is_tombstoned 跳过，绝不靠 MERGE name 盲建
- 建边批量：全表边攒一批按 edge_type 分组 UNWIND MERGE（批次数 ≤ 边类型数）
- 维度 related_columns 不再落节点字段，真身是 DIM_ON_TABLE 边（回填由 store 读侧负责）
"""
from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy import select

from app.connectors.base import ColumnMeta, TableMeta
from app.db.models import MetaColumn, MetaTable, SemanticRole, SourceKind
from app.db.models.metadata import TableLayer
from app.kg import classifier as clf
from app.kg.dto import KgEdgeDTO
from app.kg.merger import apply_auto_merge, is_fully_protected, is_tombstoned
from app.kg.store import KgDuplicateError, KgStore
from app.kg.types import DimensionType, EdgeType, EntityType

logger = logging.getLogger(__name__)

# 常见英文字段 -> 中文指标名（演示体验优化，可扩充）
METRIC_NAME_CN = {
    "gmv": "GMV", "sales_amt": "销售额", "order_cnt": "订单量", "pay_uv": "支付UV",
    "pay_amt": "支付金额", "pay_cnt": "支付单量", "refund_amt": "退款金额",
    "refund_cnt": "退款单量", "visit_uv": "访问UV", "cart_cnt": "加购量",
    "buyer_uv": "买家数", "new_user_cnt": "新增用户数", "aov": "客单价",
    "total_amt": "总金额", "unit_price": "单价", "qty": "数量", "amount": "金额",
    "cnt": "数量", "uv": "UV", "pv": "PV", "duration": "时长", "discount_amt": "优惠金额",
}
DIM_NAME_CN = {
    "region": "地区", "channel": "渠道", "city": "城市", "province": "省份",
    "product_cate": "品类", "cate": "品类", "category": "品类", "brand": "品牌",
    "is_new": "新老客", "user_type": "用户类型", "platform": "平台", "os": "操作系统",
    "pay_type": "支付方式", "status": "状态", "gender": "性别", "level": "等级",
}

_LAYER_PREFIX_RE = re.compile(r"^(ods|dwd|dws|ads|dim|fact|aggr|summary)_")

# 外键列命名：X_id / X_key / X_code / X_no（大小写与中英混排都兼容）
_ID_LIKE_RE = re.compile(r"(^|_)(id|key|code|no)$", re.IGNORECASE)


def _strip_layer(table_name: str) -> str:
    return _LAYER_PREFIX_RE.sub("", table_name or "")


def nice_metric_name(col: ColumnMeta) -> str:
    comment = (col.comment or "").strip()
    if 1 < len(comment) <= 30 and "\n" not in comment:
        # 注释常形如 "当日GMV(元)" —— 保留
        return comment
    key = col.column_name.lower()
    if key in METRIC_NAME_CN:
        return METRIC_NAME_CN[key]
    return col.column_name


def nice_dimension_name(col: ColumnMeta) -> str:
    comment = (col.comment or "").strip()
    if 1 < len(comment) <= 20 and "\n" not in comment:
        return comment
    key = col.column_name.lower()
    if key in DIM_NAME_CN:
        return DIM_NAME_CN[key]
    return col.column_name


def default_business_def(table_comment: str, col: ColumnMeta, agg: str | None) -> str:
    tc = (table_comment or "").strip()
    cc = (col.comment or "").strip() or col.column_name
    agg_text = f"，聚合方式 {agg}" if agg else ""
    return f"【自动生成】{tc}·{cc}{agg_text}。请补充业务口径。"


class KgBuildStats:
    def __init__(self) -> None:
        self.entities_created = 0
        self.entities_updated = 0
        self.entities_skipped_manual = 0

    def to_dict(self) -> dict:
        return {"created": self.entities_created, "updated": self.entities_updated,
                "skipped_manual": self.entities_skipped_manual}


async def upsert_meta(session, ds_id, tm: TableMeta, classifications: dict,
                      stats_by_col: dict | None = None, *, layer: TableLayer | None = None) -> tuple[MetaTable, bool]:
    """写 meta_tables / meta_columns，应用人工字段保护。返回 (table, created)。"""
    stats_by_col = stats_by_col or {}
    existing = (await session.execute(
        select(MetaTable).where(
            MetaTable.datasource_id == ds_id,
            MetaTable.schema_name == tm.schema_name,
            MetaTable.table_name == tm.table_name,
        )
    )).scalar_one_or_none()

    incoming = {
        "comment": tm.comment or "",
        "layer": layer or clf.classify_table_layer(tm.table_name, tm.comment),
        "row_count": tm.row_count,
        "partition_cols": _guess_partitions(tm),
    }
    if existing is None:
        row = MetaTable(datasource_id=ds_id, schema_name=tm.schema_name,
                        table_name=tm.table_name, source=SourceKind.AUTO, **incoming)
        session.add(row)
        await session.flush()
        existing = row
        created = True
    else:
        if is_fully_protected(existing):
            return existing, False
        apply_auto_merge(existing, incoming, ["comment", "layer", "row_count", "partition_cols"])
        created = False

    # 列
    existing_cols: dict[str, MetaColumn] = {
        c.column_name: c for c in (await session.execute(
            select(MetaColumn).where(MetaColumn.table_id == existing.id)
        )).scalars()
    }
    for c in tm.columns:
        cls = classifications.get(c.column_name)
        st = stats_by_col.get(c.column_name) or {}
        col_incoming = {
            "data_type": c.data_type,
            "comment": c.comment or "",
            "is_primary_key": c.is_primary_key,
            "is_nullable": c.nullable,
            "semantic_role": cls.role if cls else SemanticRole.UNKNOWN,
            "agg_hint": cls.agg.value if cls and cls.agg else None,
            "cardinality_ratio": st.get("ratio"),
            "value_examples": (st.get("examples") or [])[:15] if cls and cls.role == SemanticRole.DIMENSION else [],
        }
        ec = existing_cols.get(c.column_name)
        if ec is None:
            session.add(MetaColumn(table_id=existing.id, column_name=c.column_name,
                                   source=SourceKind.AUTO, meta_hash="", **col_incoming))
            # 关联 KG 实体时由 build_kg 落库后回填
        else:
            if is_fully_protected(ec):
                continue
            apply_auto_merge(ec, col_incoming, list(col_incoming.keys()))
    await session.flush()
    return existing, created


def _guess_partitions(tm: TableMeta) -> list[str]:
    return [c.column_name for c in tm.columns if clf._is_time_column(c)][:1]


async def build_kg(kg: KgStore, session, ds_id: uuid.UUID, meta_table: MetaTable,
                   tm: TableMeta, classifications: dict,
                   stats_by_col: dict | None = None,
                   stats: KgBuildStats | None = None) -> None:
    """为单表生成/更新 KG 实体与边。"""
    stats = stats or KgBuildStats()
    stats_by_col = stats_by_col or {}
    table_id = str(meta_table.id)

    # 表镜像先行：后续 METRIC_ON_TABLE / DIM_ON_TABLE / TABLE_JOIN 边的端点
    await kg.mirror_table(
        table_id=table_id, table_name=tm.table_name, datasource_id=str(ds_id),
        schema_name=tm.schema_name or "",
        layer=(meta_table.layer.value if hasattr(meta_table.layer, "value")
               else str(meta_table.layer or "unknown")),
        comment=tm.comment or "")

    # 预取与本表相关的已存在边到内存集合（本表指标发出的边 / 指向本表的边 / 本表发出的边），
    # 后续建边差集后攒批 merge_edges，替代每边一次查询（指标×维度边数量级最大）
    edge_keys = await kg.table_edge_keys(table_id)
    pending_edges: list[KgEdgeDTO] = []

    # 已有列 ORM 对象（物理元数据仍在 RDB）
    col_rows: dict[str, MetaColumn] = {
        c.column_name: c for c in (await session.execute(
            select(MetaColumn).where(MetaColumn.table_id == meta_table.id)
        )).scalars()
    }

    # ---- 指标 ----
    for c in tm.columns:
        cls = classifications.get(c.column_name)
        if not cls or cls.role != SemanticRole.METRIC:
            continue
        col_row = col_rows.get(c.column_name)
        existing = None
        if col_row is not None:
            # 幂等锚点：同表同物理列（墓碑判定先于一切）
            existing = await kg.find_metric_by_column(table_id, str(col_row.id))
        name = nice_metric_name(c)
        incoming = {
            "agg_function": cls.agg.value if cls.agg else None,
            "business_def": default_business_def(tm.comment, c, cls.agg.value if cls.agg else None),
            "confidence": cls.confidence,
            "business_domain": _strip_layer(tm.table_name) or "general",
        }
        if existing is None:
            # 全局唯一名处理：同名不同物理列 → 追加表上下文
            final_name = await _unique_metric_name(kg, name, meta_table)
            props = {
                "name": final_name,
                "aliases": [c.column_name],
                "table_id": table_id,
                "column_id": str(col_row.id) if col_row else None,
                "source": SourceKind.AUTO,
                "period_grain": "day",
                **incoming,
            }
            try:
                m = await kg.create_metric(props)
            except KgDuplicateError:
                # 并发/残留重名：按 _unique_metric_name 逻辑加表后缀重试一次
                props["name"] = await _unique_metric_name(kg, name, meta_table)
                m = await kg.create_metric(props)
            stats.entities_created += 1
            _queue_edge(pending_edges, edge_keys, EntityType.METRIC, m.id,
                        EntityType.TABLE, table_id, EdgeType.METRIC_ON_TABLE)
        else:
            if is_fully_protected(existing) or is_tombstoned(existing):
                stats.entities_skipped_manual += 1
                continue
            # business_def 是自动生成占位，apply_auto_merge 会跳过人工改过的字段
            auto_fields = ["agg_function", "confidence", "business_domain", "business_def"]
            if apply_auto_merge(existing, incoming, auto_fields):
                fields = {f: getattr(existing, f) for f in auto_fields}
                fields["edited_fields"] = existing.edited_fields
                fields["source"] = existing.source
                await kg.update_metric(existing.id, fields)
            stats.entities_updated += 1

    # ---- 维度 ----
    dim_ids_on_table: list[str] = []
    for c in tm.columns:
        cls = classifications.get(c.column_name)
        if not cls or cls.role != SemanticRole.DIMENSION:
            continue
        col_row = col_rows.get(c.column_name)
        name = nice_dimension_name(c)
        st = stats_by_col.get(c.column_name) or {}
        dim = await kg.get_dimension_by_name(name)
        examples = st.get("examples") or []
        if dim is None:
            dim = await kg.create_dimension({
                "name": name,
                "aliases": [c.column_name],
                "description": f"【自动生成】来自 {tm.table_name}.{c.column_name}"
                               + (f"（{c.comment}）" if c.comment else ""),
                "dimension_type": DimensionType(cls.dimension_type or "other"),
                "value_examples": examples[:15],
                "source": SourceKind.AUTO,
            })
            stats.entities_created += 1
        else:
            if is_fully_protected(dim) or is_tombstoned(dim):
                stats.entities_skipped_manual += 1
                dim_ids_on_table.append(dim.id)
                continue
            incoming = {"value_examples": (list(dim.value_examples or []) + examples)[:15]}
            if apply_auto_merge(dim, incoming, ["value_examples"]):
                await kg.update_dimension(dim.id, {
                    "value_examples": dim.value_examples,
                    "edited_fields": dim.edited_fields,
                    "source": dim.source,
                })
            stats.entities_updated += 1
        dim_ids_on_table.append(dim.id)
        # related_columns 的真身：DIM_ON_TABLE 边（属性带列定位，回填由 store 读侧负责）
        _queue_edge(pending_edges, edge_keys, EntityType.DIMENSION, dim.id,
                    EntityType.TABLE, table_id, EdgeType.DIM_ON_TABLE,
                    properties={"column_id": str(col_row.id) if col_row else None,
                                "column_name": c.column_name,
                                "table_name": tm.table_name})

    # ---- METRIC_DIM_ALLOWED：同表指标×维度 共现关系（约束校验的默认白名单） ----
    table_metrics = await kg.metrics_on_table(table_id)
    for m in table_metrics:
        if is_tombstoned(m):
            continue
        for did in dim_ids_on_table:
            _queue_edge(pending_edges, edge_keys, EntityType.METRIC, m.id,
                        EntityType.DIMENSION, did, EdgeType.METRIC_DIM_ALLOWED)

    # ---- TABLE_JOIN：库内声明了外键的优先用外键 ----
    # 命名约定推断无法覆盖的表关系由 infer_table_joins 在整库扫描结束后补齐。
    for fk in tm.foreign_keys or []:
        ref_table = (await session.execute(
            select(MetaTable).where(MetaTable.datasource_id == ds_id,
                                    MetaTable.table_name == fk["ref_table"])
        )).scalar_one_or_none()
        if ref_table is not None:
            _queue_edge(pending_edges, edge_keys, EntityType.TABLE, table_id,
                        EntityType.TABLE, str(ref_table.id), EdgeType.TABLE_JOIN,
                        properties={"join_keys": [fk["column"], fk["ref_column"]],
                                    "left_key": fk["column"], "right_key": fk["ref_column"],
                                    "join_type": "left", "inferred": False})

    if pending_edges:
        await kg.merge_edges(pending_edges)


async def infer_table_joins(kg: KgStore, session, ds_id: uuid.UUID) -> int:
    """推断星型/雪花模型的事实表→维表关系，写入 TABLE_JOIN 边（PRD 3.6「自动抽取表关系」）。

    为什么不能只靠外键：`insp.get_foreign_keys()` 对没声明 FK 的库（SQLite 演示库、
    大量离线数仓表）一律返回空，导致 TABLE_JOIN 边全空，跨表维度组合被白名单全部拦死。
    因此在整库扫描结束后按命名约定补一轮推断：

      1) 事实表上形如 X_id / X_key / X_code 的非主键列，与维表 `dim_X` 的 X_id 主键配对；
      2) 兜底：任一表上与另一表主键列同名的列。

    只向 DIM 层建边（保守策略）：事实表之间共享 region_id 不代表业务上可以互连，
    放开会产生大量无意义 JOIN 提示，反而污染 SQL 生成提示词。
    """
    tables = (await session.execute(
        select(MetaTable).where(MetaTable.datasource_id == ds_id)
    )).scalars().all()
    if not tables:
        return 0
    cols_by_table: dict[str, list[MetaColumn]] = {}
    for c in (await session.execute(
            select(MetaColumn).where(MetaColumn.table_id.in_([t.id for t in tables])))).scalars():
        cols_by_table.setdefault(str(c.table_id), []).append(c)

    by_name: dict[str, MetaTable] = {}
    pk_col_index: dict[str, MetaTable] = {}
    for t in tables:
        if t.layer != TableLayer.DIM:
            continue
        by_name.setdefault(t.table_name.lower(), t)
        by_name.setdefault(_strip_layer(t.table_name).lower(), t)
        for x in cols_by_table.get(str(t.id), []):
            if x.is_primary_key:
                pk_col_index.setdefault((x.column_name or "").lower(), t)

    # 整批预取已存在的 TABLE_JOIN 边，差集后攒批 merge_edges（替代每候选边一次查询）
    join_keys_known = await kg.edge_keys(EdgeType.TABLE_JOIN)
    pending: list[KgEdgeDTO] = []
    for t in tables:
        if t.layer == TableLayer.DIM:
            continue  # 维表之间不再连（雪花模型的中间维表由人工维护）
        for c in cols_by_table.get(str(t.id), []):
            col = c.column_name or ""
            if c.is_primary_key or not _ID_LIKE_RE.search(col):
                continue
            base = _strip_layer(_ID_LIKE_RE.sub("", col, count=1))
            target = by_name.get(base.lower()) if len(base) >= 2 else None
            if target is None:
                # 兜底：维表主键列名与事实表外键列名完全同名
                target = pk_col_index.get(col.lower())
            if target is None or target.id == t.id:
                continue
            pk = next((x for x in cols_by_table.get(str(target.id), []) if x.is_primary_key), None)
            if pk is None:
                continue
            _queue_edge(pending, join_keys_known, EntityType.TABLE, t.id,
                        EntityType.TABLE, target.id, EdgeType.TABLE_JOIN,
                        properties={"join_keys": [col, pk.column_name],
                                    "left_key": col, "right_key": pk.column_name,
                                    "join_type": "left", "inferred": True})
    if pending:
        await kg.merge_edges(pending)
    return len(pending)


async def _unique_metric_name(kg: KgStore, base: str, meta_table: MetaTable) -> str:
    name = base
    while True:
        hit = await kg.get_metric_by_name(name)
        if hit is None:
            return name
        if hit.table_id == str(meta_table.id):
            return name  # 同表重建场景，由 column 匹配先行处理
        name = f"{base}({_strip_layer(meta_table.table_name) or meta_table.table_name})"
        base = name  # 极端碰撞时最多再叠一层
        if len(name) > 100:
            return f"{name[:96]}~"


def _queue_edge(pending: list[KgEdgeDTO], known: set[tuple],
                src_type: EntityType, src_id, dst_type: EntityType, dst_id,
                edge_type: EdgeType, properties: dict | None = None) -> bool:
    """幂等攒边：known 为预取的已存在边 key 集合（内存差集），命中即跳过。

    key 元素统一取枚举 value 字符串；EdgeType/EntityType 是 str 枚举，
    与 store 端用枚举成员构造的 key 相等且同哈希，可放心混用。
    """
    key = (_val(edge_type), _val(src_type), str(src_id), _val(dst_type), str(dst_id))
    if key in known:
        return False
    known.add(key)
    pending.append(KgEdgeDTO(
        src_type=_val(src_type), src_id=str(src_id),
        dst_type=_val(dst_type), dst_id=str(dst_id),
        edge_type=_val(edge_type),
        properties=properties or {}, source=SourceKind.AUTO))
    return True


def _val(v) -> str:
    return v.value if hasattr(v, "value") else str(v)
