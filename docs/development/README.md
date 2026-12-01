# 开发与验证

本仓库是独立的纯 Python Telegram Bot 项目（读取视频 / 禁转频道识别 → 并发下载 → 发布到目标频道 + 上传 WebDAV 网盘）。
开始修改前先阅读根 [AGENTS.md](../../AGENTS.md) 和 [Bot 局部约定](../../src/tgvio/AGENTS.md)。

## 目录职责

| 目录/文件 | 职责 |
|---|---|
| `src/tgvio` | Telegram Bot 核心源码（采集、禁转识别、交互按钮、发布、WebDAV 归档） |
| `tests` | 全离线 Python 回归测试 |
| `scripts` | 规范检查、架构门禁、部署与运维工具 |
| `deploy` | 占位配置与 pinned host key |
| `docs/development` | 开发与架构说明 |
| `docs/operations` | 运维与发布规程 |
| `docs/handoffs` | 阶段交接记录 |

## 环境与依赖

生产 Python 以 `Dockerfile` 固定的 CPython 3.11 镜像及 `requirements.lock` 为准。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --no-deps -r requirements.lock
```

## 统一检查

```sh
bash scripts/check.sh
```

检查脚本离线执行治理校验（`repository_hygiene.py`）、架构分层门禁（`release_guard.py`）、字节码编译检查与全部单元测试。
