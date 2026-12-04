# CoServe 通用任务采样

按类别和数据集读取任务，选择 CoServe Agent 或普通 DSH 并发采样，按数据集保存完整会话轨迹。

## 用法

从仓库根目录执行。需要已构建的 DSH CLI、Node.js 24.9+、Git 和 Python 依赖（见 `requirements.txt`）；在目标系统重新创建 `.venv`，不要复制 Windows 虚拟环境。模型地址和凭据写在本目录 `.env`：`COSERVE_BASE_URL`、`COSERVE_API_KEY`，也支持 `DEEPSEEK_BASE_URL`、`DEEPSEEK_API_KEY`。

辅助 SDK 在 Linux 使用 `scripts/launch/dsh-local.sh` 调用 Node.js，避免直接执行没有可执行权限的构建 JS；自定义 JS 入口同样由 Node.js 启动。辅助 SDK 的 Windows 启动器 `scripts/launch/dsh-local.cmd` 使用 CRLF 换行并将输出设为 UTF-8；编辑该文件时保留 CRLF。完整主服务通过参数数组直接启动原生 DSH CLI。

```powershell
.\Coserve_rollout\.venv\Scripts\python.exe .\Coserve_rollout\run.py --category reasoning --dataset math_v4 --limit 100 --samples 2 --workers 4
```

按 CSV 顺序选择 100 道题，每题运行两次，共 200 条采样，同时最多运行四条。每次运行启动一个完整 CoServe 服务，每条采样创建独立项目、工作台视口和会话；执行 Agent 使用原生 `standard` 预设，保留文件、终端、技能加载和 CAD 能力。CAStudio 项目准备接口注入 `castudio`、`cadflow` 等技能。批次结束后关闭服务。

通过 `--harness` 切换，默认 `coserve`。普通 DSH 的用法：

```powershell
.\Coserve_rollout\.venv\Scripts\python.exe .\Coserve_rollout\run.py --harness dsh --category reasoning --dataset math_v4 --limit 100 --samples 2 --workers 4
```

`dsh` 为每条采样启动独立的原生 `sdk` profile，保留 DSH 自带的系统提示词、文件、终端、技能和子 Agent 能力，不启动 CoServe Web、CAStudio 和工作台浏览器，也不注入 CAD 项目技能。任务输入、并发参数、user-agent、tool-agent 和完整日志保存方式适用于两种模式；辅助用户和工具模型使用 `sdk-minimal` profile。

CoServe 模式的 CAD 运行时配置默认读取 `~/.coserve/castudio`；可通过 `COSERVE_CASTUDIO_TEMPLATE_DIR` 指定已配置的目录。工作台视口使用 Playwright 配套的 Chromium；首次使用 CoServe 模式前在本目录执行 `pnpm exec playwright install chromium`。

每个项目初始化独立 Git 根目录，使技能发现和 `AGENTS.md` 读取限于当前项目，避免沿用外层采样仓库。

Windows 下，普通 DSH 每次创建采样会话时，先复用 [工作目录权限准备程序](src/runtime/workspace-permissions.ts) 检查、修复本次工作目录，再通过原生 PowerShell 执行器验证启动。验证通过后才发送题目给模型，继续使用配置的沙箱模式。权限准备或终端验证失败时，本条采样记为 `error`，错误原因写入 JSONL 的 `sampling/end.data.error`。该采样的 `.runtime` 目录内，`worker/permissions.log` 和 `worker/acl-recovery/` 保存权限报告及恢复记录，`worker/workspace-check.json` 保存终端验证结果。

Agentic 自动使用任务显式提供的工具定义；加 `--user-agent` 启用自主多轮：

```powershell
.\Coserve_rollout\.venv\Scripts\python.exe .\Coserve_rollout\run.py `
  --category agentic --dataset agentic_v2 --limit 100 --workers 4 --user-agent
```

| 类别参数 | 数据目录 | 数据集 ID |
| --- | --- | --- |
| `instruction` | `01_指令遵守` | `chat_v2`、`chat_v3` |
| `long-context` | `02_长文本理解` | `long_transduction`、`long_translation` |
| `reasoning` | `03_通用推理能力` | `math_v4`、`multilingual_zh` |
| `agentic` | `04_通用Agentic能力` | `agentic_v1`、`agentic_v2` |

采集只禁用 Agentic v2 的 `tool_calling.jsonl` 和 `search.jsonl`；其它已配置分片正常采集，不逐条核验工具来源、实现或费用。模拟分片使用 tool-agent，普通任务使用 harness 自带能力；Math 与其它普通任务使用相同的采集流程。下载规则和旧分片重采方式见[通用数据采集说明](通用能力/README.md)。

## Linux 迁移

仓库可以放在任意目录。Python 默认路径由脚本位置确定；命令行显式传入的相对路径按当前工作目录解析。数据集、采样输出、`.env`、虚拟环境和本机运行时均由 Git 忽略，需要在目标机器单独准备。下载器的默认数据目录为 `Coserve_rollout/通用能力/data`，与采样入口一致。

在仓库根目录安装 Node.js 24.9+、pnpm、Git 和 Python 3.10+，重新安装依赖并构建：

```bash
pnpm install
pnpm run build:artifacts
pnpm run build:check
npm --prefix castudio ci
python3 -m venv Coserve_rollout/.venv
Coserve_rollout/.venv/bin/python -m pip install -r Coserve_rollout/requirements.txt -r Coserve_rollout/通用能力/requirements.txt
pnpm --dir Coserve_rollout install --ignore-workspace
pnpm --dir Coserve_rollout exec playwright install --with-deps chromium
cp Coserve_rollout/.env.example Coserve_rollout/.env
```

填写 `.env` 的模型地址与密钥后，查看下载器及采样参数：

```bash
Coserve_rollout/.venv/bin/python Coserve_rollout/通用能力/download.py --list
Coserve_rollout/.venv/bin/python Coserve_rollout/run.py --help
```

下载或复制数据后，可以从普通 DSH 模式开始：

```bash
Coserve_rollout/.venv/bin/python Coserve_rollout/run.py --harness dsh --category reasoning --dataset math_v4 --limit 100 --samples 2 --workers 4
```

CoServe 模式还需要 CAStudio 的 Linux CAD、求解器环境与运行时配置。配置目录通过 `COSERVE_CASTUDIO_TEMPLATE_DIR` 指定；已有独立运行时目录时可先加载 `scripts/launch/linux-env.sh`，通过 `COSERVE_RUNTIME_ROOT` 覆盖默认的仓库同级 `coserve-runtime`。仓库中的 Windows CadFlow wheel 和 CUDA DLL 适配器仅供 Windows 使用，Linux 需要对应的原生依赖。

## 参数

下表中的环境变量从本目录 `.env` 读取，已有终端环境变量优先；命令行参数优先于环境变量。

| 参数 | 作用 | 默认值 |
| --- | --- | --- |
| `--harness` | `coserve` 启动完整 CoServe Agent；`dsh` 使用普通 DSH | `coserve` |
| `--category` | 选择上表中的类别 | 必填 |
| `--dataset` | 选择该类别中的一个数据集 ID | 该类别本地已有 CSV 的全部数据集 |
| `--data-root` | 输入数据根目录 | `通用能力/data` |
| `--limit` | **每个数据集**最多取多少道题 | `100` |
| `--samples` | 每道题本次新增多少次采样，编号接着已有结果递增 | `1` |
| `--workers` | 同时执行多少条采样 | `4` |
| `--output` | 输出根目录 | `output/general` |
| `--user-agent` | 让用户模型自主继续对话 | 关闭 |
| `--max-turns` | 执行 Agent 最多接收几条用户消息 | `COSERVE_USER_MAX_TURNS`，否则 `3` |
| `--timeout` | 每条采样的总时间预算，单位秒，包含启动和多轮对话；超时后关闭运行时 | `COSERVE_ROLLOUT_TIMEOUT_MS / 1000`，否则 `900` |
| `--model` | 执行 Agent 模型 | `COSERVE_MODEL`，否则 `deepseek-flash` |
| `--user-model` | 用户模型 | `COSERVE_USER_MODEL` → `COSERVE_MODEL` → `deepseek-flash` |
| `--tool-model` | 工具模拟模型 | `COSERVE_TOOL_MODEL` → `COSERVE_MODEL` → `deepseek-flash` |
| `--max-tokens` | 执行 Agent 和用户模型单次输出的 token 上限 | `COSERVE_MAX_TOKENS`，否则 `8192` |
| `--tool-max-tokens` | 工具模型单次输出的 token 上限，包含模拟状态 | `COSERVE_TOOL_MAX_TOKENS`，否则 `8192` |
| `--dsh-bin` | 指定 DSH CLI 的 JS 入口或原生可执行文件 | `../apps/cli/lib/bin.js` |
| `-h`、`--help` | 查看参数帮助 | — |

自定义相对路径以当前终端目录为基准；上表中的默认相对路径以 `Coserve_rollout` 为基准。`--model`、`--user-model`、`--tool-model` 各自读取自己的参数和默认值。`--workers` 限制采样并发数，一条采样还可能调用自己的用户模型和工具模型。

## 文件结构

通用采样使用以下文件，下载命令另见[通用数据获取说明](通用能力/README.md)。

```text
Coserve_rollout/
├─ run.py                           参数、并发调度、按数据集汇总
├─ sampling/
│  ├─ data.py                       读取 CSV、索引和配套 JSON
│  ├─ dependencies.ts               配套文件与免费真实 MCP 接入
│  ├─ runner.py                     对话采样、DSH 与辅助模型 SDK、结束记录
│  ├─ output.py                     将原始事件实时追加到公开 JSONL
│  ├─ service.py                    启动完整服务、调用采样控制接口
│  ├─ launch.ts                     启动 CAStudio 和原生 Web profile
│  ├─ service.ts                    创建项目、加载技能、执行真实会话
│  ├─ runtime.ts                    DSH 任务指令、工具与原始事件记录
│  └─ workspace.ts                  Windows 工作目录权限准备、原生终端验证
├─ src/tool/                        复用的工具模拟实现
├─ config/
│  ├─ collection.json               数据集 ID 和目录映射
│  ├─ user-agent-prompt.txt          用户模型提示词
│  └─ tool-agent-prompt.txt          工具模型提示词
├─ 通用能力/data/
│  ├─ 任务索引.csv                   任务 ID、CSV 位置、配套文件
│  ├─ 01_指令遵守/…csv              各类别的数据集 CSV
│  ├─ 02_长文本理解/…csv
│  ├─ 03_通用推理能力/…csv
│  ├─ 04_通用Agentic能力/…csv
│  └─ 输入配置/<数据集ID>/<任务ID>.json
├─ output/general/                  数据集类型/数据集名称/CSV第i条数据/
├─ .runtime/general/                服务配置、项目工作区和调试日志
├─ requirements.txt                 Python 依赖
├─ .env                             本机模型配置
└─ README.md
```

## 输入数据格式

输入由 **数据集 CSV、任务索引 CSV、每题配套 JSON** 组成，下载器生成这些文件；数据文件不随 Git 仓库提交，需要单独下载或复制。

普通任务 CSV 示例：

```csv
任务,类型,来源
计算1+1，只回答数字。,数学推理,nvidia/Nemotron-SFT-Math-v4
```

Agentic CSV 额外包含 `system prompt`、`tool schema` 两列；采样时的初始指令和工具定义从配套 JSON 读取。`source_tools` 保存来源工具 Schema，`tools` 保存模拟分片交给 tool-agent 的工具。普通任务使用 harness 已有能力，旧 JSON 仍可直接使用。

`任务索引.csv` 中使用以下字段，`CSV数据行号` 从 1 开始，不包含表头；路径相对于 `--data-root`：

```csv
任务ID,数据集,任务CSV,CSV数据行号,配套文件
demo001,math_v4,03_通用推理能力/Nemotron-SFT-Math-v4.csv,1,输入配置/math_v4/demo001.json
```

配套 `输入配置/math_v4/demo001.json` 中使用以下字段：

```json
{
  "initial_instructions": [{"role": "system", "content": "按用户要求回答。"}],
  "tools": [],
  "source": {"dataset": "nvidia/Nemotron-SFT-Math-v4", "split": "train"}
}
```

Agentic 的 `tools` 数组使用 OpenAI function 格式，例如：

```json
[
  {"type": "function", "function": {
    "name": "lookup_order",
    "description": "按订单号查询订单",
    "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}
  }}
]
```

首条用户消息保持 CSV 原文。`initial_instructions` 中的 system/developer 内容按原顺序追加到所选 harness 的系统提示词，保留原有技能和上下文；原始角色和内容保留在采样任务记录的 `instructions` 中。模拟工具逐题注册并由 tool-agent 执行；免费真实 MCP 在该条采样的 Agent 作用域内连接，结束后关闭。所选 harness 原有工具正常保留。启用 user-agent 后，后续用户消息由它根据实际对话生成。

下载器保存的 `resources` 会在两种 harness 中复制到每条采样的独立工作目录，保留清单中的相对文件名，并通过系统上下文列出可用文件。初始消息仍是 CSV 的文本；模型可通过现有文件、图片读取和终端工具使用这些输入。每条采样修改自己的文件副本。

工具 `parameters` 必须声明根级 `"type": "object"`，解析器在启动时检查。下载脚本先为缺失的根级 `type` 补上 `object`；已有类型为 array、string 等非 object 时，将原 Schema 整体包装为必填的 `input` 字段。例如原数组参数 `["鸡蛋"]` 对应的调用变为 `{"input":["鸡蛋"]}`。已有 object 和原 Schema 内部的类型、约束保持原样；tool-agent 按转换后的定义和参数模拟执行。

## 输出数据格式

输出严格按 `output/general/数据集类型/数据集名称/i/` 保存。数据集类型与输入目录相同，数据集名称是 CSV 文件名去掉 `.csv`；`i` 是该 CSV 的第 i 条数据记录，从 1 开始，不包含表头。题面内的换行不增加编号。

```text
output/general/
├─ 03_通用推理能力/
│  └─ Nemotron-SFT-Math-v4/
│     ├─ 1/
│     │  ├─ sample-1.jsonl
│     │  └─ sample-2.jsonl
│     └─ 2/
│        └─ sample-1.jsonl
└─ 04_通用Agentic能力/
   └─ Nemotron-SFT-Agentic-v2/
      └─ 1/
         └─ sample-1.jsonl
```

例如 `03_通用推理能力/Nemotron-SFT-Math-v4/2/` 对应输入 `03_通用推理能力/Nemotron-SFT-Math-v4.csv` 的第 2 条数据。同一道题的多次采样放在同一个 `i/` 目录。已有 `sample-1.jsonl`、`sample-2.jsonl` 时，下次运行 `--samples 2` 新增 `sample-3.jsonl`、`sample-4.jsonl`，已有文件保留。编号也计入旧版 `.json` 结果，避免转换格式后从 1 重新编号。服务配置、工作目录和调试日志放在 `.runtime/general/`。

两种 harness 共用上述目录和递增编号；新采样记录的 `harness` 字段为 `coserve` 或 `dsh`。已有结果保持原样。

每次采样保存为一个 UTF-8 JSONL 文件，**一行一条记录，运行中持续追加**。开头两行分别保存任务和实际启动参数，随后按原始日志追加事件；结束时追加 `sampling/end`。以下是省略部分字段的格式示意：

```jsonl
{"type":"sampling/task","data":{"dataset":"math_v4","id":"demo001","csv_row":1,"sample":1,"prompt":"计算1+1，只回答数字。","instructions":[],"tools":[],"source":{}}}
{"type":"sampling/config","data":{"harness":"coserve","profile":"web","model":"deepseek-flash","workers":4,"samples":1,"user_agent":false,"max_turns":3,"timeout":900,"max_tokens":8192}}
{"type":"sampling/session","role":"agent","session_id":"session-id","data":{"id":"session-id"}}
{"type":"turn/start","seq":5,"time":1795868412000,"data":{"turn":1},"role":"agent","session_id":"session-id"}
{"type":"assistant/message","seq":12,"time":1795868413000,"data":{"turn":1,"step":1,"message":{"role":"assistant","content":[{"type":"reasoning","text":"模型返回的完整推理内容"},{"type":"text","text":"2"}]}},"role":"agent","session_id":"session-id"}
{"type":"sampling/end","data":{"dataset":"math_v4","task_id":"demo001","sample":1,"harness":"coserve","status":"completed","finish_reason":"completed","answer":"2","dialogue":[{"turn":1,"user":"计算1+1，只回答数字。","assistant":"2","finish_reason":"completed"}]}}
```

`sampling/task.data` 保存 CSV 题面、初始指令、工具定义、来源和题目编号。`sampling/config.data` 保存本次命令的实际参数、开始时间、运行目录、profile 和预设，不写入 API 密钥。`sampling/session.data` 保存原始会话头。

原始事件保留全部字段，包括 `type`、`seq`、`time`、`data` 及其他原有字段，只在顶层增加 `role`、`session_id` 标识来源。`role` 为 `agent`、`subagent`、`user-agent` 或 `tool-agent`。正文、推理、流式片段、工具调用与结果、失败及中断事件均保留；每个会话中的事件顺序不变，`seq` 是该会话自己的编号。不同会话按读取到日志的顺序追加，不合并其编号。

无需等整道题完成即可看到原始事件。`sampling/end.data` 保存最终状态、最后一次回复 `answer` 和逐轮对话 `dialogue`；状态为 `completed`、`turn-limit`、`error` 或 `timeout`，异常原因放在 `error` 字段。没有 `sampling/end` 表示尚未记录正常收尾，也可能是进程被直接关闭；此前已追加的记录仍留在文件中。运行状态不代表答案通过审核。

新启动的采样使用上述格式，已有结果保持原样。旧版单行对象中的 `input` 位于新格式的 `sampling/task.data`，原来的 `sessions[].header/events` 分别对应会话头记录和逐行原始事件，最终回复及对话位于 `sampling/end.data`。

输出代码：[sampling/data.py](sampling/data.py) 的 `read_tasks()` 读取 CSV 行号；[run.py](run.py) 拼接输出目录；[sampling/runner.py](sampling/runner.py) 的 `reserve_sample()` 分配编号并写入任务信息，`run_sample()` 写入启动配置和结束记录；[sampling/output.py](sampling/output.py) 的 `EventLog` 持续读取各 Agent 的原始日志，并逐行追加到公开 JSONL。
