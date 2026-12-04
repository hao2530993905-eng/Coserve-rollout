# 程序接口与样例

本文件定义生成环境和验收程序时要落实的接口，不提供已实现的工程后端。字段及模块名可以随现有项目调整，ID、准备屏障、证据来源和失败语义必须保留。下面的参数仅用于说明，不是所有任务的默认值。

## 交付布局

以项目内的 `Coserve_rollout/` 统一收纳，复用现有模块，按实际需要生成以下内容：

```text
Coserve_rollout/
  skill/<skill_name>/             可复用Skill及参考资料
  datasets/<dataset_id>/
    任务CSV                      五列，面向用户
    task-specs.json               task_id、scene绑定、可执行规则及汇总策略
    scenes/                       版本化起点及私有评测规格
    fixtures/                     版本化素材或真实输入生成器参数
    research/                     需求依据与来源记录
  scenarios/                      共享准备配方和就绪检查真实函数
  evaluation/                     共享测量函数、规则handler及注册表
  原生rollout接入                 场景选择、prepare屏障和共同收尾
  output/<run_id>/ready.json       本次实际绑定与准备证据
  output/<run_id>/evidence/        冻结后的产物、原始结果和执行记录
  output/<run_id>/evaluation.json  各规则结果及总体状态
```

仅创建本次实际产出的目录和文件，未实现程序不建空目录充数。数据包内引用以数据包或规格文件所在目录为基准，项目源码入口仍以仓库根目录定位。完整规格与私有数据保存在调度/评测侧；上述归档布局不自动赋予Agent读取权限。运行目录中可供Agent访问的部分应单独标识并受实际权限约束。布局不是要求每个任务复制一套服务。

## CSV与可执行规格的关系

CSV的环境JSON携带稳定task_id和scene_id，并引用实际创建的规格文件。CSV保留简短可读规则；task-specs为相同rule_id保存确定性参数和数据选择。

下面是一个“空项目设计板件”的规格结构示例，尺寸来自假设的任务条件；生成真实任务时必须填写对应任务自己的要求，并实现所列handler：

```json
{
  "schema_version": 1,
  "scenes": {
    "cad_blank_v1": {
      "version": 1,
      "requires": ["cad_build", "step_inspection"],
      "prepare": {"handler": "scene.empty_cad", "parameters": {}},
      "inputs": [],
      "ready_checks": [
        {"handler": "ready.empty_cad", "parameters": {}}
      ]
    }
  },
  "tasks": {
    "panel_design_a": {
      "scene_id": "cad_blank_v1",
      "rules": [
        {
          "id": "R1",
          "handler": "geometry.rectangular_panel",
          "parameters": {
            "outer_mm": [90, 55, 4],
            "holes": [
              {"center_mm": [12, 12], "diameter_mm": 4.2},
              {"center_mm": [78, 43], "diameter_mm": 4.2}
            ],
            "length_tolerance_mm": 0.01
          },
          "evidence_roles": ["final_step"]
        },
        {
          "id": "R2",
          "handler": "deliverables.editable_cad",
          "parameters": {"require_rebuild": true},
          "evidence_roles": ["final_step", "source", "build_record"]
        }
      ],
      "completion_policy": {
        "required_rule_ids": ["R1", "R2"],
        "require_goal_achieved": false
      }
    }
  }
}
```

`evidence_roles`是选择语义，不是允许Agent随便给文件贴标签。采集器从原生交付、项目和版本记录解析对应角色，检查实际关联；若多个文件均可能是最终版，要按明确选择规则确定，歧义不能任意选一个能通过的文件。

共享场景时多个task_id可指向同一scene_id，各自保留规则和参数。需要场景变体时在规格中明确允许的scene_id及对应参数，运行时记录选中的变体。不要从row index推断任务身份；旧CSV只有唯一scene_id时可在迁移阶段建立稳定task_id映射。

## 注册表与参数解析

在源码内维护允许的prepare、ready、check、dialogue函数注册表；配置只选择名称及数据参数。加载时校验每个handler存在、参数符合对应schema、规则ID唯一、引用和汇总规则完整。未知handler或遗漏参数在首条prompt前失败，不留到评分时才发现。

每个检查器自己的参数schema应与任务能力匹配。不能用一个任意JSON字典掩盖参数没有被消费，也不能把自然语言check字段传给eval。共享handler可以服务多个任务，完整参数绑定仍须逐项存在。

下面是语言无关的函数职责，生成代码时需落实为实际类型及函数：

```text
prepare(scene_spec, owned_resources) -> PreparedRun | PrepareFailure
check_ready(scene_spec, prepared_state) -> ReadinessResult
run_task(task_spec, prepared_run, user_side_dialogue) -> ExecutionOutcome
freeze_evidence(prepared_run, execution_outcome) -> EvidenceSnapshot
evaluate(task_spec, snapshot, evaluator_context) -> EvaluationResult
cleanup(owned_resources) -> CleanupResult
```

prepare不得生成任务答案；evaluate不得改变被测运行。场景初始化异常不进入run_task。评分函数执行前，所需参考数据、函数及可读取结果格式均须通过预检。

## 准备记录

真实 `ready.json` 至少绑定：

- task_id、scene_id、场景版本和本次run_id。
- 实际project/workspace、需要时的baseline/build等动态ID。
- 公开输入位置及摘要、所需能力探测结果。
- 准备阶段创建的记录集合、相关运行时版本、实际就绪时间。

空场景可以没有baseline。已有基准则必须关联成功且未过期的实际结果。不能把示例ID或空记录写入已有基准的ready来宣称就绪。准备失败写结构化原因与日志，不发布ready成功文件。

## 检查函数与结果

生成的检查函数接收只读快照、已经解析的类型化参数和评测上下文，返回规则状态、期望、实测值、证据引用及诊断。内部测量与汇总可复用；用户仍看到原始rule_id。

例如板件handler必须实际解析STEP并提取外形、孔轴、直径和位置后比较；不能仅做以下任一替代：检查文件存在、扫描源码常量、比对Agent自报的dimensions，或把接口示例原样当实测结果。

evaluate按completion_policy汇总。`require_goal_achieved`仅在用户要求必须达到工程目标时启用；允许正确报告未达标或保留基准的任务，规则通过与goal未达成可以并存。该策略应与用户可读rubric一致，不得隐藏更严的达标门槛。

`evaluation.json`包括task/scene/run及检查器版本、四类总体状态、所有规则结果和证据摘要。缺失handler、错误参考或内部崩溃始终可见，不能吞掉后输出通过。

## 三类入口

生成并实际接通等价操作：

1. 仅准备指定场景，并输出可读取的准备结果。
2. 按task_id选择scene，准备完成后开始原生对话，最后收集与评分。
3. 输入已保存的只读证据重新评分，不启动被测Agent，不改动原项目。

入口以仓库真实CLI和应用启动规则为准。命令行参数传到最末消费者，路径参数可配置，缺依赖给出明确原因。不要把上述职责名称冒充已经存在的终端命令。

## 从样例推广到任意新任务

新任务的产物、物理指标或必须路径变化时，先定义证据及判定算法，再实现或复用handler；场景起点变化时实现或复用配方。任务表、规格、程序和反例测试一起生成和核对，不依赖固定题号、任务数或一套冻结的handler列表。

程序生成阶段可以使用AI辅助写代码；实际准备与评分是已保存程序的确定执行。运行证据决定是否可用，配置中声明“已实现”或“已验证”不构成证明。
