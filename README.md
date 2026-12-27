<p align="center">
  <img src="docs/images/logo.svg" alt="Binggo" width="80" height="80">
</p>

<h1 align="center">Binggo · bil-1 数字人格抽奖运营系统（DPMS）</h1>

<p align="center">
  <strong>本机 B 站抽奖助手</strong> —— 自动发现抽奖活动、一键/三连自动参与、定时调度、中奖深检推送
</p>

<p align="center">
  Python 3.12 · FastAPI · SQLite · Vite + TypeScript ·
  <em>Local-first：数据只在本机，仅监听 127.0.0.1</em>
</p>

---

## 项目简介

**Binggo** 是 bil-1 数字人格抽奖运营系统（DPMS）的核心组件：一个本地运行的 B 站抽奖自动化工具。围绕「**发现 → 筛选 → 参与 → 跟踪 → 中奖检测**」闭环设计，全程在本机完成，无需第三方服务器。

- 自动扫描 UP 合集 / 话题 / 手动清单 / 外部 API / 监控用户转发，增量入库
- Web 控制台浏览、筛选、统计活动，点击按钮即可参与
- 定时调度器到点自动执行更新与参与，撞车即停、失败自动降级
- 中奖深检（@/回复/私信 + 关键词）命中后通过 15 种渠道推送提醒

## 功能特性

### 抽奖发现
| 数据源 | 说明 |
| --- | --- |
| DS-1~7 | 内置 UP 合集（视频简介 / 专栏 / Opus 动态帖），增量检查点 |
| DS-8 手动清单 | `config/manual_dyids.txt`，每行一个动态 ID/链接 |
| DS-9 话题源 | `config/topic_tags.txt`，按话题名抓取热门/历史动态 |
| DS-10 外部 API | `config/api_sources.txt` 支持公网 HTTP(S) JSON 和本地 `file://` 文件。网页添加的文件须在 `BINGGO_HOME` 内。每次跳转都核验公网地址，失败时按列表里的短编号排查 |
| WATCH 监控 | 监控用户转发动态窗口同步，补合集漏网 |

### 自动参与
- **五连参与**：点赞 → 关注 → 收藏 → 转发 → 评论；**预约抽奖**两步（关注 + 预约）
- **转发抽奖增强**：LLM 结构化解析正文（奖品/开奖时间/条件）、评论验证码 OCR、抄热评、@好友带话题、目标乱序 + 随机延迟、充电抽奖自动跳过
- **参与文案**：自定义固定文案 / 随机借用评论区热评（可剔除作者与屏蔽词）

### 日常查看
- **从概览进入活动**　点击“未参加”“已结束”或“进行中”即可查看对应列表。筛选变化时三连候选同步更新。实际执行前若账号或候选已变化，请重新核对。
- **最近任务**　概览先显示 4 条，可展开查看最近 30 条。点击“只看需留意”能找到待核实、部分完成、记录不全、失败或中断记录。点开某条可查看对应编号的结果和处理建议，查看记录不会重新执行任务。
- **定时调度**　运行中可看到本次启动的北京时间、当前账号或多账号轮转模式，以及上次刷新各步骤的结果。停止调度后清空面板里的批次，历史记录仍在“最近任务”中。错过的三连不会在恢复后补发。
- **记录不全**　操作可能已生效。请先核对活动或平台记录，检查本机磁盘空间和写入权限。数据库完全只读时，详细结果可能只保留到本次服务退出或下一项任务开始。后来显示“已中断”也不代表操作已经撤销。
- **连接和自检**　顶部显示实时更新或定时刷新。定时调度和任务日志可用键盘打开，按 Esc 关闭。概览底部可检查本机配置、复制用户目录路径。

### 账号与网络
- **多账号池**：扫码登录自动登记，Web 界面一键切换，参与记录按 uid 隔离
- **共享与独立设置**　默认沿用共享配置。在设置页的“参与增强”和“通知推送配置”中可分别选择“仅 UID …”。新配置从默认值开始，通知凭据需单独填写。保存后在下次任务生效。“恢复共享”会删除该账号对应的独立配置，请先确认。删除账号同时移除该账号的凭据、代理和独立设置，保留参与历史。
- **代理**　优先使用 `BINGGO_PROXY`，再看账号独立代理和 `config/proxy.json`。与本地控制台通信的 MCP 客户端直连本机。
- **请求和回执**　保留读取重试和限流。写请求超时或回执异常时显示“待核实”，不会自动重发。请先到 B 站核实再决定是否重新操作。

### 定时与通知
- **定时调度**：整点刷新批次（一键更新→监控扫描→状态刷新）、非刷新小时每 5 分钟三连参与；时间槽可视化展示
- **中奖深检**　扫描 @我、回复和私信。每行一条关键词规则，`~` 表示排除，后匹配的规则优先，清空并保存会停用匹配。只在通知确认送达且命中会话的未读来信完整时标记已读。每会话最多读取 20 条，超出或未读完会保留未读并提示。
- **15 渠道推送**：Server酱 / Bark / PushDeer / Telegram / 钉钉 / 企业微信（应用+机器人）/ iGot / PushPlus / Qmsg / 邮件 / Gotify / 飞书 / 酷推 / Server酱(旧)

### 治理与安全
- **关注分区**　启用后，只把本次新关注的用户移入临时分区。清理只取关能核实新增记录和分区的用户，手动放进分区的人会保留。
- **清理**　默认先预演。天数只约束转发删除，白名单同时保护删除和取关。即使评论失败，已确认的转发仍可单独识别。单条参与和三连均没有预演，调用会实际执行。
- **本地安全**：仅绑定回环地址、Cookie/活动库/参与记录全在本机、日志与诊断包脱敏、凭据不回显

## 快速开始

> **已有用户升级前**　请先退出旧程序，关闭旧控制台标签页，并备份整个用户数据目录。首次启动会将 SQLite 升级至 v6，旧版不能直接打开新库。回退须使用对应版本的完整备份。v4 升级只能从仍保留的记录提取清理依据，已裁剪的转发 ID 和无法证明由本程序新增的关注无法补回。v6 从旧库当前最大的任务编号接续，已被旧版清掉的任务编号无法追溯。

### 源码运行（开发模式）

```bash
python -m pip install -r requirements.txt
python scripts/run_dashboard.py        # 或 python binggo_launcher.py
# 浏览器打开 http://127.0.0.1:8787
```

首次使用：控制台「登录」扫码 → 配置 LLM（转发抽奖解析用）→ 一键更新拉取活动 → 参与 / 开启定时调度。

### 打包安装

| 平台 | 方式 |
| --- | --- |
| Windows | `packaging/windows/build.ps1`（PyInstaller onedir + Inno Setup 安装包） |
| macOS | `packaging/macos/build.py`（dmg/zip） |

打包版默认把数据保存在 `%APPDATA%\Binggo`（Windows）或 `~/Library/Application Support/Binggo`（macOS）。解压 ZIP 也使用默认目录。设置 `BINGGO_PORTABLE=1` 后改用程序所在目录（macOS 用 `.app` 的父目录）。若已指定 `BINGGO_HOME`，则始终使用该目录。

## 配置说明

所有配置集中在 `config/`（模板以 `*.example` 提供，首次启动自动复制）：

| 文件 | 用途 |
| --- | --- |
| `cookies.txt` | 登录凭据（扫码登录自动写入，**请勿提交**） |
| `participate_enhance.json` | 参与增强：抄热评 / @好友 / 话题 / 乱序 / 随机延迟 / 分区 |
| `notify.json` | 15 渠道推送凭据和中奖关键词。`****` 仅保留同一配置中已有的凭据。新建独立配置请重新填写，清空字段后保存可移除 |
| `accounts/{uid}.participate_enhance.json`、`accounts/{uid}.notify.json` | 可选。各自完整替代对应的共享配置。文件损坏时修复原文件或明确恢复共享，避免任务换用其他账号的设置 |
| `manual_dyids.txt` / `topic_tags.txt` / `api_sources.txt` | DS-8 / DS-9 / DS-10 数据源清单 |
| `llm.env` | LLM 凭据（OpenAI 兼容，仅转发抽奖解析消耗） |

常用环境变量：`BILI_COOKIE`（临时 Cookie）、`BILI_RPS`（请求速率）、`BINGGO_PROXY`（代理 URL）、`BINGGO_CAPTCHA_OCR_URL`（评论验证码 OCR 服务）、`BINGGO_HOME`（自定义数据目录）。

## 项目结构

```
├── binggo_launcher.py        # 桌面启动器（单实例、拉起服务、开浏览器）
├── src/                      # 领域层（不依赖 Web）
│   ├── bilibili_client.py    # B 站 API 客户端（WBI 签名/限流/重试）
│   ├── bilibili_login.py     # 扫码登录
│   ├── lottery_*.py          # 分类/解析/补全/开奖时间/参与/动作
│   ├── notify.py             # 15 渠道推送
│   ├── draw_check.py         # 中奖深检
│   ├── clear_follows.py      # 清理动态与取关
│   ├── account_pool.py       # 多账号池
│   ├── sources/              # DS-1~10 数据源
│   ├── pipeline/             # 发现流水线（分类→详情→状态→入库）
│   └── db/                   # SQLite 数据层（schema v6 + 迁移）
├── web/                      # FastAPI 控制台 + 前端
│   ├── app.py                # 全部 REST API + SSE
│   ├── actions.py            # 任务动作执行器（login/refresh/participate/…）
│   ├── job_runner.py         # 任务状态机（互斥/持久化/取消）
│   ├── auto_scheduler.py     # 定时调度器（时间槽）
│   └── frontend/             # Vite + TS 前端（无框架原生 DOM）
├── mcp/                      # MCP stdio 扩展（只调用本地 API）
├── scripts/                  # 运维/迁移/调试脚本
└── tests/                    # pytest 套件（约 470 项）
```

## 开发与测试

```bash
python -m pytest tests              # 后端测试（mock，可离线）
cd web/frontend
npm run typecheck                   # 前端类型检查（strict）
npm run test                        # 前端单测（vitest）
npm run build                       # 构建前端到 web/static/dist
```

## 文档

- `docs/fullstack-roadmap.md` — 全栈演进路线（10 个方向）
- `docs/pipeline-redesign.md` — 发现流水线设计
- `docs/plans/` — 各方向拍板与实现规范
- `DESIGN.md` — （注：仓库内为遗留的第三方设计资产，与本项目无关）

## 许可证

[MIT](LICENSE)
