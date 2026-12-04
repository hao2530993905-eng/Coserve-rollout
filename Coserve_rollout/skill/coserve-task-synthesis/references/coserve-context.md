# CoServe 核对入口

本文件帮助定位事实，不固定某一版本的能力。路径均相对用户指定的 CoServe 仓库；文件移动时搜索实际入口，不依赖某台机器的绝对路径。

## 产品与用户

先读 `README.zh.md` 和 `castudio/README.md`。CoServe 把 DSH 的原生对话和工具运行时与 CAStudio 的本地 CAD/CAE 服务结合；任务对象是通过对话完成零件设计、模型检查、受支持的分析与工程交付的中文用户。具体用户画像和需求频率仍需调研，不从产品名称推断。

模型上下文入口可从 `packages/context/tool-castudio/` 查起，原生自动优化执行器可从 `packages/client/ui-castudio/` 查起。检索工具注册和实际服务调用，确认名称和可用模式；不能仅凭 UI 按钮判断 Agent 可以调用。

## 场景初始化

- `Coserve_rollout/src/cli.ts`：任务加载、启动参数和模式选择。检查是否已有场景参数，以及任务字段是否向下传递。
- `Coserve_rollout/run.py`：现有TS入口的参数转发；新增参数沿用该路径。
- `Coserve_rollout/src/runtime/shared-host.ts`：批次共用的原生 Web host 与 CAStudio 服务，持有它们的生命周期。
- `Coserve_rollout/src/runtime/rollout-plugin.ts`：配置schema、BatchConfig、项目准备、会话和sample各执行分支，承接准备屏障及共同取证评分。
- `Coserve_rollout/src/runtime/studio-worker.ts`：每次运行的独立后端、数据目录和解释器配置准备。
- `Coserve_rollout/README.md`：运行入口、配置、检查模式、数据位置和验收说明；文档中的说明不等于本次环境已经通过检查。
- `castudio/server/app.ts`：项目、文件、构建、发布、热工况与求解接口。
- `castudio/server/storage.ts`、`history.ts`、`builds.ts`：项目存储、历史与构建关联。准备基准时保留真实关联记录。

已有独立项目机制可以承接场景初始化，但不能直接宣称已支持场景 ID。必须核对参数解析、准备入口和“就绪后才发消息”的实际实现。

核对当前任务归一化和配置schema是否保留新增字段；仅在src/cli.ts读到字段仍可能在下游丢失。原生appReady只说明服务启动，不是场景就绪。普通、user-agent和interactive分支都要到共同收尾，不能只在普通turns循环后评分。独立host销毁后端之前完成后台工作收束与取证。

## 热分析与自动优化

核对 `castudio/server/thermal.ts`、`thermal-editor.ts`、`optimization.ts`、`optimization-core.ts` 和 `castudio/shared/optimization.ts`。

核对本 skill 编写时的实现，内置自动优化依赖 Gmsh 可编辑源码、匹配的成功构建与发布 STEP、未过期的成功热仿真、真实 CUDA 求解结果，以及宿主中的自动优化执行器。只放一个 STEP 文件或只配好 CPU 热求解器，不足以启动这一工作流。未来版本变化时以实际实现为准。

热分析主要是固体导热配合给定对流、辐射和热源条件。不能把它当作 CFD 风场求解。优化中更改鳍片几何并冻结换热系数，也不能据此声称完成真实风道优化。

尝试上限、质量比例、显著改善阈值、停滞停止和复核网格参数从实际策略读取，不能把示例数值固定成所有任务的要求。比较温度指标时核对具体定义；例如稳态最高温度与整个瞬态过程峰值不能混用。

没有最佳候选时可能只有基准细网格复算；存在最佳候选时才有成对复核。验收不应要求一个合法的无改善结束也必须存在候选复核记录。

完整交付能力查看 `castudio/server/delivery.ts`、`delivery-report.ts` 与产品说明。优先复用真实交付清单和结果，避免另造一套与现有产物不一致的字段。

优化可能创建关联的派生项目，证据采集要沿原生关联覆盖它们。assistant回合结束不代表优化执行器或求解器已结束。温度原始场、单位和时间含义从实际输出定义确认，不把显示用表面数据自动当作完整体场。

## 结构分析与几何检查

结构入口查看 `castudio/server/structural.ts`、`cylinder-objects.ts` 与 `resources/parametric/`、结构仿真资源。核对本 skill 编写时，集成结构流程针对固定构件集合的加筋圆柱壳理想化；不能自动扩展为任意导入零件的通用 FEA。

几何检查和差异比较从 `castudio/server/cad-inspections.ts`、`measurements.ts` 查起。使用实际实体运算检查体积、包围盒、质量和增加或去除的材料。截图可作为附加交付，不单独证明尺寸或差异正确。

## 适用任务的初始状态

| 任务目标 | 场景准备 | 留给 Agent 的工作 |
| --- | --- | --- |
| 从零设计零件 | 空项目和 CAD 运行环境 | 建模、检查和导出 |
| 电路板外壳适配 | 版本化 PCB STEP 和附件信息 | 导入核对、询问必要缺项、设计外壳 |
| 供应商改版核对 | 两版 STEP；实际修改清单仅评测侧持有 | 差异计算与结果交付 |
| 新建模型并热分析 | 热求解环境和题目要求的输入数据 | 建模、工况设置、求解和结论 |
| 已有散热器优化 | 可编辑模型、构建历史、固定工况和成功基准 | 调用内置优化并交付最终推荐 |
| 从零设计再优化 | CAD、CUDA 和优化执行器 | 基准设计与计算、优化、复核和交付 |
| 加筋圆柱分析 | 指定版本圆柱对象及结构求解环境 | 题目要求的参数修改、分析、比较和交付 |

上述分类用于确定准备责任，不要求每个分类只对应一个场景。场景与任务数量没有一一对应关系。
