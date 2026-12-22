# 实验五 · 多智能体 SQL 编排架构

编排层接收一个 `AgentWorkflow`，由现有 `Workflow`、整体目标、检查点 ID 和可选任务契约组成。`Workflow` 中的 SQL、绑定和依赖来自外部，初始计划版本固定为 1。标准答案和参考查询由实验评价器保管。

```mermaid
flowchart TD
    Request[外部 SQL DAG 与任务目标] --> Control[编排控制器]
    Control <--> Planner[Planner · 计划评估与调整建议]
    Control --> Executor[Executor · 一次性执行许可]
    Executor --> Engine[既有 WorkflowExecutor 与 SQLExecutor]
    Engine --> Mysql[(MySQL)]
    Engine --> Facts[共享状态 · 真实节点终态与产物]
    Facts --> Check{显式检查点}
    Check --> Review[Verifier · 程序契约及语义判断]
    Review --> Decision[Orchestrator · 提议行动与控制器裁决]
    Decision -->|继续| Engine
    Decision -->|暂停并收尾| Control
```

| 角色 | 实现 | 输入与输出 |
| --- | --- | --- |
| PlannerAgent | Mock 或真实 LLM | 依据目标、描述、依赖、产物契约和绑定来源评估固定计划，输出任务不确定性和后续观察建议。重规划请求仅可引用受影响的待执行后继和本轮可复用产物 |
| ExecutorAgent | 确定性 | 按本轮一次性许可调用 `WorkflowExecutor`。执行器保存原生结果，通过同一条执行路径产生阶段、来源、错误码、I/O 证据、计时及绑定来源 |
| VerifierAgent | 确定性规则及 Mock 或真实 LLM | 程序验证 SQL 成功、列、行数、完整性和下游标量条件。模型评估已披露证据是否支持任务目标与剩余计划，证据不足可报 `UNKNOWN` |
| OrchestratorAgent | Mock 或真实 LLM 提议，程序授权 | 启动规划和执行，派发验证，按状态、证据和阶段裁决有限动作。`FINISH` 只在必需节点均成功并通过最终目标验证后可用 |

## 检查点与调用顺序

`WorkflowExecutor.run` 接受可选观察者。协调线程提交节点的终态和结果后，同步调用观察者，再释放后继。普通节点记录事实并返回。关键节点先执行确定性验证，再请求语义审查和行动提议，最后由控制器裁决。`CONTINUE_EXECUTION` 释放后继。暂停会关闭工作流的新 SQL 入场，已提交并行任务完成原有查询生命周期及容量收尾，再回报终态与产物。串行和并行仍使用原调度器。既有不带观察者的入口保持默认串行。执行层用 `PAUSED` 标记未完成的合法执行前缀，节点仍使用原六态。

控制器决定何时发送 `REQUEST_VERIFICATION`。模型动作没有 SQL、参数、工具选择和任意执行入口。提前 `FINISH`、规则冲突时要求继续、超范围任务或证据引用均会被拒绝。模型超时、输出错误或预算耗尽会记录编排诊断。收到已证实的执行失败时保留 SQL 失败来源。其他缺少可用判断的场景进入 `NEED_CLARIFICATION`。已接受的重规划请求进入 `PAUSED_FOR_REPLAN`，规划输出再次校验，失败时继续暂停并记录原因。

## 状态、产物与消息

- 每轮建立独立 `SharedWorkflowState`，保存原图、六态节点、执行事实、产物摘要和验证消息。控制器独占变更权限。Planner、Verifier、Orchestrator 模型只收到拷贝的 JSON 视图。
- 反馈和产物 ID 带运行 ID 与序号。上下文保存计划版本、绑定来源、字段、行数、类型与截断状态。SQL 行和值存于进程内既有结果对象，模型视图省略原始结果、SQL 文本、参数值、连接配置和驱动错误文本。符合确定性契约的本轮产物可出现在重规划复用建议中。
- 消息同步记录发送者、接收者、任务、依据、状态版本、UTC 时间和单调时刻。共享 JSONL 保存结构化动作、规则原因、证据、方案类型与受影响节点。重规划自由文本只通过本地运行结果提供，日志省略该自由文本。
- 模型接收研究目标、任务描述和必要的结构化元数据。输入被标明为数据，SQL 和结果文本不进入模型提示词。模型输出无法改变 DAG，也无法越过数据库安全校验或直接执行工具。

## 模式、模型和边界

`static` 运行原调度流程并记录结果，无模型或模型检查点。`mock` 与 `real` 通过同一个模型入口、严格输出模式和动作控制器。Mock 根据通用契约和现场反馈给出固定逻辑的判断。真实模式复用现有 OpenAI 兼容客户端，配置 `LLM_API_KEY`、`LLM_MODEL`、可选 `LLM_BASE_URL`、`LLM_TIMEOUT` 和 `LLM_TEMPERATURE`，并安装 `repair` 可选依赖。默认每运行最多 24 次模型调用、12 个控制轮次。轮次分别用于初始计划、检查点审查、最终审查和重规划建议。Token 以服务商返回为准。

当前检查点审查在协调线程同步进行。模型耗时计入总耗时。方案调整仅以建议保存，执行前缀尚不能恢复为新一轮同图状态。自动改图、SQL 生成与修正、重试、分布式调度和工作流一致性快照属于其他实验范围。 [实验四调度架构](scheduling_architecture.md)
