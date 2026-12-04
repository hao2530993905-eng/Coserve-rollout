from pathlib import Path
import csv, json, re

root = Path(__file__).resolve().parent / 'Coserve_rollout'
out = Path(__file__).resolve().parent / 'output/coserve-feishu-share-v2'
out.mkdir(parents=True, exist_ok=True)

def read(p):
    return p.read_text(encoding='utf-8-sig')

def standalone(text):
    return re.sub(r'\[([^\]]+)\]\((?!https?://)([^)]+)\)', lambda m: m[1] + '（见本文附录同名章节）', text)

def code(obj):
    return '\n```json\n' + json.dumps(obj, ensure_ascii=False, indent=2) + '\n```\n'

skill = root / 'skill/coserve-task-synthesis'
main = re.sub(r'^---\n.*?\n---\n', '', read(skill/'SKILL.md'), flags=re.S)
text = '# CoServe 任务生成 Skill 完整阅读版\n\n本文件包含 Skill 正文及全部五份配套说明，可在飞书中独立阅读。正文中引用的说明已收录为附录；文中的源码路径用于标识项目文件，不是网页跳转链接。\n\n' + standalone(main)
for p in sorted((skill/'references').glob('*.md')):
    text += '\n\n---\n\n## 附录 ' + re.search(r'^# (.+)', read(p), re.M).group(1) + '\n\n' + standalone(read(p))
(out/'CoServe_Skill完整阅读版.md').write_text(text, encoding='utf-8')

def cases(folder, filename, title, intro, appendices):
    rows = list(csv.DictReader(read(folder/filename).splitlines()))
    parts = ['# '+title, intro, '每个 case 按任务、难度、交互、环境设置及 rubric 展开。配套规格已全文收录在本文附录；代码路径和运行命令是供工程实现使用的文字，不需要点击本地文件才能阅读本材料。']
    for i, row in enumerate(rows,1):
        env = json.loads(row['环境设置'])
        tid = env.get('task_id', env.get('scene_id', str(i)))
        parts += ['## Case '+str(i).zfill(2)+' '+tid, '### 任务', row['任务'], '**难度：** '+row['难度'], '**是否需要交互：** '+row['是否需要交互'], '### 环境设置', code(env), '### Rubric']
        rules = json.loads(row['rubric'])
        for r in rules:
            parts += ['#### '+r.get('id','')+' '+r.get('type',''), '**通过条件：** '+r.get('pass',''), '**检查方式：** '+r.get('check','')]
    for label,p in appendices:
        content = read(p)
        parts += ['## 附录 '+label, code(json.loads(content)) if p.suffix == '.json' else standalone(content)]
    result = '\n\n'.join(parts)+'\n'
    assert not re.search(r'\]\((?!https?://)',result)
    (out/(title+'.md')).write_text(result,encoding='utf-8')
    print(title, len(rows), len(result))

base=root/'datasets/coserve_zh_v1'
selected=root/'datasets/coserve_zh_selected8_v1'
cases(base, 'CoServe_Agent_中文任务集.csv', 'CoServe_36题Case完整阅读版', '36 题按基础、进阶、复杂、综合挑战分档。原目录的场景状态为规划，不能据此认定全部初始化和验收程序已经实现或运行通过。', [('完整场景配置',base/'CoServe_Agent_场景配置.json')])
cases(selected, 'CoServe_Agent_中文任务集_八题_rubric_v2.csv', 'CoServe_八题Case完整阅读版', '包含 03、08、10、14、18、25、26、35 八题及 26 条可执行规则绑定，采用 08、10 题更新后的 rubric。已实现、初始化就绪和真实 Agent 通过分别记录；历史验证不等同于新版全部通过。', [('08 和 10 题 rubric 更新说明',selected/'task08_task10_rubric_v2.md'),('八题完整执行规格',selected/'task-specs.json'),('参考路径与必要条件',selected/'rubric-paths.json'),('历史验证记录',selected/'validation.json')])
print(out)
