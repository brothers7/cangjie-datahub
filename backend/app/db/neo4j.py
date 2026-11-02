"""Neo4j 连接管理：驱动懒加载单例 / 约束与索引初始化 / 健康探测。

图谱是问答主链路（口径校验、表路由都依赖它），因此 readyz 对 Neo4j
采取硬失败策略（不可达即 503），与 Qdrant 的降级策略不同。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.core.config import settings

if TYPE_CHECKING:  # 仅类型标注，避免无驱动环境下 import 即炸
    from neo4j import AsyncDriver

logger = logging.getLogger(__name__)

_driver: "AsyncDriver | None" = None


def get_driver() -> "AsyncDriver":
    """懒加载 AsyncDriver 单例（驱动内部自带连接池，线程/协程安全）。"""
    global _driver
    if _driver is None:
        from neo4j import AsyncGraphDatabase

        _driver = AsyncGraphDatabase.driver(
            settings.neo4j_url,
            auth=(settings.neo4j_user, settings.neo4j_password),
            max_connection_pool_size=50,
            connection_acquisition_timeout=10.0,
        )
        logger.info("Neo4j driver initialized: %s", settings.neo4j_url)
    return _driver


async def close_driver() -> None:
    global _driver
    if _driver is not None:
        await _driver.close()
        _driver = None


def get_kg():
    """获取领域级图谱存取对象（每次调用新建，内部复用驱动连接池）。"""
    from app.kg.store import KgStore

    return KgStore(get_driver(), database=settings.neo4j_database or None)


async def ping() -> bool:
    """readiness 探测：执行一次最轻量查询。"""
    try:
        driver = get_driver()
        await driver.verify_connectivity()
        return True
    except Exception as exc:
        logger.warning("Neo4j ping failed: %s", exc)
        return False


# 唯一约束：社区版只支持节点属性唯一约束，不支持关系唯一约束——
# 关系去重由写路径 MERGE + known-set 内存去重保证（见 kg/store.py 模块 docstring）。
_NODE_CONSTRAINTS = [
    ("kg_metric_id", "KgMetric", "id"),
    ("kg_dimension_id", "KgDimension", "id"),
    ("kg_table_id", "KgTable", "id"),
    ("kg_rule_id", "KgValidationRule", "id"),
]

_NODE_INDEXES = [
    ("kg_metric_status", "KgMetric", "status"),
    ("kg_metric_table", "KgMetric", "table_id"),
    ("kg_metric_name", "KgMetric", "name"),
    ("kg_dimension_status", "KgDimension", "status"),
    ("kg_dimension_name", "KgDimension", "name"),
    ("kg_table_datasource", "KgTable", "datasource_id"),
]


async def init_constraints() -> None:
    """启动时幂等创建唯一约束与索引（IF NOT EXISTS，可重复执行）。"""
    driver = get_driver()
    db = settings.neo4j_database or None
    async with driver.session(database=db) as s:
        for name, label, prop in _NODE_CONSTRAINTS:
            await s.run(
                f"CREATE CONSTRAINT {name} IF NOT EXISTS "
                f"FOR (n:{label}) REQUIRE n.{prop} IS UNIQUE"
            )
        for name, label, prop in _NODE_INDEXES:
            await s.run(
                f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{label}) ON (n.{prop})"
            )
    logger.info("Neo4j constraints/indexes ensured")
