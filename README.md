<div align="center">

<picture>
  <img src="docs/assets/readme-hero.svg" alt="TGVIO — 独立 Telegram 视频采集与 WebDAV 归档机器人" width="100%" />
</picture>

<br/>

<p>
  <a href="#快速开始"><img src="https://img.shields.io/badge/3_分钟部署-纯_Docker_无网页依赖-0A84FF?style=for-the-badge" alt="3 分钟部署" /></a>
  <a href="#禁转频道与交互按钮"><img src="https://img.shields.io/badge/核心能力-禁转频道识别_·_频道+网盘-30D158?style=for-the-badge" alt="禁转频道识别" /></a>
  <a href="#常用指令与按钮"><img src="https://img.shields.io/badge/交互体验-苹果风_Bot_内嵌控制台-1D1D1F?style=for-the-badge" alt="苹果风 Bot 交互" /></a>
</p>

<h3>PPEEopenlist（115List）专属 Telegram 配套助手：115 分享秒存、成人/影视磁力离线、禁转短视频归档与多平台无水印直下。</h3>
<p>无需切网页、无需手动选路径：发 115 分享自动秒存入 <code>影视库</code> 并触发 TMDB 整理，发成人磁力自动识番号离线到 <code>Yello/长视频</code>，禁转短视频归档到 <code>Yello/短视频</code>。</p>

</div>

---

## 一眼看懂怎么用

<div align="center">
  <img src="docs/assets/readme-flow.svg" alt="TGVIO 三步工作流" width="100%" />
</div>

---

## 禁转频道与交互按钮

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🔒 专为「禁止转发频道」深度优化</h3>
      <p>在机器人内向导式登录个人账号后，自动把 <strong>🔒 禁转频道</strong> 置顶。不仅识别原生视频，也能准确抓出伪装成文件的 <code>.mkv/.mp4/.mov</code> 原片，自动过滤贴纸与动图广告，并恢复分条发送的邻近标题。</p>
    </td>
    <td width="50%" valign="top">
      <h3>🎛️ 苹果风内嵌控制台，单手点选不刷屏</h3>
      <p>底部固定 4 键快捷栏，所有挑选、翻页、筛选（仅视频 / 未采集 / 全部）、合并合集、任务重试与网盘检测都在同一张消息卡片原地刷新，选完一键决定「仅存网盘」或「发频道 + 存网盘」。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🔗 贴链接直接抓，支持批量与话题</h3>
      <p>直接复制私密/禁转频道消息链接发给机器人即可下载，支持单条、多条混合、话题链接（<code>/c/频道/话题/消息</code>）以及连续范围（如 <code>.../100-105</code>）。</p>
    </td>
    <td width="50%" valign="top">
      <h3>☁️ 清爽直读 WebDAV + 传完秒清盘</h3>
      <p>默认按 <code>日期/序号_来源/原片.mp4</code> 直接写入网盘，没有多余配置文件；先传临时区再校验大小后移动到位，确认成功后立刻删除服务器本地缓存。</p>
    </td>
  </tr>
</table>

<div align="center">
  <img src="docs/assets/readme-bot-ui.svg" alt="清爽直读 WebDAV 与传完即清缓存" width="100%" />
</div>

---

## 常用指令与按钮

给机器人发 `/start` 会展开底部 4 键快捷栏（`📥 开始收集` · `🔒 禁转挑选` · `📋 任务进度` · `⚙️ 控制台`），也可直接使用命令：

| 指令 | 作用 |
| :--- | :--- |
| `/start` | 打开 PPEEopenlist 助手主控台与底部快捷栏（115 空间、队列、整理与来源状态） |
| `/115` | PPEEopenlist 115 助手（115 空间/健康状态、自动整理动态、一键清 115 离线记录；也可直接粘贴 115 分享或磁力链接） |
| `/find` | 调用 PPEEopenlist 内置 PanSou 115 + BT 站内找资源，查重并一键入 `影视库` |
| `/pick` | 打开禁转与来源频道挑选器，抓取短视频归档至 `Yello/短视频`（支持仅视频筛选、多选、合并与标广告） |
| `/dl` / `/douyin` | 抖音/小红书/B站/X/TikTok/IG/YouTube/快手无水印直下（直接发链接即可，多线程加速回传、不发频道不存网盘） |
| `/begin` | 开始手动收集（转发多条视频/图片/链接攒成一批，服务器重启不丢） |
| `/end` | 结束收集，合并发布到你的频道 + 上传网盘 |
| `/end_archive` | 结束收集，**仅存网盘**（不发到频道） |
| `/undo` / `/cancel` | 撤回上一条暂存内容 / 取消本次收集并清空草稿 |
| `/jobs` / `/status` | 查看任务队列明细、一键重试失败项或查看当前状态 |

---

## 快速开始

只需要一台装有 Docker 的 Linux 服务器，提前准备好机器人 Token（`@BotFather`）、Telegram API 密钥（`my.telegram.org`）和目标频道即可。

```bash
git clone https://github.com/Xioaruan912/TGVIO.git
cd TGVIO
bash install.sh
```

运行后选择 **「1) 安装并启动」**，按中文提示填完基础信息，脚本会自动构建镜像并启动机器人。完成后在 Telegram 给机器人发 `/start` 即可点按钮使用。

> 之后想配置 WebDAV 网盘、查看日志或更新版本，再次运行 `bash install.sh` 即可在菜单一键操作。

### ✨ 不会敲命令？直接让你的 AI 帮你装

把下面这段话直接复制给你的 AI 助手（Antigravity / Cursor / Claude Code 等），让它全程一步步带你部署：

```text
请帮我部署 https://github.com/Xioaruan912/TGVIO.git 。
先阅读仓库的 README.md 和 AGENTS.md，然后用通俗中文一步步向我索要必要信息
（服务器 SSH、Telegram Bot Token、API_ID/API_HASH、目标频道、我的用户 ID，以及可选的 WebDAV 网盘配置）。
优先通过项目自带的 install.sh 和 Docker Compose 完成纯 Bot 容器安装（无需配置网页和域名）。
全程不要泄露或提交我的任何密钥与 session，部署完成后帮我确认容器 healthy，并告诉我如何在 Telegram 里点按钮开始使用。
```

---

<details>
<summary><strong>🔧 进阶运维与开发者入口（展开查看）</strong></summary>

<br/>

- **数据与迁移**：`.env`、`data/`（SQLite 状态库）、`session/`（Bot 与个人来源会话）、`downloads/`（临时缓存）、`logs/` 均保存在服务器本地，迁移机器时一并备份即可，**切勿提交到仓库或外传**。
- **生产环境一键发布（维护者）**：仅接受已推送到 `main` 的干净提交，自动保留回滚点，详见 [运维规程](docs/operations/README.md)：
  ```bash
  python3 scripts/deploy_hostdzire.py --phase R2-NN
  ```
- **参与开发**：请先阅读 [AGENTS.md](AGENTS.md) 了解架构约定与代码地图；提交前运行 `bash scripts/check.sh`。本项目基于 [LICENSE](LICENSE) 开源。

</details>

---

> **🤖 致 AI Agent（部署与开发指引）**
>
> - **帮普通用户部署时**：用通俗中文分步引导准备凭证，优先通过 `bash install.sh` / `.env.example` + Docker Compose 安装纯 Bot 容器；严禁将 `.env`、Token、密钥或 Session 写入 Git 或明文回显；完成后核验容器 `healthy`。
> - **接手二次开发时**：请先完整阅读根目录的 **[AGENTS.md](AGENTS.md)**（已固化纯 Bot 定位、禁转频道视频识别规范、苹果风 Bot 交互按钮工作流、测试与 VPS 发布门禁）。`AGENTS.md` 已确立的核心工作流与红线**只允许在文末续写区或 `docs/handoffs/` 中增量追加，严禁覆盖或删改前序规范**，且提交记录请勿附带 AI `Co-Authored-By` 署名。
