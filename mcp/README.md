# Binggo MCP（私人本地扩展）

将本机已运行的 Binggo 控制台能力，通过 **MCP stdio** 暴露给任意 Agent。  
**不修改**主项目 `src/` / `web/` 业务代码；只 HTTP 调用 `http://127.0.0.1:8787`。

规范见仓库：`docs/plans/10-mcp.md`、`docs/plans/10-mcp-impl.md`。

## 前置

1. 控制台已启动且监听 **8787**（开发：`python scripts/run_dashboard.py`）
2. 安装本扩展依赖（任选其一）：

```bash
pip install -r mcp/requirements.txt
# 或
pip install -e mcp/
```

## 启动

在仓库根目录：

```bash
python -m binggo_mcp
```

若未 `pip install -e mcp/`，需把 `mcp` 目录加入 `PYTHONPATH`：

```bash
# Windows PowerShell
$env:PYTHONPATH = "mcp"
python -m binggo_mcp
```

## 验证安装

任选与安装方式匹配的一条命令，在仓库根目录运行。检查会初始化 stdio 并列出工具，不调用工具，也不要求控制台已运行。

```bash
python mcp/smoke_startup.py --requirements-only  # requirements.txt
python mcp/smoke_startup.py                     # editable package
```

## 挂到任意 MCP 客户端（通用示例）

与能正常识别的 stdio 服务对齐时，**务必带 `"type": "stdio"`**（Cursor 等客户端把它当必填；缺了可能直接不加载）。

推荐（绝对路径，少踩 PATH / 相对路径坑）：

```json
{
  "mcpServers": {
    "binggo": {
      "type": "stdio",
      "command": "C:/Users/15745/miniconda3/python.exe",
      "args": ["-m", "binggo_mcp"],
      "cwd": "D:/Code_list/Code_Python/bilibili_binggo",
      "env": {
        "PYTHONPATH": "D:/Code_list/Code_Python/bilibili_binggo/mcp"
      }
    }
  }
}
```

说明：

| 项 | 注意 |
|----|------|
| `type` | 写成 `"stdio"`，与 `codegraph` 一致 |
| `command` | 用**绝对路径**的 python（Agent 启动时 PATH 往往不是你终端里的 conda） |
| `PYTHONPATH` | 用 `.../mcp` 的**绝对路径**；`"mcp"` 相对路径在部分客户端会解析失败 |
| 已 `pip install -e mcp/` | 可去掉 `env.PYTHONPATH`，但仍建议绝对路径 python |

改完后：打开客户端的 MCP / Tools 面板看 `binggo` 是否变绿；Cursor 可 **Reload Window** 或开关一次该 MCP。

若仍失败，在终端手动跑同一条命令排查：

```powershell
cd D:\Code_list\Code_Python\bilibili_binggo
$env:PYTHONPATH = "D:\Code_list\Code_Python\bilibili_binggo\mcp"
C:\Users\15745\miniconda3\python.exe -m binggo_mcp
```

应挂起等待输入（stdio 正常）；若立刻 `ModuleNotFoundError`，说明包路径仍不对。

## Agent 说明

| 规则 | 说明 |
|------|------|
| 基址 | 固定 `http://127.0.0.1:8787`，直连本机，忽略环境代理，拒绝重定向 |
| 串行 | 全部 tool 同一进程内全局锁，不能并发 |
| Job | 除登录外，按启动回执的 `job.id` 等到终态。指定 `job_get(job_id=…)` 查看原任务，省略编号则读当前任务 |
| 参与核对 | 查看 `job.state`、`job.attention` 和 `job.result`。单条读 `actions`，三连按动态编号读 `items` 或 `completed`。即使 `state=success` 也应报告 `receipt_incomplete`。遇到 `outcome_unknown` 时先核实，不能直接重发 |
| 登录 | `account_login` 在二维码就绪后返回 PNG 和任务信息。后续 `job_get` 与 `account_login_qrcode` 都传入同一 `job_id` |
| 取消 | 仅支持 `account_login_cancel(job_id=…)` 关闭对应的扫码登录 |
| 密钥 | 不回传 Cookie / 明文 API Key |
| MCP instructions | `binggo_mcp/instructions.py` + 各 tool docstring |
| Skill（本机 Agent） | 开放格式 SSOT：[`skills/binggo-mcp/`](skills/binggo-mcp/)；多 Agent 挂载见 [`skills/adapters/`](skills/adapters/) |

## 本机自检

在安装本目录依赖后，从 `mcp/` 执行 `python -m unittest discover -s tests -v`。测试使用模拟接口，检查 SDK 能否将扫码和换码的图片、任务编号一起返回。项目根目录的 `tests/test_job_addressing.py` 另测回环直连、同类任务接续、查询和取消。

## 工具一览

见 `docs/plans/10-mcp-impl.md` §2。重载 MCP 后可读到 instructions；挂上 Skill 后 Agent 按场景编排调用。
