# 实验三 · 多条 SQL 任务依赖与执行状态管理

## 背景与研究问题

实验一确认 SQL 执行反馈可被可靠获取，实验二验证规则行动决策。实验三检验给定依赖的多条已生成 SQL 能否按拓扑约束执行、使用前置查询的真实结果，并在失败后只阻塞受影响分支。

本阶段采用固定 DAG、单机顺序执行、每节点一次调用和固定只读演示数据。目标是验证基础机制；动态调度和故障恢复算法尚待研究。

## 输入、执行和输出

输入定义包含 `workflow_id` 与任务列表。每个任务有 `task_id`、SQL 模板、`depends_on` 和可选的 `bindings`。一个绑定声明源任务和结果列，来源须为直接依赖。Benchmark 文件在 `workflow` 对象外保存测试期望、独立参考查询及故障注入配置，只有执行定义进入 `WorkflowExecutor`。

执行前用 Kahn 算法检查 DAG。合法任务按输入位置打破拓扑并列，依次处理。所有直接依赖成功后，任务经历 `PENDING → READY → RUNNING → SUCCESS/FAILED`。有任何直接依赖失败或阻塞时经历 `PENDING → BLOCKED`。任务通过时间戳、原因和 `blocked_by` 关联失败传播。整体输出为 `SUCCESS`、`PARTIAL_FAILURE`、`FAILED` 或 `INVALID`。

参数解析使用源节点真实行集，要求未截断、恰一行且目标列唯一。NULL 和不支持的标量类型会在工作流层失败。解析成功后由驱动绑定值。评价期望支持普通 JSON 整数、布尔值和文本，以及 `{"type":"decimal","value":"12.50"}`、`{"type":"date","value":"2025-01-02"}`。比较要求类型和值同时相符。执行反馈保留原始错误码、消息、来源和阶段。共享日志保存绑定名和类型、反馈类别和原始错误码。

## 案例设计

| 案例 | 主要验证 | 预期工作流状态 |
| --- | --- | --- |
| E3-01 | 单节点与单次执行接口 | SUCCESS |
| E3-02 | 多个独立节点与输入顺序 | SUCCESS |
| E3-03 | 链式依赖，输入逆序排列 | SUCCESS |
| E3-04 | `workflow_001` 分支，复用工程部门 ID | SUCCESS |
| E3-05 | 汇聚，从两个上游分别绑定值 | SUCCESS |
| E3-06 | 根节点字段错误，后代全部阻塞 | FAILED |
| E3-07 | 中间失败与多级阻塞，另一分支和独立节点继续 | PARTIAL_FAILURE |
| E3-08 | 独立节点触发 MySQL 1064，依赖链继续 | PARTIAL_FAILURE |
| E3-09 | 前置为空仍成功，后置绑定失败 | PARTIAL_FAILURE |
| E3-10 | 标量目标字段缺失 | PARTIAL_FAILURE |
| E3-11 | 标量查询返回多行 | PARTIAL_FAILURE |
| E3-12 | 流式结果截断，拒绝传递 | PARTIAL_FAILURE |
| E3-13 | 循环依赖，全图拒绝 | INVALID |
| E3-14 | 依赖任务不存在，全图拒绝 | INVALID |
| E3-15 | 任务 ID 重复，全图拒绝 | INVALID |
| E3-16 | 临时只读受限账户触发真实 MySQL 权限错误 | PARTIAL_FAILURE |
| E3-17 | 前置标量是 NULL | PARTIAL_FAILURE |
| E3-18 | 节点安全校验拒绝，独立节点继续 | PARTIAL_FAILURE |

## 指标

| 指标 | 计算方式 |
| --- | --- |
| 实验案例通过率 | 状态、顺序、绑定、反馈、提交数和参考结果等断言均符合预期的任务组比例 |
| Workflow Validation Accuracy | 合法性判定与预期一致的工作流比例 |
| Dependency Compliance Rate | 合法工作流中，每条依赖边和每节点的状态、提交、实际调用与结果发布事件均合规的比例 |
| State Match Rate | 预期与实际状态一致的节点数除以双方记录节点 ID 的并集大小 |
| Parameter Binding Accuracy | 绑定名和值均匹配的参数数除以预期和实际参数集合的并集大小 |
| Failure Propagation Accuracy | 预期或实际存在阻塞的工作流中，阻塞集合完全匹配的比例 |
| Node Execution Success Rate | 预期合法工作流的成功节点数除以全部计划节点数，失败和阻塞节点纳入分母 |
| Workflow Success Rate | 预期合法工作流中，所有节点均成功的比例 |
| Result Correctness | 独立参考结果可评价的节点中，结果一致的比例 |
| Average Workflow Latency | 预期合法工作流的平均墙钟时间，参考执行和日志写入另计 |
| Blocked Task Count / Submitted SQL Count | 阻塞节点累计数 / 驱动完整写出或收到查询响应的目标 SQL 累计数。适用范围见[调度架构](scheduling_architecture.md) |

不适用的比例为 JSON `null`。实验预期失败或非法的工作流可以判定 PASS，故三个成功率指标的含义不同。参考查询带顶层 `ORDER BY` 时比较顺序。无排序要求的案例，例如按地区汇总销售额，使用无顺序的多重集合比较。

## 复现与分析

在项目根目录运行以下命令。完整实验复用临时 MySQL，启动时加载 `data/init_demo.sql`，实验结束关闭临时实例。

```powershell
uv run python -m app.evaluation.workflow_experiment --repetitions 3
uv run python -m app.evaluation.workflow_experiment --case-id E3-07 --repetitions 3
```

每次运行都会保存元数据、工作流轨迹、节点表、案例表和汇总 JSON。E3-04 的绑定判定见案例表及节点表的类型。E3-07 的 `D` 与 `F` 的 `blocked_by` 可与 `C`、`E` 和 `G` 的实际执行记录对照。E3-13～15 的提交数应为零。E3-09 与 E3-12 展示成功执行后的两类标量绑定失败。

MySQL 8.0.31 上的新三轮复验为 54/54。45 次合法工作流中有 15 次全节点成功，156 个计划节点中有 93 个成功、30 个失败、33 个阻塞。执行器调用 108 次，105 次收到目标查询响应。扩充后共 90 项独立参考结果对照，均一致。复验指标、适用分母和日志见[实验四第一阶段复验报告](experiment_4_stage_1_remediation_report.md)。

## 限制与扩展

本实验数据量固定，查询间使用独立事务，尚未验证并发变更下的跨节点快照一致性。中间数据保存在内存，标量绑定涵盖完整单行结果的常见原生值，生产级的大规模结果传递、并行执行与全局预算优化仍是后续课题。

下一阶段可保持节点与参数接口，单独替换就绪任务选择和执行方式。静态调度实验应控制图、数据与节点 SQL。动态编排可使用这里的反馈与状态事件定义恢复动作及其评价口径。
