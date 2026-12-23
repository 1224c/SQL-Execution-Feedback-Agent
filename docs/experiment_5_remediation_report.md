# 实验五定向修复与重新验收

论文《基于执行反馈的多条 SQL 任务编排研究》

| 验收对象 | 结论 |
| --- | --- |
| **实验五基础系统** | **PASS**。三个 P1 已关闭。251 项测试全部通过，含 44 项隔离 MySQL 测试。实验一至四回归、实验五 Mock 与静态基准均通过。 |
| **真实 LLM** | **NOT_VERIFIED**。DeepSeek 已在本地配置。默认环境的请求未返回可用响应或 Token 计量，外网运行的自动审批两次超时。 |

实验五现可作为固定 DAG、反馈闭环和检查点评价机制的基线。论文若要将真实多智能体语义判断作为实验六的正式对照，仍需在可连通环境执行有预算的真实服务专项。

## 1. 版本与修复前证据

分支 experiment/multi-agent-orchestration，修复前 HEAD ec349618ae624d9de00573425a58959d6f6d030b。修复保存在该分支当前工作区。实验四冻结标签继续指向 26e2819a1ac63a4342b13b38627f749049691734。实验三、四、五原验收报告和原始日志均保留。正式数据库未用于任何测试。

修复前重新运行历史 audit.py。真实 MySQL 让结果 ID 从 1 改成 2，二者均完成并获得 SUPPORTED。删除验核、批准、模型和产物等数据后的副本仍获 PASS。原 Contract 将 column_types 判为未知字段并拒绝。 [修复前重跑](../logs/experiment_5/remediation-ec34961/baseline.txt) · [原验收](experiment_5_validation_report.md)

## 2. 缺陷闭环

| 问题 | 修复前 | 修复方式 | 实际测试证据 | 当前状态 |
| --- | --- | --- | --- | --- |
| P1-01 目标完成误报 | 原生结果为 2 仍完成；形状正确被当成目标证据 | 添加有限值约束和证据状态。SQL、契约与整体目标分别记录。全局 FINISH 要求有效确定性目标证据、必要检查点获准及最终语义意见 | 同一请求、SQL、DAG 和模型配置，隔离库从 ID 1 到 2。真库第一轮 A/B 均接收，第二轮只接收 A，分别 COMPLETED / SUPPORTED 与 PAUSED_FOR_REPLAN / VIOLATED。强制模型提早 FINISH 被拒绝，变成 NEED_CLARIFICATION，B 仍零提交 | **关闭** |
| P1-02 评价假通过 | 缺模型、批准、事实及产物，或拒绝冒充批准仍通过 | 独立审核推导每轮必须存在的证据，配对模型请求响应、事实版本、验证、裁决、产物谱系和实际 SQL 提交时间。沿传递依赖检查所有先决检查点 | 正常且有两个检查点的真实 MySQL 工作流通过。18 种单独删改全部被拒，包含移除完整检查点、迟审批、拒绝冒充获准、伪造目标和跨轮引用。叠加删除验证及其他证据的旧反例也被拒。 [组合反例](../logs/experiment_5/remediation-ec34961/verified-final/composite-audit.txt) | **关闭** |
| P1-03 显式列类型缺失 | 只知道标量能否绑定 | 可选列类型及可空契约，与驱动原生值严格比较。全 NULL、空结果不足以证明实际类型。截断前缀可证明已观测违反 | 单测覆盖 integer、decimal、float、boolean、string、date、datetime 及混合值。真库验证 Decimal、date、datetime 表示，TRUE 在 PyMySQL 表现为 int，因此不通过严格 boolean 契约 | **关闭** |
| P2 状态与审计 | 快照版本与消息序号混用，关键记录无法独立关联 | 事实版本独立推进。消息序号与事实快照版本分开。模型请求/响应、调用和裁决使用可校验的 ID。共享日志保留结构化判断、规则理由、拒绝原因与模型理由摘要哈希 | Mock/Static 各 39 次的消息、调用与数据库轨迹独立对账；篡改测试通过 | 已修复 |
| P2 指标与暂停范围 | Agent 完成率及节点分母不明确，建议范围易与全局暂停混淆 | 指标分开统计；检查点动作逐项对照。暂停记录建议任务、未入场任务、当时在途任务及保留产物 | 正常与暂停的 benchmark CSV/JSON、真库并行后继和归档日志 | 已修复 |

业务约束是输入的一部分，独立参考 SQL 与期望答案仍在评价层。仅显式开启 disclose_numeric_scalar 时，模型才可见约束关联且完整的单行数值。所有 SQL 字符串、原始行与实际字符串值继续留在执行层。已有真实 SQL 输出含指令性文本的保护和 Mock 测试继续通过。跨进程产物持久化不在本阶段。

主要实现涉及 [契约](../app/multi_agent/contracts.py)、[结构](../app/multi_agent/schemas.py)、[Verifier](../app/multi_agent/roles.py)、[裁决](../app/multi_agent/orchestrator.py)、[共享状态](../app/multi_agent/shared_state.py)、[模型会话](../app/multi_agent/llm_client.py)、[独立证据审核](../app/evaluation/agent_audit.py) 和 [评价](../app/evaluation/agent_orchestration_experiment.py)。四角色、两个调度器、SQL 安全、参数绑定、查询生命周期和执行器原实现保留。测试只对需要确认完成的旧测试夹具补充外部明确约束，继续检查原成功断言、输入隔离与 SQL 审计。原报告及原反例脚本保持。

## 3. 回归结果

Windows x64，Python 3.13.9，pytest 9.2.0，MySQL 8.0.31，现有虚拟环境。所有集成 SQL 写入、表锁和连接故障仅用于项目启动的独立实例。

| 执行项 | 实际结果 | 证据 |
| --- | --- | --- |
| 全量 pytest | **251 通过、0 失败、0 跳过，44 项真实 MySQL** | [全量及专项终端](../logs/experiment_5/remediation-ec34961/verified-final/full_pytest_verified.txt) |
| 实验一，三轮 | 30/30 | [终端](../logs/experiment_5/remediation-ec34961/feedback.txt) |
| 实验二，三轮 | 42/42 | [终端](../logs/experiment_5/remediation-ec34961/decision.txt) |
| 实验三，三轮 | 54/54，默认串行峰值 1 | [终端](../logs/experiment_5/remediation-ec34961/workflow.txt) |
| 实验四，串行三轮 | 54/54 | [终端](../logs/experiment_5/remediation-ec34961/serial.txt) |
| 实验四，1/2/4/8 槽各三轮 | 各 108/108、各 54/54 对一致。基准实测峰值 1/2/3/3 | [1 槽](../logs/experiment_5/remediation-ec34961/parallel-1.txt) · [2 槽](../logs/experiment_5/remediation-ec34961/parallel-2.txt) · [4 槽](../logs/experiment_5/remediation-ec34961/parallel-4.txt) · [8 槽](../logs/experiment_5/remediation-ec34961/parallel-8.txt) |
| 实验五 Mock，三轮 | 39/39；检查点 27/27；协作证据完整 39/39；错误继续 0/30 | [终端](../logs/experiment_5/remediation-ec34961/verified-final/e5_verified_mock.txt) · [汇总](../logs/experiment_5/c63cfcd2-787a-4132-878f-293da015935e/experiment_summary.json) |
| 实验五 Static，三轮 | 39/39；SQL 全成功 30/39；LLM 调用 0 | [终端](../logs/experiment_5/remediation-ec34961/verified-final/e5_verified_static.txt) · [汇总](../logs/experiment_5/6f72f1a1-11fc-4201-b1bf-18751e4eb98d/experiment_summary.json) |
| 独立对账 | 78 个实验五工作流及实验一至四的日志一致。发送前超时、已发送超时、编码和写出状态不明重新与真实服务器记录核对 | [Agent 对账](../logs/experiment_5/remediation-ec34961/verified-final/agent-reconcile.txt) · [全套对账](../logs/experiment_5/remediation-ec34961/verified-final/independent-reconcile.txt) |

Mock 模式 SQL 工作流全成功 24/39，Agent 完成 6/39。目标 SUPPORTED 为 6/39，VIOLATED 为 3/39，UNKNOWN 为 30/39。24 个可独立核对 SQL 的运行中参考均一致。六个原仅凭正确 SQL 结果就声称完成的案例定义，三轮共 18 次，现在保持目标 UNKNOWN 并请求澄清。两个明确业务目标案例在满足约束时可完成。检查点触发的正确暂停依然可作为功能案例通过。基准修订保留旧 SQL 和参考语义，并依据新的分层协议记录期望行动。 [协议](experiment_5_protocol.md)

## 4. 真实模型尝试与预算

DeepSeek 配置保存在 Git 忽略的本地 .env，模型为 deepseek-flash，使用官方 API 地址。专项仅使用独立演示库和获得披露许可的合成数值。当前脚本有全局 14 次尝试上限、单次 512 个输出 Token 上限、SDK 零重试，遇到传输超时或不可用即停止。单轮控制器最多 5 次模型调用、4 个控制轮次。预算控制与解析路径见 [专项](../scripts/validate_agent_real.py) 和 [DeepSeek API 文档](https://api-docs.deepseek.com/api/create-chat-completion/)。

默认环境的早期运行两次尝试均为 Planner 超时，无目标 SQL 提交、无模型响应、无 Token 返回。之后以无认证请求确认默认环境无法解析 api.deepseek.com。两次请求在允许网络访问的环境运行，均在进程启动前因自动审批超时被拒。未重复启动真实基准批次。共享归档中未找到配置的凭据字符串。成功请求数和费用只有供应商账单才能确认，本地不把请求超时推断成零计费。 [真实请求日志](../logs/experiment_5/remediation-ec34961/real.txt)

## 5. 复现命令

```powershell
$py = '.venv/Scripts/python.exe'
$env:PYTHONUTF8 = '1'
$ev = 'logs/experiment_5/remediation-ec34961'
& $py scripts/pytest_isolated_mysql.py -v -s
foreach ($module in 'feedback_experiment','decision_experiment','workflow_experiment') {
    & $py -m "app.evaluation.$module" --repetitions 3
}
& $py -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3
foreach ($workers in 1,2,4,8) {
    & $py -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers $workers --repetitions 3
}
foreach ($mode in 'mock','static') {
    & $py -m app.evaluation.agent_orchestration_experiment --mode $mode --repetitions 3
}
& $py scripts/reconcile_agent_orchestration.py "$ev/verified-final"
& $py "$ev/reconcile.py"
& $py scripts/validate_agent_real.py logs/experiment_5/real-small-sample
```

## 6. 实验六基线边界

三个 P1 均有修复前复现和修复后证据。运行时继续使用同步检查点、全局停止新入场及原查询生命周期。原生值在本轮结果中保留，模型决策只使用最小必要证据。当前目标正确性以显式业务条件和独立参考的覆盖范围为准。固定 DAG 的基础系统、反馈研究和评价机制可复用。真实 DeepSeek 的语义判断、输出一致性和实际 Token 计量仍待服务连通后验收。
