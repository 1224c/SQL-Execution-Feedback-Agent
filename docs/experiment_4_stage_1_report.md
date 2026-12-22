# 实验四第一阶段 · 多条 SQL 静态调度报告

本文记录初版开发验收。当时的后续反例见[原验收报告](experiment_4_stage_1_validation_report.md)，当前实现与结论见[复验报告](experiment_4_stage_1_remediation_report.md)。

## 目标和基线

从 `experiment-3-baseline`（`bc2dd00`）增量开发，验证给定 DAG 上的串行与有界并行能否产生一致结果，并检查并行情况下的依赖、状态和调用上限。基线测试 123 项通过。研究输入为外部 SQL 与明确依赖，工作流的节点、边与 SQL 在运行期间固定。

## 实现与复用

- 新增 `app/workflow/schedulers/`。串行策略内联执行 Kahn 排序结果，并行策略通过 READY 最小堆、有限槽位和 Future 完成事件推进后继。
- `WorkflowExecutor` 负责一轮任务状态、参数、反馈和结果的汇总，原有 DAG 验证和标量解析继续使用。协调线程先保存上游成功结果，再释放下游，工作线程负责单次调用。
- 运行结果增加提交顺序、完成顺序、节点时间和并发事件，原有实际执行顺序和提交数口径继续适用。
- `app/cli.py` 支持 `--scheduler` 与 `--max-workers`。`app/evaluation/scheduling_experiment.py` 复用实验三案例、参考验证及临时库，在并行模式下增加同案例串行对照。原实验三继续核对精确串行顺序。
- 数据库执行器分别处理驱动异常和工作线程意外异常。执行器的未预期异常交给协调层记录为节点失败，保留异常类型。

## 测试与观察

基于 Event 和 Barrier 的测试覆盖单节点、链、分支、汇聚、跨层推进、独立任务饱和运行、并发数 1/2/4/8、非法配置、重复与非法 DAG、多源绑定、局部与多级失败、并发失败、阻塞集合、运行隔离和异常后线程池退出。真实 MySQL 集成测试同时观察到了两条打开的不同连接，并核对绑定、参考结果、连接归还和失败传播。

| 验证项 | 实际结果 |
| --- | --- |
| 全量 Pytest，启用 MySQL | 149 通过，0 失败，0 跳过 |
| 实验一，三轮 | 30/30 |
| 实验二，三轮 | 42/42 |
| 实验三，旧评价口径，三轮 | 54/54 |
| 实验四串行验证，三轮 | 54/54 |
| 实验四并行验证，4 槽位，三轮 | 108/108 次运行通过，54/54 对配对一致 |
| E3-07，2 槽位，三轮 | 6/6 次运行通过，3/3 对配对一致 |

MySQL 版本为 8.0.31。配对验证中串行实测峰值为 1，并行实测峰值为 3，均满足对应上限。节点的预期失败、依赖阻塞和非法图拒绝均有独立记录。验证工具把案例预期、独立参考 SQL 和对照比较留在评价层。回归对照发现按输入初始化记录会改变逆序案例的 CSV 展示顺序，任务结果已按原参考拓扑顺序保存。

```powershell
$env:RUN_MYSQL_TESTS = '1'
uv run python -m pytest -q
Remove-Item Env:RUN_MYSQL_TESTS
uv run python -m app.evaluation.feedback_experiment --repetitions 3
uv run python -m app.evaluation.decision_experiment --repetitions 3
uv run python -m app.evaluation.workflow_experiment --repetitions 3
uv run python -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3
uv run python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers 4 --repetitions 3
uv run python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers 2 --case-id E3-07 --repetitions 3
```

每次调度验证的案例 CSV、节点轨迹 JSONL、汇总 JSON 和环境元数据保存到 `logs/experiment_4_stage_1/<实验ID>/`。本阶段判定 **PASS**，覆盖范围为静态调度功能与已有实验回归。

## 已知问题与后续性能实验

调用方可在客户端超时后得到结果，而 `run_bounded` 内层线程可能还在等待。这个行为已用可复现测试验证。调度指标明确区分 Future 槽位与下层查询。生产级取消确认、连接容量控制和服务端并发观测仍需单独研究。固定演示库支持结果对照，各节点事务之间的快照一致性有待后续验证。

本阶段记录耗时用于基本观测。正式性能实验应增加图宽、关键路径长度、节点耗时分布和数据规模等控制变量，并在固定环境中区分冷启动与预热轮次。建议在下一阶段同步采集 MySQL 活跃会话、服务器等待、连接数及时间分布，再报告吞吐、分位耗时、峰值和资源成本。任务恢复、重规划和自动修正另设实验。
