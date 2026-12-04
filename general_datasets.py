from pathlib import Path
import json, html

groups = []
def group(name, rows, note=''):
    groups.append({'name':name,'rows':rows,'note':note})

group('中文阅读理解与长上下文', [
['DuReader','https://github.com/baidu/DuReader','中文阅读问答；参考答案、F1','约20万问题','GitHub；训练候选，长答案需额外质量检查'],
['CMRC2018','https://huggingface.co/datasets/hfl/cmrc2018','中文片段抽取；EM / F1','训练集10,142条','Hugging Face；训练候选'],
['C3','https://github.com/nlpdata/c3','中文阅读理解选择题；选项匹配','19,577题','GitHub；训练候选'],
['ChID','https://github.com/chujiezheng/ChID-Dataset','中文成语填空；候选答案匹配','约72.9万个填空位置','GitHub；按填空位置计数'],
['CLUE','https://github.com/CLUEbenchmark/CLUE','中文分类、语义匹配、自然语言推理；标签匹配','多个子数据集','GitHub；按子任务与划分选取'],
['LongBench v2','https://huggingface.co/datasets/zai-org/LongBench-v2','中英双语长上下文多项选择；选项匹配','503题','Hugging Face；独立评测'],
['RULER','https://github.com/NVIDIA/RULER','长文本检索、变量追踪；生成答案与规则验证','可按模板生成','GitHub生成器；可扩展任务，可做中文本地化'],
])
group('通用学科知识', [
['ExamQA','https://huggingface.co/datasets/dirtycomputer/ExamQA','多学科考试与阅读增强语料；按题型验证','约63.84万指 wiki_all 增强样本；考试题数另核','Hugging Face中文镜像；原始项目 https://github.com/nlpdata/examqa'],
['MMLU-Pro','https://huggingface.co/datasets/TIGER-Lab/MMLU-Pro','综合学科高难度选择题；选项匹配','约1.2万题','Hugging Face；独立评测'],
['C-Eval','https://cevalbenchmark.com/index.html','52个中文学科选择题；选项匹配','13,948题','项目官网；独立评测'],
['CMMLU','https://github.com/haonan-li/CMMLU','67个中文学科选择题；选项匹配','11,528题','GitHub；独立评测'],
], 'ExamQA 的 wiki_all.json 为 Wikipedia 阅读理解增强样本，不能将其数量直接写成真实考试题数量。')
group('指令遵循', [
['IFEval','https://huggingface.co/datasets/google/IFEval','格式、长度、关键词等指令；25类规则检查器','541条 Prompt','Hugging Face；基准评测'],
['IFBench','https://github.com/allenai/IFBench','复杂可验证约束；官方 Python Verifier','58类测试约束＋29类额外训练约束','GitHub；训练约束用于生成，测试约束留作评测'],
['IFEvalG','https://github.com/allenai/open-instruct/tree/main/open_instruct/IFEvalG','约束任务生成框架；约束检查函数','可扩展生成','GitHub生成器；复用生成器和检查函数'],
], '规则检查保证显式约束达标；内容准确性和有用性另行过滤。')
group('Web Research 与多跳检索', [
['HotpotQA','https://huggingface.co/datasets/hotpotqa/hotpot_qa','英文多跳问答；答案与支持事实','约11.3万题，训练集9万余','Hugging Face；训练候选，需配置检索语料'],
['2WikiMultiHopQA','https://github.com/Alab-NII/2wikimultihop','英文多跳问答；答案与支持证据','约19.2万题','GitHub；训练候选，需配置检索环境'],
['FRAMES','https://huggingface.co/datasets/google/frames-benchmark','英文多网页研究；标准答案','824题','Hugging Face；独立评测'],
['WebWalkerQA','https://huggingface.co/datasets/callanwu/WebWalkerQA','英文网站导航与搜索；答案、起始网站','680题','Hugging Face；导航与搜索评测'],
['BrowseComp-ZH','https://github.com/EnvCommons/BrowseComp-ZH','中文深度搜索；客观短答案，官方采用 LLM Judge','289题，11个领域','GitHub；独立评测，纯规则评分需另实现'],
['BrowseComp','https://openai.com/index/browsecomp/','英文高难度搜索；客观短答案','1,266题','官方项目页；独立评测'],
['WebCPM','https://github.com/thunlp/webcpm','中文搜索查询、信息抽取、长答案整合','pipeline 数据约11万条','GitHub；任务或搜索行为来源，无逐题纯规则验收器'],
], '开放式研究报告不能仅凭短答案验收；检索训练需固定语料或可复现网页环境，并处理答案别名、证据和时间有效性。')
group('Function Calling 与中文工具使用', [
['BFCL','https://huggingface.co/datasets/gorilla-llm/Berkeley-Function-Calling-Leaderboard','工具选择、参数、并行与多轮调用；AST或执行验证','多类别，含数百条多轮用例','Hugging Face；独立评测与 Verifier 参考'],
['xLAM Function Calling 60K','https://huggingface.co/datasets/Salesforce/xlam-function-calling-60k','标准工具调用；格式、参数与调用参考结果','60,000条','Hugging Face；训练候选，执行等价性需另验'],
['API-Bank','https://github.com/AlibabaResearch/DAMO-ConvAI/tree/main/api-bank','工具对话；API运行结果和调用正确性','73种工具、314段评测对话','GitHub；小规模可执行工具环境'],
['ToolBench / StableToolBench','https://github.com/OpenBMB/ToolBench','多API工具任务；工具执行或模拟环境','ToolBench 16,464种API、约12.65万条指令','GitHub；任务来源，Stable版本另核环境及规模'],
['ACEBench','https://github.com/chenchen0103/ACEBench','中英文工具调用；调用匹配与模拟环境评估','中文约967条 Normal/Special，另50条Agent任务','GitHub；data_zh、possible_answer_zh及评分脚本'],
['T-Eval','https://huggingface.co/datasets/lovesnowbest/T-Eval','中英文工具使用；理解、规划、检索、执行、检查分步评估','材料未给出统一题量','Hugging Face；评测数据与流程'],
['CToolEval','https://aclanthology.org/2024.findings-acl.928/','中文真实API交互；工具任务评估','材料未给出统一题量','论文入口；材料称源码仓库未正常访问，可用性待核'],
], 'ACEBench 材料另列中英文合计4,538个API，覆盖8个主要领域、68个子领域；不将API数量等同于任务数量。')
group('数学与逻辑推理', [
['APE210K','https://github.com/Chenny0808/ape210k','中文数学应用题；数值与算式验证','约21万题','GitHub；训练候选'],
['Math23K','https://github.com/SCNU203/Math23k','中文数学应用题；算式求值','约2.3万题','GitHub；按划分选取'],
['GSM8K','https://huggingface.co/datasets/openai/gsm8k','英文数学应用题；数值答案','8,792题','Hugging Face；训练与测试划分分开'],
['DeepMind Mathematics','https://github.com/google-deepmind/mathematics_dataset','数学题生成器；程序生成标准答案','发布数据每模块200万对；可继续生成','GitHub生成器；按模块控制难度与规模'],
['OpenMathInstruct-2','https://huggingface.co/datasets/nvidia/OpenMathInstruct-2','数学问题；expected_answer 验证','约60万独立问题；约1,400万问答记录','Hugging Face；按问题去重，抽取问题与标准答案'],
], 'OpenMathInstruct-2 的问答记录包含同题多条模型推理轨迹，不能按记录数计算独立任务量。')
group('代码生成与执行验证', [
['APPS','https://huggingface.co/datasets/metr-evals/apps','算法编程；单元测试','10,000题','Hugging Face；训练候选，需沙箱执行'],
['CodeContests','https://huggingface.co/datasets/deepmind/code_contests','竞赛编程；输入输出测试','材料口径为数千道竞赛题','Hugging Face；按原始划分核对题量'],
['MBPP','https://huggingface.co/datasets/google-research-datasets/mbpp','基础Python代码生成；单元测试','974题','Hugging Face；按划分选取'],
['LiveCodeBench','https://github.com/LiveCodeBench/LiveCodeBench','代码生成与执行测试','按发布版本变化','GitHub；保留独立评测并记录版本'],
['DS-1000','https://ds1000-code-gen.github.io/','NumPy、Pandas等数据科学代码；执行测试','1,000题','项目官网；数据科学代码评测'],
['open-thoughts/CodeContests','https://huggingface.co/datasets/open-thoughts/CodeContests','Agentic RL编程任务；沙箱与测试用例','9,644个任务','Hugging Face；复用任务及执行环境封装'],
])
group('结构化信息与数据库', [
['Spider','https://yale-lily.github.io/spider','自然语言转SQL；查询结果验证','10,181问句、200个数据库','项目官网；仅用可用训练划分训练'],
['BIRD','https://bird-bench.github.io/','自然语言转SQL；查询结果验证','12,751组问答、95个数据库','项目官网；训练与评测数据库分开'],
['TAT-QA','https://nextplusplus.github.io/TAT-QA/','表格与文本数值问答；数值、答案集合、单位','16,552题','项目官网；按任务划分选取'],
['FinQA','https://finqasite.github.io/','金融数值问答；计算结果或程序执行','约8,000题','项目官网；按划分选取'],
], 'SQL 优先在隔离数据库中执行并比较查询结果，避免仅按SQL字符串判定。')
group('Agentic Workflow 与状态化交互', [
['τ²-bench','https://github.com/sierra-research/tau2-bench','多领域工具交互；数据库终态、动作与交互规则','多领域任务环境','GitHub；可复现环境，部分沟通奖励采用语义Judge'],
['ToolSandbox','https://github.com/apple/ToolSandbox','状态化多轮工具任务；中间状态、最终里程碑','状态化任务集合，材料未列题量','GitHub；复用工具环境与里程碑检查'],
], '纯规则RLVR应选取数据库、动作或状态断言；不能将所有自然语言沟通要求视为确定性检查。')

out=Path(__file__).resolve().parent / 'output/general-datasets-feishu'
out.mkdir(parents=True, exist_ok=True)
intro='按能力整理公开任务、生成器和执行环境，用于重新采样 Rollout。数量沿用所提供材料的统计口径；许可未给出者标为待核对。训练与评测划分分别使用。'
headers=['数据集','网址','数据类型','数量','许可','获取方式']
def esc(s): return html.escape(s)
parts=['<p>'+esc(intro)+'</p>']
for g in groups:
    parts += ['<h3>'+esc(g['name'])+'</h3>','<table border="1"><thead><tr>'+''.join('<th>'+h+'</th>' for h in headers)+'</tr></thead><tbody>']
    for name,url,kind,count,get in g['rows']:
        vals=[esc(name),'<a href="'+esc(url)+'">'+esc(url)+'</a>',esc(kind),esc(count),'待核对',esc(get)]
        parts.append('<tr>'+''.join('<td>'+v+'</td>' for v in vals)+'</tr>')
    parts+=['</tbody></table>']
    if g['note']: parts+=['<p>'+esc(g['note'])+'</p>']
parts+=['<p>任务组织：保留 Prompt、标准答案或检查器及必要环境，用新模型重新执行；不将旧模型轨迹数量计为独立任务数量。</p>']
(out/'datasets.html').write_text(''.join(parts),encoding='utf-8')
(out/'datasets.json').write_text(json.dumps(groups,ensure_ascii=False,indent=2),encoding='utf-8')
print('groups',len(groups),'rows',sum(len(g['rows']) for g in groups))
