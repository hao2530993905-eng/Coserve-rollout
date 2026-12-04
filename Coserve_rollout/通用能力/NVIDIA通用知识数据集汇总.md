# NVIDIA 通用知识能力数据集汇总

整理日期：2026-11-29。范围来自[飞书文档的“通用知识能力数据集”一栏](https://tcngahnnfhss.feishu.cn/wiki/OA0HwTEsEisuhqkuEjjch90SnWn)。Multilingual v1 仅保留中文（zh）的代码、数学和 STEM 数据。

同一数据集只在第一行显示名称，第二列逐个列出数据文件。文件均位于对应仓库的 data 目录，点击文件名可查看源文件。

| 数据集 | 数据文件 | 样本数 | 工具类型 |
|---|---|---:|---|
| [Instruction Following Chat v2](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Instruction-Following-Chat-v2) | [reasoning_off.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Instruction-Following-Chat-v2/blob/main/data/reasoning_off.jsonl) | 1,068,273† | 无 |
|  | [reasoning_on.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Instruction-Following-Chat-v2/blob/main/data/reasoning_on.jsonl) | 929,237† | 无 |
| [Instruction Following Chat v3](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Instruction-Following-Chat-v3) | [chat.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Instruction-Following-Chat-v3/blob/main/data/chat.jsonl) | 637,663† | 无 |
|  | [instruction_following.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Instruction-Following-Chat-v3/blob/main/data/instruction_following.jsonl) | 249,748† | 无 |
| [Long Context Transduction v1](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Long-Context-Transduction-v1) | [train.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Long-Context-Transduction-v1/blob/main/data/train.jsonl) | 10,000 | 无 |
| [Long Context Translation PG19 v1](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Long-Context-Translation-PG19-v1) | [train.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Long-Context-Translation-PG19-v1/blob/main/data/train.jsonl) | 4,335 | 无 |
| [Math v4](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4) | [train-00000-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00000-of-00012.parquet) | 23,605 | 无，COT |
|  | [train-00001-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00001-of-00012.parquet) | 23,654 | 无，COT |
|  | [train-00002-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00002-of-00012.parquet) | 41,982 | 无，COT |
|  | [train-00003-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00003-of-00012.parquet) | 43,327 | 无，COT |
|  | [train-00004-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00004-of-00012.parquet) | 42,926 | 无，COT |
|  | [train-00005-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00005-of-00012.parquet) | 44,853 | 无，COT |
|  | [train-00006-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00006-of-00012.parquet) | 44,278 | 无，COT |
|  | [train-00007-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00007-of-00012.parquet) | 41,178 | COT＋TIR 混合 |
|  | [train-00008-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00008-of-00012.parquet) | 51,742 | TIR：Python 计算工具 |
|  | [train-00009-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00009-of-00012.parquet) | 63,242 | TIR：Python 计算工具 |
|  | [train-00010-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00010-of-00012.parquet) | 63,116 | TIR：Python 计算工具 |
|  | [train-00011-of-00012.parquet](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4/blob/main/data/train-00011-of-00012.parquet) | 61,528 | TIR：Python 计算工具 |
| [Multilingual v1（仅中文）](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Multilingual-v1) | [super-v3_code_zh_translated_final.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Multilingual-v1/blob/main/data/super-v3_code_zh_translated_final.jsonl) | 154,653 | 无 |
|  | [super-v3_math_zh_translated_final.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Multilingual-v1/blob/main/data/super-v3_math_zh_translated_final.jsonl) | 88,594 | 无 |
|  | [super-v3_stem_zh_translated_postedit_final.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Multilingual-v1/blob/main/data/super-v3_stem_zh_translated_postedit_final.jsonl) | 258,069 | 无 |
| [Agentic v1](https://huggingface.co/datasets/nvidia/Nemotron-Agentic-v1) | [interactive_agent.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-Agentic-v1/blob/main/data/interactive_agent.jsonl) | 19,028 | 模拟工具 |
|  | [tool_calling.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-Agentic-v1/blob/main/data/tool_calling.jsonl) | 316,094 | 模拟工具 |
| [Agentic v2](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Agentic-v2) | [interactive_agent.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Agentic-v2/blob/main/data/interactive_agent.jsonl) | 278,880 | 模拟工具 |
|  | [search.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Agentic-v2/blob/main/data/search.jsonl) | 5,968‡ | 真实搜索工具 |
|  | [tool_calling.jsonl](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Agentic-v2/blob/main/data/tool_calling.jsonl) | 707,052‡ | 模拟工具＋Toucan 真实 MCP 工具 |

---

### 统计口径与来源说明

- 样本数指原始记录或完整对话条数，不按消息数、工具调用次数或项目筛选后的 CSV 条数计数。表中“无”表示无工具调用；“模拟工具”表示工具结果由模型模拟；“真实工具”表示采集轨迹时实际执行了工具。
- † Chat v2/v3 的分文件数量来自公开提取项目在 2026-06-30 记录的原始行数，本次没有重新全量扫描。Chat v2 两文件合计 1,997,510 条，与 NVIDIA 官方总数 1,998,568 条相差 1,058 条，差异尚未确认；Chat v3 合计 887,411 条。来源：[v2 扫描记录](https://huggingface.co/datasets/jamesdborin/Nemotron-SFT-Instruction-Following-Chat-v2-prompt-only/blob/main/summary.md)、[v3 扫描记录](https://huggingface.co/datasets/jamesdborin/Nemotron-SFT-Instruction-Following-Chat-v3-prompt-only/blob/main/summary.md)。
- Math v4 的分文件数量已直接读取 Parquet 元数据核实，合计 545,431 条；其中 COT 为 285,516 条，TIR 为 259,915 条。表中工具类型按 subset 分类，本次未逐条检查每条 TIR 是否实际发起调用。TIR（Tool-Integrated Reasoning）指工具辅助推理，这里的工具主要是 Python 执行环境。来源：[Math v4 官方说明](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Math-v4)、[Python TIR 方法说明](https://arxiv.org/html/2512.15489v1)。
- Multilingual v1 本表仅保留中文文件，合计 501,316 条。它们是代码、数学和 STEM 问答及推理数据；题目包含代码不等于对话中存在工具调用。来源：[官方统计](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Multilingual-v1)。
- ‡ Agentic v2 的描述段落写约 120 万条 tool-calling、6,977 条 search，但最后的统计表写 707,052 条、5,968 条。本表采用最后的统计表，三个文件合计 991,900 条；本次没有重新全量数行。来源：[官方卡片](https://huggingface.co/datasets/nvidia/Nemotron-SFT-Agentic-v2)。
- Agentic v1 的两个文件及 Agentic v2 的客服交互文件均采用模拟工具环境；Agentic v2 的工具调用文件还包含 Toucan 子集。Toucan 的用户任务由模型合成，但轨迹包含真实 MCP 工具执行。NVIDIA 未公布混合文件中真实 MCP 样本的具体数量。来源：[Agentic v1 官方说明](https://huggingface.co/datasets/nvidia/Nemotron-Agentic-v1)、[NVIDIA 技术报告第 24、25 页](https://research.nvidia.com/labs/nemotron/files/NVIDIA-Nemotron-3-Super-Technical-Report.pdf)、[Toucan 原始说明](https://huggingface.co/datasets/Agent-Ark/Toucan-1.5M)。
- 下载数据中的 tool schema 和历史返回结果，并不等于已经接入可运行的工具。重新采样时，需要另行配置 Python、搜索或相应的 MCP 服务。
