# 实验五 · 基于执行反馈的基础多智能体 SQL 任务编排

## 一、本次实验完成情况

在 `experiment/multi-agent-orchestration` 分支实现四个协作角色、共享状态、可审计的受控执行、显式反馈检查点和仅保存建议的暂停。开发从实验四冻结提交 `26e2819a1ac63a4342b13b38627f749049691734` 开始，验收针对其上的本地工作树。本文列出的原始日志路径和两份历史验收报告均对应本地工作区。

## 二、系统架构与目录变化

| 路径 | 内容 |
| --- | --- |
| `app/multi_agent/` | 结构化输出、协作角色、模型会话、运行状态、受控工具与日志 |
| `app/workflow/` | 可选节点观察者、协调线程检查点、暂停入场与并行在途收尾 |
| `app/evaluation/agent_orchestration_experiment.py` | 隔离 MySQL 基准、独立参考查询、验收指标与证据输出 |
| `data/agent_workflow_benchmark.json` | 12 个代表案例，数据变更案例含两个版本 |
| `tests/test_agent_orchestration.py`、`tests/test_mysql_remediation.py` | 结构化输出、权限、状态隔离、检查点与真实 MySQL 复验 |
| `scripts/reconcile_agent_orchestration.py` | 独立从终端、CSV、JSONL 和 MySQL 样本复核 |

## 三、四类角色的具体实现

Planner 使用任务目标、描述、绑定来源及前序证据提出计划观察点和后续调整建议。Executor 获得单次运行许可后调用现有工作流，保存执行事实及产物。Verifier 用程序校验实测列、行数、截断和标量契约，再请求模型判断语义适用性。Orchestrator 协调检查点、校验提议并记录实际行动。 [多智能体架构](multi_agent_architecture.md)

## 四、模型与确定性工具的职责

真实模式的 Planner、Verifier 和 Orchestrator 共用 OpenAI 兼容客户端，并分别使用角色提示词和结构化协议。Mock 使用同一接口，按现场状态和契约生成输出。Executor、SQLExecutor、参数解析、调度、查询生命周期与裁决均由确定性代码负责。两种编排模式的 SQL 修复和重试均关闭。模型输出无执行工具入口。

## 五、共享状态与通信

各轮用独立运行 ID 构造状态与单调事件序列。共享状态登记任务反馈、产物摘要、依赖与绑定谱系。模型读取拷贝的 JSON 视图。消息关联角色、上下文版本与本轮证据。共享日志保存结构化消息、提议和控制器裁决，默认省略数据库原始行、参数值、SQL、驱动错误正文和方案自由文本。并发隔离测试核对产物、反馈、消息、模型调用次数均按运行区分。

## 六、完整执行流程

验证输入 DAG 后请求 Planner，授权 Executor 按原调度策略运行。节点完结时同步发布状态与结果。普通节点继续调度，检查点先核验契约并请求语义检查，控制器随后校验行动。完成之前再次审查整体目标。停止时记录原因和保留产物，已提交的任务完成安全收尾。

## 七、执行反馈怎样改变后续任务

E5-08 每轮使用相同的外部请求哈希。隔离库只有一个工程部门时，A 返回 1 行，控制器允许 B 执行，员工计数与独立参考一致。给另一个部门设置同样的名称后，A 的 SQL 仍成功，但返回 2 行。确定性验证发现唯一标量冲突，编排提出重规划建议。B 在变更版中零调用。MySQL 专项按标记查询的接收顺序为 `[A, B, A]`。两种数据版的全部三个配对重复都从独立日志核对通过。

并行测试用两个独立根及 Event 重现暂停。一个不受依赖约束的任务已在途，完成后成功保留产物。尚未入场的根和受检查点约束的后继均无调用。真实 MySQL 另用表锁观察到两个 Agent 工作流目标查询在不同会话同时在途。 [真实 MySQL 专项全量日志](../logs/experiment_5/acceptance/full_pytest_verified.txt)

## 八、测试案例与实际结果

| 指标 | Mock 与真实 MySQL | 静态与真实 MySQL |
| --- | ---: | ---: |
| 预设场景通过 | 39/39 | 39/39 |
| 全部 SQL 节点成功 | 24/39 | 30/39 |
| 独立参考支持目标完成 | 24/39 | 30/39 |
| 依赖合规 | 39/39 | 39/39 |
| 检查点合规 | 27/27 | 不适用 |
| 绑定断言 | 21/21 | 21/21 |
| 行动匹配 | 39/39 | 不适用 |
| 行动合法 | 48/54 | 不适用 |
| 正确继续 | 15/15 | 不适用 |
| 正确暂停 | 12/12 | 不适用 |
| 错误暂停 / 漏暂停 | 0/27 · 0/12 | 不适用 |
| 违规入场 | 0 | 0 |
| 执行器调用 / 目标提交 | 69 / 69 | 75 / 75 |
| 模型调用 / 控制轮次 | 153 / 99 | 0 / 0 |
| Token | Mock 无服务商返回 | 不适用 |

合法率分母含 3 次故意提前完成和 3 次非法 JSON，均触发安全拒绝。静态模式在两组模型故障注入场景里走原执行路径，因此多完成 6 次工作流。两种模式的成功率反映不同控制语义，当前基准用于功能验证。按实际单次验收汇总，Mock 模型计时约 96 毫秒，Agent 总耗时约 2.72 秒。静态 Agent 总耗时约 2.56 秒。空结果允许继续，多行唯一标量冲突暂停。模型错误、伪造证据、提前完成、轮次和调用预算、非法计划任务 ID 也有专项断言。 [Mock 日志](../logs/experiment_5/87496060-a15c-4817-82dc-93111e66066b/experiment_summary.json) · [静态日志](../logs/experiment_5/3b4c3505-e6c5-4591-adf6-6727fdbe49fa/experiment_summary.json) · [独立对账](../logs/experiment_5/acceptance/e5-reconcile.txt)

## 九、实验一至四兼容性

全量隔离 pytest 最终 **201 通过、0 失败、0 跳过**。首次全量中 CLI 文件日志测试失败，缩短 Windows 测试输出目录后通过。实验一至三各运行三轮，分别 30/30、42/42、54/54。实验四串行 54/54，1/2/4/8 并行分别 108/108，各有 54/54 配对一致。既有 MySQL 超时迟发、已发取消、独立会话、容量未确认、提交计量和依赖逆序回归，以及 60 轮混合 DAG 测试继续通过。 [全量日志](../logs/experiment_5/acceptance/full_pytest_verified.txt) · [实验一至四对账](../logs/experiment_5/acceptance/legacy-reconcile.txt)

## 十、真实 MySQL 与真实 LLM 证据

可复验环境为 Windows、Python 3.13.9、pytest 9.2.0 和 MySQL 8.0.31。pytest 和基准用独立数据目录、随机端口与临时账户。实验真实数据库证据涵盖结果变化、依赖、参数回读、失败反馈和并行重叠。真实 LLM SDK 已安装。已检查的工作区缺少 API Key 和模型名，真实命令返回配置错误并退出 2，未向外部模型发送请求。Mock 结果只作为机制证据。 [真实模型命令输出](../logs/experiment_5/acceptance/e5_real.txt)

## 十一、限制

当前运行内的验证同步由协调线程处理。全局暂停会保留已经入场的查询，再停止本轮。非检查点节点会保存确定性契约判断，参数仍逐值按原解析器检查，整体目标在最终阶段审查。共享证据提供字段、行数和类型，复杂目标往往需要额外可披露证据。只保存方案建议，动态改图、持久化恢复、跨运行产物复用、自动修正和性能改进留待独立研究。

## 十二、复验命令

在仓库根目录执行。以下 PowerShell 命令对应本轮验收使用的本机解释器与隔离 MySQL。

```powershell
$env:PATH = 'D:\mysql\mysql-8.0.31-winx64\bin;' + $env:PATH
$env:PYTHONUTF8 = '1'
$python = '.venv/Scripts/python.exe'
& $python scripts/pytest_isolated_mysql.py -v -s
& $python -m app.evaluation.agent_orchestration_experiment --mode mock --repetitions 3
& $python -m app.evaluation.agent_orchestration_experiment --mode static --repetitions 3
& $python -m app.evaluation.agent_orchestration_experiment --mode real --case-id E5-08 --repetitions 3
foreach ($module in @('feedback_experiment', 'decision_experiment', 'workflow_experiment')) {
    & $python -m "app.evaluation.$module" --repetitions 3
}
& $python -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3
foreach ($workers in @(1, 2, 4, 8)) {
    & $python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers $workers --repetitions 3
}
& $python scripts/reconcile_agent_orchestration.py logs/experiment_5/acceptance
& $python scripts/reconcile_static_scheduling.py logs/experiment_5/acceptance --pytest-log full_pytest_verified.txt
```

Git 版本、配置、调度策略、实际 argv、Python、MySQL 和哈希随案例集合落盘。实验五数据哈希为 `55f9e0a189983144b82d413418ab25c901be6d6d41afed9bc63fda9a92b3a68a`，数据库初始化哈希为 `7e92e07b328993654c47a93b29566ed410547db3152128c3e29743bd4dee5a01`。单次运行入口和配置详见 [README](../README.md)，指标和案例见 [实验五协议](experiment_5_protocol.md)。

## 十三、本阶段验收结论

**CONDITIONAL PASS。** 基础多智能体协作、共享状态、工具约束、真正的 MySQL 执行反馈闭环和既有实验回归均已通过。真实模型模式已实现并完成配置缺失路径检查，仍待具备配置后的服务商调用、结构化协作和 Token 计量小样本验收。
