# Bot 局部约定

继承根 AGENTS.md；本文件约束 `src/tgvio`。

- `main.py` 只装配；`application` 通过 `ports` 访问能力；Telegram handler 不直接写 SQL。
- SQLite Job、claim、effect/receipt 为真相。并发下载、有序发布、归档独立、恢复和幂等不得被重构破坏。
- partial/uncertain 不盲目重发；外部 IO 不能持有数据库事务。
- 媒体分类统一经由 `adapters/telegram/media_classify.py`，确保禁转频道的文档伪装视频（`.mkv`/`.mp4`/`DocumentAttributeVideo`）被准确识别且过滤贴纸/GIF。
- ffmpeg / yt-dlp / WebDAV 有界预算、超时和取消必须保留；归档失败保护本地缓存，确认归档成功后立即清理对应缓存。
- 新配置同步根 `.env.example`；新 schema 只添加不可变 migration。
- 所有测试离线用 fake；提交前跑 `bash scripts/check.sh`，生产发布走 `scripts/deploy_hostdzire.py`。
