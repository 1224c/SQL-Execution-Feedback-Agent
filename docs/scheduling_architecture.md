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
| `state_manager.py` | 验证六种状态的转换，输出 UTC 时间和单调时间 |
| `sql_executor.py`、`query_lifecycle.py` | 只读安全校验、会话初始化、目标 SQL 写入证据、截止与收尾 |
| `evaluation/workflow_audit.py` | 将状态终态、提交、实际调用区间和结果发布时间逐边关联 |
| `evaluation/scheduling_experiment.py` | 配对运行串行与并行策略，对照节点反馈、绑定与结果 |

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
| `driver_calls` | 进入目标 `cursor.execute` 的次数，包含驱动编码失败 |
| `submitted_sql_count`、单 SQL 的 `total_attempts` | 驱动完整写出目标查询或随后得到目标查询响应的次数 |
| `server_confirmed_count`、`unknown_send_count` | 收到目标查询响应的次数、写入开始但结果不确定的次数，均由执行器采集 |
| `dependency_ready_ns`、`ready_time` | 满足依赖的单调时刻、调度器标记 READY 的 UTC 时间。两种策略的根节点各自共享本轮初始就绪时刻 |
| `waiting_time_ms` | 从满足依赖至进入执行器的单调时钟间隔，包含排队和绑定准备 |
| `execution_time_ms`、`execution.io.cleanup_time_ms` | 从执行器入口到获得结果或停止等待的耗时，以及随后进行的收尾耗时。调用时间线包含两段 |
| `peak_concurrency` | 从实际执行器调用的开始与结束区间回放得到的峰值，相同时刻先处理结束 |
| `concurrency_events` | 每次进入或离开执行器的 UTC 时间、单调偏移和实际活跃调用数 |
| `total_time_ms` | 从工作流验证开始至调度汇总的墙钟间隔，参考查询和日志写入另计 |

## 连接与超时

每次目标 SQL 执行创建独立 SQLAlchemy 连接和 PyMySQL 游标，使用 `NullPool` 与只读事务。正常和异常路径均由原有上下文清理。线程池的生命周期限定在工作流调用内。参数绑定继续由数据库驱动处理，工作流沿用 SELECT 权限和原有只读校验。

`max_workers` 在每轮工作流内约束未处理 Future、执行器调用和可能占用服务器的目标 SQL。目标 SQL 在 PyMySQL 写入前检查截止。达到截止后，执行器关闭入场权限。已经进入写入的查询可能占用服务器，只有收到终结响应且底层关闭，或独立控制连接确认原会话消失，才允许后续节点使用该容量。控制连接核对服务器 UUID，使用同一数据库账户终止原会话，并轮询进程列表。MySQL 的 `KILL` 请求本身是异步的。 [MySQL KILL](https://dev.mysql.com/doc/refman/8.0/en/kill.html)

收尾等待预算为 2 秒。确认失败记录 `unconfirmed`，后续待执行节点以 `database_capacity_unconfirmed` 终止，依赖失败的节点按原规则阻塞，已在途节点各自收尾。后台线程仍可能存活，`worker_pending` 记录返回时的状态。`peak_concurrency` 从外层调用区间计算。隔离专项使用 `PROCESSLIST` 采样目标查询在途数，并用 `mysql.general_log` 盘点服务器接收。控制连接、会话初始化和参考查询各自发生在目标 SQL 计数范围之外。 [MySQL PROCESSLIST](https://dev.mysql.com/doc/refman/8.0/en/show-processlist.html)

不同工作流之间没有共享配额。各节点使用独立事务，工作流级一致性快照属于后续研究。

## 运行

```powershell
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler serial
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler dag_parallel --max-workers 4
uv run python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers 4 --repetitions 3
```

研究范围是给定 DAG 上的串行与有界并行。图、SQL 与结果传递规则在运行期间固定。自动重试、动态重规划、故障恢复及性能优化属于后续实验。
