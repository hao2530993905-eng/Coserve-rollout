# 通用能力数据下载

按[数据集汇总](NVIDIA通用知识数据集汇总.md)下载初始任务输入，输出可以直接交给当前 `Coserve_rollout/run.py`。覆盖 8 个数据集、26 份源文件；按要求禁用 Agentic v2 的 `data/search.jsonl` 和 `data/tool_calling.jsonl`，其余 24 份开放。Multilingual 只配置中文文件，Math 的 12 份 Parquet 全部开放，使用通用 Parquet 读取流程。

每题保存首条 user 之前完整的 system/developer 指令、首条 user 文本、显式 tool schema、来源和必要的配套输入。原 assistant 消息、思维链、后续 user、工具返回结果和标准答案不落盘。原始 JSONL 按完整行流式读取；Parquet 按输入所在列和行组读取，嵌套消息只读取角色、内容及附件字段，排除独立的思维链和调用轨迹列，不缓存完整源文件。

## 命令

以下命令适用于 Linux Bash 环境，默认使用系统 `python3`。先进入克隆仓库的根目录，例如：

```bash
cd '/path/to/Coserve-rollout'
```

安装下载依赖：

```bash
python3 -m pip install -r ./Coserve_rollout/通用能力/requirements.txt
```

按脚本中列出的顺序执行 20 项下载任务：

```bash
bash ./Coserve_rollout/通用能力/download_sequential.sh
```

脚本通过自身位置查找 `download.py`，仓库可以放在任意目录；默认写入本目录的 `data`。每项任务成功后才启动下一项，失败立即停止并返回失败状态。直接修改脚本中的命令即可调整顺序和数量；不带 `--count` 的任务会沿断点读取至源文件末尾。重复运行时，每项任务沿用下载器的续传和新增批次规则。

如需指定 Python 解释器：

```bash
PYTHON=/path/to/python3 bash ./Coserve_rollout/通用能力/download_sequential.sh
```

查看数据文件：

```bash
python3 -X utf8 ./Coserve_rollout/通用能力/download.py --list
```

从一个文件新增 270,000 条任务，默认保留已有数据并接着源断点下载：

```bash
python3 -X utf8 ./Coserve_rollout/通用能力/download.py \
  --dataset agentic_v2 \
  --file data/interactive_agent.jsonl \
  --count 270000
```

不传 `--count` 则下载至所选源文件末尾。只传 `--dataset agentic_v1` 会遍历该数据集的所有开放文件；下载全部开放数据使用 `--all`：

```bash
python3 -X utf8 ./Coserve_rollout/通用能力/download.py --all
```

采样前先安装 rollout 的 Python 依赖，并按[采样说明](../README.md)完成 DSH 构建及模型配置。下载数据后，使用默认下载目录的示例：

```bash
python3 -m pip install -r ./Coserve_rollout/requirements.txt
python3 -X utf8 ./Coserve_rollout/run.py \
  --category agentic \
  --dataset agentic_v1 \
  --data-root './Coserve_rollout/通用能力/data' \
  --limit 100 \
  --user-agent
```

| 下载参数 | 用法 |
| --- | --- |
| `--dataset <ID或仓库名>` | 选择数据集，支持 ID、完整仓库名或仓库短名 |
| `--file <路径>` | 指定配置中的仓库文件，需配合 `--dataset` |
| `--all` | 遍历所有开放文件，与 `--dataset` 二选一 |
| `--count <正整数>` | 本批新增有效任务数，需指定数据集及文件；中断后相同数量继续补完该批，完成后重跑再新增一批 |
| `--output <路径>` | 指定 `通用能力` 下的输出子目录；默认本目录的 `data`；显式相对路径按当前终端目录解析 |
| `--restart` | 先删除选中文件的原有任务和资源，再从头采集；必须指定数据集和文件，其它分片保留 |
| `--max-scan <整数>` | 每份文件本次最多扫描的源记录数，默认 `0` 不限；适合试读 null 题面较多的文件 |
| `--list` | 离线列出数据集、文件和开放状态 |
| `--status` | 离线查看保存数量、源行号、是否到末尾和跳过原因，可配合数据集与文件参数 |
| `--export` | 从本地数据库重建所选数据集的 CSV 与任务索引，不联网，不读取原始轨迹 |
| `--config <路径>` | 使用另一份配置，默认本目录的 `config.json` |
| `--run` | 执行下载；选择数据集或 `--all` 时已经默认执行，无需额外添加 |
| `-h`、`--help` | 查看帮助 |

数据集 ID：`chat_v2`、`chat_v3`、`long_transduction`、`long_translation`、`math_v4`、`multilingual_zh`、`agentic_v1`、`agentic_v2`。

`--count` 超过剩余可用条数时正常读到末尾，显示实际保存数量。所有非空初始输入按源记录分别保存，不去重；即使首条 user、system 和工具完全相同，也保留不同源行。断点续传只跳过已经保存或确认为空的源行。

记录级别只跳过没有初始用户输入的空记录，不做去重、语言筛选、工具类型判断或关键词过滤。只有图片或文件而没有用户文字的输入也保留。工具定义保存在逐题 JSON 中；模拟工具分片的 `tools` 供 tool-agent 使用，普通任务的来源 Schema 保存在 `source_tools`，执行时使用当前 harness 已有能力。工具 Schema 只做 JSON 解析和现有 tool-agent 所需的参数格式归一化；无法解析时停止并报错，不静默丢弃记录。

工具的 `parameters: null`（包括字符串编码的 `"null"`）按无参工具处理，正常保存并继续采集。模拟工具的 `tools` 和 CSV 中对应的 `tool schema` 使用只接受空对象 `{}` 的参数定义；`source_tools` 保留解析后的原始 `null`，不补造业务参数。

Chat v3 的 `chat.jsonl` 部分首条 user 在发布文件中就是 `null`，这些记录计入空输入；不会拿后续对话补出题面。

配套输入只从初始消息的媒体内容块及 `attachments`、`files`、`images`、`documents` 等显式字段读取，支持其中的公开 HTTP 地址、仓库相对路径、Base64、Parquet 内嵌二进制和额外 `context`/`input_context`。题面文字里的普通 URL、Markdown 链接、文件后缀和 `<image>` 字样均原样保留，不据此下载文件；模拟工具任务中的 URL 可直接作为工具参数。真正的图片、PDF、音视频等输入需要由媒体块或附件字段明确提供，不按域名或工具名称猜测。文件保存到 `配套资源`，逐题 JSON 记录本地路径、文件名、MIME、大小和 SHA256。明确声明的资源不存在、无访问权限或网络失败时会停止当前源，保留在该记录之前的断点并报错，不跳过该题。

断点与任务内容保存在 `.state/collection.sqlite3`，每 100 行及退出时提交；突然断电最多重读未提交的最后一批，不跳过未保存记录。JSONL 按源字节续传，Parquet 跳过已读完的行组。CSV 和任务索引为可重建导出文件，中途关闭后可用 `--export` 重建。下载进度显示源行、已保存数量、本次新增和空记录数量。

源文件末尾的 HTTP 416 通过远端文件长度确认：长度等于本地字节断点时正常结束并记录已读完；服务未返回 `Content-Range` 时使用 HEAD 查询长度，无法确认或长度不匹配则报错保留断点。同一输出目录只允许一个下载进程写入，重复启动会明确提示目录被占用。导出 CSV 的数量为该数据集全部分片合计，全局任务索引的数量为所有已保存数据集合计。

## 项目结构

```text
通用能力/
├─ download.py                 下载与查询入口
├─ download_sequential.sh      按顺序执行预设下载任务，失败时停止
├─ config.json                 数据集、固定版本和源文件配置
├─ requirements.txt            Parquet 读取依赖
├─ collector/
│  ├─ inputs.py                初始输入提取和配套资源保存
│  ├─ transport.py             JSONL 字节续传、Parquet 行组读取
│  └─ store.py                 断点、任务保存和 rollout 格式导出
├─ tests/test_download.py      输入、续传和当前采样读取兼容验证
└─ data/
   ├─ 01_指令遵守/            每个数据集一份 CSV
   ├─ 02_长文本理解/
   ├─ 03_通用推理能力/
   ├─ 04_通用Agentic能力/
   ├─ 输入配置/<数据集ID>/    每题一份完整初始输入 JSON
   ├─ 配套资源/<数据集ID>/    图片、文件和额外上下文
   ├─ 任务索引.csv            关联 CSV 行号与逐题 JSON
   └─ .state/collection.sqlite3
```

同一数据集不同源文件写入同一个 CSV，原始文件名与行号保存在逐题 JSON 的 `source` 中。rollout 根据 `任务索引.csv` 找到输入 JSON；文件会随任务复制进独立采样工作区，无需改动现有采样代码。

验证脚本：

```bash
python3 -B -X utf8 -m unittest discover -s ./Coserve_rollout/通用能力/tests -v
```
