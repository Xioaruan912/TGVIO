# 架构与行为边界

## 数据流

```text
Telegram 转发 / 链接 / 禁转频道挑选（Bot 交互按钮）
        │
        ▼
SQLite Job -> 并发下载 / ffprobe 分析 -> 按序发布到目标频道（可选）
                                      -> 上传 WebDAV 网盘（clean 直读目录）-> 立即清理本地缓存
```

## Python 依赖方向

| 层 | 职责 |
|---|---|
| `domain` | 标准库与纯业务模型，不接触网络/存储/UI |
| `application` | 用例、状态协调与 `ports`，不导入具体 `adapters`/`infrastructure` |
| `infrastructure` | SQLite、迁移、媒体探测/转码、URL 安全校验 |
| `adapters` | Telegram 接入、禁转频道读取、苹果风 Bot 按钮 UI、WebDAV 客户端 |
| `main.py` | 装配与生命周期，不被业务模块导入 |

自动门禁按 `scripts/release_guard.py` 执行；Python 生产文件不超过 `1000` 行。

## 必须保留的核心契约

- Job 与副作用以 SQLite 为真相；下载并发，发布按接受顺序，claim 与状态事务有界。
- 外部发布先落计划，返回后记录 receipt/effect；partial/uncertain 不盲目重发。
- 归档与发布状态独立：WebDAV 支持 `clean`（默认清爽直读目录，无 `manifest.json`/`_COMPLETE.json`，保留 `.staging` 原子移动与远端大小校验）及历史 `v1`/`v2` 兼容；上传失败保护缓存，确认提交后立刻清理本地缓存。
- 禁转频道视频识别统一走 `media_classify.py`，兼容文档伪装视频、多链接/话题链接/范围链接、私密频道实体自动预热与邻近标题恢复。
- Bot 交互回调 `callback_data` 严格 ≤ `64` 字节，全量鉴权 `allowed_users`，原地编辑不刷屏。
