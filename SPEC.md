# Binggo 系统规格（SPEC）

> 交接文档（2026-08）。面向接手开发：描述系统边界、数据模型、关键机制、当前状态与已知 gap。
> 审计状态（缺陷、证据、修复顺序、关闭条件）唯一来源：`docs/14-全量逐函数与漏洞审计-2026-08-12.md`；Obsidian 01–12 为个人知识库可选镜像。

> 最近审计：2026-08-12（底稿 docs/14）。本文中的“必须/不得”是目标不变量；“当前状态”是代码快照事实，修复前不得当作已通过。

## 1. 系统概述

Binggo 是本机（local-first）B 站抽奖助手：数据源发现抽奖活动 → SQLite 活动库 →
Web 控制台（仅 127.0.0.1）浏览与参与 → 定时自动参与 → 中奖提醒 → 过期清理。
数据（Cookie、活动库、参与记录）只在本机，不上云。

- 技术栈：Python 3.12 · FastAPI · SQLModel/SQLite（WAL）· Vite + TS（无框架）· PyInstaller + Inno Setup
- 入口：`binggo_launcher.py`（launcher 守护 serve 子进程，`--serve` 模式跑 `src/dashboard_server`）
- 端口：源码 8787，打包版 8181（`dashboard_server` 按 `is_frozen` 区分）
- 版本 SSOT：`src/app_paths.__version__`（当前值以代码为准，本文不写死）；发布仓库 `selinyi123/bil-1`

## 2. 分层与模块

| 层 | 模块 | 职责 |
|---|---|---|
| 领域 `src/` | `bilibili_client.py` | B 站 API：httpx、WBI 签名（`_ApiError` 业务码）、限流、重试 |
| | `bilibili_auth.py` | `resolve_effective_uid()` 身份统一、CSRF/uid 解析 |
| | `account_pool.py` | 多账号池（{uid}.txt + active + {uid}.json proxy）、原子切换回滚 |
| | `sources/` | DS-1~10 数据源（fingerprint 增量、`commit_source_checkpoint`） |
| | `source_settings.py` | DS-8/9/10 Web 受控配置（file:// 沙箱、URL 脱敏） |
| | `pipeline/` | 发现流水线：去重→分类→enrich（每 worker 独立 client）→落库 |
| | `participation*.py` | 参与编排、单事务持久化、文案、前置校验 |
| | `lottery_actions.py` | 动作执行 + `ActionResult(extra)`（created_dynamic_id） |
| | `clear_follows.py` | 清理（exact ownership、默认 dry_run、分区取关） |
| | `draw_check.py` / `notify.py` | 中奖深检（送达确认）、15 渠道通知（业务码校验） |
| | `db/` | SQLite schema v6、活动和参与记录、清理归属、任务计数与快照 |
| API `web/` | `app.py` | FastAPI 路由 + 中间件链（AssetCache→ApiContract→LocalControlPlaneGuard） |
| | `actions.py` | run_action 统一执行器（refresh_all/participate/三连/check_prize/clear_follows…） |
| | `product_routes.py` | 新架构路由（source-settings、settings/proxy） |
| | `job_runner.py` / `auto_scheduler.py` | 任务状态机 + 定时调度 |
| | `local_guard.py` | Host/Origin 校验（DNS rebinding + 跨站 mutation 防护） |
| 前端 `web/frontend/` | Vite + TS | 无框架模块化：settings/sources/jobs/account/activities/shell |
| 扩展 | `mcp/` | MCP stdio（仅 HTTP 调控制台，不改业务） |
| | `scripts/` | 约 30 个运维/迁移/调试脚本 |
| | `packaging/` | Windows/macOS 打包（build.ps1、binggo.spec、installer.iss） |

## 3. 数据模型（SQLite，schema v6）

- `activities`：活动库（payload_json 全量 + 升格列）；`participations(uid,dynamic_id)`：用户状态
- `participation_actions` 保存每账号最近 500 条动作日志，含失败或中断前已确认的动作。
- `cleanup_ownership` 以账号、归属种类与目标 ID 为联合主键，独立于日志裁剪。v4 升级只回填尚存的转发记录，不推断旧关注归属。确认删除或取关后撤销对应依据。
- `jobs`：任务（state/error_kind/message/result_json…）；`account_uid` 为服务端绑定的实际账号，历史任务和 login 可为 NULL
- `job_counter` 只保存当前库已分配的最大任务编号。v5 升级时先取库内现存的最大编号，随后才能清理过期任务。新编号和回执在同一事务提交。v6 库丢失编号记录或编号落后于现存任务时拒绝启动。升级前已被旧程序彻底删除的历史编号无法重建。
- `account_profile_cache(uid 主键)`：账号资料缓存（v3 迁移，不再串号）
- `source_checkpoints(source_id)`：数据源 checkpoint（cv_id 存 fingerprint）
- `watch_users` / `message_watch` / `draw_reminder_snapshots` / `watch_sync_snapshots` 等
- `SchemaMeta(id=1, version=SCHEMA_VERSION)` 记录库版本。程序支持的版本由 `src/db/schema.py` 定义。

### 3.1 升级保护与恢复演练

`init_db` 先读版本。未来库、版本记录异常、已有业务表却缺少版本、关键历史表缺失均拒绝启动。读取版本时保留 WAL 中已提交的内容，拒绝后关闭连接不将 WAL 写回主文件。SQLite 可更新共享读状态文件。空库首次建表和正常同版本启动不创建升级快照。

升级旧库时先取得写者锁，再以 `BEGIN IMMEDIATE` 保护版本复核、SQLite 一致性复制和升级。保留当前数据目录下的 `db-backups/`，快照校验不通过时停止升级。所有迁移、建表、主键与列检查、版本和历史内容核对均在提交前完成。v4 生成的清理归属在后续迁移前单独记录摘要。保留已知计数器与现存最大任务编号中的较大者。提交后才启用 WAL，切换失败须告知用户升级已经提交。

快照是私有的 SQLite 文件，可能含个人记录。文件名绑定时间、类型、版本与内容校验值。校验用于发现意外损坏，不能证明文件来自可信来源。失败后重试升级前，只有最新一份升级快照与此次副本内容相同且重新验证通过，才会复用。手动创建独立保存。没有自动清除历史快照的行为，诊断包和迁移包不带出快照目录。

| 控制台入口 | 作用 |
|---|---|
| `GET /api/backups` | 只列出可选快照的编号、类型、时间、版本和大小。列表不代表演练通过 |
| `POST /api/backups` | 不接收路径，手动保存当前版本数据库。任务运行中或写者忙时拒绝 |
| `POST /api/backups/rehearse` | 只接收 `backup_id`，同样受写保护。返回库版本、各账号参与及回执数、精确转发和旧版转发及关注归属数、活动与任务数、已分配的最大任务编号 |

恢复演练与离线检查命令共用 `rehearse_backup`。在独立临时目录核对文件、SQLite 完整性和外键，用独立连接运行同一套迁移，提交后重新打开并核实记录可读性。保留原有旧标识不改写。无法按账号核对或归属证据异常时演练失败。演练不切换用户目录、不执行工作库启动引导、不重放任务，不覆盖工作库或原快照。清理仍须另做预演和归属检查。

## 4. 关键机制

### 4.1 身份与多账号
- `resolve_effective_uid()`：BILI_COOKIE env > 账号池活跃 > cookies.txt——UI 显示与实际请求身份必须一致。
- BILI_COOKIE env 生效时：`set_active` 拒绝切换、扫码登录仅登记、legacy 收养跳过、`has_login_cookie` 识别 env、logout 返回明确错误。
- `set_active`/`register_login_cookie`：先写 cookies.txt 再写 active，失败回滚（原子性加固）。
- 账号级 Proxy：`accounts/{uid}.json`；`get_proxy_url(uid)` 三层优先 env > account > global；proxy.json mtime 热更新。
- `/api/settings/enhance` 和 `/api/settings/notify` 的 GET、PUT 默认操作共享设置。传入 `account_uid` 只能操作当前生效账号。DELETE 必须指定该账号，删除相应的独立配置后恢复共享。首次打开独立表单从默认值开始，不复制共享凭据。
- 执行时分别读取 `config/accounts/{uid}.participate_enhance.json` 和 `config/accounts/{uid}.notify.json`。各文件缺失时继承相应共享配置，文件损坏时报告错误。参与线程共享任务启动时的增强配置，深检和推送共用执行账号的一份通知配置。
- **共享 `ActivityRow` 的账号态字段一律需要溯源**：`activity_status` 由多条路径写入、
  `platform_participated`（`notice.participated`）与 `reserve_reserved`
  （`fetch_reserve_button_status`）来自带登录态的接口，三者都是**账号态事实**却存在共享行。
  平台事实随写入记录 `platform_observed_uid`，读侧仅在观测账号 == 当前账号时才采信；
  遗留数据无溯源一律不信任（fail-closed，代价是重复一次幂等参与动作）。
- **共享 `ActivityRow.activity_status` 不是账号状态权威**：它由 `apply_initial_status` /
  `status_refresh` / `participation` 多条路径写入，跨账号共用同一行。账号态的唯一权威是
  `ParticipationRow(uid, dynamic_id)`。读侧（`web/activity_service._resolve_activity_status`）
  对可参与活动一律走 `src.activity_status.resolve_activity_status()`，按
  「已结束 > per-UID participation > 平台事实 > 默认」判定；只有不可参与类型才回落共享字段。
  新增读路径不得再以共享 `activity_status` 短路，否则会跨账号污染。

### 4.2 参与链路
- 单条参与和三连会真实执行。HTTP 和 `run_action` 收到 `dry_run` 或 `dryRun` 一律拒绝，清理保留预演。
- 按 like、follow、favorite、repost、comment 的顺序记录动作。状态不明时跳过对应写入并记录 `state_unknown`。评论最多读取三页，未到末页且未找到匹配时保留未知。
- 非幂等 POST 只在平台明确拒绝的限流业务码（-352、-509）下执行单请求退避。网络异常、跳转、HTTP 错误、损坏回包或无有效业务码时停止重发并提示核实。
- `record_participation_outcome_unlocked` 在一个事务内保存动作、清理依据、账号参与结果及适用的活动更新。后续失败或取消也保留已取得的动作证据。
- 三连的 `fail_fast_event` 只处理本批业务失败，`cancel_event` 只代表用户取消。两种情况都先等在途请求返回，分别以 `error`（`business_partial`）和 `cancelled` 收口。已开始但未取得回执的步骤只能记为 `ok=null, partial=true`。绑定账号的三连完成后与单条一致，不能用当前活跃账号的参与状态回写共享活动库。
- `ActionResult.extra.skipped` 表示已满足或无需操作而跳过的步骤，`extra.optional` 表示互动抽奖允许的评论限制。即使省略了说明原文，仍按这些标记展示结果。转发抽奖仍要求评论成功。
- 平台动作与 SQLite 提交分别确认。参与台账事务失败时原事务回滚，`ParticipateResult` 保持实际动作和参与判定，并返回 `receipt_incomplete=true`。任务回执只供核对，没有清理授权，不回填台账、不重复参与、不改变下一任务的执行策略。
- `ActionResult.extra` 区分已创建的 `created_dynamic_id`、成功但缺 ID 的 `ownership_unknown`、已发出但回执不确定的 `outcome_unknown`。预约和五连共用关注逻辑，只有本次新建且移入分区成功才记录取关依据。

### 4.3 数据源与发现
- DS-1~7：UP 合集/话题专栏（video/cv/opus_post）；DS-8 手动清单；DS-9 话题；DS-10 外部 API/JSON（URL 或 file://）。
- 增量：内容 fingerprint（sha256/ETag/Last-Modified）存 `SourceCheckpointRow.cv_id`；内容未变 → `updated=False` 不触发流水线；空批次/清空配置推进指纹（旧 snapshot 不再残留）；DS-10 全部源失败显式抛错。
- DS-10 以 URL 摘要作键，配置列表和错误共用前 12 位编号。文件路径只解码一次，网页新增限制在 `BINGGO_HOME`。HTTP(S) 每跳检查全部解析地址并连接已核验的公网 IP，保留域名证书校验，禁止 HTTPS 降级，跨站不传旧认证及条件头。
- 流水线：分类（LLM 兜底）→ enrich（每 worker 独立 client，池式取还）→ 落库；只处理新链接。

### 4.4 任务模型
- **写者锁（`src/writer_lock.py`）**：`data/binggo.writer.lock`，跨平台非阻塞文件锁，
  互斥 Job、常规 Web 写操作和有副作用的 CLI。全局 FastAPI 依赖在任务运行时拒绝写操作，允许取消任务和停止调度。
  新建任务由 `JobRunner.try_start` 取锁，开启调度在后续投递时走任务锁。有副作用的 CLI
  （participate 及 docs/cli.md 中四个默认预览的维护命令）
  共用同一把锁。`JobRunner` 的单槽只是 Web 进程内互斥，管不到 CLI；跨进程正确性由本锁承担。
  无 `--force`，无阻塞等待；CLI 拿不到锁即退出码 2。与 `binggo_launcher` 的单实例锁
  是两件事（那把答"只跑一个 launcher"，这把答"只有一个写者"）。
- `JobRunner`：先取写者锁再占内存槽；取不到锁等同"已有任务在跑"（返回 None → API 报 JOB_BUSY）。
  单槽互斥、状态机（running/success/error/cancelled/interrupted）、`error_kind` 分类
  （internal/business/business_partial/cancelled/network）、SSE 事件、启动恢复。
  锁在 worker 线程 finally 中释放，异常路径同样释放。
  `error_kind` 增加 `identity` 分类。
- 服务启动时先取得同一把写者锁，再标记中断任务和清理超过七天的终态记录。其他写者仍在运行时不接管。
- 控制台与 MCP 按任务回执编号查询 `GET /api/jobs/{job_id}`，取二维码和取消操作带 `job_id`。历史列表 `GET /api/jobs/recent` 默认 30 条，最多 50 条，仅返回摘要。当前任务发生变化时，仍按原编号核实结果。
- 在执行步骤前用现有进度记录保存单条 `dynamic_id` 或三连 `targets`。计划和进度都不能证明动作已执行。单条回执读取 `result.actions`，三连读取 `result.items` 或 `result.completed`。活动 ID 与转发 ID 以字符串传输。若平台结果未知与本机保存异常并存，保留两个标记，`attention` 优先为 `unknown`。
- 超过 `RESULT_JSON_MAX_BYTES` 上限后用 `compact_participation` 保留编号、参与判定、动作和风险标记。SQLite 空间不足时尝试只保存关键事实，仍无法写入时只留终态与风险标记。若数据库完全不可写，内存回执仅在当前任务槽中可见，重启只能以已落盘记录为准。
- 服务端独立确定身份、候选与分区。手动执行清理必须携带 `expected_uid`、`params.expected_partition`、`params.preview_id` 和布尔 `params.dry_run=false`。清理预演可以只提交动作名，默认选中 `delete_dynamic` 和 `unfollow` 两项，至少选择一项，转发默认保留 30 天。三连的 `expected_dynamic_ids` 保持可选。核对失败时界面不自动重发。
- **Job 身份策略（`web/job_runner.JOB_IDENTITY_POLICY`）**：每个 action 必须显式登记，
  未登记者默认按 `bound` 处理并要求 `account_uid`——新增 action 忘了登记会被拒绝启动，
  而不是静默放行。三种策略含义**不可混为一谈**：
  - `unbound`（仅 `login`）：不需要账号身份，它的目的就是取得身份。
  - `bound`（`refresh_*`）创建时由服务端
    `resolve_effective_uid()` 绑定 `account_uid`（不接受客户端 params 传入），
    worker 起步再核对一次，不一致则 fail-closed 为 `error_kind=identity`。
    **这是身份准入检查与审计标记，不是凭据冻结**——任务执行期间各自建客户端，
    其安全性部分依赖「任务运行期间禁止 Web 切号」（`_reject_mutation_while_job_running`）。
    若将来允许运行中切号，这些 action 要么升级为 `context`，要么在关键身份操作处重新验证。
  - `BilibiliClient(account_context=..., proxy=...)` **同时传两者会抛 ValueError**：
    context 的代理是执行身份的一部分，而显式 `proxy=` 表达的是调用方自己的意图；
    静默采纳任一方都会让另一方失效，属于调用点的错误，不由构造函数替调用方决定。
  - `BilibiliClient` 默认头里带着登录 Cookie，所以它的出站目标是一张**精确主机白名单**
    （`COOKIE_EGRESS_HOSTS`，不用 `*.bilibili.com` 通配）：入口 `_http_get/_http_post` 拒绝非 https
    或非白名单主机，httpx 请求钩子再拒绝离开 B 站域名或降级为 http 的重定向跳转。
    新增 B 站接口主机时要显式加入白名单；非 B 站服务（通知、LLM、OCR、DS-10、更新检查）
    一律用各自独立的 httpx 客户端，不经过 `BilibiliClient`（ACCEPTANCE I24）。
  - `context`（`participate` / `participate_triple` / `check_prize` / `clear_follows`）在 `bound` 基础上再
    `capture_current_account_context(expected_uid=...)` 捕获不可变 Cookie/CSRF/UID/Proxy
    快照，整个任务用同一份凭据。捕获时会**重新**从 Cookie 解析 UID 并要求与绑定 UID 相等，
    因此不是"检查完就盲跑"的 TOCTOU。
- **平台事实与溯源是不可分割的元组**（`status_refresh.PLATFORM_FACT_FIELDS`）：
  `platform_participated` / `reserve_reserved` / `platform_observed_uid` 必须同进同出。
  更新 fact 而保留旧 provenance 会制造「B 的事实 + A 的 observed_uid」，
  让读侧误认为是当前账号自己观测到的结果，绕过 4.1 的账号隔离。
  账号绑定 preflight 的 `observed_uid` 取绑定 UID，并断言 `client.login_uid` 与之一致。
- `AutoScheduler`：时间槽触发（refresh_all 批次 + participate_triple）；`_is_hard_failure` 按 error_kind 判定（字符串兜底）；触发前校验 `validate_job_prerequisites`（未登录/LLM 未就绪 soft skip）。
- 启停串行化。每轮使用独立停止信号，停止时等待旧调度循环退出，不取消已经交给 JobRunner 的任务。
- **撞车不再停机**：`CollisionError` 由 fatal 改为**跳过本时间槽**（标记该 slot key 已处理，
  下个槽照常）。一次撞车让调度器死到人工重启属于"一次失败长期降级"；正确性归锁，韧性归调度器。
  调度器**从不** `cancel` 对方正在运行的任务。
- `refresh_all` 全部源检查失败时返回 `ok=False`。部分失败时无论有无更新，均在消息和 `sources_failed` 中说明。

### 4.5 安全边界
- 启动器在打开浏览器前核对本机 `/api/runtime` 的服务标识、版本、主机、端口和数据目录。新启动的服务还必须匹配子进程 PID。拒绝跳转、错误响应和非预期服务。
- `LocalControlPlaneGuard`：/api/* Host 校验（仅 127.0.0.1/localhost/[::1]，DNS rebinding 防护）+ mutation 方法 Origin 校验（非本机 403）。
- 通知接口对凭据和渠道地址脱敏，保存后再次脱敏。同一范围内的掩码才可恢复原值。敏感文件写入前核验临时文件权限，Windows 使用仅当前用户有权访问的 DACL。权限无法保证时停止写入，自检报告旧文件权限问题。
- **清理预演**　`POST /api/jobs` 仅向发起预演的请求返回顶层 `preview_id`。收到编号尚不能执行。`JobRunner` 仅在预演成功、存在目标且回执保存成功时保留一份不可变计划。编号不进任务参数快照、历史、日志、SSE 或浏览器存储。重新预演、服务重启或五分钟到期后原计划失效。执行任务在身份检查前于锁内取走匹配的计划，失败、取消也不复用。客户端不能指定目标数组。
- **复核范围**　每次任务固定执行身份。先读完整的动态和分区，再核对账号、保存的分区名称和实际分区 ID、删除与取关开关、天数、白名单以及所有可执行项。只取关时不读取动态，只删除转发时不读取分区成员或分区 ID。归属证据、作者、转发时间或平台提供的关注关系时间变化都会改变目标。昵称和顺序不影响比较，执行沿用预演顺序。新增手动关注不会纳入执行。读取不全、同名分区不唯一、过期、目标变化等情况整批不写。差异记录列出新增和移出的目标。
- **归属和回执**　新转发按创建 ID 核实，旧证据仅在完整快照内同源唯一时兼容。取关要求同一账号和分区的新增证据。白名单同时保护两类动作，启用时源作者不明也保留。Web 每次写入前保存当前目标和有界进度，保存失败则停止。清理写入不重发，只有平台确认后才按原证据撤销归属。取消等待当前请求返回，进程中断的在途项标为待核实。终态明细过大时优先保存异常、差异和实际目标。历史只能核对。平台读取和写入之间仍有时间差，无法凭 UID 判断预演前已发生的取关和重新关注。
- 中奖深检读取通知配置，空列表禁用匹配，后命中的规则优先。区分未命中、部分未查完、全部读取失败与推送未获确认。至少一个渠道明确确认送达，并且命中私信会话的未读来信不超过 20 条且序号连续、与快照一致时，才能对该会话标记已读。无需标记与尝试失败分开报告。
- 通知渠道：`_http_ok` 必须先要求 HTTP 2xx，再按 provider 业务码校验（fail-closed）；飞书官方签名（HMAC key=`timestamp\nsecret`，msg 空）。3xx 不得进入 `sent`。


### 4.6 LLM
- 仅转发抽奖解析使用（forward_parser：`_strict_bool` 严格布尔、`_extract_json_object` raw_decode）；`test_llm_connection` 校验 `choices[0].message.content` 结构。

### 4.7 多账号串行轮转
- **只串行，不并行**：并行要拆掉「全机同时只有一个写者」（§8 #7），那是改地基不是加功能。
  轮转发生在时间槽之间，`JobRunner` 单槽与写者锁语义完全不变。
- **无记忆**：轮到谁由 `rotation_uid_for_slot()` 从槽 key 派生（`时*12 + 分//5` 对账号数取模，
  账号按 uid 排序），**不存游标**。因此不存在"上次轮到谁""上次谁失败了"这类状态——
  账号冷却/灰度/健康度是 `AGENTS.md` 机制判据明确拒绝的账号级 FSM。
  代价：增删账号会让映射整体平移。轮转不承诺公平配额，只承诺每个号都会轮到。
- **不切 active**：`capture_account_context_for_uid()` 直接读 `accounts/{uid}.txt`，
  不经过 `cookies.txt`，UI 顶部身份不受后台任务影响，也不反复重写配置文件。
  身份正确性由该函数自身保证（存的 cookie 解析出的 uid 必须等于请求 uid，否则 fail-closed）。
- **轮转任务跳过"绑定 UID == 生效身份"校验**：那道校验守的是「任务创建后活跃账号被切走」，
  与轮转要表达的意图相反。`JobRunner.try_start(capture_uid=...)` 是唯一入口，
  UI 手动发起的任务不传它，原有 fail-closed 一字未动。
- **开关不持久化**：`POST /api/auto/start {"rotate_accounts": true}`，仅本次运行有效，默认关闭。
  调度器自身重启即停，开关比它活得久会造成"我以为没开轮转，一按启动就用多个号操作"。
- **服务端可拒绝**：账号池不足 2 个、或 `BILI_COOKIE` 覆盖身份（env 表达的是"所有请求都用
  这个身份"，与逐账号轮转互斥）时不启用，回执 `rotate_accounts=false` 并记日志。
- **范围**：`participate_triple`（非整点小时的 `:05`~`:55`）与 `check_prize`（整点小时的 `:30`）。
  `refresh_*` 写的是**共享**活动表，换个账号跑得到同一批结果，纯属放大对 B 站的请求量；
  `clear_follows` 是破坏性动作，不进无人值守轮转。
- **轮转序号只能相加，不能相乘**：任何乘数 `k` 都会在 `k % 账号数 == 0` 的池规模上
  让那一项整个消失。踩过两次——`时*12` 让 2/3/4/6/12 个账号的小时项失效（每个 uid 的
  动作时刻永久固定在同一组「分」上，是可观测的关联签名）；改用「本日第几个整点」后
  又写成 `yday*8`，8 对 2/4/8 取模为 0，最常见的池规模下 `00:30` 永远归 uid 最小的号。
  现在两个函数都是纯相加（`gcd(1, n) = 1` 对每种池规模成立）。守卫测试按池规模参数化，
  否则用 3 个账号测恰好落在能平移的那档。
- **深检刻度可补跑**：`_run_refresh_batch` 同步阻塞整个调度线程（三次 `_wait_until_terminal`，
  上限六小时），用 `minute == 30` 精确匹配的话，批次跑到 `:47` 才返回时那一刻度根本不被
  求值，静默消失。判据改为「已过 `:30` 且本小时未跑过」，槽 key 固定用 `:30` 保证补跑时
  选到的账号与准点一致。
- **三连刻度不补跑，这是结论不是遗留**：它同样是精确分钟匹配，长批次同样会吃掉跨过的刻度。
  但两者的密度差三个数量级——三连每天 176 个刻度（16 个非刷新小时 × 11 个五分钟位），
  深检每天 8 个、间隔 3 小时。批次结束后最多 5 分钟就有下一个三连刻度，而候选是
  「尚未参加的活动」，它们不会因为刻度被跳过而消失，下一刻度照样选得到。**没有东西被永久漏掉，
  只是那段时间吞吐降低**。深检不同：错过 `:30` 要等 3 小时，中奖通知与私信已读同步延迟。
  反过来说，给三连加补跑会在长批次刚结束时立刻打一次、5 分钟后再打一次，
  制造的正是我们在 §4.7 其余条目里小心避免的突发请求特征。
- **`check_prize` 已升级为 `context`**：它会 `mark_dm_read()` 标记私信已读，是代表用户的写入；
  不冻结凭据的话，轮转时它会按"当前活跃 cookie"去读并标记**别的号**的私信。
  **对手动执行也有行为变化**：上下文捕获要求 cookie 同时解析出 uid 与 csrf，
  而 `bound` 不做这个检查。只有 SESSDATA、缺 `bili_jct` 的 `cookies.txt` 现在会在捕获阶段
  直接失败——标记私信已读本就需要 csrf，早失败优于跑到一半失败，但这是轮转之外的路径。
- **定时深检一律推送**：`_click_and_wait` 只给 `participate_triple` 传参数，`check_prize`
  拿到空 dict，于是 `params.get("push", True)` 恒为 True。设置页那个推送勾选框只作用于
  手动执行，界面上已注明。
- **中奖通知带账号标识**：`_account_label()` 从账号资料缓存取昵称，取不到则只写 UID。
  轮转下不写清是哪个号，收到"命中 N 条"也不知道去哪个号领奖。
- **候选按执行账号的台账筛**：`pick_triple_participate_targets(viewer_uid=...)`，
  轮转任务传绑定账号的 uid，UI 手动三连不传（落回活跃账号）。
  **这句话此前写在规格里但代码没做**：写入端是 per-uid 的
  （`participate_activity(account_uid=account_context.uid)` 落 `ParticipationRow(uid=B)`），
  读取端却一路 `participation_uid()` → `get_active_uid()`。隔离只封了写路径的一半，
  后果双向：A 参加过的活动 B 永远轮不到，B 自己参加过的下一槽仍显示「未参加」而被**重复参与**。
  与不变量 #3 是同一形状的缺陷——都把「执行身份」误读成「当前活跃身份」。
- **已知取舍**：各账号仍会参与**同一批**活动（活动库共享，每个号各自取自己未参加的前几条）。
  产品决策为允许；多号参与同一抽奖通常违反活动规则，中奖可能被取消，且是较强的账号关联信号。
  未配独立代理时会共用出口 IP——启动时**只警告不阻止**。

## 5. 当前状态

- 测试与构建验证记录（含历史数字）见 docs/14 §6、§11、§12；验收不设固定测试数量门槛（ACCEPTANCE T1）。
- 历轮审查修复、LAS 迁移接线和前端产品化以当前工作区代码为准；远端推送需以本次发布证据确认。
- 安装器覆盖安装与 8181 启动属于发布验收项，当前文档不以历史文字代替实际证据。
- 审计底稿：`docs/14-全量逐函数与漏洞审计-2026-08-12.md`。

## 6. 已知 gap / roadmap（详见 docs/13-LAS功能迁移审计.md）

- **单条技术失败的链接会被永久遗漏（已知取舍，不是 bug，勿修）**：
  `run_new_links_pipeline` 单条 classify/enrich 技术失败记入 `skip_reasons` 后继续，整体正常返回；
  上层随后照常 `commit_source_checkpoint`。若上游容器此后不再变化，该链接不会再进入增量发现。
  **这是有意选择**——按 `AGENTS.md` 的机制判据，失败重试表属于制度层，已否决；
  「失败就不推进 checkpoint」被判定为不值得的额外处理。跳过失败、继续下一条即为最终语义。
- ~~**GET 路径存在维护性写入**~~（**已关闭**）：三处读路径写入已分别处理，
  见 §8 不变量 #14，守卫测试 `tests/test_get_no_write.py`（4 例，均先在旧代码上验红）。
  - 活动过期 UPDATE → 读时派生（`src/activity_store.iter_activity_rows(derive_end=True)`），
    `refresh_expired_activity_statuses()` 删除；
  - `seed_from_candidates_if_empty()` / `ensure_legacy_account()` → 挪入
    `src/app_paths._bootstrap_user_data()`，与既有的种子灌入同处执行；
    `web/product_routes._require_local_account()` 里的第四处收养一并移除
    （它被 `GET /api/settings/proxy` 走到，仅在已登录时可达，原 gap 未记录）。
  - 验证：全量 `python -m pytest -q` 通过。**测试数量不写进文档**——它每次改动都变，
    写下来只会变成又一处需要维护的陈述（docs/13 已立此规则，此处此前违反过）。
- **活动列表仍需扫描活动库**。`src/activity_store.iter_activity_rows` 在同一条 SQLite 查询内逐条转换记录，按需派生过期状态。概览边读边计数，列表保留匹配的展示行用于排序和分页。两者使用相同的可见性判断，读取不产生维护性写入。
  账号观测、奖品、标题和可参与条件仍依赖行内数据。数据量继续增长时，先核对查询结果和账号隔离，再评估将筛选条件移到 SQL。
- **多账号编排**　`participate_triple` 与 `check_prize` 支持按时间槽逐账号轮转，见 §4.7。清理只由当前账号手动发起。并行隔离和账号健康度不在本项目范围内。
- **身份边界**　`refresh_*` 仍按 `bound` 策略核对身份。`clear_follows` 与其他 `context` 动作必须显式传入冻结凭据。`test_context_actions_are_plumbed.py` 要求为每个 `context` 动作登记接线测试。裸构造客户端仍会解析当前环境身份，调用点的意图需要结合策略表核对。
- **导入 `web.app` 有真实的 import 期副作用**（外部复审指出，**此前本节误记为"无"**）：
  模块顶层执行 `ensure_user_dirs()`（创建目录、分发种子配置）、`setup_logging(console=False)`
  与 `runner.recover_on_startup()`（把残留 running 任务改写为 interrupted，**写库**）。
  这是 FastAPI 单进程应用的常见形态、也是 `_bootstrap_user_data` 得以把写入挪出 GET 路径的落点，
  因此**不判定为缺陷**；但「import 即建目录、即写 jobs 表」必须写下来——
  任何以 `import web.app` 为前提的脚本、测试或工具都在这个前提之下运行。
  （前一版结论"全仓无 import 期 I/O"是错的：当时的检索只匹配 `name = call()` 形式的赋值，
  漏掉了裸函数调用。检索方法本身是缺陷来源，记在这里。）
- **SSE 事件有界**。最多 32 个订阅，每个队列默认 256 条。先订阅再取快照，异步等待时不长期占用工作线程，断开后释放订阅。满队列先丢旧进度等噪声，尽量保留最近一条调度日志。若全是关键事件，淘汰最早一条并记录警告。任务结果仍可按编号读取。
- **`classify` 串行是真实的吞吐损失，并发确实有用**（外部复审纠正了前一版的论断）：
  令牌桶的 `acquire()` 取到令牌即返回，网络等待发生在其之后，因此串行链路的实际速率是
  `min(3 rps, 1/RTT)`——RTT 超过约 333 ms 时限速器根本没打满，令牌白白流走。
  `enrich` 阶段的 worker client 池正是为此存在（每个 `BilibiliClient` 有自己的 `_http_lock`，
  共享单 client 会串行化 HTTP）。所以此前「二者必有一处判断是错的」的答案是：
  **enrich 的池子是对的，classify 的单 client 串行是那一处错**。
  成本模型仍是「请求数 × 限速」——`classify_new_link` 每条链接 3~5 个请求，N 条约 `4N/3` 秒
  是**下界**；降低每条链接的请求数依然是更大的杠杆，但有界并发是真实且未采摘的收益。
- `get_engine()` 以数据库绝对路径判断是否重建引擎。仅建引擎时调用 `resolve()`。运行时若改变目录链接的指向，须重启服务。
- **覆盖率的缺口集中在副作用不可回滚的模块**：全量约 70%。
  但 `lottery_actions` 37.8%（400 语句）、`notify` 37.7%（300）、`bilibili_client` 42.4%（467）、
  `participation` 53.9%（267）——这四个模块合计约 1400 语句，平均覆盖不到一半，
  而它们正是真实账号上真实动作的执行层、送达层、传输层与台账层。
  纯逻辑模块（codec、status、time、parser）反而覆盖良好。**方向反了。**
- **不存在「库 + JSON 双轨持久化」**（两轮外部复审各误判过一次，记在这里免得第三次）：
  `data/output/*_latest.json` 这些路径看着像第二个存储，实际**没有任何代码写它们**——
  `sources/common.save_result()` 只调 `save_ds_check_dict()` 落库，`path` 仅作返回值。
  读侧 `load_previous_output(path)` 也不读文件，它拿**文件名当键**去查快照表。
  即路径是 DB 行的寻址方式，不是落盘位置。唯一真实的取舍是这个寻址方式本身：
  它曾让 ds8/ds9/ds10 漏登记而静默回退到不存在的文件（已修，映射改为从
  `SOURCE_OUTPUTS` 派生，守卫 `test_snapshot_filename_registry.py`）。
  彻底的修法是让快照按 source_id 寻址、废掉文件名，需改 10 个数据源模块，**未做**。
- **粉丝数线路无记忆**：`get_user_followers` 的 card → relation/stat 两线每次调用都从第一条开始，成功线路不跨调用保留。
- 账号级参与增强和通知渠道现可选用独立配置，详见 §4.1。
- ~~**refresh_all 有更新+部分失败时 result 缺 sources_failed**~~（**已关闭**）：三态现在都返回
  该字段，消息也明示失败数。守卫：`test_refresh_all_progress.py` 三例覆盖全失败 /
  无更新+部分失败 / 有更新+部分失败。
- **产品决策项**：AI 评论、only_followed 降级、随机动态（当前 B 站环境价值待验证）。
- ~~**npm audit**~~（**已关闭**）：`npm audit` → 0 vulnerabilities。`nanoid`/`postcss` 走
  `npm audit fix`；其余 5 条（含 1 critical）全部来自 `vitest@2` 内嵌的 `vite@5.4.21` +
  `esbuild@0.21.5`，升 `vitest@5` 后复用顶层 `vite@6.4.3`，整簇消失，配置无需改动。
  同时移除未使用的 `jsdom`（`vitest.config.ts` 用的是 `environment: "node"`，源码零引用）。

## 7. 审计状态

当前已知缺陷（A-01~D-03）的严重度、证据、修复顺序与关闭条件见 `docs/14-全量逐函数与漏洞审计-2026-08-12.md`；本文不复制审计寄存器。关闭审计项时更新底稿并附代码位置与测试证据。

2026-09-11 做过一轮全项目复审（隐藏副作用 / 兼容性 / 性能 / 测试充分性 /
胶水层 / 架构）。**结论与证据写在 docs/14 审计底稿**，不在本文重复；
由它产生的未关闭条目已并入 §6。

## 8. 设计不变量

> **这一节的写法是有意的。** 上一版把不变量写成六条抽象原则，其中
> 「分页收缩不影响最终覆盖」和「运行中 mutation 不得改变上下文」**在写下之后
> 仍然各被违反了一次**（见下表"曾被违反"列）。原因是抽象原则没有落点：
> 读的人无法判断该去哪一行代码检查它，改代码的人也不会在破坏它时收到任何信号。
>
> 因此每条不变量必须同时给出**强制点**（哪段代码承担它）与**守卫测试**
> （破坏它时哪个测试会红）。没有守卫测试的不变量等于没有不变量——
> 新增不变量时请一并补测试，而不是只增加一行描述。
> 本节自身的自洽性由 `tests/test_spec_invariants_are_guarded.py` 守：
> 表中引用了不存在的测试文件、或某行不变量没填守卫测试，都会失败。

### 8.1 跨层不变量

这些不变量的共同特征是：**没有任何单个函数写错**，缺陷只在两个各自正确的
机制组合处出现。它们是本项目历史上缺陷最集中的地方。

| # | 不变量 | 强制点 | 守卫测试 | 曾被违反 |
|---|---|---|---|---|
| 1 | 共享 `ActivityRow` 的账号态字段不是账号状态权威；可参与活动的展示状态一律由 `resolve_activity_status()` 按「已结束 > per-UID participation > 平台事实 > 默认」判定 | `web/activity_service._resolve_activity_status` | `test_activity_service_status_authority.py` | ✅ 读侧曾以 `status_classified` 短路，遮蔽 per-UID 参与记录 |
| 2 | `platform_participated` / `reserve_reserved` / `platform_observed_uid` 是**不可分割的元组**，必须同进同出 | `src/status_refresh.PLATFORM_FACT_FIELDS` | `test_platform_fact_provenance.py` | ✅ 账号绑定路径恢复 fact 却保留新 provenance，制造「B 的事实 + A 的标签」 |
| 3 | 平台事实的 `observed_uid` 必须是**实际发出请求的身份**，不是"当前 active 账号" | `participate_preflight`（断言 `client.login_uid == account_uid`） | `test_platform_fact_provenance.py` | ✅ 曾用 `participation_uid()`，与绑定账号可能不一致 |
| 4 | Job 启动时绑定的执行身份在运行中不得改变；`context` 策略的 Cookie/CSRF/UID/Proxy 是冻结快照 | `account_context.capture_current_account_context`、`BilibiliClient.__init__` | `test_account_context.py` | ✅ 注释写着"不要重新解析"，三行后的 `if proxy is None` 就在重新解析 |
| 5 | 每个 Job action 必须显式登记身份策略；**未登记者默认拒绝**，不是默认放行 | `web/job_runner.JOB_IDENTITY_POLICY` | `test_job_identity_policy.py` | ✅ 原 `try_start` 允许 `account_uid=None` 并静默跳过身份守卫 |
| 6 | 对外部集合分页遍历时不得边遍历边修改；先读完再执行 | `src/clear_follows.PARTITION_PAGE_SIZE` 附近的两段式实现 | `test_clear_follows_partition.py` | ✅ 120 人分区只取关 70 人，且**预演与真实执行数字不一致** |
| 7 | 写者锁只仲裁**任务级**写者；持锁**不**代表"DB 此刻不会被改"，不得据此写 read-modify-write；也**不**约束平台侧并发——一个 `participate_triple` 任务自己就开 3 个 B 站会话 | `src/writer_lock.py` 模块文档 + §4.4 | `test_writer_lock.py` | — |
| 8 | 字符串布尔值按字面量判定，不得依赖 `bool()`；`None` 表示"未知"不得被压成 `False` | `src/db/activity_codec._as_bool` / `_as_bool_strict` | `test_sqlite_data_layer.py` | ✅ `bool("false")` 为真，且 `skipped`/`status_classified` 两列原本绕过转换 |
| 14 | **GET 端点一律不得写库**，无例外：可推导的状态读时派生，一次性引导放启动 | 派生：`src/activity_store.iter_activity_rows(derive_end=True)`；引导：`src/app_paths._bootstrap_user_data` | `test_get_no_write.py` | ✅ 四处：`_load_activities_payload` 在 GET 里 UPDATE 过期活动（不受 #7 仲裁）、`GET /api/watch-users` 灌候选名单、`GET /api/accounts` 与 `GET /api/settings/proxy`（经 `_require_local_account`）收养遗留 cookie |
| 15 | 选目标读的台账必须是**执行身份**的台账；轮转下活跃身份与执行身份不是同一个号 | `web/activity_service._filtered_activity_rows` 的 `viewer_uid` 参数 | `test_triple_targets_viewer_uid.py` | ✅ 候选一路读 `participation_uid()`，轮转账号据 A 的台账选目标，既漏参与又重复参与；与 #3 同形 |
| 16 | MCP 只经 HTTP 消费控制面：不得 import `src.*` / `web.*`，且它调用的每个 `/api` 路径必须是真实路由 | `mcp/binggo_mcp/client.py`（唯一出口） | `test_mcp_api_contract.py` | — |

> #14 编号接在 §8.2 之后，但性质是跨层的（HTTP 读语义 × 锁边界），故列于本表。
> 这条规则**没有例外**——留一个例外，下一个人就会照着例外写新端点。

### 8.2 领域不变量

| # | 不变量 | 强制点 | 守卫测试 |
|---|---|---|---|
| 9 | 外部写入缺少回执时不自动重发，区分未执行和已发出待核实 | `BilibiliClient._post`、`ActionResult.extra` | `test_write_outcome.py`、`test_participation_edges.py` |
| 10 | 清理只执行同账号、同分区、同条件下已预演并复核的目标。归属独立于日志裁剪。历史不可执行 | `cleanup_ownership.record_ownership`、`clear_follows`、`JobRunner` | `test_clear_follows.py`、`test_participation_edges.py`、`test_clear_follows_partition.py`、`test_clear_follows_plan.py`、`test_cleanup_jobs.py` |
| 11 | 完整成功、降级成功、业务部分失败、取消、内部失败、网络失败、结果未知必须结构化表达，**不得依赖中文 message 判定** | `JobStatus.error_kind`、`job_attention`、`ActionResult.extra` | `test_auto_scheduler.py`、`test_participation_edges.py`、`test_job_events_publish.py`、`test_job_store.py` |
| 12 | secret 不进 URL 异常、日志、SSE、诊断、前端 storage 或普通响应；Windows 写盘权限失败不得静默 | `log_redact` / `secrets_inventory` / `config_health` | `test_log_redact.py` |
| 13 | 代码版本、更新 API、Release、installer、构建产物与测试指向同一 SSOT | `app_paths.__version__`、`update_check.GITHUB_REPO` | `test_update_check.py` |
| 17 | 旧库变更前保存并核验一致快照。升级失败回滚，恢复演练仅写临时副本 | `db.schema.init_db`、`db.backups.create_backup`、`db.recovery.rehearse_backup` | `test_db_upgrade.py`、`test_db_backups.py`、`test_db_rehearsal.py`、`test_backups_api.py` |

### 8.3 机制判据（新增机制前的准入）

> **这个机制是否让「下一个任务的行为取决于上一个任务的失败」？**
> 是 → 制度层，拒绝；否 → 请求级节流，接受。

完整对照表与已按此移除的机制见 `AGENTS.md`。判据管的是**不要新增**制度层；
8.1 管的是**不要拆开**已有的跨层约束。两者解决的不是同一类问题。

## 9. 规范变更规则

- 新增公开函数、Web mutation、外部写请求、持久化字段、数据源协议、MCP 工具或安装器动作时，更新 SPEC 与 ACCEPTANCE 相应章节；审计类状态只写入 docs/14。
- 新增副作用必须增加成功、失败/取消、结果未知或并发边界测试。
- 关闭 gap 必须附代码位置、测试命令与结果，不能只删除 gap 文本。
- 版本、发布仓库、端口、路径和工具版本只保留一个 SSOT，其他文档引用且不写死当前值；Obsidian 01–12 为可选镜像，不作为仓库验收依赖。
