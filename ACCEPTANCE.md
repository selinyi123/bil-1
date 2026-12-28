# Binggo 验收标准（ACCEPTANCE）

> 交接文档（2026-08）。验收覆盖构建、测试、功能、安全/不变量、发布与文档一致性。
> 每次改动（尤其涉及身份/参与/清理/凭据/数据源）必须通过对应不变量验收。
> 审计状态（A-01~C-07 及其关闭条件）唯一来源：`docs/14-全量逐函数与漏洞审计-2026-08-12.md`；本文件不复制审计寄存器。

> 验收等级：
> - **REQUIRED**：违反则不能合并/发布。
> - **REQUIRED-WHEN-TOUCHED**：仅当改动触及对应子系统时阻断合入；未触及时不适用。
> - **ADVISORY**：记录风险，可附 justification 合并。
>
> 没有执行的命令必须标记“未验证”，不得用历史结果代替本次证据。开发环境与历史踩坑见 `docs/development.md`，不属于验收标准。

## 1. 构建验收

| # | 检查项 | 命令/路径 |
|---|---|---|
| B1 | 后端可导入、无语法错误 | `python -m pytest tests/ -q` 收集成功 |
| B2 | 前端类型检查 + 构建通过 | `cd web/frontend && npm ci && npm run build`（vite build + tsc --noEmit） |
| B3 | 前端产物存在 | `web/static/dist/index.html` |
| B4 | PyInstaller 打包成功 | `powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1` → `dist/Binggo/Binggo.exe` |
| B5 | 安装包/便携包产物 | `dist/Binggo-Setup-win64.exe`、`dist/Binggo-Portable-win64.zip`（版本号与 `src/app_paths.__version__` 一致） |
| B6 | 打包版启动可用 | 双击/`Start-Process` 后 `http://127.0.0.1:8181` 返回 200，进程持续（launcher + serve） |

## 2. 测试验收

| # | 检查项 | 阈值 |
|---|---|---|
| T1 | 全量 pytest | 当前适用测试集合不得出现 unexpected failure（不设固定数量门槛；历史数字作为审计证据见 docs/14 §6） |
| T2 | 改动模块的聚焦测试 | 相关测试文件全绿 |
| T3 | 不变量测试覆盖 | 见 §4 清单，每个不变量必须有对应测试用例 |
| T4 | 前端 e2e（契约） | `web/frontend` 下 Playwright smoke / frontend-contract 通过（CI 执行） |

## 3. 功能验收（核心路径）

| # | 场景 | 预期 |
|---|---|---|
| F1 | 扫码登录 → 账号池登记 | `accounts/{uid}.txt` 生成、active 指向该 uid、UI 显示与实际请求身份一致 |
| F2 | BILI_COOKIE env 存在时 | 切号被拒（明确提示）、logout 返回明确错误、扫码仅登记不切换 |
| F3 | 参与活动 | 已满足而跳过、未执行、已确认、失败、写入待核实须可区分。后续失败或取消仍保留已确认的转发 ID。参与事务失败时保留动作与保存异常标记，不用任务详情补写清理归属。仅明确新建的关注可移入分区 |
| F4 | 旧参与预演参数 | 单条、三连按准入规则通过后，参数含 `dry_run` 或 `dryRun` 时返回 HTTP 400。不得创建任务、发送参与请求或写参与状态 |
| F5 | 三连参与 | 内部失败为 `error/business_partial`，用户取消为 `cancelled`。等在途请求返回，按活动编号核对各自的步骤与记录异常。已开始的步骤不能直接算成功。绑定账号的三连不得把个人参与状态写回共享活动 |
| F6 | 一键更新 refresh_all | 全部源失败 → `ok=False`；部分失败 → 消息明示；内容未变不触发流水线 |
| F7 | 清理 clear_follows | 默认预演。第 501 条日志不得挤掉归属。已知 ID 精确匹配，历史兼容只允许完整快照内同源唯一。先读取再清理，同账号同分区有新增证据才取关，白名单同时保护两类操作 |
| F8 | 中奖深检 | 使用已保存规则，空列表停用。区分零命中、部分读取、全部失败及通知未确认。会话内全部未读来信连续且与快照相符、通知送达后才标记。20 条完整允许，21 条保留未读，仅 @ 命中无需标记 |
| F9 | 数据源管理（Web） | DS-8/9 typed 保存；DS-10 脱敏增删；file:// 仅限 BINGGO_HOME；Job 运行中 mutation 被拒 |
| F10 | 通知 | 仅 HTTP 2xx 且业务码通过才记"已发送"；3xx/业务码异常不记 sent；飞书签名官方算法；配置凭据不回显 |
| F11 | 调度重启 | `stop()` 后旧 Scheduler generation 不再写状态/投递；快速 stop→start 同时最多一个 loop |
| F12 | Web mutation | Job 运行中 mutation 默认返回 JOB_BUSY（当前实现为全量 fail-closed）；取消等安全例外必须显式白名单并有测试；按资源冲突收窄的演进见 I18 |
| F13 | 任务寻址 | 控制台和 MCP 按原任务编号等待、查看、取码与取消。连续同类任务、旧 SSE、服务重启均不串号。旧编号不能取消新任务。最近任务可按活动核对原动态与已确认的转发，打开详情不触发平台请求，不提供参与重试 |
| F14 | 导入一致性 | 旧 JSON 导入入口已移除。若重新引入，须验证 DS/WATCH 快照失败时核心导入不留下无标记提交 |
| F15 | DS-10 网络边界 | 默认拒绝 loopback/private/link-local/multicast/unspecified 和重定向私网；异常不含原始 URL |
| F16 | 发布入口 | update API、前端 Release、installer、测试全部指向 `selinyi123/bil-1` |
| F17 | 维护和安装归属 | 脚本默认预演。安装器遇到运行中的本应用应提示关闭，不按进程名终止程序。启动器打开浏览器前核对运行信息、版本和数据目录，新服务须匹配子进程。安装覆盖及启动验证须另列证据 |
| F18 | Job 账号绑定 | UI/auto 创建的非 login Job 持久化服务端 `account_uid`；执行前 UID 不一致时以 `error_kind=identity` 失败，且不调用 `run_action`；历史任务保持 NULL |
| F19 | 账号独立设置 | 未配置时沿用共享值。独立凭据不从其他范围复制。轮转任务使用执行账号的快照。旧页面 UID 不符时拒绝修改。独立文件损坏时禁止切用共享渠道。移除配置须明确指定账号 |
| F20 | 控制台 | 概览计数与相应列表一致。慢响应不覆盖新筛选。切号不串草稿。网络错误不冒充凭据过期。窄屏可操作，定时与日志可用键盘进入、关闭并还原焦点。统一呈现部分完成、待核实和记录不全。结束批次的步骤、时间与阶段同屏一致 |
| F21 | 连续运行 | 断开 SSE 归还订阅，任务结束释放写者锁，重启恢复不打断其他写者。按相同负载阶段对照句柄、线程、内存，核对数据库完整性与残留任务。恢复显示时校时，不补投错过的三连。记录保存遇到只读或空间不足时提示核对结果，绝不重发动作。超长参与回执保留步骤与有效编号。空间连精简步骤也容不下时，优先保留待核实和记录不全标记。重启后不能将计划或进度当作确认记录 |

## 4. 安全与不变量验收（来自历轮 review，必须始终成立）

| # | 不变量 | 说明 |
|---|---|---|
| I1 | **清理 ownership** | Binggo 绝不删除非 Binggo 创建的动态；删除前归属校验（created id 精确 / 旧记录源 id 兼容）；默认 dry_run |
| I2 | **凭据不泄露** | 任意 GET/PUT/logs/diagnostics 永不返回真实 secret（含 bot_token/pass/push）；`notify.json` secret 权限写盘 |
| I3 | **身份一致** | UI active uid = HTTP Cookie uid = participation uid = job uid（`resolve_effective_uid` 单一真相源） |
| I4 | **取消语义** | 只有用户取消才产生 `cancelled`；内部业务失败终态 `error`（`business_partial` 不污染 internal 统计） |
| I5 | **部分副作用可追溯** | 失败 job 必须精确记录已执行动作（completed + partial:true） |
| I6 | **源健康** | 全部数据源失败永不返回 success；DS-10 全失败显式抛错 |
| I7 | **schema 兼容** | 未来版本 DB 在任何写操作前 hard fail；绝不自动降级回写；meta 行丢失 fail-closed |
| I8 | **通知确认** | provider 未确认成功（非 2xx、业务码失败/无法解析）绝不进入 `sent` |
| I9 | **预演边界** | 参与拒绝预演参数。清理缺省为预演，只有显式布尔 `dry_run=false` 才可删除或取关。预演不撤销归属 |
| I10 | **读函数无写副作用** | 读路径函数不得写库；seed/过期状态更新走显式函数 |
| I11 | **事务原子** | 参与动作、清理归属、参与状态和适用的活动更新同一事务，任一写入失败不得留下局部提交 |
| I12 | **Web 防护** | Host 非回环 / mutation 带非本机 Origin → 403（LocalControlPlaneGuard） |
| I13 | **数据源沙箱** | Web 新增 file:// 仅限 BINGGO_HOME（percent-encoding 解码后校验） |
| I14 | **重试语义** | 幂等读取可按瞬态错误重试。非幂等 POST 仅对平台明确拒绝的限流业务码 -352、-509 在同一请求内退避。超时、HTTP 错误、跳转及异常回包不重发 |
| I15 | **探测三态** | 区分已执行、未执行和未知。未知不触发对应的点赞、关注、收藏、转发、评论或预约。读取不完整也不能证明尚未执行 |
| I16 | **调度代际** | stop 返回后旧 generation 不再发布事件或投递任务；同一时刻最多一代活跃 |
| I17 | **导入原子性** | 重新引入批量导入时，核心表与 DS/WATCH 快照须在同一事务提交，或显式记录分段提交结果及恢复位置 |
| I18 | **mutation 门禁** | Job 运行期间不得变更该 Job 绑定的执行上下文或与其存在资源冲突的数据；当前实现以全量 fail-closed 满足（运行中所有 mutation 返回 JOB_BUSY），安全例外显式 allowlist；若按资源冲突收窄，必须保持 fail-closed 语义并补逐路由测试 |
| I23 | **Job 身份冻结** | `account_uid` 只能由服务端在创建时绑定，禁止从 `params` 注入；worker 在 `run_action` 前核验当前有效 UID，匹配才执行，NULL 仅兼容 login/历史任务 |
| I19 | **DS-10 网络与日志** | 检查每跳全部 DNS 结果，连接核验过的公网地址，保持域名证书校验，跨站不传旧认证。原始 URL 不进入异常、Job、SSE、诊断和前端 |
| I20 | **任务可寻址** | 等待、取消、取码、终态查询均按 job_id 核对。单库已分配的编号在历史全部过期、关闭和重启后仍然递增。升级从可见最大编号接续。编号与回执一同提交或回滚 |
| I21 | **维护脚本安全** | 破坏性脚本默认 dry-run，`--apply` 才写入，输出目标/归属/数量 |
| I22 | **安装器进程安全** | 只操作本安装 PID/路径，不按镜像名全局强杀 |

## 5. 发布验收

| # | 检查项 |
|---|---|
| R1 | `src/app_paths.__version__` 已 bump（SSOT）且 git tag 对应 |
| R2 | merge 到发布分支前 CI 与受影响测试必须通过（commit 不设全量测试硬门槛）；推送 `selinyi123/bil-1` main 或发布 Release 必须有用户明确发布授权 |
| R3 | build.ps1 产出 Setup + Portable，版本号与 __version__ 一致 |
| R4 | 覆盖安装后 8181 可用、功能冒烟（F1/F6 至少） |
| R5 | 仓库内文档同步：AGENTS.md、SPEC.md、ACCEPTANCE.md、docs/13、docs/14 审计底稿；Obsidian 01–12 为个人知识库可选镜像，不作为发布阻断项 |
| R6 | 发布信息一致。`src/app_paths.__version__`、更新 API、前端 Release、installer 和构建产物使用一致的版本与仓库 |
| R7 | 证据包保存测试与构建命令、版本、产物路径、未验证项和风险接受记录，排除所有敏感信息 |

## 6. 审计追踪

审计 ID → 验收项映射、修复顺序与关闭记录见 `docs/14-全量逐函数与漏洞审计-2026-08-12.md`（§7 修复顺序、§8 回归矩阵、§8.1 映射）。关闭审计项时在底稿中标记“已修复”并附代码位置与测试证据，不删除历史结论。

## 7. 新增行为的验收模板

新增功能或修复缺陷时，PR/变更说明至少填写：

1. 输入与身份：调用入口、uid/job_id、配置快照；
2. 外部副作用：请求方法、是否幂等、结果未知如何处理；
3. 持久化：写入表、事务边界、失败回滚/恢复；
4. 安全边界：secret、URL、Host/Origin、路径、进程归属；
5. 测试：按风险模型覆盖适用维度（success / validation failure / external failure / unknown outcome / retry / cancellation / concurrency / boundary）；高风险外部副作用至少覆盖 failure + unknown outcome；无对应语义的维度（如纯展示改动）不强制；
6. 文档：更新 SPEC/ACCEPTANCE 相应章节（审计类状态写入 docs/14）；
7. 证据：实际命令与结果，未执行项明确标注。
