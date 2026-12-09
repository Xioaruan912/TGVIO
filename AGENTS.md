# TGVIO：AI 开发总工作流与不可覆盖约定

> **⚠️ 强制续写协议（Append-Only Governance Rule）**
> 本文件由用户确认并固化为 TGVIO 独立纯 Bot 架构的标准工程与苹果风交互工作流。
> **任何后续接手的 AI Agent 严禁覆盖、重写或删减第 1–5 节已确立的规则与工作流**（除非用户在当前对话中明确要求修改某条具体条款）。
> 新增经验、新模块约定或阶段交接，**只允许在第 6 节「后续 Agent 续写区」中增量追加**（本文件受 `scripts/repository_hygiene.py` 160 行上限约束；长篇交接请写入 `docs/handoffs/YYYY-MM-DD-主题.md` 并在第 6 节留一行索引）。

---

## 1. 产品定位与硬性红线（不可妥协）

1. **独立纯 Telegram Bot（无 Web、无外部播放器耦合）**：
   - 本仓库只做 Telegram Bot：读取视频（转发、`/begin`…`/end`、链接、**禁止转发频道**）→ 高可靠下载 → **发布到目标频道 + 上传到 WebDAV 网盘**（支持仅存网盘模式）。
   - 不再引入 Web 控制台、前端构建或 Node.js 依赖；所有交互、个人号登录、禁转频道挑选、队列重试与设置全部在 Telegram 聊天内完成。
2. **禁转频道视频识别第一优先级**：
   - 统一经由 `adapters/telegram/media_classify.py` 识别原生视频与伪装为文件/文档的视频（`DocumentAttributeVideo`、`video/*`、`.mp4`/`.mkv`/`.mov`/`.webm` 等），自动过滤贴纸与 GIF 动图，支持邻近纯文本标题恢复与私密频道实体缓存自动预热。
   - 链接解析（`domain/telegram_links.py`）支持 `/c/<id>/<msg>`、话题链接 `/c/<id>/<topic>/<msg>`、`?comment=`、`tg://privatepost`、多链接与范围（`100-105`）。
3. **清爽直读 WebDAV + 传完即清缓存**：
   - 默认使用 `TGVIO_ARCHIVE_LAYOUT=clean`：直接按 `YYYY-MM-DD/序号_来源/视频文件` 上传清晰文件，不写入多余的 `manifest.json`/`_COMPLETE.json`/封面图；保留 `.staging` 原子移动、远端大小校验与瞬时重试。
   - 确认上传或任务完成后立即清理对应本地缓存（VPS 100G 磁盘敏感）；禁止绕过仓储直接 `rm -rf downloads`。
4. **安全与隐私**：`.env`、Token、密钥、Session、数据库及用户媒体绝不写入 Git、截图或回复输出；清理 VPS 非 TGVIO 文件前必须先只读盘点并获得用户授权。

---

## 2. Bot 交互按钮与文档：苹果工作流（Apple-style Workflow）

涉及 Telegram 按钮交互（`bot_ui.py` / `bot_ui_pick.py`）或 `README.md` 时，遵循 Apple 设计原则：

1. **即时响应 & 原地刷新**：所有 `CallbackQuery` 必须先验证 `allowed_users`，立即 `event.answer(toast)` 给出轻反馈，并原地 `event.edit(...)` 更新卡片（不刷屏发新消息）。
2. **空间一致 & 渐进披露**：顶部统一面包屑标题，底部固定返回锚点（`‹ 切换频道` / `‹ 返回控制台`）；挑选列表仅在选中条目后动态浮现提交/合并/标广告操作栏；每条 `callback_data` 严格 ≤ `64` 字节。
3. **克制与低技术密度**：按钮每行最多 2–3 个，文案面向普通用户直白易懂；`README.md` 动效 SVG 改动必须经真实浏览器渲染截屏走查。

---

## 3. 代码地图与架构预算

先按地图定位，再只读目标文件（详见 [开发入口](docs/development/README.md) 与 [架构](docs/development/ARCHITECTURE.md)）：

- **装配与配置**：`src/tgvio/main.py`（WAL + 120s 单例租约）、`config.py` ↔ `.env.example`
- **苹果风 Bot 交互与控制**：`adapters/telegram/bot_ui.py`（主控面板/队列/存储/设置）、`adapters/telegram/bot_ui_pick.py`（禁转频道挑选/个人号登录向导）→ `application/bot_control.py`
- **禁转识别与输入**：`adapters/telegram/media_classify.py`、`adapters/telegram/user_source.py`、`adapters/telegram/source_runtime.py`、`adapters/telegram/intake_runtime.py`、`domain/telegram_links.py`
- **任务、发布与归档**：`application/intake.py` → `media_downloader.py` → `orchestrator.py` → `execution.py` / `job_runner.py` → `archive_planner.py` / `archive_executor.py` / `archive_runtime.py` → `adapters/webdav_archive.py`、`auto_recovery.py`
- **存储与迁移**：`infrastructure/sqlite_*.py`、`infrastructure/migrations/NNNN_*.sql`（不可变递增迁移）

**硬性预算**：Python 生产文件 ≤ `1000` 行；遵守 Clean Architecture 分层（严禁在 Telegram adapter 直接写 SQL）。

---

## 4. 验证、提交与 VPS 发布门禁

1. **必跑本地检查**（提交前全部通过）：
   ```sh
   python3 scripts/repository_hygiene.py
   python3 scripts/release_guard.py architecture .
   git diff --check
   PYTHONPATH=src .venv/bin/python -m unittest discover -s tests
   ```
   - 测试全部离线使用 fake/临时库，禁止连接生产 Telegram 或 WebDAV。
   - Git 提交遵循 `feat/fix/refactor/docs/chore(scope): ...`，禁止向提交信息添加 AI `Co-Authored-By` 署名。
2. **生产发布唯一通道**（详见 [运维入口](docs/operations/README.md)）：
   - 仅同步文档/规范时无需重启线上服务；代码变更须先推送干净提交至 `origin main`，再执行：
     ```sh
     python3 scripts/deploy_hostdzire.py --phase R2-NN
     ```
   - 严禁容器内改源码或 `docker cp` 热修；上线后实测容器 `healthy` 与启动日志无异常。

---

## 5. 事实优先与交付纪律

- 先核实 `git status`、源码与只读线上证据；区分「本地已测」「已推送 GitHub」「已切换线上容器」，绝不捏造未运行的验证结果。

---

## 6. 后续 Agent 续写区（Append-Only）

> 规则：仅在此处追加一行摘要与 `docs/handoffs/` 链接，**严禁删除或改写前序条目及第 1–5 节**。

- `2026-11-23`：确立 `/begin` 持久化草稿、WebDAV/下载高可靠重试、传完即清缓存与低技术密度动效 `README.md`（基线 `R2-85`）。
- `2026-12-01`：按用户决策转型为独立纯 Telegram Bot（移除 Web 控制台、Node 构建与旧播放器文档），保留「发布到频道 + WebDAV」双输出，新增清爽直读 `clean` 网盘布局、深度优化禁转频道视频识别与多链接/话题链接解析，并按苹果工作流上线全套 Bot 交互按钮系统。
- `2026-12-01`：修复主控台异常数与 `page_failures()` 口径对齐并补「历史」页、强化频道+网盘双确认后秒清缓存（含 `archive_only` 与 `publish/` 临时分段目录），并新增抖音无水印分析/直接回传用户下载与入队网盘能力（`domain/douyin.py`、`adapters/douyin_resolver.py`、`bot_ui_douyin.py`）。
- `2026-12-01`：按用户要求收紧抖音去水印流程（`R2-89`）：移除抖音入队频道与 WebDAV 路径及对应按钮，仅保留解析无水印原片/原图直接回传给用户下载、展示无水印直链与回传后立即清空临时缓存。
- `2026-12-01`：上线全机器人统一实时进度系统（`R2-90`）：打通 Telegram 频道上传与 WebDAV 归档字节级进度回传（`application/transfer_progress.py`）、新建防限流实时进度卡（`adapters/telegram/live_progress.py`），覆盖 `/end`、频道直链、`/pick` 挑选、重试与抖音无水印下载/回传，以及主控台/队列/详情页的实时进度条与速率展示。
- `2026-12-01`：完成四项结构与体验升级（`R2-91`）：拆分 `intake_runtime.py` 手动收集逻辑至 `intake_manual.py`；为抖音与多平台直下接入 `BoundedTelegramUploader` 并发分片加速回传；扩展小红书/B站/X/TikTok/IG/YouTube/快手无水印直下（`domain/direct_media.py`、`adapters/direct_media_resolver.py`，不发频道不存网盘）；新增发版后旧镜像与旧发布包自动清理（`scripts/prune_releases.py`）。
- `2026-12-01`：转型升级为 PPEEopenlist（115List）专属 Telegram 配套助手（`R2-92`）：新增 115 分享链接解析/挑文件选季云端秒存与磁力/成人番号磁力智能分类离线（`domain/ppee_links.py`、`adapters/openlist_client.py`、`bot_ui_openlist.py`），自动适配 `影视库`（`/115/影视库` + TMDB 自动整理）、`Yello/长视频`（`/115/Yello/长视频` + 10008 一键清记录重试）与 `Yello/短视频` 三大路径，并集成 115 空间状态与站内 PanSou/BT 找资源（`/115`、`/find`）。
- `2026-12-01`：修复 115 分享链接解析多处边界缺陷并补全结构化日志与访问码交互补录（`R2-93`）：修复 Python Unicode `\b` 导致中文紧跟提取码丢码、`#片名` 误判访问码、括号/反引号/前置提取码与多域名支持、Telegram 超链接实体（`MessageEntityTextUrl`）与带封面图转发帖优先解析、115 错误码（4100012/4100008/4100024 等）精准翻译与直接回复 4 位访问码自动重试。
- `2026-12-02`：定位并修复 115 分享访问码区分大小写根因（`R2-94`）：实测确认 115 `webapi/share/snap` 的 `receive_code` 严格区分大小写，移除 `ppee_links.py` 对 4 位访问码的 `.lower()` 强转并增加大小写回退重试，同步在 `115List` 本地 `server/handles/tgvio_share115.go` 修正 `strings.ToLower` 根因。
- `2026-12-02`：重构 115 分享/磁力/搜片入库交互防误存污染（`R2-95`）：拆分 `bot_ui_openlist_views.py` 视图模块，所有入库入口统一弹出并列显式选择按钮（「🎬 存入影视库 (普通)」vs「🔞 存入长视频 (成人)」，绝不双写）；入库/离线后立即提供「↩️ 撤销（删除本次存入/新建目录并取消整理标记）」与「🔀 撤回改存另一库」一键纠偏。
- `2026-12-03`：零命令智能收口与防重/精准撤回全栈升级（`R2-96`）：拆薄 `bot_ui_openlist.py` 为视图/分享/磁力/聚合四模块（均 `<= 450` 行）并补 3+ 分享链接分页批处理；新增独立番号自动直搜磁力（Sukebei RSS + Knaben 并发，[adult_search.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/adult_search.py)）、纯文本片名意图分流卡、无 `/begin` 单条/相册快捷入短剧网盘卡片与精简底栏（`BTN_FIND` + 6 个核心菜单命令）；联动 `115List` `af3db62c` 精确落盘名单 `names` 撤回（免除密码目录 `fs/list`）、按 `info_hash` 精准撤销 115 离线任务、入库前零损耗本地防重提醒与影视库 TMDB 整理轻回执轮询。
- `2026-12-03`：搜片准确度大修与全能片库伴侣（`R2-97`）：修复 `ReplyMarkupInvalidError` 并升级分页筛选找资源及 6 引擎中文女优扩展磁力直连；对齐 `115List` `/@space` 新增默认开启的隐身中性文案与自动/手动脱敏（[runtime_flags.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/application/runtime_flags.py)）；新增 [bot_ui_openlist_doctor.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/bot_ui_openlist_doctor.py)（零损耗片库错放归位/缺集秒补/重复体检）、[bot_ui_openlist_media.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/bot_ui_openlist_media.py)（TMDB 待确认候选点选、115 离线进度与死种一键换源、射手网中文字幕挂载）；新增宿主机孤儿 `job-*` 目录自净（[cache_cleanup.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/application/cache_cleanup.py)）与 115 风控/空间主动告警守护（[openlist_monitor.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/application/openlist_monitor.py)）。
- `2026-12-06`：评论区多视频与禁转评论直链原生解析（`R2-98`）：修正 [telegram_links.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/domain/telegram_links.py) 对 `?comment=<id>` 与 `?comment=<start>-<end>` 的解析，升级 [user_source.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/user_source.py) `resolve_link_bundle` 原生通过 `reply_to` 拉取同楼层频道/匿名管理员多视频并继承主帖文案，[media_downloader.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/media_downloader.py) 补齐讨论群未缓存时的 `reply_to` 下载回退，并在未 `/begin` 直发链接时通过 [bot_ui.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/bot_ui.py) / [intake_manual.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/intake_manual.py) 弹出「整楼评论 / 仅本条」快捷选择卡。
- `2026-12-06`：多链接智能识别与全频道评论视频直观挑选（`R2-99`）：拆分 [user_source_threads.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/user_source_threads.py) 实现多贴并发解析 `inspect_links` 与按页缩略图拉取，升级 `list_recent_media` / `capture_at` 支持以评论区承载视频的频道展示与采集；新增 [bot_ui_links.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/bot_ui_links.py) 直观逐集勾选卡（含时长/大小/分辨率、`🖼 预览图`、全选/仅原链与一键跳 `/pick` 全频道浏览），并在 [telegram_links.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/domain/telegram_links.py) 与 [source_runtime.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/adapters/telegram/source_runtime.py) 支持直接发送频道主页链接自动打开浏览。
- `2026-12-09`：归档恢复校验、链接草稿持久化与 iPhone 空间音频封装修复（`R2-100`）：合入 `a741cc5` 强化 WebDAV 归档断点 SHA-256 核验与防覆盖（`webdav_client.py`/`archive_commit.py`/`archive_executor.py`）、新增 `0019_link_drafts.sql` 支持批量链接导入状态分类与重启恢复、更新 `install.sh` 支持 `clean` 目录选项；同时修复 [media_transformer.py](file:///root/.gemini/antigravity/scratch/TGVIO/src/tgvio/infrastructure/media_transformer.py) `remux_faststart` / `split_video` 映射主音视频轨并剔除苹果私有 `apac`/`mebx` 轨道（异常封装自动回退原片直传）。
