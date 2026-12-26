# 实验六第一阶段 · 自主构建初始 SQL DAG 验收

## 验收结论

| 验收对象 | 结论 | 证据摘要 |
| --- | --- | --- |
| 自主规划基础机制 | **PASS** | Mock 与 Rule-only 三轮各 51/51，覆盖 17 类案例。Mock 9/9 保留案例通过 |
| 确定性校验与执行安全性 | **PASS** | 非法或未解决的计划零目标 SQL，校验、提案、版本、执行证据缺失会被审核拒绝 |
| 真实 MySQL 集成 | **PASS** | Mock 构建的 36 个计划均通过 SQL 执行和独立结果对照，90 条目标 SQL 与服务端会话对账 |
| 真实 LLM 自主规划能力 | **NOT VERIFIED** | 六案干跑通过，实际供应商调用 0 次。本轮没有新的付费请求授权 |

工作区开发自 `d8813a13be4ae9dfb80a353367a1bbf4abf83054`，分支为 `experiment/auto-dag-planning`。实验五历史中的真实模型协作仍为 **CONDITIONAL PASS**。最新历史报告确认 14 次真实响应，语义对照 0/1。此次验收保留原报告、标签和实验五真实语义限制。 [实验五最终结果](experiment_5_final_validation_report.md)

## 从外部 SQL 到提交计划

新增 `app/auto_dag/` 的输入、分析、校验、编译、提交和运行入口。扩展 `app/multi_agent/roles.py` 的 Planner 初始规划与 Verifier 初始语义审查，保留运行时四角色。Orchestrator 的确定性协调层负责提交及授权。Executor 复用原调度与查询生命周期。`app/workflow/` 新增按运行隔离的外部参数绑定和可选上游原生类型检查。旧固定 DAG 和实验入口继续可用。评价和复算位于 `app/evaluation/auto_dag_experiment.py`、`scripts/reconcile_auto_dag_experiment.py`，测试位于 `tests/test_auto_dag_planning.py`、`tests/test_auto_dag_mysql.py`。 [架构](auto_dag_planning_architecture.md)

实际输入把 `T7`、`T2`、`T9` 以无边的任务集合提交。`T2` 用外部 `target_department` 取得 `department_id`。`T7` 的参数名为 `dept_id`，`T9` 为 `department_key`，两者声明的含义均为获准部门标识。规则把结构证据交给 Planner。校验器检查任务、SQL、候选来源、声明、绑定覆盖和无环性，提交 `T2 → T7`、`T2 → T9` 两条 DATA 边，并将 T2 设为检查点。最后两条查询并行使用 T2 实际产物。 [原始输入](../data/auto_dag_demo.json) · [程序生成 Mermaid](experiment_6_stage_1_generated_dag.mmd) · [计划与运行样本](../logs/experiment_6_stage_1/b6917d83-dced-4e5d-b346-0fb8f3b3f38c/committed_plan.json)

`auto-dag-plan` 命令实际返回 `COMMITTED` 和空执行字段。`auto-dag-run` 在隔离 MySQL 上实际返回 `COMPLETED`、SQL `SUCCESS`、目标 `SUPPORTED`。真实库专项持锁观察到 T7、T9 两个不同会话同时在途。一般日志按会话收到 `[T2,T9,T7]`，未通过计划没有新增目标 SQL。另一专项只把真实根查询返回的 ID 从 1 变为 2，保持原请求和已提交计划，T2 仍返回一行，值约束使工作流暂停。服务器仅接收 T2。输入置换的三个配对由独立脚本确认边和绑定相同。 [计划 CLI](../logs/experiment_6_stage_1/acceptance/demo_plan_cli.txt) · [运行 CLI](../logs/experiment_6_stage_1/acceptance/demo_run_cli.txt) · [MySQL 专项](../logs/experiment_6_stage_1/acceptance/full_pytest_final.txt) · [独立复核](../logs/experiment_6_stage_1/acceptance/auto-reconcile.txt)

## 实验六结果

| 指标 | Mock + 隔离 MySQL | Rule-only 仅规划 |
| --- | ---: | ---: |
| 符合预设 | 51/51 | 51/51 |
| 自然案例 / 故障案例 / 保留集 | 45/45 · 6/6 · 9/9 | 45/45 · 6/6 · 9/9 |
| 提交计划 | 36/51 | 30/51 |
| 已提交计划语义正确 | 36/36 | 30/30 |
| 必要边精确率 / 召回率 | 48/48 · 48/48 | 33/33 · 33/33 |
| 误边 / 漏边 / 容许冗余 | 0 / 0 / 0 | 0 / 0 / 0 |
| 计划绑定正确 | 54/54 | 33/33 |
| 已提交计划节点覆盖 | 90/90 | 69/69 |
| 正确澄清 / 不必要澄清 | 3/3 · 0/48 | 12/12 · 0/39 |
| 实际绑定正确 | 54/54 | 无执行 |
| 工作流 SQL 成功 / 执行依赖合规 | 36/36 · 36/36 | 无执行 |
| 独立参考匹配 / 目标正确完成 | 36/36 · 36/36 | 无执行 |
| MySQL 目标接收 / 未提交计划违规 SQL | 90 / 0 | 0 / 0 |
| 模型替身调用 | 231 次，含执行期各角色 | 0 次 |

Rule-only 遇到异名参数等缺少唯一同名候选的情形会澄清。两种模式对这些案例的预期不同，51/51 表示符合各自预登记的预期。全量 Mock 轮次的规则分析、初始规划、确定性校验、构建合计约 99.17、110.03、11.62、2.81 毫秒。目标 SQL 调用耗时累计约 4.85 秒，总耗时约 12.30 秒，后者含日志和参考查询。使用 Mock 时 Token 为不可用。性能数字仅为本次运行观测。 [Mock 汇总](../logs/experiment_6_stage_1/d9ec6140-fca1-40b1-9fc1-441709dcd1c8/experiment_summary.json) · [规则汇总](../logs/experiment_6_stage_1/02029ea5-53e0-40c8-8b79-12b1418f276e/experiment_summary.json) · [分母](experiment_6_stage_1_protocol.md)

首轮 E6-07 的外部测试 SQL 使用未加引号的 `first_value` 作为别名，MySQL 8 返回 1064。修改的是基准输入中的标识符引用，参考语义、依赖和预期均保留。运行系统始终原样执行收到的 SQL。初轮因此为 48/51，原始记录保留。 [初轮输出](../logs/experiment_6_stage_1/acceptance/auto_mock_initial.txt)

## 全量测试和历史回归

Windows，Python 3.13.9，MySQL 8.0.31。项目临时实例使用独立数据目录和端口。全量 pytest **304 通过、0 失败、0 跳过**。针对性负例包括非法 SQL、伪占位符、循环和自依赖、无效输出、跨运行引用、注入值、节点删改、预算和证据文件缺失。

实验一至三各跑三轮，通过 **30/30、42/42、54/54**。实验四串行 **54/54**，1/2/4/8 槽并行各 **108/108**，每组 54 对一致。实验五 Mock 和 Static 各 **39/39**，已重新对账。 [全量测试](../logs/experiment_6_stage_1/acceptance/full_pytest_final.txt) · [实验一至四复核](../logs/experiment_6_stage_1/acceptance/legacy-reconcile.txt) · [实验五复核](../logs/experiment_6_stage_1/acceptance/e5-reconcile.txt)

## 真实模型与后续边界

真实模式复用现有 DeepSeek/OpenAI 兼容客户端。配置缺失和预算用尽均会显式返回。真实专项的默认干跑完成六个预登记场景，付费请求为零。仅传入预算而未指明授权时，脚本返回退出码 2。本轮结果只证明 Mock 的控制链路以及真实执行引擎的集成。真实规划的消歧、业务顺序语义和输出稳定性须另行授权验证。当前可构建并封存初始 DAG 版本 1，运行时保留暂停和重规划建议。动态改图、自动恢复和跨运行产物复用留待后续。 [干跑记录](../logs/experiment_6_stage_1/acceptance/real_preflight_checked.txt) · [授权检查](../logs/experiment_6_stage_1/acceptance/real_budget_guard.txt)

## 复现命令和输入指纹

```powershell
$env:PATH = 'D:\mysql\mysql-8.0.31-winx64\bin;' + $env:PATH
$python = '.venv/Scripts/python.exe'
& $python -m app.cli auto-dag-plan --file data/auto_dag_demo.json --agent-mode mock
& $python -m app.evaluation.auto_dag_experiment --mode mock --repetitions 3
& $python -m app.evaluation.auto_dag_experiment --mode rule --plan-only --repetitions 3
& $python scripts/pytest_isolated_mysql.py -v -s
& $python scripts/validate_auto_dag_real.py
$ev = 'logs/experiment_6_stage_1/acceptance'
& $python scripts/reconcile_auto_dag_experiment.py "$ev/auto_mock_final.txt" "$ev/auto_rule_final.txt"
```

基准输入 SHA-256 `829db7b6de5c6eb603b286a1fc1f9b5456aeb7dd8762d5762acf88d2a5fb61ca`，评价定义 `e576779cc50daab3bf032c9a1bf097765cd636efe883a6ad2b619f6d4658b249`。完整命令、环境、种子哈希和每次记录在验收日志和实验汇总。代码与证据保存在本地实验分支。
