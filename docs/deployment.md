# 生产部署清单

本文档面向生产/准生产环境的部署与升级。本地体验请直接 `make up`（见 README）。

## 1. 部署前必改项

复制 `.env.example` 为 `.env` 后，**生产环境必须修改以下项**（不改 = 重大安全风险）：

| 配置项 | 要求 |
| --- | --- |
| `JWT_SECRET` | 随机 >= 32 字符强密钥，例如 `openssl rand -hex 32` |
| `SECRET_ENCRYPTION_KEY` | base64 编码的 32 字节主密钥：`python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"` |
| `POSTGRES_PASSWORD` | 数据库口令；注意 `APP_DB_URL` 中的口令要同步修改 |
| `NEO4J_PASSWORD` | 图数据库（知识图谱存储）口令；`APP_ENV=production` 下空值/弱口令（含默认值 `neo4j_dev_pw`）将**拒绝启动** |
| `APP_ENV` | 设为 `production`：弱密钥（默认 `JWT_SECRET`、空 `SECRET_ENCRYPTION_KEY`、弱 `NEO4J_PASSWORD`）将**拒绝启动** |
| `DEFAULT_ADMIN_PASSWORD` | 首次登录后立即在"用户管理"界面修改管理员密码 |

建议同时检查：`LOGIN_MAX_FAILS` / `LOGIN_LOCK_MINUTES`（登录限流）、`ALERT_WEBHOOK_URL`（失败告警）。

## 2. 启动

```bash
git clone https://github.com/brothers7/cangjie-datahub.git
cd cangjie-datahub
cp .env.example .env   # 按上表修改
docker compose up -d --build
```

- 前端：http://localhost:8080
- 后端 API 文档：http://localhost:9000/docs
- 健康检查：`curl http://localhost:9000/api/readyz`（compose 已配置为 backend 的 healthcheck，frontend 等 backend healthy 后才启动）

compose 启动五个服务：`postgres` / `neo4j` / `qdrant` / `backend` / `frontend`。映射到宿主机的端口：backend（`BACKEND_PORT`）、frontend（`FRONTEND_PORT`）、neo4j（Bolt 7687 / HTTP 7474，可用 `NEO4J_BOLT_PORT` / `NEO4J_HTTP_PORT` 覆盖——Bolt 端口供宿主机 migrate CLI 与开发调试，7474 浏览器控制台按需开启）。排障用 `make neo4j-shell` 进容器内 cypher-shell。Neo4j 内存可用 `.env` 的 `NEO4J_HEAP`（默认 512m）与 `NEO4J_PAGECACHE`（默认 256m）调整（社区版资源收紧，演示/中小规模足够）。

镜像以非 root 用户运行（后端 `appuser`，前端 `nginxinc/nginx-unprivileged` 官方非 root 镜像）。

## 3. 反向代理与 TLS

生产环境建议在 frontend（nginx）之前再挂一层反向代理（Caddy / Nginx / 云 LB）终止 TLS：

- 只暴露 443，将 `FRONTEND_PORT` 绑定到内网或 `127.0.0.1:8080`。
- 内置 nginx 已透传 `X-Forwarded-Proto`，外层代理设置 `X-Forwarded-Proto https` 即可。
- SSE（问答流式输出）要求代理**关闭响应缓冲**；前端容器内 nginx 已调优（`proxy_buffering off`），外层代理若再套一层需同样关闭缓冲（如 nginx 的 `proxy_buffering off;` 或加 `X-Accel-Buffering: no`）。
- 上传/请求体上限为 10m（`client_max_body_size`），外层代理不要比这更小。

## 4. 数据卷与备份

compose 定义了四个命名卷，**全部需要纳入备份**：

| 卷 | 内容 | 备份建议 |
| --- | --- | --- |
| `pg_data` | 应用库（用户、配置、任务、审计……全部业务数据） | `docker compose exec postgres pg_dump -U data_agent data_agent > backup-$(date +%F).sql`，每日 + 异地 |
| `neo4j_data` | 知识图谱语义本体（指标/维度/规则/JOIN 关系，Neo4j 存储） | 打包卷目录快照；叠加 `python -m app.kg.migrate dump --source neo4j` 定期导出 JSON（迁移完成后 dump 默认读的 RDB 旧表已 drop，须用 `--source neo4j`；迁移窗口内则用默认 `--source rdb` 留档，见 §5「KG 迁移」）。自动构建部分可由元数据重扫重建，人工登记的口径只能靠备份恢复 |
| `qdrant_data` | 向量索引（语义记忆/指标召回） | 可直接打包卷目录；丢失也可由元数据重扫重建，优先级低于 pg_data |
| `demo_data` | 演示 SQLite 库 | 一般无需备份，`make reseed-demo` 可重建 |

备份命名卷目录的通用方式（以 pg_data 为例）：

```bash
docker run --rm -v cangjie-datahub_pg_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/pg_data-$(date +%F).tar.gz -C /data .
```

（卷名以 `docker volume ls` 实际前缀为准。）

## 5. 升级流程

```bash
git pull
docker compose build
docker compose up -d
```

数据库迁移（本项目已引入 Alembic，迁移脚本在 `backend/alembic/`）：

- **老部署（库已由旧版 create_all/bootstrap 建过表）**：首次接入 Alembic 先标记基线，之后只应用增量：

  ```bash
  docker compose exec backend alembic -c alembic/alembic.ini stamp head   # 仅首次
  docker compose exec backend alembic -c alembic/alembic.ini upgrade head
  ```

- **新部署**：`upgrade head` 即可。

> 注意：若老库中仍有 `kg_metrics` 等知识图谱关系表（本次升级含 KG → Neo4j 迁移），
> **不要直接 `upgrade head`**（会 drop 旧表）——先按下文「KG 迁移」一节完成 dump → import → verify，最后再执行 `upgrade head`。

过渡期 bootstrap 仍保留 `create_all` + 轻量补列（`_migrate_columns`）兜底，幂等兼容；正式迁移请走 Alembic。

升级顺序建议：先备份 `pg_data` 与 `neo4j_data` → 构建新镜像 → `up -d` → 执行迁移 → 验证 `/api/readyz`。

### KG 迁移（老部署升级：关系表 → Neo4j）

本次升级把知识图谱从应用库四张关系表（`kg_metrics` 等）迁到 Neo4j，**数据不会自动搬运**，按下述顺序执行：

```bash
# 1) 切换前备份（读的是 RDB 旧表，新旧版容器内均可执行）
docker compose exec backend python -m app.kg.migrate dump --out /tmp/kg_dump.json
docker compose cp backend:/tmp/kg_dump.json ./kg_dump.json   # 拷出宿主机留档

# 2) 升级镜像并启动（compose 会拉起 neo4j 服务）
git pull && docker compose build && docker compose up -d

# 3) 灌图（MERGE 幂等，可重跑；先 --dry-run 看计划）
docker compose exec backend python -m app.kg.migrate import --in /tmp/kg_dump.json

# 4) 对账（RDB 计数 vs Neo4j 计数，有差异则退出码非 0；必须赶在 drop 旧表之前跑）
docker compose exec backend python -m app.kg.migrate verify

# 5) 对账通过后删除旧四表
docker compose exec backend alembic -c alembic/alembic.ini upgrade head
```

也可以用 Makefile 包装：`make migrate-kg CMD="dump --out /tmp/kg_dump.json"`（输出文件在容器内，记得 `docker compose cp` 拷出）。

**回退**（切回关系表存储，顺序不能反——downgrade/import 依赖新版里的迁移脚本与工具）：

```bash
# 1) 仍在新版镜像上：重建四张 kg_* 表
docker compose exec backend alembic -c alembic/alembic.ini downgrade -1
# 2) 数据写回关系表（不带 --in 时从 Neo4j 全量导出，切换后有新增数据也能带走）
docker compose exec backend python -m app.kg.migrate import --to-rdb --in /tmp/kg_dump.json
# 3) 回滚代码与镜像
git checkout <旧版 commit> && docker compose up -d --build
```

## 6. 回滚

1. 代码回滚：`git checkout <上一个可用 tag/commit>`，然后 `docker compose up -d --build`。
2. 数据库回滚：Alembic 支持 `downgrade`（如 `alembic -c alembic/alembic.ini downgrade -1`），但**降级不一定可逆**；生产回滚以"恢复升级前的 `pg_dump` 备份"为准：

   ```bash
   docker compose down
   docker volume rm cangjie-datahub_pg_data   # 确认已另有备份！
   docker compose up -d postgres
   cat backup-2026-10-20.sql | docker compose exec -T postgres psql -U data_agent data_agent
   docker compose up -d
   ```

3. 验证：`curl http://localhost:9000/api/readyz` 返回 `db: ok`、`neo4j: ok`，再登录界面抽查关键功能。

若本次升级包含 KG → Neo4j 迁移（老部署），回滚需先按 §5「KG 迁移」的回退步骤把图谱数据写回关系表（`alembic downgrade` + `import --to-rdb`），再回滚代码镜像。
