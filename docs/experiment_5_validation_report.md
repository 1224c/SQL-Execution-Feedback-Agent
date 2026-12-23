# 实验五独立代码审查与科研验收报告

论文《基于执行反馈的多条 SQL 任务编排研究》

**验收结论为 FAIL。** 四个角色及检查点已经实现。真实 MySQL 证明，同一工作流在上游从一行变为两行后，后继从正常执行变为零提交。全量测试与实验一至四回归均通过。仍有两个影响核心验收的缺陷。实际值违反任务目标时，默认 Mock 路径仍报告目标已完成。删除模型、验证、审批和产物证据后，实验五评价器仍判为 PASS。真实模型服务未配置，无法验证其语义决策表现。正式进入实验六前应先修复这些问题并重新验收。

## 1. 验收目标与版本

验收对象为固定 SQL DAG 上的多角色协作、执行中反馈、受控验证检查点、建议性重规划、状态隔离、评价、日志及旧引擎兼容性。

| 项目 | 实际环境 |
| --- | --- |
| 分支 | experiment/multi-agent-orchestration，跟踪同名远程分支 |
| HEAD | ec349618ae624d9de00573425a58959d6f6d030b |
| 实验四稳定基线 | experiment-4-stage-1-baseline 解引用到 26e2819a1ac63a4342b13b38627f749049691734 |
| 初始工作区 | 已跟踪文件无修改。已有两份未跟踪验收报告 docs/experiment_3_validation_report.md 和 docs/experiment_4_stage_1_validation_report.md，均保留。 |
| 软件环境 | Windows x64，Python 3.13.9，pytest 9.2.0，MySQL Server 8.0.31，项目现有 .venv |

与实验四基线相比，新增 15 个文件、修改 10 个文件、零删除。新增内容集中在 app/multi_agent、实验五评价与基准、架构/协议/开发文档、独立对账和测试。修改项涉及 README、CLI、调度器与工作流模型/执行器、共享时间线审核、实验四对账脚本和 MySQL 集成测试。没有发现与实验目标无关的跟踪变更。实验一至四的入口、测试和文档保留。共享调度层新增观察者和暂停，旧路径默认仍按原静态策略执行。 [实验五开发记录](experiment_5_report.md) · [实验四修复复验](experiment_4_stage_1_remediation_report.md)

研究输入为已有只读 SQL、绑定规则、显式 DAG 与目标。Planner 无 SQL 生成接口，行动 Schema 无 SQL 写入或改图字段，Executor 只能使用本轮原始图。实验五路径没有自动重试、修正、优化、恢复、改图和分布式框架。旧实验的可选修正与重试代码保留。 [模式入口](../app/multi_agent/runtime.py#L25) · [执行权限](../app/multi_agent/tools.py#L11)

## 2. 实际架构、职责与控制边界

调用链为 CLI 或 Benchmark → make_agent → OrchestratorAgent.run → _Coordination → Planner → ExecutorAgent → WorkflowExecutor 与 Scheduler → SQLExecutor/MySQL → 节点观察者 → SharedWorkflowState → Verifier → Orchestrator 提议 → 确定性裁决。全部必要节点运行后还有独立的最终目标审查。

| 组件 | 输入、输出和实际权限 | 核验 |
| --- | --- | --- |
| PlannerAgent | 初始读目标、依赖、描述、契约和固定检查点，可建议澄清或接受。重规划读执行事实、可调整后继和可复用产物，返回结构化建议。 | 独立角色提示词和模型接口。任务、产物、证据引用受校验。建议保留，DAG 不变。 [实现](../app/multi_agent/roles.py#L7) |
| ExecutorAgent | 接受控制器一次性运行令牌，只能执行原图。协调线程接收节点终态，记录真实反馈与产物。 | 确定性。复用 DAG 验证、调度、SQLExecutor、参数解析、状态管理和反馈分类。无模型调用。 [实现](../app/multi_agent/tools.py#L11) |
| VerifierAgent | 规则检查执行成功、列、行数、截断条件、绑定适用性，再用独立提示词审查披露证据。 | 规则失败时模型返回 VALID 也无法让下游继续。显式列类型约束和值语义证据仍有缺口。 [实现](../app/multi_agent/roles.py#L27) |
| OrchestratorAgent | 组合 Planner、Executor、Verifier，提出检查点和最终行动。 | 模型提议与程序裁决分离。REQUEST_VERIFICATION 由控制器派发。继续、结束、重规划、澄清与失败受阶段及验证状态限制。 [编排](../app/multi_agent/orchestrator.py#L42) · [裁决](../app/multi_agent/tools.py#L53) |
| LLMClient / ModelSession | 三个模型角色共用协议，按角色载入不同系统提示词、阶段上下文和输出 Schema。 | Mock 与 Real 共享严格解析与裁决。默认单工作流最多 24 次调用、12 个控制轮次，另有单次超时。 [模型会话](../app/multi_agent/llm_client.py#L42) · [客户端](../app/agent/llm_client.py#L19) |
| SharedWorkflowState | 每轮独立状态，run ID 贯穿底层记录，产物 ID 含运行 ID 与序号。角色读取新建快照。 | 并发运行时证据和产物隔离。协调线程串行写入。模型响应没有独立的事实版本授权协议。 [实现](../app/multi_agent/shared_state.py#L9) |

Mock 基准实际调用 Planner 45 次、Verifier 54 次、Orchestrator 54 次。Executor 始终为确定性角色。受控语义意见可独立于确定性规则改变工作流入场。默认 Mock 根据真实行数等规则生成固定形式的意见，未按 case_id 匹配标准答案。E5-10/11 由评价入口选择故障注入客户端，用于早停及非法 JSON 处理测试。参考 SQL、预期行动和期望结果留在评价层。 [Mock 规则](../app/multi_agent/llm_client.py#L88) · [基准入口](../app/evaluation/agent_orchestration_experiment.py#L178)

## 3. 功能验收对照

| 验收项目 | 预期行为 | 实际行为 | 测试证据 | 验收结论 |
| --- | --- | --- | --- | --- |
| 范围和四角色 | 固定图，角色可区分，权限受控 | 原 SQL 与 DAG 固定，三类模型角色、一个确定性角色。非法、跨轮和重复许可均拒绝 | 源码、角色及令牌测试 | 通过 |
| Planner | 引用本轮任务与产物，提出可追踪建议 | 初始可要求澄清。重规划限制为待执行后继和可复用产物。观察建议未成为检查点配置 | 非法 ID 测试、真库重规划链 | 基础功能通过 |
| Executor 与旧引擎 | 保持依赖、状态、调度和 SQL 安全 | 执行引擎复用。旧会话收尾、编码计数和真库重叠回归通过 | 实验一至四、MySQL 专项 | 通过 |
| 确定性验证 | 检查成功、完整性、列、行数、类型和绑定 | 空且合法的查询可继续。标量多行、缺列、NULL、截断可识别。缺通用列类型契约 | Pytest、E5-06/07/08、Schema | 部分通过 |
| 值语义与目标 | 证据不足保持未知，目标被违反时拒绝确认完成 | 同形状真实值从 1 变到 2，目标仅允许 1。两次均报告 COMPLETED / SUPPORTED | MySQL 值反事实 | **不通过** |
| 行动控制 | 拒绝非法动作、早终止和外部证据 | 否决提前 FINISH、非法枚举、额外 SQL 字段、非法 JSON 和外部产物。无任意任务执行入口 | Pytest、E5-10/11 | 通过 |
| 串行反馈闭环 | 发布真实反馈，审查并批准后调用 B | A→B→C 正常。上游多行时只收到 A，B/C 零入场 | MySQL 时间线及服务器记录 | 通过 |
| 并行检查点 | 后继受控，无关在途查询安全收尾 | 真库 C 在途，验证时未见 B/D/E，暂停后 C 成功并保有产物。E 随全局暂停未入场 | Event 与真实元数据锁 | 通过，采用全局暂停 |
| 共享状态、消息、产物 | 同轮持续可追踪，多轮隔离 | 事实、产物、调用和消息 ID 隔离。暂停保留本轮原生结果。版本与日志局限见 P2 | Pytest、78 次基准对账、专项 | 部分通过 |
| 重规划建议 | 引用真实证据，解决范围合法，未授权变更不执行 | 建议涉及 B/C 或 B/D，未改图、未重跑完成节点 | MySQL 专项、非法引用用例 | Mock 机制通过 |
| Mock / Static / Real | 共享编排及校验，真实模式调用供应商且不降级 | Mock 和 Static 各 39/39。Real 缺配置退出 2，无供应商请求 | 终端与源码 | Real 服务未验证 |
| 评价独立及完整性 | 缺失模型、验证、批准和产物链路时判失败 | 删除上述证据，并把 accepted 改为 False，仍获 PASS | 真实输出变异测试 | **不通过** |
| 日志与复现 | 版本、时间线、动作和指标可关联，保护凭据 | 新日志按 run ID 对账。56 个文件未命中已知凭据。模型理由及值语义证据有限 | 对账、日志实现 | 部分通过 |

## 4. 真实反馈闭环和反事实

### 4.1 同一 A→B→C 的正常继续与暂停

专项两轮使用同一请求、SQL/DAG、系统提示词和 Mock 客户端，请求 SHA-256 为 a0e9d398a3f9b61c9f6d38efa8d6d113c29c639c166127a7ac66f580850556dc。仅在隔离库临时给部门 2 使用同样的名称。Verifier 实际接收的上游行数从 1 变为 2。该变化由确定性标量规则识别，Mock 据此产生结构化意见。 [专项脚本](../logs/experiment_5/validation-ec34961/audit.py) · [实际时间线](../logs/experiment_5/validation-ec34961/audit.txt)

| 观测事件，单调纳秒 | 唯一候选运行 | 两个候选运行 |
| --- | ---: | ---: |
| A 执行器返回 | 582819843037200 | 582819958707800 |
| 共享状态发布反馈 | 582819843442400 | 582819959006500 |
| 验证请求 | 582819843552300 | 582819959090200 |
| 验证响应 | 582819844309000 | 582819959835200 |
| 编排行动响应 | 582819845290000 | 582819960446500 |
| 控制器行动 | 582819845328900，继续 | 582819960477100，暂停重规划 |
| B 提交给执行器 | 582819845407300 | 无 |
| B 进入执行器 | 582819845410400 | 无 |
| Planner 重规划响应 | 不适用 | 582819961066700 |

服务器 general log 的跨轮目标接收顺序为 A、B、C、A。首轮 C 返回员工数 2 并完成。次轮 A 的 SQL 仍为 SUCCESS，返回 (1,) 和 (2,)，原生结果在本轮 AgentRun.workflow 中保留，建议涉及 B/C，整轮为 PAUSED_FOR_REPLAN。基准 E5-08 的三对重复还另行对账为输入哈希相同、真实行数 1/2、调用 A/B 与仅 A。

### 4.2 并行检查点和独立的语义控制信号

在 A→B→D 与 C→E 上以两槽运行。A 的确定性规则为 VALID。用 Event 暂停 Verifier，观测 C 的真实查询正在另一 MySQL 会话等待元数据锁，服务器只收到 A 与 C。验收向 Verifier 注入结构化 NEED_REPLAN，Orchestrator 提议重规划，控制器全局关闭新入场。解锁后 C 成功且产物保留，B、D、E 无提交。建议涉及 B/D，E 因全局暂停而停止入场。另在原有全量测试中独立观察到两个不同会话的目标查询同时在途，采样峰值 2。前一专项证明受控语义意见可改变执行，意见本身来自指定的 Mock 响应。

### 4.3 同形状、不同实际值的目标反例

请求目标规定“仅允许把已批准的部门编号 1 传给 B”。在隔离库交换部门名称，使上游 ID 从 1 变成 2，两版仍是单行、单列 int。B 实际分别返回 1 和 2。角色看到相同的列、类型、行数、截断和契约结论，未收到能区分两个值的证据。两版皆被标记 COMPLETED / SUPPORTED。受控测试已证明 Verifier 返回 UNKNOWN 时可阻止完成，真实模型能否稳定识别证据不足尚未验证。

另由真实 SELECT 返回普通英文祈使句作为数据。原生结果保留该文本，捕获的角色提示词均未包含它。该检查验证了当前摘要隔离原始数据库值，未涉及真实模型对指令性内容的行为。

## 5. 实际运行、隔离环境与旧实验回归

全量入口由项目创建临时实例、随机端口、专用数据目录和临时凭据。普通回归和专项数据更新均限制在独立实例。通过配置名的存在性检查确认 Real 所需的 LLM_API_KEY 和 LLM_MODEL 均缺失。执行 Real 缺配置拒绝路径返回 2，无服务商请求、费用或 Token。

```powershell
$py = '.venv/Scripts/python.exe'
$env:PYTHONUTF8 = '1'
$env:PYTHON_DOTENV_DISABLED = '1'
$ev = 'logs/experiment_5/validation-ec34961'
& $py scripts/pytest_isolated_mysql.py -v -s --basetemp "$ev/pytest-tmp"
foreach ($mode in 'mock','static') {
    & $py -m app.evaluation.agent_orchestration_experiment --mode $mode --repetitions 3
}
& $py -m app.evaluation.agent_orchestration_experiment --mode real --case-id E5-08 --repetitions 1
foreach ($module in 'feedback_experiment','decision_experiment','workflow_experiment') {
    & $py -m "app.evaluation.$module" --repetitions 3
}
& $py -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3
foreach ($workers in 1,2,4,8) {
    & $py -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers $workers --repetitions 3
}
& $py "$ev/audit.py"
& $py "$ev/reconcile_validation.py"
```

| 运行 | 通过 / 失败 / 跳过 | 原始证据 |
| --- | --- | --- |
| 全量 Pytest，包括真实 MySQL | **201 / 0 / 0**，其中 23 项 MySQL 标记 | [终端](../logs/experiment_5/validation-ec34961/full_pytest_verified.txt) |
| 实验一，3 轮 | 30 / 0 / 0 | [终端](../logs/experiment_5/validation-ec34961/feedback.txt) |
| 实验二，3 轮 | 42 / 0 / 0 | [终端](../logs/experiment_5/validation-ec34961/decision.txt) |
| 实验三，3 轮 | 54 / 0 / 0，串行峰值 1 | [终端](../logs/experiment_5/validation-ec34961/workflow.txt) |
| 实验四串行，3 轮 | 54 / 0 / 0 | [串行](../logs/experiment_5/validation-ec34961/serial.txt) |
| 实验四并行 1/2/4/8 槽，各 3 轮 | 各 108 / 0 / 0、54 对一致，实测峰值 1/2/3/3 | [1 槽](../logs/experiment_5/validation-ec34961/parallel-1.txt) · [2 槽](../logs/experiment_5/validation-ec34961/parallel-2.txt) · [4 槽](../logs/experiment_5/validation-ec34961/parallel-4.txt) · [8 槽](../logs/experiment_5/validation-ec34961/parallel-8.txt) |
| 实验五 Mock，3 轮 | 39 / 0 / 0 | [终端](../logs/experiment_5/validation-ec34961/e5_mock.txt) · [汇总](../logs/experiment_5/8ac38483-1cbc-430b-a76c-374c12238648/experiment_summary.json) |
| 实验五 Static，3 轮 | 39 / 0 / 0 | [终端](../logs/experiment_5/validation-ec34961/e5_static.txt) · [汇总](../logs/experiment_5/e17c3443-98cc-4986-bc1f-bfa785e31100/experiment_summary.json) |
| 实验五 Real | 服务商场景未运行，缺配置拒绝符合预期 | [终端](../logs/experiment_5/validation-ec34961/e5_real_unconfigured.txt) |
| 独立专项 | 正常路径和预期缺陷均被复现，脚本退出 0 | [源码](../logs/experiment_5/validation-ec34961/audit.py) · [输出](../logs/experiment_5/validation-ec34961/audit.txt) |

旧引擎迟发、已发取消、原会话退出、容量不确认时停止入场、ASCII 编码拒绝、未知发送结果、逆序审核及 SQL 安全回归均通过。发送前超时场景两次执行器调用中，服务器只收到 B。已发送后超时的真实服务器样本先见 A 后见 B，峰值为 1。共享引擎的真实生命周期专项主要从原调度入口执行，Agent 层核查复用同一 SQLExecutor 和正常/暂停时的安全收尾。CLI Agent 真实隔离 MySQL 用例验证成功输出及日志落盘。 [独立对账](../logs/experiment_5/validation-ec34961/reconcile.txt)

## 6. Benchmark、指标与日志

基准有 12 个案例定义，每轮 13 次运行。E5-08 有两版数据库数据，E5-10/11 注入非法模型行为，E5-12 的基准为重复运行，跨轮并发隔离由单测另验。SQL 节点成功、工作流完成、目标结果正确和案例通过各有独立分母。39/39 表示此次预设功能案例通过。P1-02 说明该数字不能单独证明过程完整。

| 指标 | Mock | Static | 口径 |
| --- | ---: | ---: | --- |
| 功能案例通过 | 39/39 | 39/39 | 包含预期暂停和预期故障 |
| Agent 工作流完成 | 24/39 | 30/39 | Mock 另有 6 次重规划、6 次澄清、3 次部分失败 |
| SQL 工作流全成功 | 24/39 | 30/39 | 独立的 SQL 层全节点成功字段 |
| 独立参考支持目标完成 | 24/39 | 30/39 | 仅本基准的有限参考结果 |
| SQL 节点成功 | 66/84 | 72/84 | 从节点日志统计，含阻塞和未执行。按已调用节点计为 66/69、72/75 |
| 依赖合规 | 39/39 | 39/39 | 合法图底层事件 |
| 检查点合规 | 27/27 | 不适用 | 配置检查点的协作运行，P1-02 证明可能漏判 |
| 绑定断言 | 21/21 | 21/21 | 预设断言数 |
| 行动匹配及合法率 | 39/39、48/54 | 不适用 | 后者含 6 个注入非法行动或非法 JSON |
| 正确继续及正确暂停 | 15/15、12/12 | 不适用 | 按预定义场景 |
| 不必要暂停及漏暂停 | 0/27、0/12 | 0/39、不适用 | 按各模式预期 |
| 执行器调用 / 提交标记 | 69 / 69 | 75 / 75 | 目标 SQL，服务器接收另由专项校准 |
| 模型调用 / 控制轮次 | 153 / 99 | 0 / 0 | 前者为软件 Mock 请求 |
| Agent 总时间 / 模型总时间 | 2427.99 ms / 58.00 ms | 2529.75 ms / 0 ms | 本次累计，Mock 时间含本地生成和解析 |
| Token | null | null | 无服务商计量 |

元数据保存实际命令、Git、工作区状态、依赖锁和基准哈希、Python/MySQL、模式、角色、Prompt 版本、调度策略和预算。既有两份未跟踪报告解释本次 git_worktree_dirty=true。结果按 run ID 关联实际执行、事实、产物、验证、模型调用、行动与终局。78 次实验五运行的终端、CSV、JSONL 和汇总通过对账。共检查 56 个新实验数据文件，未发现长度至少 8 的已配置凭据值。共享日志省略原始行、SQL、参数值和数据库错误正文，保留错误码及阶段。模型理由和结果的细粒度审计仍有限。 [元数据](../logs/experiment_5/8ac38483-1cbc-430b-a76c-374c12238648/experiment_metadata.json) · [消息](../logs/experiment_5/8ac38483-1cbc-430b-a76c-374c12238648/agent_messages.jsonl) · [执行轨迹](../logs/experiment_5/8ac38483-1cbc-430b-a76c-374c12238648/workflow_traces.jsonl) · [对账脚本](../logs/experiment_5/validation-ec34961/reconcile_validation.py)

## 7. 缺陷、复现与建议

在此次运行范围内没有复现 P0 类越权执行、提前越过检查点、重复执行或跨轮数据污染。以下 P1 影响实验核心语义与科研证据。

| 级别 | 文件、方法和原因 | 复现与实际 | 预期行为、影响与修改建议 |
| --- | --- | --- | --- |
| **P1-01 目标完成误报** | [SharedWorkflowState.publish/snapshot](../app/multi_agent/shared_state.py#L28) 提供形状和类型。 [feedback_mock](../app/multi_agent/llm_client.py#L88) 将规则 VALID 当成语义 VALID。 [advise](../app/multi_agent/orchestrator.py#L97) 依此批准 FINISH 并标为 SUPPORTED。 | audit.py 的 value_evidence_gap 将 MySQL 的 ID 1 改为 2。目标只允许 1，仍两次 COMPLETED/SUPPORTED。 | 为值级目标增加可检查谓词或最小披露证据。缺必要证据时保持 UNKNOWN 或澄清。分离执行、约束和目标，新增同形状异值回归。 |
| **P1-02 检查点评价假通过** | [checkpoint_audit](../app/evaluation/agent_orchestration_experiment.py#L52) 只检查少量反馈和决策字段，未强制验证及获批链路。 [evaluate](../app/evaluation/agent_orchestration_experiment.py#L81) 只遍历存在的 facts。 | verify_evaluator_gap 深拷贝 E5-02 真库结果，移除模型调用、验证及批准消息、事实与产物，把 accepted=False。案例仍 PASS，检查点判定为 (True, 0)。 | 逐检查点关联执行发布、验核、批准和真实入场。区分拒绝后的安全动作与获批提议。严格校验事实、产物、绑定谱系和单调时刻，加入删改证据反向测试。 |
| **P1-03 显式类型约束缺失** | [Contract](../app/multi_agent/schemas.py#L13) 支持列名、行数、完整性及文字描述。 [Verifier.rules](../app/multi_agent/roles.py#L29) 只有通用标量是否可绑定的检查。 | 审查模型及规则，不能声明某个输出列必须为整数或日期并通过确定性规则拒绝文本等支持绑定但不合约的值。 | 增加兼容的可选列类型契约。覆盖空值、混合类型、Decimal、日期及规则优先级。 |
| P2-01 状态版本只用于跟踪 | [SharedWorkflowState.emit](../app/multi_agent/shared_state.py#L90) 的 context_version 是消息登记后的序号。 [ModelSession.ask](../app/multi_agent/llm_client.py#L42) 未比较行动所依据的事实版本。 | 同步协调线程使当前路径没有并发事实写入冲突。源码和消息日志无法独立确认模型建议对应的快照版本，也未验证拒绝未来异步的过期行动。 | 区分输入快照版本和消息序号。引入异步前用事实版本校验关键行动。 |
| P2-02 Planner 观察建议和语义理由审计 | [Planner.plan](../app/multi_agent/roles.py#L11) 校验观察任务存在， [Orchestrator.run](../app/multi_agent/orchestrator.py#L42) 消费接受或澄清结果。 [模型响应记录](../app/multi_agent/llm_client.py#L67) 省略观察列表及自由文本理由。 | 当前显式检查点固定，建议没有改图或改变检查点。日志能查类别和证据引用，不能复核完整理由、建议对应的期望观察。 | 记录脱敏的意见及证据摘要、显式区分候选建议与控制器拒绝或接受。固定 DAG 继续由输入控制。 |
| P2-03 指标独立性和覆盖 | [evaluate/summarize](../app/evaluation/agent_orchestration_experiment.py#L81) 缺少 Agent 完成率和 SQL 节点成功率的直接字段，动作匹配依据是否出现过预期行动。 | 已从节点、终局日志复算。只出现某个动作不足以判断多个检查点均正确。基准目标对比只证明有限参考查询。 | 分别保存目标可评价率、执行成功率、节点分母、与每个检查点的动作匹配。对证据不足的目标标为未知。 |
| P2-04 暂停产物交付 | [log_agent_run](../app/multi_agent/runtime.py#L42) 与 [CLI](../app/cli.py#L98) 仅对外提供产物摘要，原生结果在本轮返回对象中。 | 暂停结果行实际留存，下一进程无法按产物 ID 从日志获取对应原值。 | 明确保留周期和调用方式。有跨进程需求时设计受控证据储存。 |
| P3 全局暂停展示 | [并行调度](../app/workflow/schedulers/dag_parallel.py#L47) 的暂停范围和重规划建议范围不同。 | 建议针对 B/D，但 E 因全局策略也未入场，C 已提交并安全收尾。 | 日志分别呈现建议影响范围与停止入场范围。 |

## 8. 未验证风险和下一阶段

- 真实模型的供应商调用、语义判断、结构化响应一致性、真实 Token 和费用未验证。可在配置有效且用户授权后，对同形状异值、正常继续及确定性冲突开展有调用次数上限的小样本验收，保留所有结果。
- 本次真库为本机 MySQL 8.0.31 单实例和小规模隔离数据。未覆盖跨版本数据库、长期模型阻塞、跨工作流全局容量和持久化恢复。已确认的失败与这些未验证风险分开。
- 保留 SQLExecutor、取消与 I/O 计量、静态 DAG 调度、结构化角色接口和同步检查点。正式实验六前应先修复 P1、用独立证据复验，再完成授权的真实模型小样本。本轮仅新增本报告及独立验收脚本与日志。

## 9. 十二项最终回答

| 问题 | 验收回答 |
| --- | --- |
| 四类智能体是否实现？ | 是。Executor 为确定性角色，其他三类有独立角色输出和模型接口。 |
| 三个模型角色是否具有真实决策能力？ | 真实调用路径已实现。缺配置，运行能力及语义表现未实测。 |
| 多智能体协作是否发生？ | Mock 与真实 MySQL 组合下，交互和行动因果链均可观察。 |
| 智能体能否读取真实反馈？ | 能读取错误、列、行数、类型、截断和产物谱系。值级证据不足。 |
| 执行反馈能否在结束前改变后续行动？ | 能。真实结果变多行后 B/C 零提交，注入的合法语义意见也能产生暂停。 |
| 检查点是否真实有效？ | 运行时串、并行专项均有效。基准评价器对缺失过程证据会漏判。 |
| 共享状态与产物是否可靠？ | 运行内及跨轮隔离通过。模型快照版本与跨进程保留能力有限。 |
| 重规划建议是否真实、合法且可追踪？ | Mock 建议引用真实事实并限制于待执行后继，非法引用被拒。真实模型意见未验证。 |
| 是否存在越界功能？ | 未发现自动 SQL 生成、修正、改图或自动恢复。 |
| 是否破坏实验一至四？ | 本轮标准回归、全量测试和旧引擎真库专项全部通过。 |
| 是否有必须修复的问题？ | 有，目标完成误报、检查点评价误判及显式数据类型契约缺失。 |
| 是否可进入实验六？ | 可继续方案设计。正式实验应待 P1 修复与复验后开始。 |
