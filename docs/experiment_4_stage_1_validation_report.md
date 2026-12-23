# 实验四第一阶段独立验收报告

《基于执行反馈的多条 SQL 任务编排研究》

**验收结论为 FAIL。** 固定 DAG 的串行、事件驱动并行、参数传递和选择性失败传播均已实现，并通过正常路径的真实 MySQL 验证。受控阻塞反例证实，客户端超时后原请求仍能迟发，导致配置 1 个执行槽时 MySQL 同时处理两条目标查询。评价器还会将实际执行时间线逆序的链判为 PASS。标准基准通过率因此需要结合独立证据理解，实验四第一阶段暂不能作为后续动态编排的正式基线。

## 1. 验收目标、版本和边界

验证给定 DAG 上的统一调度接口、确定性串行、事件驱动并行、并发上限、状态一致性、数据传递、失败传播、资源收尾、评价与实验一至三回归。

| 项目 | 实际情况 |
| --- | --- |
| Git 分支 | `experiment/static-scheduling`，跟踪同名远程分支 |
| 被审提交 | `ab793a2b4c848b46ef64281d2dc074a71c3f1757` |
| 实验三基线 | `bc2dd00e4e983102c9a9b04f04b2c9ea405e16ab`，标签 `experiment-3-baseline` |
| 初始工作区 | 无已跟踪文件修改。现有未跟踪文件 `docs/experiment_3_validation_report.md` 已保留。 |
| 环境 | Windows x64，Python 3.13.9，pytest 9.2.0，MySQL Community Server 8.0.31 |
| 对照范围 | 固定 SQL、固定依赖、隔离只读工作负载，以及单独设计的受控故障。 |

`git diff --name-status bc2dd00..HEAD` 显示新增 9 个文件、修改 7 个文件，无删除。新增项为 4 个调度包文件、调度实验入口、2 份文档及 2 份测试。修改项为 README、CLI、SQL 执行器、实验三评价入口、工作流执行器、状态管理器和工作流 Schema。变更与调度目标有关。共享 SQL 执行器异常捕获范围改变波及原单 SQL 路径，见 P1-03。

`Workflow` 继续接收外部 SQL 与显式 `depends_on`。验证器、执行器和两个调度策略都沿用固定图，工作流路径不构造 LLM 客户端、不调用修正器、不重试、不改 SQL 或依赖。单 SQL 实验保留既有修正和重试。实验二和相关测试使用 MockLLM，SQL 与反馈来自真实 MySQL。审查未发现初始 SQL 生成、Text-to-SQL、自动建图、动态恢复或分布式调度框架。

## 2. 实际架构与线程职责

| 模块调用关系 | 实际职责 |
| --- | --- |
| [CLI main](../app/cli.py#L70) → [make_scheduler](../app/workflow/schedulers/__init__.py#L8) → [WorkflowExecutor.run](../app/workflow/workflow_executor.py#L30) | 支持默认串行与显式并行。旧用法 `WorkflowExecutor(executor, config).run(workflow)` 同样默认为串行。 |
| `WorkflowExecutor.run` → [topological_order](../app/workflow/dependency_graph.py#L13) | 在选择任何任务前验证全图。按输入位置打破拓扑并列。非法图返回 INVALID，执行器调用为零。 |
| [Scheduler / TaskHooks](../app/workflow/schedulers/base.py#L43) → [SerialScheduler.schedule](../app/workflow/schedulers/serial.py#L10) 或 [DAGParallelScheduler.schedule](../app/workflow/schedulers/dag_parallel.py#L19) | 共用 `ready / prepare / submitted / finished` 钩子。串行遍历计划顺序。并行策略使用 READY 堆、未完成前驱计数和 `FIRST_COMPLETED`，仅在有槽位时提交 Future。 |
| [每轮 _RunContext](../app/workflow/workflow_executor.py#L75) → [StateManager](../app/workflow/state_manager.py#L13)、[resolve_parameters](../app/workflow/parameter_resolver.py#L15) | 协调线程独占图状态、结果字典、阻塞原因、就绪堆及 Future 集合。上游成功值先存入本轮字典，再释放后继。 |
| [invoke](../app/workflow/schedulers/base.py#L26) → [SQLExecutor.execute](../app/database/sql_executor.py#L26) → [make_engine](../app/database/connection.py#L24) | 两策略调用同一 SQLExecutor。工作线程只拿 SQL、超时和本节点参数副本，返回结果与时间。每次执行单独使用 NullPool 连接、只读事务和 SSCursor。底层等待包装另起线程。 |
| [_RunContext.finished](../app/workflow/workflow_executor.py#L143) → [analyze](../app/agent/feedback_analyzer.py#L33) → [WorkflowRunResult](../app/workflow/schemas.py#L87) → [ExperimentLogger](../app/utils/logger.py#L37) | 两策略共享反馈分类、结果结构和日志。内部执行异常保留类型、记为本地节点失败。数据库失败保留原始码、消息、来源和阶段。 |
| [scheduling_experiment](../app/evaluation/scheduling_experiment.py#L127) → [evaluate_case](../app/evaluation/workflow_experiment.py#L90) | 复用实验三案例和独立参考查询。并行结果允许不同顺序，配对比较状态、绑定、阻塞和查询结果。校验执行时间线的独立性存在缺口，见 P1-01。 |

两种调度策略没有复制 SQL 校验、连接、绑定、反馈或状态更新逻辑。新增固定图调度策略可实现 `Scheduler` 并复用钩子。当前接口由调度器一次性驱动整轮执行，若要支持外部取消与确认、动态变更或恢复预算，需要先明确执行生命周期。

## 3. 测试和回归实测

使用仓库已有虚拟环境及缓存。对外部模型键从实验进程环境移除，禁用 dotenv。全量 Pytest 由 [隔离入口](../logs/experiment_4_stage_1/validation-20261221-ab793a2/full_pytest.py) 建立本机临时 MySQL，再以 `RUN_MYSQL_TESTS=1` 及其临时凭据执行 `python -m pytest -v`。专项 [audit.py](../logs/experiment_4_stage_1/validation-20261221-ab793a2/audit.py) 在同一隔离方式下使用一份临时演示种子，供服务器观测和数据变更。正式库、原有服务、历史日志和原未跟踪报告保持原状。

```powershell
$env:UV_CACHE_DIR = Join-Path (Get-Location) '.uv-cache'
$env:PYTHONUTF8 = '1'
$env:PYTHON_DOTENV_DISABLED = '1'
$evidence = 'logs/experiment_4_stage_1/validation-20261221-ab793a2'
uv run --offline --no-sync python "$evidence/full_pytest.py"
uv run --offline --no-sync python -m app.evaluation.feedback_experiment --repetitions 3
uv run --offline --no-sync python -m app.evaluation.decision_experiment --repetitions 3
uv run --offline --no-sync python -m app.evaluation.workflow_experiment --repetitions 3
uv run --offline --no-sync python -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3
foreach ($workers in 1,2,4,8) {
    uv run --offline --no-sync python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers $workers --repetitions 3
}
uv run --offline --no-sync python "$evidence/audit.py"
uv run --offline --no-sync python "$evidence/reconcile.py"
```

| 执行项 | 通过 / 失败 / 跳过 | 峰值或配对结果 | 本次终端与数据证据 |
| --- | --- | --- | --- |
| 全量 Pytest，含真实 MySQL | 149 / 0 / 0，其中 MySQL 标记 10 项 | 所有用例实际运行 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/pytest.txt) |
| 实验一 | 30 / 0 / 0 | 10 案例 × 3 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/e1.txt) · [CSV](../logs/experiment_1/8500f8b1-e607-499c-8336-facc13db487b/experiment_results.csv) |
| 实验二 | 42 / 0 / 0 | 14 案例 × 3 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/e2.txt) · [CSV](../logs/experiment_2/332f8306-07bc-46ef-9432-5b4608b70e0d/experiment_results.csv) |
| 实验三 | 54 / 0 / 0 | 峰值 1，保留预期串行顺序 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/e3.txt) · [汇总](../logs/experiment_3/99271d3c-e402-4e9b-9ecf-d8c4c32b5036/experiment_summary.json) |
| 实验四 serial | 54 / 0 / 0 | 峰值 1 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/serial.txt) · [汇总](../logs/experiment_4_stage_1/917f000f-d695-41a3-bb01-322c980b3739/experiment_summary.json) |
| 实验四 dag_parallel，1 | 108 / 0 / 0 | 并行策略峰值 1，54/54 配对一致 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/parallel-1.txt) · [汇总](../logs/experiment_4_stage_1/bbc4322c-548d-4109-a497-96bbc3a1e703/experiment_summary.json) |
| 实验四 dag_parallel，2 | 108 / 0 / 0 | 并行策略峰值 2，54/54 配对一致 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/parallel-2.txt) · [汇总](../logs/experiment_4_stage_1/eb845f7a-47b9-4b4f-ba4d-f242def07e6d/experiment_summary.json) |
| 实验四 dag_parallel，4 | 108 / 0 / 0 | 并行策略峰值 3，54/54 配对一致 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/parallel-4.txt) · [汇总](../logs/experiment_4_stage_1/fbb48672-f6af-43b3-ba95-b9a33a6a12ba/experiment_summary.json) |
| 实验四 dag_parallel，8 | 108 / 0 / 0 | 并行策略峰值 3，54/54 配对一致 | [终端](../logs/experiment_4_stage_1/validation-20261221-ab793a2/parallel-8.txt) · [汇总](../logs/experiment_4_stage_1/8b2478ad-1f03-4b1c-99fd-a77294b59beb/experiment_summary.json) |

并行模式的 108 次由相同 54 个案例重复各跑串行和并行构成。标准基准没有宽度足以用满 4 或 8 槽的运行。原有 Barrier 测试用每组 `2 × max_workers` 个独立节点实际占满 1、2、4、8 个执行器槽，断言每个节点恰执行一次。独立的七节点专项再做 60 次 Barrier 受控运行，30 次整体成功、30 次已知分支失败，全部符合断言。每轮峰值为 2，状态终结、调用数和运行 ID 正确。该重复测试使用受控执行器。

第一次真库专项在普通锁等待的客户端超时场景观察到服务器峰值 1，未达到当时探针要求的峰值 2，因此保留 [首次记录](../logs/experiment_4_stage_1/validation-20261221-ab793a2/audit-attempt1.txt)。最终把普通锁等待与受控发送停顿分成两个场景，在新实例完整重跑。后者在真实库复现槽位释放后的超额服务端并发。两者分别报告。专项退出 0 表示所有正常行为及预期缺陷复现均满足断言。 [最终专项输出](../logs/experiment_4_stage_1/validation-20261221-ab793a2/audit-final.txt)

## 4. 验收项目对照

| 验收项目 | 预期行为 | 实际结果 | 证据 | 是否通过 |
| --- | --- | --- | --- | --- |
| 固定图与统一接口 | 同一图校验、绑定、SQL 执行、反馈和结果结构 | 同一调用链，仅就绪调度策略有变化。无自动修正、重试和动态恢复。 | 源码调用关系，真实实验一至四 | 是 |
| 默认串行、非法图、旧顺序 | 默认峰值 1，完整图拒绝后零调用，旧基准拓扑不变 | 实验三三轮顺序一致。非法图零执行，真实自环包含独立节点仍零提交。 | 实验三、单测、真库 general log | 是 |
| 四独立节点并行 | 2 槽下存在重叠、无重复、最终退出 | Barrier 验证四节点恰执行一次且峰值 2。另有两个真实目标查询同步在不同 MySQL 会话等待同一表。释放后均成功。 | Pytest `test_independent_nodes_overlap_up_to_limit_and_run_once[2]`、专项 `overlap` | 是 |
| 链式依赖 | 8 槽仍严格顺序、峰值 1 | 逆序输入 D/C/B/A，服务器收到 A/B/C/D，峰值 1。 | 真库专项 `chain`、受控单测 | 是 |
| 分支与汇聚 | 分支只在 A 成功后并行，汇聚等待两个上游 | Event 检查分支重叠，Barrier 核对汇聚的两个前置。真库记录 A 后 C/B 然后 J，J 读取两份真实标量。 | `test_ready_descendant_starts_while_slow_sibling_still_runs`、`test_join_waits_for_both_parent_results`、真库 `changes` | 是 |
| 事件驱动 | A→B→D、A→C 中，B 结束后 D 可在 C 结束前开始 | C 的受控执行等待 D 开始，B、C 和 C、D 两组区间均实测重叠。 | Event 受控单测 | 是 |
| 调度器并发配置 | 1/2/4/8 上限有效，非法值拒绝 | 受控实际峰值 1/2/4/8。真库基准峰值分别 1/2/3/3。CLI 拒绝 0、-1、1.5 和串行指定 2，构造器还拒绝布尔值。 | Pytest、[CLI 记录](../logs/experiment_4_stage_1/validation-20261221-ab793a2/cli-invalid.txt) | 是，限调度器槽位 |
| 状态、隔离和退出 | 完整合法轨迹，恰一终态，无重复和挂起 | 60 次受控混合图全部符合。不同运行使用独立结果字典。工作线程常规异常局部失败，池线程收尾已检查。 | 60 次专项、`test_worker_exception_produces_local_failure_and_pool_joins` | 是，限已测状态与池线程 |
| 参数数据传递 | 本轮结果通过驱动传递，上游失败或无效值不送下游 | 实测库中 Engineering 映射 1→3，两个分支都收到新 ID，汇聚结果 (2,2)→(3,8)。并行基准支持多源、空、多行、NULL、缺列、截断。绑定失败无伪造 MySQL 错误。 | 真库 `changes`、E3-05/09/10/11/12/17、参数测试 | 是 |
| 局部及多级失败传播 | B 失败，D/F 阻塞，C/E/G 继续 | B 的真实 1054，服务器共收到 A/B/C/E/G 五条目标 SQL。D→B、F→D。其余根、叶、安全、连接、并行多失败与汇聚混合成败均覆盖。 | 真库专项 `branchfail`、`offline`、并行 MySQL 用例、标准基准及受控叶节点故障 | 是 |
| 连接、游标及只读 | 独立数据库连接、无共享游标、只读校验保留 | 真库 checkout/checkin 核实 4 个独立连接配对归还。独立上下文、只读事务和游标清理路径见源码。E3-18 仍拒绝多语句。 | 并行 MySQL 测试、SQLExecutor、E3-18 | 是，限正常与已测故障 |
| 超时与底层并发 | 超时后不再迟发旧请求，并能确认实际资源释放 | 普通锁等待样本峰值为 1。注入驱动发送停顿后，A 超时返回，B 获取槽位，MySQL 同时观察到 A/B 两条目标查询，执行器峰值仍为 1。 | 专项 `timeout` 与 `stalledsend` | **否** |
| 依赖评价与提交计数 | 执行器时间线观看因果顺序，提交数可反映真实发送 | 评价器对倒序时间线给 PASS。客户端编码失败导致日志报提交 2，服务器只收到 A 一条。 | 真库结果变异检查、编码反例 | **否** |
| 向后兼容 | 实验一至三及旧接口保持既有行为 | 基准全部通过。注入 RuntimeError 后旧单 SQL API 的结构化异常处理发生回归。 | 三项回归实验、源码 diff、异常专项 | **部分通过** |

### 并发与资源口径

1. **调度器管理并发**是当前工作流的未回收 Future 和执行器调用区间。预设 1/2/4/8 均有受控测试，`peak_concurrency` 根据单调开始/结束事件回放。
2. **执行器后台线程**由 `run_bounded` 创建。等待方超时返回后，后台工作未取消，测试可观察到它仍存活。Future 槽被回收不代表后台工作结束。
3. **服务器目标查询并发**通过隔离 MySQL `information_schema.PROCESSLIST` 观察。本次证据为两条目标 SQL 在不同会话同时等待元数据锁，体现服务端在途查询重叠。释放锁后，正常并发场景两条查询均成功。这项试验未测两条查询的 CPU 同时执行或性能增益。

真库反例借助 Event 将 A 暂停在游标执行入口，超过调用方 450 ms 等待预算，B 得到下一槽并释放 A。两条 SQL 随后经原驱动发送给真实 MySQL，观察到两个会话同时在途。本轮没有在未注入发送停顿的锁等待中观察到超额并发。实测说明当前限额不能保证底层资源上限，复现里使用的时序条件在报告中明确区分。

## 5. 日志与指标的可复现性

- `planned_order` 是完整参考拓扑序。 `submission_order` 是协调线程交付给执行槽的顺序。 `actual_order` 是进入 SQLExecutor 的顺序。 `completion_order` 是退出 SQLExecutor 的顺序。绑定失败和阻塞节点不进入后面三个顺序。它们可与参考拓扑顺序不同，并行实际时间线仍须遵守每条依赖边。
- 日志记录策略与上限、实测峰值、UTC 就绪/提交/开始/结束、等待和执行耗时、任务终态与轨迹、绑定、失败及阻塞、反馈及工作流耗时。墙钟间隔、等待间隔和执行区间使用单调时钟。UTC 字段适合事件定位。两策略对 READY 的时点不同，等待值当前不能直接横向作公平比较。
- 独立脚本按 `run_id` 及实验/案例/轮次对账终端、CSV、JSONL 和 JSON。对新日志额外用执行器开始与结束事件直接回放 DAG 依赖和峰值。全部正常日志通过回放。实验三和实验四串行各为 108 次执行器调用、105 次目标提交标记。四种配对运行各为 216 次执行器调用、210 次提交标记。已提交标记的含义及反例见 P1-02，整个基准未逐条采集服务器接收记录。 [对账脚本](../logs/experiment_4_stage_1/validation-20261221-ab793a2/reconcile.py) · [对账输出](../logs/experiment_4_stage_1/validation-20261221-ab793a2/reconcile.txt)
- 实验四每次运行保存四类文件。以 2 槽运行目录为例，可以从元数据定位 Git、Python/MySQL、哈希、策略和上限，从 CSV 查案例结论，从 JSONL 追错误原文与任务时间。CLI 命令保存在本轮终端证据，程序自身元数据未另存完整命令。 [元数据](../logs/experiment_4_stage_1/eb845f7a-47b9-4b4f-ba4d-f242def07e6d/experiment_metadata.json) · [案例表](../logs/experiment_4_stage_1/eb845f7a-47b9-4b4f-ba4d-f242def07e6d/experiment_results.csv) · [轨迹](../logs/experiment_4_stage_1/eb845f7a-47b9-4b4f-ba4d-f242def07e6d/workflow_traces.jsonl)
- 检查本次新生成的 29 个实验数据日志，未发现长度至少 8 的已配置数据库密码或 API 键值。实验日志按已知秘密值替换。专项使用的服务端通用日志只在临时实例内，随实例清理。任意 SQL、绑定及错误消息可能包含业务敏感值，当前做法仅能处理已配置的精确字符串。

## 6. 问题清单与修复要求

| 分级 | 文件和原因 | 复现与实际 | 预期与建议 |
| --- | --- | --- | --- |
| **P0-01** | [run_bounded](../app/utils/deadline.py#L9) 超时后直接返回，内层任务继续。[SQLExecutor._execute](../app/database/sql_executor.py#L96) 在发送前检查一次截止时间，检查后的停顿仍可迟发。[DAGParallelScheduler.schedule](../app/workflow/schedulers/dag_parallel.py#L55) 在外层调用完成后回收槽位。 | `audit.py` 中 `stalledsend`。宽度 1，A 在 SSCursor 开始发送前被 Event 暂停，调用超时后 B 开始。真实服务器同时看到 A、B，调度峰值为 1。另有受控单测证实后台线程可在槽位回收后存活。 | 明确任务截止与 I/O 生命周期。回收数据库配额前须确认底层调用完成、取消或会话关闭，阻止已超时任务再提交。单列客户端超时、取消确认及服务器在途数。加入实际观测回归。 |
| **P1-01** | [check_schedule](../app/evaluation/scheduling_experiment.py#L27) 分开验证状态轨迹和调用区间，但未用实际开始和结束事件验证真实调用的依赖边。 | 对一个真实成功的 A→B→C 结果，把调用区间及实际/完成顺序变为 C→B→A，保留原状态轨迹和其他语义断言。 `evaluate_case` 仍返回 `passed=True` 与 `dependency_compliance=True`。 | 按单调执行器事件断言所有有依赖的调用在上游成功结束后才开始，并验证提交、开始、返回和状态转换互相对应。把此反例纳入评价器回归。独立对账脚本已按实际区间复算此次正常日志。 |
| **P1-02** | [_RunContext.finished](../app/workflow/workflow_executor.py#L143) 用反馈阶段 `execution` 推断提交。阶段在 [SQLExecutor](../app/database/sql_executor.py#L103) 调用驱动之前改变。实验三同类问题仍在。 | 临时库上游返回中文，后继故意配置 ASCII 连接。客户端编码失败，无 MySQL 错误码。项目记录 2 次已提交，服务器日志只收到 A。 | 分开记录执行器调用、到达驱动、成功写出和服务器已确认。未发出和发送未知应分别编码。用隔离实例侧观测校准主要科研提交指标。 |
| **P1-03** | [SQLExecutor.execute](../app/database/sql_executor.py#L49) 相较实验三将泛异常改为仅捕获 MySQL/DBAPI 异常，实验四由 `invoke` 承接。[Orchestrator.run](../app/agent/orchestrator.py#L56) 旧入口仍直调执行器。 | 对 SQLExecutor 内部调用注入 `RuntimeError`。工作流按节点失败处理，旧单 SQL API 向外抛异常。实验三的共享执行器原捕获该异常并形成失败结果。正常实验一/二全部通过，回归限定在此异常路径。 | 统一两入口的内部错误约定，内部错误类型用本地来源，保留实验一/二结构化终止与日志。输出不含原异常的敏感文本。补双入口异常回归。 |
| **P1-04** | 串行 [schedule](../app/workflow/schedulers/serial.py#L10) 访问节点才标 READY。并行 [schedule](../app/workflow/schedulers/dag_parallel.py#L25) 先标多个根，前置终态后及时释放后继。两者 [_RunContext](../app/workflow/workflow_executor.py#L101) 的等待计时起点语义不同。 | 检查两个独立根节点的轨迹。串行的 B 待 A 完成后才 READY。并行即使 1 槽，B 也在 A 开始前 READY 并记录排队等待。 | 分别记录满足依赖与被调度选中的时刻，或统一 READY 时间语义。修正前禁止用两模式的 `waiting_time_ms` 直接推导排队效率。 |
| **P2-01** | [调度实验元数据](../app/evaluation/scheduling_experiment.py#L135) 不记录实际 argv、分支、未跟踪状态和依赖锁哈希。标准基准主要复用实验三功能用例，图宽和异常类型覆盖有限。 | 查看四种配对目录的元数据。宽度 4、8 实测峰值均为 3，宽度饱和证据来自受控单测。5/18 案例有独立参考 SQL，配对一致性主要核对两策略结果。 | 持久化完整命令、环境与版本指纹。额外保留不依赖性能阈值的宽图、客户端超时和晚发送专项，并明示参考覆盖分母。 |
| **P2-02** | [日志写入](../app/utils/logger.py#L37) 省略实际结果行，没有单独归档可独立复算每次比较的结果摘要和判定依据。异源敏感数据超出已知值替换范围。 | JSONL 可追原始错误、绑定和节点时间，不能从该文件单独重算查询结果比较。本轮没有命中已配置凭据。 | 保存适当权限下的类型化结果摘要、预期引用与比较原因。区分原始审计日志和对外共享日志。 |
| **P3** | [scheduling_architecture.md](scheduling_architecture.md) 已说明三个并发层次中的限制，但 [原开发报告](experiment_4_stage_1_report.md) 将本阶段评为 PASS。 | 本次正常结果与原报告相符，多了真实服务器迟发反例和评价反例。 | 同步验收结论与指标口径，用“归还执行器槽”描述已实现边界，待服务端观测确认后再报告数据库限额。 |

## 7. 未验证项、已知限制与下一阶段

- 真库范围为本机 MySQL 8.0.31 单实例、小规模只读演示数据。未验证多 MySQL 版本、正式库、跨节点一致性快照、全局连接池容量及无注入情况下的超额并发频率。
- 1/2/4/8 槽全部通过受控饱和测试。标准真库基准最高观察到 3 个重叠调用，未用真实宽图证明四槽或八槽的服务器饱和。真库已验证双会话真实并行、链式、分支/汇聚、数据变更、反馈及传播。
- 叶子故障与 D 跨层先于 C 结束以受控执行器覆盖。测试未用大规模负载或吞吐、加速比推断调度优越性。
- 可继续复用 DAG 验证、调度策略接口、协调线程状态机、标量绑定和结构化反馈。正式动态编排之前，优先解决 P0-01，再补 P1 的适配、独立评价和时间/计数口径，重跑同版基准和故障专项。

## 8. 五个验收问题

1. **上次开发任务是否真正完成？** 静态调度功能代码已落地，正常路径有充分实测。资源上限与科研评价尚未满足完整验收。
2. **当前系统是否具备可靠的 DAG 并行调度？** 在固定 DAG 和正常返回的执行器范围内，依赖、并行、状态与失败传播可靠。客户端超时后的实际数据库并发仍缺可靠控制。
3. **是否有必须立即解决的问题？** 有。优先修复超时后迟发与槽位过早释放，再修复会接受倒序执行的评价器及提交计数偏差。
4. **是否破坏实验一至三？** 三套标准回归全部通过，实验三保持旧顺序。共享 SQLExecutor 的异常处理改动确实改变了原单 SQL API 的异常路径。
5. **是否可进入执行反馈驱动的动态任务编排研究？** 可开展设计与测试编写。正式实验应等到资源生命周期、评价及向后兼容缺陷修复并重验之后。
