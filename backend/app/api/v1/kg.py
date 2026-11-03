"""知识图谱：可视化数据 / 指标与维度 CRUD / 合并 / 约束规则 / 校验报告。

存储已迁移 Neo4j：图谱实体读写走 app.kg.store（get_kg()），
权限收窄用的表清单仍从 RDB MetaTable 查询（跨库两段式，内存按 id join）。
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import accessible_datasource_ids, get_current_user, require_admin
from app.core.errors import NotFoundError, PermissionDenied, ValidationError
from app.db.models import MetaTable, SourceKind
from app.db.neo4j import get_kg
from app.db.session import get_db
from app.kg.dto import KgDimensionDTO, KgEdgeDTO, KgMetricDTO
from app.kg.merger import mark_edited
from app.kg.service import metric_context
from app.kg.store import KgDuplicateError
from app.kg.types import DimensionType, EdgeType, EntityType, MetricStatus, RuleSeverity, RuleType
from app.kg.validator import run_validation
from app.schemas.entities import (DimensionUpdateIn, MetricCreateIn, MetricMergeIn,
                                  MetricUpdateIn, RuleIn)

router = APIRouter(prefix="/kg", tags=["kg"])

# analyst 也可查看图谱（在路由函数内放开）；写操作走 require_admin


@router.get("/graph")
async def get_graph(datasource_id: str | None = None, q: str | None = None,
                    types: str = "metric,dimension,table", limit: int = 400,
                    db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    import uuid as _u

    want = set((types or "").split(","))
    nodes, edges_out = [], []
    store = get_kg()

    tables_q = select(MetaTable)
    if datasource_id:
        tables_q = tables_q.where(MetaTable.datasource_id == _u.UUID(datasource_id))
    allowed = await accessible_datasource_ids(db, user)   # 非 admin 只看有权数据源
    if allowed is not None:
        if datasource_id:
            ds_filter = ([_u.UUID(datasource_id)]
                         if _u.UUID(datasource_id) in allowed else [])
        else:
            ds_filter = allowed
        tables_q = tables_q.where(MetaTable.datasource_id.in_(ds_filter))
    tables = {str(t.id): t for t in (await db.execute(tables_q)).scalars()}

    if "metric" in want:
        # 权限收窄等价于旧 SQL 的 table_id IN (可见表子查询)：
        # admin 且未指定数据源 → 不过滤（None）；否则按可见表集合过滤（空集短路由 store 处理）
        table_ids = list(tables) if (datasource_id or allowed is not None) else None
        for m in await store.list_metrics(status=MetricStatus.ACTIVE,
                                          table_ids=table_ids, limit=limit):
            nodes.append({"id": str(m.id), "name": m.name, "type": "metric",
                          "business_domain": m.business_domain, "agg": m.agg_function,
                          "unit": m.unit, "source": m.source.value,
                          "table_id": str(m.table_id) if m.table_id else None})
    if "dimension" in want:
        for d in await store.list_dimensions(status=MetricStatus.ACTIVE, limit=limit):
            nodes.append({"id": str(d.id), "name": d.name, "type": "dimension",
                          "dimension_type": d.dimension_type.value, "source": d.source.value})
    if "table" in want:
        for tid, t in tables.items():
            nodes.append({"id": tid, "name": t.table_name, "type": "table",
                          "layer": t.layer.value, "comment": t.comment[:60]})

    if q:  # 名称过滤（高亮用）
        ql = q.lower()
        nodes = [n for n in nodes if ql in n["name"].lower()]

    node_ids = {n["id"] for n in nodes}
    type_by_id = {n["id"]: n["type"] for n in nodes}
    if node_ids:
        # 只取两端都在可见节点集合内的边（与旧 SQL 的 src_id/dst_id 双 IN 等价）
        for e in await store.edges_between_nodes(list(node_ids), limit=2000):
            sid, did = str(e.src_id), str(e.dst_id)
            edges_out.append({"src": sid, "src_type": type_by_id[sid],
                              "dst": did, "dst_type": type_by_id[did],
                              "edge_type": e.edge_type,
                              "properties": e.properties})
    return {"nodes": nodes, "edges": edges_out}


# ---------- 指标 ----------

@router.get("/metrics")
async def list_metrics(datasource_id: str | None = None, status: str | None = None,
                       domain: str | None = None, q: str | None = None,
                       db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    import uuid as _u
    store = get_kg()
    table_ids = None
    allowed = await accessible_datasource_ids(db, user)
    if datasource_id:
        # 显式指定数据源也要校验权限（非 admin 越权指定时视为无权限 → 空集）
        if allowed is not None and _u.UUID(datasource_id) not in allowed:
            raise PermissionDenied("没有该数据源的访问权限")
        table_ids = [str(t) for t in (await db.execute(
            select(MetaTable.id).where(MetaTable.datasource_id == _u.UUID(datasource_id))
        )).scalars()]
    elif allowed is not None:   # 非 admin 只看有权数据源的指标
        table_ids = [str(t) for t in (await db.execute(
            select(MetaTable.id).where(MetaTable.datasource_id.in_(allowed))
        )).scalars()]
    rows = await store.list_metrics(
        status=MetricStatus(status) if status else None,
        table_ids=table_ids, domain=domain, order_by_name=True)
    out = [_metric_out(m) for m in rows]
    if q:
        ql = q.lower()
        out = [m for m in out if ql in m["name"].lower()
               or any(ql in a.lower() for a in m["aliases"]) or ql in (m["business_def"] or "").lower()]
    return out


def _metric_out(m: KgMetricDTO) -> dict:
    return {"id": str(m.id), "name": m.name, "aliases": m.aliases or [],
            "business_def": m.business_def, "formula": m.formula,
            "agg_function": m.agg_function, "unit": m.unit, "value_range": m.value_range,
            "period_grain": m.period_grain, "business_domain": m.business_domain,
            "table_id": str(m.table_id) if m.table_id else None,
            "status": m.status.value, "confidence": m.confidence,
            "source": m.source.value, "edited_fields": m.edited_fields or []}


@router.post("/metrics")
async def create_metric(body: MetricCreateIn, user=Depends(require_admin)):
    store = get_kg()
    try:
        m = await store.create_metric({
            "name": body.name, "aliases": body.aliases, "business_def": body.business_def,
            "formula": body.formula, "agg_function": body.agg_function, "unit": body.unit,
            "value_range": body.value_range, "business_domain": body.business_domain,
            "table_id": body.table_id or None, "column_id": body.column_id or None,
            "source": SourceKind.MANUAL, "confidence": 1.0})
    except KgDuplicateError:
        raise ValidationError("指标名已存在") from None
    # 保持与旧外键等价语义：挂了表的指标补一条 METRIC_ON_TABLE 边
    if m.table_id:
        await store.merge_edge(KgEdgeDTO(
            src_type=EntityType.METRIC.value, src_id=m.id,
            dst_type=EntityType.TABLE.value, dst_id=m.table_id,
            edge_type=EdgeType.METRIC_ON_TABLE.value, source=SourceKind.MANUAL))
    return _metric_out(m)


@router.patch("/metrics/{metric_id}")
async def update_metric(metric_id: str, body: MetricUpdateIn, user=Depends(require_admin)):
    store = get_kg()
    m = await store.get_metric(metric_id)
    if m is None:
        raise NotFoundError("指标不存在")
    editable = ["name", "aliases", "business_def", "formula", "agg_function", "unit",
                "value_range", "period_grain", "business_domain", "status"]
    changed = [f for f in editable if getattr(body, f) is not None]
    if "status" in changed:
        try:
            body.status = MetricStatus(body.status).value
        except ValueError:
            raise ValidationError(f"status 非法：{body.status}") from None
    if "name" in changed:
        if await store.metric_name_exists(body.name, exclude_id=metric_id):
            raise ValidationError("指标名已存在")
    if changed:
        fields = {f: getattr(body, f) for f in changed}
        mark_edited(m, changed)   # 人工口径保护（就地改 DTO 的 edited_fields/source）
        fields["edited_fields"] = m.edited_fields
        fields["source"] = m.source
        fields["lock_version"] = m.lock_version + 1
        updated = await store.update_metric(metric_id, fields)
        if updated is not None:
            m = updated
    return _metric_out(m)


@router.delete("/metrics/{metric_id}")
async def deprecate_metric(metric_id: str, user=Depends(require_admin)):
    """软删除（废弃）：tombstone，重扫不复活。"""
    store = get_kg()
    m = await store.get_metric(metric_id)
    if m is None:
        raise NotFoundError("指标不存在")
    mark_edited(m, ["status"])
    await store.update_metric(metric_id, {"status": MetricStatus.DEPRECATED,
                                          "edited_fields": m.edited_fields,
                                          "source": m.source})
    return {"ok": True}


@router.post("/metrics/{metric_id}/merge")
async def merge_metric(metric_id: str, body: MetricMergeIn, user=Depends(require_admin)):
    store = get_kg()
    src = await store.get_metric(metric_id)
    dst = await store.get_metric(body.target_metric_id)
    if src is None or dst is None:
        raise NotFoundError("指标不存在")
    if src.id == dst.id:
        raise ValidationError("不能合并到自身")
    # 别名并入目标（合并后的完整列表），来源置 MERGED + MERGED_INTO 边（store 事务内完成）
    merged_aliases = list(dict.fromkeys((dst.aliases or []) + [src.name] + (src.aliases or [])))
    merged_aliases = [a for a in merged_aliases if a != dst.name][:20]
    # edited_fields 保护语义：store.merge_metrics 不做，先 mark_edited 算出字段值，
    # 合并完成后用 update_metric 补写（顺序：合并先落库，保护字段后补，互不干扰）
    mark_edited(dst, ["aliases"])
    mark_edited(src, ["status", "merged_into_id"])
    await store.merge_metrics(src.id, dst.id, merged_aliases)
    await store.update_metric(dst.id, {"edited_fields": dst.edited_fields, "source": dst.source})
    await store.update_metric(src.id, {"edited_fields": src.edited_fields, "source": src.source})
    return {"ok": True}


@router.get("/metrics/{metric_id}/context")
async def metric_ctx(metric_id: str, db: AsyncSession = Depends(get_db), _=Depends(require_admin)):
    """调试：查看注入 LLM 的口径上下文。"""
    store = get_kg()
    m = await store.get_metric(metric_id)
    if m is None:
        raise NotFoundError("指标不存在")
    table = await db.get(MetaTable, uuid.UUID(m.table_id)) if m.table_id else None
    text = await metric_context(store, db, [m], table, [])
    return {"context": text}


# ---------- 维度 ----------

@router.get("/dimensions")
async def list_dimensions(q: str | None = None, db: AsyncSession = Depends(get_db),
                          user=Depends(get_current_user)):
    store = get_kg()
    rows = await store.list_dimensions(order_by_name=True)
    # 非 admin：related_columns 剔除无权数据源的落点列
    allowed_tables: set[str] | None = None
    allowed = await accessible_datasource_ids(db, user)
    if allowed is not None:
        if allowed:
            tids = (await db.execute(select(MetaTable.id).where(
                MetaTable.datasource_id.in_(allowed)))).scalars().all()
            allowed_tables = {str(t) for t in tids}
        else:
            allowed_tables = set()
    out = []
    for d in rows:
        row = _dim_out(d)
        if allowed_tables is not None:
            row["related_columns"] = [r for r in row["related_columns"]
                                      if str(r.get("table_id")) in allowed_tables]
        out.append(row)
    if q:
        ql = q.lower()
        out = [d for d in out if ql in d["name"].lower()]
    return out


def _dim_out(d: KgDimensionDTO) -> dict:
    return {"id": str(d.id), "name": d.name, "aliases": d.aliases or [],
            "description": d.description, "dimension_type": d.dimension_type.value,
            "value_examples": d.value_examples or [], "related_columns": d.related_columns or [],
            "status": d.status.value, "source": d.source.value}


@router.patch("/dimensions/{dim_id}")
async def update_dimension(dim_id: str, body: DimensionUpdateIn, user=Depends(require_admin)):
    store = get_kg()
    d = await store.get_dimension(dim_id)
    if d is None:
        raise NotFoundError("维度不存在")
    editable = ["name", "aliases", "description", "dimension_type", "value_examples", "status"]
    changed = [f for f in editable if getattr(body, f) is not None]
    if "status" in changed:
        try:
            body.status = MetricStatus(body.status).value
        except ValueError:
            raise ValidationError(f"status 非法：{body.status}") from None
    if "dimension_type" in changed:
        try:
            body.dimension_type = DimensionType(body.dimension_type).value
        except ValueError:
            raise ValidationError(f"dimension_type 非法：{body.dimension_type}") from None
    if changed:
        fields = {f: getattr(body, f) for f in changed}
        mark_edited(d, changed)
        fields["edited_fields"] = d.edited_fields
        fields["source"] = d.source
        updated = await store.update_dimension(dim_id, fields)
        if updated is not None:
            d = updated
    return _dim_out(d)


@router.delete("/dimensions/{dim_id}")
async def deprecate_dimension(dim_id: str, user=Depends(require_admin)):
    store = get_kg()
    d = await store.get_dimension(dim_id)
    if d is None:
        raise NotFoundError("维度不存在")
    mark_edited(d, ["status"])
    await store.update_dimension(dim_id, {"status": MetricStatus.DEPRECATED,
                                          "edited_fields": d.edited_fields,
                                          "source": d.source})
    return {"ok": True}


# ---------- 约束规则 ----------

@router.get("/rules")
async def list_rules(user=Depends(get_current_user)):
    rows = await get_kg().list_rules()
    rows = sorted(rows, key=lambda r: r.rule_type.value)
    return [{"id": str(r.id), "rule_type": r.rule_type.value, "target_type": r.target_type,
             "target_id": str(r.target_id) if r.target_id else None,
             "rule_config": r.rule_config, "severity": r.severity.value,
             "message": r.message, "enabled": r.enabled, "source": r.source.value} for r in rows]


@router.post("/rules")
async def create_rule(body: RuleIn, user=Depends(require_admin)):
    if body.rule_type not in {t.value for t in RuleType}:
        raise ValidationError("规则类型非法")
    r = await get_kg().create_rule({
        "rule_type": RuleType(body.rule_type), "target_type": body.target_type,
        "target_id": body.target_id or None,
        "rule_config": body.rule_config, "severity": RuleSeverity(body.severity),
        "message": body.message, "enabled": body.enabled, "source": SourceKind.MANUAL})
    return {"id": str(r.id)}


@router.patch("/rules/{rule_id}")
async def update_rule(rule_id: str, body: dict, user=Depends(require_admin)):
    store = get_kg()
    r = await store.get_rule(rule_id)
    if r is None:
        raise NotFoundError("规则不存在")
    fields = {}
    for f in ("rule_config", "severity", "message", "enabled", "target_type"):
        if f in (body or {}):
            fields[f] = RuleSeverity(body[f]) if f == "severity" else body[f]
    if fields:
        await store.update_rule(rule_id, fields)
    return {"ok": True}


@router.delete("/rules/{rule_id}")
async def delete_rule(rule_id: str, user=Depends(require_admin)):
    if not await get_kg().delete_rule(rule_id):
        raise NotFoundError("规则不存在")
    return {"ok": True}


# ---------- 指标×维度 ALLOWED/FORBIDDEN 边（矩阵编辑） ----------

@router.post("/metric-dim-rule")
async def set_metric_dim_rule(body: dict, user=Depends(require_admin)):
    """body: {metric_id, dim_id, allowed: bool|null}；null=删除显式规则。"""
    mid, did = body["metric_id"], body["dim_id"]
    store = get_kg()
    # 换边 = 删旧 ALLOWED/FORBIDDEN + MERGE 新边
    await store.delete_edges_between(
        mid, did, [EdgeType.METRIC_DIM_ALLOWED, EdgeType.METRIC_DIM_FORBIDDEN])
    if body.get("allowed") is True:
        await store.merge_edge(KgEdgeDTO(
            src_type=EntityType.METRIC.value, src_id=mid,
            dst_type=EntityType.DIMENSION.value, dst_id=did,
            edge_type=EdgeType.METRIC_DIM_ALLOWED.value, source=SourceKind.MANUAL))
    elif body.get("allowed") is False:
        await store.merge_edge(KgEdgeDTO(
            src_type=EntityType.METRIC.value, src_id=mid,
            dst_type=EntityType.DIMENSION.value, dst_id=did,
            edge_type=EdgeType.METRIC_DIM_FORBIDDEN.value, source=SourceKind.MANUAL))
    return {"ok": True}


@router.get("/validation/report")
async def validation_report(datasource_id: str | None = None,
                            db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    import uuid as _u
    if datasource_id:
        allowed = await accessible_datasource_ids(db, user)
        if allowed is not None and _u.UUID(datasource_id) not in allowed:
            raise PermissionDenied("没有该数据源的访问权限")
    return await run_validation(get_kg(), db, datasource_id)


@router.post("/validation/run")
async def run_validation_now(datasource_id: str | None = None,
                             db: AsyncSession = Depends(get_db), _=Depends(require_admin)):
    return await run_validation(get_kg(), db, datasource_id)
