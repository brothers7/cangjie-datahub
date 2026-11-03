"""pytest 公共夹具。

测试全部跑在独立的临时 SQLite 上（tmp_path），不碰 local/data_agent.db，
避免污染本地开发数据。配置通过环境变量注入，必须在 import app.* 之前设置。
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# 关键：必须在任何 app.* 被 import 之前设好环境变量。
# conftest 是 pytest 加载的第一个模块，此时 app.core.config 尚未求值；
# 若延后到 fixture 里设置，settings 已经指向 local/data_agent.db，
# 测试会直接写进本地开发库（并且被库里已有的数据撞唯一约束）。
_TEST_DB_DIR = Path(tempfile.mkdtemp(prefix="data-agent-tests-"))
os.environ.setdefault("APP_DB_URL", f"sqlite+aiosqlite:///{_TEST_DB_DIR / 'test.db'}")
os.environ.setdefault("DEMO_DB_ENABLED", "false")
os.environ.setdefault("DEMO_DB_PATH", str(_TEST_DB_DIR / "demo.db"))
os.environ.setdefault("BOOTSTRAP_CREATE_ALL", "true")
os.environ.setdefault("QDRANT_URL", "http://127.0.0.1:1")  # 测试不连向量库
os.environ.setdefault("TAVILY_API_KEY", "")
# 未标记 neo4j 的用例若意外触图：快速失败（连接拒绝），而非默认地址超时悬挂。
# 标记用例由 neo4j_url 夹具把 settings 改指到真实测试实例。
os.environ.setdefault("NEO4J_URL", "bolt://127.0.0.1:1")


def _assert_isolated_db() -> None:
    from app.core.config import settings

    if "data-agent-tests-" not in settings.app_db_url:
        raise RuntimeError(
            f"测试库未隔离，当前指向 {settings.app_db_url!r}。"
            "检查是否有模块在 conftest 之前 import 了 app.core.config。"
        )


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="session", autouse=True)
def _env():
    _assert_isolated_db()
    yield


@pytest.fixture(scope="session")
async def engine(_env):
    # 环境变量就绪后才能导入应用模块（settings 在 import 时求值）
    from app.db.models import Base
    from app.db.session import dispose_engine, get_engine
    from app.db.session import get_engine as _ge

    _assert_isolated_db()
    eng = _ge()
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()
    dispose_engine()


@pytest.fixture
async def session(engine):
    """每个用例跑在一个外层事务里，用例内的 commit 只是释放 savepoint。

    这样用例自己调 session.commit() 也不会把数据留在库里，
    用例之间互不影响（否则前一个用例建的同名指标会让后一个用例撞唯一约束）。
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    conn = await engine.connect()
    trans = await conn.begin()
    s = AsyncSession(bind=conn, join_transaction_mode="create_savepoint",
                     expire_on_commit=False, autoflush=False)
    try:
        yield s
    finally:
        await s.close()
        await trans.rollback()
        await conn.close()


@pytest.fixture
async def committed(engine):
    """真实提交的会话（API 级测试用）：HTTP 请求走独立连接，只能看到已提交数据。
    用例结束后按行删除清理，不依赖回滚。"""
    from sqlalchemy.ext.asyncio import AsyncSession

    async with AsyncSession(bind=engine, expire_on_commit=False) as s:
        created: list = []
        s._test_created = created  # type: ignore[attr-defined]
        try:
            yield s
            await s.commit()
        finally:
            # 逆序删除测试创建的行（先子后父，规避外键）。
            # 外键行（DatasourcePermission）在 _mk_ds 之后 add，逆序删会先删它再删 DataSource。
            for row in reversed(created):
                try:
                    await s.delete(row)
                except Exception:
                    pass
            try:
                await s.commit()
            except Exception:
                await s.rollback()


@pytest.fixture
def uid() -> callable:
    return uuid.uuid4


# ==================== Neo4j（知识图谱存储）====================
# KG 迁移 Neo4j 后，图谱相关用例（含 scanner/governance 等间接触图的链路）
# 统一打 @pytest.mark.neo4j：有 NEO4J_TEST_URI（CI）直连，否则 testcontainers
# 自动拉起 neo4j:5.26-community；两者都没有则跳过（不视为失败）。
# 注意：neo4j AsyncDriver 绑定单一事件循环，整个测试会话共享一个 loop
# （pyproject 的 asyncio_default_*_loop_scope=session），驱动单例才安全。

def _bind_neo4j(uri: str, user: str, password: str) -> None:
    """把全局 settings 指向测试实例（get_driver 首次调用时才读，此刻改仍生效）。"""
    from app.core.config import settings

    settings.neo4j_url = uri
    settings.neo4j_user = user
    settings.neo4j_password = password


@pytest.fixture(scope="session")
async def neo4j_url(_env):
    """测试用 Neo4j 实例地址；不可用时为 None（标记用例将 skip）。"""
    uri = os.environ.get("NEO4J_TEST_URI")
    if uri:
        _bind_neo4j(uri, os.environ.get("NEO4J_TEST_USER", "neo4j"),
                    os.environ.get("NEO4J_TEST_PASSWORD", "neo4j"))
        from app.db.neo4j import init_constraints
        await init_constraints()
        yield uri
        return
    try:
        import docker

        docker.from_env().ping()
    except Exception:
        yield None
        return
    try:
        from testcontainers.community.neo4j import Neo4jContainer
    except ImportError:  # 旧版包路径
        try:
            from testcontainers.neo4j import Neo4jContainer
        except ImportError:
            yield None
            return
    password = "neo4j_test_pw"
    container = Neo4jContainer("neo4j:5.26-community", password=password)
    container.start()
    try:
        _bind_neo4j(container.get_connection_url(), "neo4j", password)
        from app.db.neo4j import init_constraints
        await init_constraints()
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture(autouse=True)
async def _kg_isolation(request):
    """neo4j 标记用例：每个用例前清空全图（用例间隔离）；无实例则跳过。"""
    if request.node.get_closest_marker("neo4j") is None:
        return
    if request.getfixturevalue("neo4j_url") is None:
        pytest.skip("无可用 Neo4j：设置 NEO4J_TEST_URI 或启动 Docker（testcontainers 自动拉起）")
    from app.db.neo4j import get_kg

    await get_kg().clear_all()


@pytest.fixture
async def kg_store(neo4j_url):
    """图谱领域存取入口（图已被 _kg_isolation 清空）。配合 @pytest.mark.neo4j 使用。"""
    if neo4j_url is None:
        pytest.skip("无可用 Neo4j：设置 NEO4J_TEST_URI 或启动 Docker")
    from app.db.neo4j import get_kg

    return get_kg()
