"""图谱质量校验回归测试（PRD 3.2.6）：重复指标 / 注释缺失 / 白名单不可达组合。

Neo4j 迁移后：图谱实体与边经 KgStore 写入，run_validation 签名为
run_validation(kg_store, session, datasource_id)；字段注释检查仍走 RDB。
"""
from __future__ import annotations

import pytest

from app.db.models import (AggFunc, DataSource, DbType, DsStatus, MetaColumn, MetaTable,
                           SemanticRole, SourceKind, TableLayer)
from app.kg.dto import KgEdgeDTO
from app.kg.types import (DimensionType, EdgeType, EntityType, MetricStatus, RuleSeverity,
                          RuleType)
from app.kg.validator import run_validation

pytestmark = pytest.mark.neo4j


async def _table(kg_store, session, ds, name, layer):
    """RDB 建 MetaTable + Neo4j 镜像 KgTable 节点。"""
    t = MetaTable(datasource_id=ds.id, schema_name="main", table_name=name,
                  layer=layer, source=SourceKind.AUTO)
    session.add(t)
    await session.flush()
    await kg_store.mirror_table(table_id=str(t.id), table_name=name,
                                datasource_id=str(ds.id), schema_name="main",
                                layer=layer.value)
    return t


async def _col(session, table, name, role, comment=""):
    c = MetaColumn(table_id=table.id, column_name=name, data_type="TEXT",
                   semantic_role=role, comment=comment, source=SourceKind.AUTO)
    session.add(c)
    await session.flush()
    return c


async def _metric(kg_store, table, name, aliases=(), agg=AggFunc.SUM, business_def="人工口径"):
    """store.create_metric + METRIC_ON_TABLE 边（datasource 过滤依赖它）。"""
    m = await kg_store.create_metric({
        "name": name, "aliases": list(aliases), "table_id": str(table.id),
        "agg_function": agg, "business_def": business_def,
        "status": MetricStatus.ACTIVE, "source": SourceKind.AUTO,
    })
    await kg_store.merge_edge(KgEdgeDTO(
        src_type=EntityType.METRIC, src_id=m.id,
        dst_type=EntityType.TABLE, dst_id=str(table.id),
        edge_type=EdgeType.METRIC_ON_TABLE))
    return m


async def _dim(kg_store, name, table, column_name):
    """store.create_dimension + DIM_ON_TABLE 边（related_columns 的真身），返回回填后的 DTO。"""
    d = await kg_store.create_dimension({
        "name": name, "dimension_type": DimensionType.GEO,
        "status": MetricStatus.ACTIVE, "source": SourceKind.AUTO,
    })
    await kg_store.merge_edge(KgEdgeDTO(
        src_type=EntityType.DIMENSION, src_id=d.id,
        dst_type=EntityType.TABLE, dst_id=str(table.id),
        edge_type=EdgeType.DIM_ON_TABLE,
        properties={"column_name": column_name, "table_name": table.table_name}))
    return await kg_store.get_dimension(d.id)


async def _edge(kg_store, edge_type, src_type, src_id, dst_type, dst_id, props=None):
    await kg_store.merge_edge(KgEdgeDTO(
        src_type=src_type, src_id=str(src_id),
        dst_type=dst_type, dst_id=str(dst_id),
        edge_type=edge_type, properties=props or {}))


@pytest.fixture
async def graph(session, kg_store):
    ds = DataSource(name="校验源", db_type=DbType.SQLITE, database_name=":memory:",
                    status=DsStatus.CONNECTED)
    session.add(ds)
    await session.flush()
    # dws 明细表（有 region_id）与 ads 汇总表（没有地区列）
    dws = await _table(kg_store, session, ds, "dws_trade_daily", TableLayer.DWS)
    await _col(session, dws, "region_id", SemanticRole.DIMENSION, "地区ID")
    await _col(session, dws, "gmv", SemanticRole.METRIC, "成交额")
    ads = await _table(kg_store, session, ds, "ads_region_rank", TableLayer.ADS)
    await _col(session, ads, "order_cnt", SemanticRole.METRIC, "订单量")
    dim = await _table(kg_store, session, ds, "dim_region", TableLayer.DIM)
    await _col(session, dim, "region_name", SemanticRole.DIMENSION, "地区名称")
    region = await _dim(kg_store, "地区名称", dim, "region_name")
    return {"ds": ds, "dws": dws, "ads": ads, "dim": dim, "region": region}


async def test_validation_reports_unreachable_whitelisted_combo(session, kg_store, graph):
    """白名单写了地区维度，但指标挂在没有地区列、也 JOIN 不过去的 ads 表上。"""
    m = await _metric(kg_store, graph["ads"], "订单量", ["order_cnt"])
    await _edge(kg_store, EdgeType.METRIC_DIM_ALLOWED, EntityType.METRIC, m.id,
                EntityType.DIMENSION, graph["region"].id)
    issues = await run_validation(kg_store, session, graph["ds"].id)
    hit = [i for i in issues if i["category"] == "unreachable_dim_combo"]
    assert hit and hit[0]["severity"] == "error"
    assert "地区名称" in hit[0]["message"]


async def test_validation_clears_when_join_edge_added(session, kg_store, graph):
    """补上表关系后同一条白名单不再报错 —— 报错必须可修，不能是永久噪音。"""
    m = await _metric(kg_store, graph["ads"], "订单量", ["order_cnt"])
    await _edge(kg_store, EdgeType.METRIC_DIM_ALLOWED, EntityType.METRIC, m.id,
                EntityType.DIMENSION, graph["region"].id)
    # 可达性靠 related_columns 的 table_id 判定，ads 表上得有外键列才连得上
    await _col(session, graph["ads"], "region_id", SemanticRole.DIMENSION, "地区ID")
    await _edge(kg_store, EdgeType.TABLE_JOIN, EntityType.TABLE, graph["ads"].id,
                EntityType.TABLE, graph["dim"].id,
                {"left_key": "region_id", "right_key": "region_name"})
    issues = await run_validation(kg_store, session, graph["ds"].id)
    assert [i for i in issues if i["category"] == "unreachable_dim_combo"] == []


async def test_validation_detects_duplicate_metric(session, kg_store, graph):
    await _metric(kg_store, graph["ads"], "订单量", ["order_cnt"])
    await _metric(kg_store, graph["dws"], "订单量(dws)", ["order_cnt"])
    issues = await run_validation(kg_store, session, graph["ds"].id)
    assert [i for i in issues if i["category"] == "duplicate_metric"]


async def test_validation_flags_missing_agg_and_placeholder_def(session, kg_store, graph):
    await _metric(kg_store, graph["ads"], "无聚合指标", agg=None,
                  business_def="【自动生成】口径待补充")
    issues = {i["category"] for i in await run_validation(kg_store, session, graph["ds"].id)}
    assert "metric_agg_missing" in issues
    assert "metric_def_placeholder" in issues


async def test_validation_flags_missing_comment_on_unclassified_column(session, kg_store, graph):
    await _col(session, graph["dws"], "col_x", SemanticRole.UNKNOWN, "")
    issues = await run_validation(kg_store, session, graph["ds"].id)
    assert [i for i in issues if i["category"] == "missing_comment"]


async def test_validation_detects_allowed_forbidden_conflict(session, kg_store, graph):
    m = await _metric(kg_store, graph["dws"], "销售额", ["gmv"])
    for et in (EdgeType.METRIC_DIM_ALLOWED, EdgeType.METRIC_DIM_FORBIDDEN):
        await _edge(kg_store, et, EntityType.METRIC, m.id, EntityType.DIMENSION,
                    graph["region"].id)
    issues = await run_validation(kg_store, session, graph["ds"].id)
    assert [i for i in issues if i["category"] == "conflict_dim_rule"]


async def test_validation_flags_bad_value_range_rule(session, kg_store, graph):
    await kg_store.create_rule({
        "rule_type": RuleType.METRIC_VALUE_RANGE, "target_type": "global",
        "severity": RuleSeverity.WARN, "rule_config": {"range": "not-a-range"},
        "enabled": True, "source": SourceKind.MANUAL,
    })
    issues = await run_validation(kg_store, session, graph["ds"].id)
    assert [i for i in issues if i["category"] == "invalid_rule_config"]
