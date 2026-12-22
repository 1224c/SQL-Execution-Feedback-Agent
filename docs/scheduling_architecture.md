# 实验四第一阶段 · 固定 DAG 调度架构

两种策略共享同一工作流、SQL 安全规则、数据库执行、参数解析和反馈分类。调度策略只决定哪个就绪节点获得下一个执行槽位。这样可以对同一批已生成 SQL 做可比的串行与并行实验。

```mermaid
flowchart TD
  W[外部 SQL 与显式依赖] --> V[完整 DAG 验证]
  V -->|合法| R[WorkflowExecutor · 每轮独立上下文]
  V -->|非法| X[INVALID · 零次执行器调用]
  R --> S{Scheduler}
  S --> A[Serial · 按参考拓扑序调用]
  S --> B[DAG Parallel · READY 堆与有界 Future 集合]
  A --> P[协调线程检查依赖并绑定参数]
  B --> P
  P --> Q[SQLExecutor · 每调用独立连接]
  Q --> F[协调线程分类反馈并保存结果]
  F -->|还有任务| S
  F -->|全部终态| L[统一结果、时间线与日志]
```

## 职责和线程归属

| 组件 | 职责 |
| --- | --- |
| `schedulers/base.py` | 定义 `Scheduler`、调度钩子、执行器调用时间及异常结果 |
| `schedulers/serial.py` | 按 Kahn 参考拓扑顺序在当前线程执行节点 |
| `schedulers/dag_parallel.py` | 用输入位置最小堆选择 READY 节点，用线程池和 `FIRST_COMPLETED` 等待完成 |
| `workflow_executor.py` | 每次验证整张图，创建运行上下文，处理状态、绑定、反馈及汇总 |
| `state_manager.py` | 验证原有六种状态的转换，并输出带 UTC 时间的事件 |
| `sql_executor.py` | 负责原有只读安全检查、数据库连接、服务端与客户端超时、原始结果 |
| `evaluation/scheduling_experiment.py` | 审计状态和并发时间线，配对比较两种策略的节点结果 |

串行和并行策略通过 `ready`、`prepare`、`submitted`、`finished` 调用同一控制器。协调线程独占状态、结果字典、READY 堆和 Future 集合。工作线程只持有执行器、SQL、超时和独立参数副本，返回结果及时间。下一阶段可通过同一个接口接入其他就绪任务选择策略。

## 就绪与失败传播

串行模式按原拓扑顺序逐个推进，默认调用 `WorkflowExecutor(executor, config).run(workflow)` 与实验三一致。

并行模式先将无依赖节点设为 READY。协调线程按输入位置选取节点，并且只提交空闲槽位可容纳的任务。任一 Future 完成后，协调线程先保存成功结果并写入终态，再递减后继节点的未完成前置数。后继全部直接前置进入终态后，立即按结果决定 READY 或 BLOCKED。多个阻塞前置按依赖声明顺序完整记录在 `blocked_by`。阻塞传播沿边推进，无关节点继续。这里的完成事件可以跨越 DAG 层。例如 B 完成后可安排其后继 D，即使与 B 同层的 C 仍在运行。

任务经过 `PENDING → READY → RUNNING → SUCCESS/FAILED`，或者 `PENDING → BLOCKED`。RUNNING 包含参数准备阶段。绑定失败、阻塞任务都没有执行器调用、提交、开始时间或数据库反馈。工作线程意外异常记录为 `executor_internal_error`，错误类型保存在 `failure_detail`。预期的数据库错误仍保留分类和原始错误码。遇到调度不变量破坏时，线程池退出并由入口报告错误。

## 观测字段

| 字段 | 定义 |
| --- | --- |
| `planned_order` | 按输入位置打破并列的合法参考拓扑序 |
| `submission_order` | 协调线程将查询交给执行槽位的顺序 |
| `actual_order`、`executor_calls` | 工作线程或串行线程进入 SQLExecutor 的顺序及次数 |
| `completion_order` | SQLExecutor 调用返回或抛出异常的顺序 |
| `submitted_sql_count` | 到达目标查询的驱动调用点的次数。通过此字段与反馈阶段共同识别实际发送证据 |
| `ready_time`、`submitted_time`、`started_time`、`finished_time` | UTC 时间。绑定失败或依赖阻塞保留终态时间 |
| `waiting_time_ms` | 从 READY 至进入执行器的单调时钟间隔，包含绑定准备 |
| `execution_time_ms` | 执行器返回的单次耗时。未收到执行结果时记录调用区间或零 |
| `peak_concurrency` | 从实际执行器调用的开始与结束区间回放得到的峰值，相同时刻先处理结束 |
| `concurrency_events` | 每次进入或离开执行器的 UTC 时间、单调偏移和实际活跃调用数 |
| `total_time_ms` | 从工作流验证开始至调度汇总的墙钟间隔，参考查询和日志写入另计 |

## 连接与超时

每次目标 SQL 执行创建独立 SQLAlchemy 连接和 PyMySQL 游标，使用 `NullPool` 与只读事务。正常和异常路径均由原有上下文清理。线程池的生命周期限定在工作流调用内。参数绑定继续由数据库驱动处理，工作流沿用 SELECT 权限和原有只读校验。

`max_workers` 限制当前工作流的未处理 Future 数及执行器调用重叠。原有 `run_bounded` 在客户端超时后返回反馈，底层线程依然可能等待驱动或服务端。受控事件测试复现了槽位释放后底层线程仍活跃的情况。真实 MySQL 服务端查询数和残余驱动线程数未纳入峰值指标。每个调用仍受原有网络和服务端超时约束。本阶段实验数据固定，各节点的独立事务没有全工作流一致性快照。

## 运行

```powershell
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler serial
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler dag_parallel --max-workers 4
uv run python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers 4 --repetitions 3
```

研究范围是给定 DAG 上的串行与有界并行。图、SQL 与结果传递规则在运行期间固定。自动重试、动态重规划、故障恢复及性能优化属于后续实验。
