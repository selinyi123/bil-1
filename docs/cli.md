# CLI 命令手册

## ⚠️ CLI 与 Web 控制台互斥

会写 B 站或本地持久状态的 CLI 与 Web 任务**共用一把跨进程写者锁**
（`<用户数据目录>/data/binggo.writer.lock`）。同一时刻本机只允许一个写者。

受锁保护的命令：

| 命令 | 副作用 |
|---|---|
| `participate.py` | 真实参与抽奖（点赞/关注/收藏/转发/评论、预约） |
| `maintain_local_activities.py` | 改写活动库 |
| `purge_all_dead_links.py` | 从活动库删除失效动态 |
| `rollback_ds_containers.py` | 回退数据源 checkpoint |
| `rebuild_all_activity_details.py` | 重抓并覆盖详情，移除失效活动 |

上表后四个维护命令默认预览，显式传入完整的 `--apply` 才修改本地共享库。
运行前核对输出中的数据目录和目标 ID。预览仍占用写者锁，检查失效链接和来源时会读取平台。
重抓详情的预览只列出候选 ID，实际操作中遇到的失效记录无法预先确定。
回退会在取齐七个目标后一次写入。维护命令要求已有当前版本的数据库。

**拿不到锁时的行为**：立即打印 `已有写任务正在运行，请稍后再试。` 到 stderr，
并以**退出码 2** 退出。**不阻塞等待**——`refresh_all` 可能跑几十分钟，
等待等于挂死终端。

**没有 `--force`**：一把可以绕过的锁，在事故复盘时提供不了任何保证。
要跑 CLI 请先在控制台停掉正在运行的任务，或等它结束。

反过来同样成立：CLI 持锁期间，Web 控制台启动任务会被拒绝（提示任务忙），
定时调度器会**跳过本时间槽**并在下一个槽照常继续——不会停机。

> 只读命令（`check_ds.py`、`check_messages.py` 等）不加锁，随时可跑。

> **锁的覆盖范围**：仲裁的是任务级写者（JobRunner 任务 + 上表 CLI）。
> 活动过期状态在读时推导，首次数据初始化在启动时完成。持有本锁不会阻止其他读请求。
> 建不出锁文件时（只读目录、权限错误等）视为**获取失败**，不会放行。

## 总览
```bash
python scripts/bili_login.py # 哔哩哔哩扫码登录
python scripts/check_ds.py 1 # DS-1…DS-7 更新检查（编号见下）
python scripts/merge_links.py # 合并各数据源的活动链接
python scripts/classify_links.py # 活动链接抽奖类型分类
python scripts/fetch_activity_info.py # 抽奖活动信息拉取
python scripts/participate.py # 参与活动（互动/转发/预约）
python scripts/run_dashboard.py # 本地 Web 控制台
python scripts/db_backups.py # 列出本机数据库快照
```

## `db_backups.py`

在源码根目录运行，使用与控制台相同的用户目录。若之前指定了 `BINGGO_HOME`，请指向原来的用户目录。源码版默认使用仓库根目录。命令不会启动控制台、初始化工作库或读取登录凭据。

```bash
python scripts/db_backups.py
python scripts/db_backups.py --rehearse "列表中的完整 id"
```

第一条按新到旧列出快照的编号、类型、版本、时间和字节数。列表只核对文件属性，不能证明内容可用。第二条在临时副本里核对校验值、完整性和外键，按当前版本升级，再重新打开副本并输出核对结果。请使用完整编号，控制台显示的六位尾号仅供辨认。

命令成功返回 0，演练失败返回 1，参数错误返回 2。原工作库丢失时仍可演练。没有覆盖、下载、重放任务或自动删除快照的选项。

## `bili_login.py`

**说明**：哔哩哔哩扫码登录

**指令**：

```bash
python scripts/bili_login.py
```

**功能**：用手机 App 扫码登录，保存 Cookie 供后续脚本使用。

## `check_ds.py`

**说明**：UP 合集每日更新检查（DS-1…DS-7）

**指令**：

```bash
python scripts/check_ds.py 1
python scripts/check_ds.py 5 --force
```

**编号**：1=哔哩抽奖小助理（视频）、2=番茄薯条喵、3=你的抽奖工具人、4=J君名、
5=互动抽奖娘（Opus 帖）、6=糯米是个背包、7=大锦鲤。未标注的均为专栏。

**功能**：检查该 UP 的最新容器（视频 / 专栏 / Opus 帖）是否更新，有更新时从正文
或简介提取活动链接；`--force` 忽略已记录的容器链接，强制重新解析当前最新一条。

## `merge_links.py`

**说明**：合并各数据源的活动链接

**指令**：

```bash
python scripts/merge_links.py
```

**功能**：读取各数据源的最新结果，按动态 ID 去重合并，写入 `data/output/merged_latest.json`。输出中包含 `new_activity_ids` / `new_count`，用于标识尚未出现在 `enriched_latest.json` 中的新链接。

## `classify_links.py`

**说明**：活动链接抽奖类型分类

**指令**：

```bash
python scripts/classify_links.py
python scripts/classify_links.py --force
```

**功能**：读取合并结果，通过 B 站 API 将每条活动归类为转发抽奖、预约抽奖或互动抽奖，写入 `data/output/classified_latest.json`。默认仅对 `classified_latest.json` 中尚未出现的新链接发起分类，已有记录直接复用；`--force` 忽略缓存并全量重跑。

## `fetch_activity_info.py`

**说明**：抽奖活动信息拉取（P1+P2+P3）

**指令**：

```bash
python scripts/fetch_activity_info.py
python scripts/fetch_activity_info.py --force
```

**功能**：读取分类结果，对互动/预约抽奖调用 `lottery_notice` 拉取奖品、开奖时间、抽取人数、中奖名单；对转发抽奖提取动态正文并由 LLM 纯解析奖品、开奖时间、参与条件、抽取人数。转发类活动状态默认 `未参加`；互动/预约类根据 B 站接口或参与记录判断。默认仅初始化 `enriched_latest.json` 中尚未存在的新活动；已有记录复用并同步参与状态。已结束活动走缓存；`--force` 全量重拉。

## `participate.py`

**说明**：参与活动（P4）

**指令**：

```bash
python scripts/participate.py 1208931614786060297
```

命令从本机活动库识别类型，会实际执行参与。互动和转发依次检查点赞、关注、收藏、转发和评论，预约依次检查关注和预约。已满足的步骤会跳过。

命令输出 JSON。退出码 0 表示 `status=joined`，仍须核对 `receipt_incomplete`。若为真，SQLite 参与记录保存未确认，请保留输出并按 `actions` 核实平台结果。平台回执未知的步骤带 `extra.outcome_unknown`。请勿直接重跑参与命令。

## `run_dashboard.py`

**说明**：本地 Web 控制台

**指令**：

```bash
python scripts/run_dashboard.py
```

**功能**：在 `http://127.0.0.1:8787` 启动本地面板（Windows 安装包版为 `8181`）。展示 B 站账号信息（昵称、头像、关注/动态/私信未读、登录是否过期），提供「一键更新活动链接」（增量检查六个数据源 → 合并 → 分类 → 拉取详情，历史记录全部保留），以及可筛选的活动状态表与单行参与操作。参与状态按登录 UID 分目录存储。所有任务均为手动触发，同一时间只运行一个任务。
