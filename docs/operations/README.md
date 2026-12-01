# 运维：版本、发布与清理

## 版本事实分开记录

| 事实 | 证据 |
|---|---|
| Git 源码 | full commit、clean worktree、live `origin/main` ref |
| VPS 同步源码 | `git archive` hash、独立 snapshot 目录与文件 manifest |
| 候选镜像 | OCI revision、image ID、测试证据 |
| 正在运行 | `docker inspect` 实际容器 ID / image / health / restart |

生产 `/root/TGVIO` 保留 `.env`、`session/`、`data/`、`downloads/`、`logs/`，均以 VPS 本地为准，绝不提交进 Git。

## 应用发布

- 唯一正式入口：`python3 scripts/deploy_hostdzire.py --phase R2-NN`（仅接受干净且已推送的 `origin main`）。
- TGVIO 为纯 Python Telegram Bot 容器（无对外监听端口、无 Node 构建阶段）；每次发布自动保留上一可用镜像、release source 与一致性 SQLite 备份。
- 仅更新文档/规范/测试时无需重建或重启线上容器。
- 禁止容器内直接改源码、`docker cp` 热修或覆盖运行卷。

## 磁盘与缓存清理

- 正常任务确认发布与网盘归档成功后会自动即时清理本地 `downloads/` 缓存；禁止手工 `rm -rf downloads`。
- 清理宿主机日志或旧构建缓存前须先只读 `df` / `du` 盘点并获用户确认；保留当前版本与最近可用回滚镜像，禁止 `docker system prune -a --volumes`。
