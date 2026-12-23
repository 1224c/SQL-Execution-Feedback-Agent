# 实验三完整性检查与验收报告

论文《基于执行反馈的多条 SQL 任务编排研究》

验收日期 2026-12-21 · 被审提交 `bc2dd00e4e983102c9a9b04f04b2c9ea405e16ab`

## 1. 总体完成情况

**CONDITIONAL PASS（有条件通过）。** 固定 DAG 的顺序执行、真实结果传递和选择性失败传播均经 MySQL 8.0.31 验证。18 个基准案例各运行三次，54/54 符合文件中的预期。当前评价器可在阻塞节点缺失状态轨迹和阻塞原因时判定通过，SQL 提交计数也会把客户端向服务器发送查询前的编码失败计为已提交。应在使用实验三结果作为实验四正式比较基线前修复 P1 问题并重跑。

### 研究边界

| 开发要求 | 验收状态 | 核验结果 |
| --- | --- | --- |
| 接收外部已经生成的多条 SQL | 已完成且通过测试 | `Workflow.tasks[].sql` 随输入提供。真实 CLI 与实验入口均用该字段执行。 |
| 依赖由人工或上游提供 | 已完成且通过测试 | 依赖来自 `depends_on`。绑定来源必须是已声明的直接依赖。 |
| 初始 SQL 生成、Text-to-SQL 排除在范围外 | 已完成且通过测试 | 两条执行路径均从已有 SQL 进入。单条 SQL 的任务描述用于可选修正。 |
| 保留可选 SQL 修正工具 | 已完成且通过测试 | 实验二以模拟模型返回修正建议，修正后的 SQL 在真实 MySQL 执行。 |
| 实验三默认关闭修正和重试 | 已完成且通过测试 | 实验入口显式禁用。工作流 CLI 独立分支不构造修正器，节点只调用一次执行器。无真实 LLM 凭据完成实验三，并在启用单 SQL 修正与重试的环境变量下验证工作流 CLI。 |
| DAG 构建和确定性的拓扑执行 | 已完成且通过测试 | 全图预校验，拓扑并列按输入索引选择。真实服务器核验逆序、多分支和非法图。 |
| 任务状态与隔离 | 已完成且通过测试 | 合法运行实测六种节点状态、终态及时间与原因。同一执行器重复运行和跨工作流使用各自的状态、历史和结果。意外执行异常见 P1-04。 |
| 中间结果传递 | 已完成且通过测试 | 真实结果随数据库中的部门映射变化，驱动绑定通过整数、Decimal、日期和含引号文本测试。评价器对原生类型的覆盖见 P1-03。 |
| 失败传播 | 已完成且通过测试 | 直接阻塞原因能够递归追溯，失败分支停止提交，独立分支继续。评价缺口见 P1-02。 |
| 并行调度、动态重规划、多 Agent 协作、模型训练均暂缓 | 已完成且通过测试 | 工作流循环为静态且顺序的单机执行。执行器内部线程用于限制调用者的等待时间。没有引入以上后续能力。 |
| 可审计的实验评价与复现 | 部分完成 | 固定基准、日志关联和重复结果已验证。部分指标和报告字段需要补齐。 |
| 真实目标 SQL 提交统计 | 存在错误 | 在客户端发送前编码失败的案例中，执行器将两次调用都记为提交，服务器仅收到 1 条目标查询。 |

### 源码与结构审查

- [app/workflow](../app/workflow/) 按输入、模型、DAG、状态、绑定、执行分工。结果字典和状态管理器均在 `WorkflowExecutor.run` 内创建。Kahn 循环只移除有限节点和边，顺序执行循环按已验证的有限列表遍历。终态没有后继转换。
- 工作流复用 [SQLExecutor](../app/database/sql_executor.py#L16)、[ExecutionResult 和 Feedback](../app/schemas.py#L34)、[反馈分类](../app/agent/feedback_analyzer.py#L33) 及 [数据库连接](../app/database/connection.py#L24)。`sql_validator` 继续作为共享只读校验。依赖图的占位符扫描用于检查声明一致性，SQL 执行前的 AST 校验用于检查语法角色和只读规则。单 SQL Orchestrator 与执行器分别校验同一模板，是可注入执行回调与直接调用两处已有的入口保护。
- [app/agent](../app/agent/) 的决策、Schema 读取、修正与 LLM 客户端服务于原有单 SQL 接口。工作流只从该包使用反馈分类。执行器通过 `RunConfig` 取得 SQL 超时，数据库行数上限在创建 `SQLExecutor` 时固定。测试故障注入使用 `task_executors`，全项目未见用生产工作流引入外部 Agent 或调度框架。
- [app/evaluation](../app/evaluation/) 负责独立参考 SQL、可控故障、评价和聚合。`WorkflowExecutor.run` 只收到 `case.workflow`，指定节点用哪个实验执行器由独立的 `executor_overrides` 决定。预期状态、结果和绑定值留在评价入口，参考查询在工作流执行完成后运行。工作流、任务及绑定模型拒绝未知字段，Benchmark 的期望数据单独保存在外层。
- 未发现会影响本阶段验收的闲置类、重复数据库实现或过度抽象。`SQLTask.description` 属于可选输入元数据，当前执行和追踪均未消费。对实验三传入完整 `RunConfig` 会携带当前入口不用的单 SQL 字段，见 P3。单 SQL 的既有接口通过集成、实验一和实验二回归，并通过 CLI 直接执行冒烟测试。

## 2. 功能验收表

| 功能 | 实现文件 | 验证方式 | 检查结果 | 存在的问题 |
| --- | --- | --- | --- | --- |
| 五类 DAG | [dependency_graph.py](../app/workflow/dependency_graph.py#L12)、[workflow_executor.py](../app/workflow/workflow_executor.py#L22) | 原有单测、基准与临时服务器 `general_log` | 已完成且通过测试 | 并列结果取决于输入顺序。固定输入下确定，打乱输入后仍符合依赖。 |
| 非法图预拒绝 | [dependency_graph.py](../app/workflow/dependency_graph.py#L12) | 合法独立节点与环、自环、缺失依赖、重复 ID 混合输入 | 已完成且通过测试 | 输入 JSON/Schema 异常走 CLI 通用错误分支，见 P2-02。 |
| 节点状态转换 | [state_manager.py](../app/workflow/state_manager.py#L8) | 单测非法边与终态重入，真实轨迹检查 previous、current、时间和原因 | 已完成且通过测试 | 执行接口抛出意外异常时缺少终态输出，见 P1-04。 |
| 结果存储与标量绑定 | [parameter_resolver.py](../app/workflow/parameter_resolver.py#L15)、[workflow_executor.py](../app/workflow/workflow_executor.py#L34) | 数据变更实测、多上游汇聚、绑定拒绝案例 | 已完成且通过测试 | 类型约定为完整单行、唯一列、非 NULL 的受支持标量。 |
| PyMySQL 参数绑定与只读校验 | [parameters.py](../app/database/parameters.py#L32)、[sql_validator.py](../app/database/sql_validator.py#L39)、[sql_executor.py](../app/database/sql_executor.py#L95) | 真库验证引号、百分号、反斜杠、Unicode、命名参数样式文本及数值和日期。单测检查参数位置和安全拒绝。 | 已完成且通过测试 | PyMySQL 在客户端完成参数适配和转义。预执行本地错误的计数见 P1-01。 |
| 统一反馈分类 | [feedback_analyzer.py](../app/agent/feedback_analyzer.py#L33)、[sql_executor.py](../app/database/sql_executor.py#L24) | 实验一、实验三及真实工作流故障补测 | 已完成且通过测试 | 工作流绑定失败由 `failure_reason` 和 `failure_detail` 表示，没有 MySQL 错误码。 |
| 失败传播 | [workflow_executor.py](../app/workflow/workflow_executor.py#L40) | 根失败、分支中间失败、独立失败、多分支失败 | 已完成且通过测试 | 真实路径正确。当前基准判定只比阻塞集合，见 P1-02。 |
| 工作流重跑与跨工作流隔离 | [workflow_executor.py](../app/workflow/workflow_executor.py#L34) | 同实例运行五类图、复用任务 ID、同图更新数据后重跑 | 已完成且通过测试 | 当前验证限定为固定调度、独立读事务。 |
| 基准覆盖与参考结果 | [workflow_benchmark.json](../data/workflow_benchmark.json)、[workflow_experiment.py](../app/evaluation/workflow_experiment.py#L83) | 核对协议、人工推导代表性结果、比较真实查询 | 部分完成 | 5/18 案例有参考 SQL。类型约定和补测归档问题见 P1-03、P2-01。 |
| 指标与日志 | [workflow_experiment.py](../app/evaluation/workflow_experiment.py#L150)、[logger.py](../app/utils/logger.py#L37) | 三遍复算、日志关联、故障变更、已配置凭据匹配 | 部分完成 | 计数和误判见 P1。日志的期望轨迹、时间口径及脱敏见 P2。 |

### 2.1 DAG 与失败传播实测

以下顺序来自补充测试中的服务器目标查询日志，每条记录带实验标签。计划顺序、执行器入口顺序和服务器接收顺序在五个成功案例中一致。

| 拓扑 | 输入排列 | 服务器接收顺序 |
| --- | --- | --- |
| 三个独立任务 | C、A、B | C、A、B |
| 链 A → B → C | C、B、A | A、B、C |
| A 分支到 B 和 C | C、B、A | A、C、B |
| A、B 汇聚到 C | C、B、A | B、A、C |
| A → B → D → F 与 A → C → E → F | F、E、D、C、B、A | A、C、E、B、D、F |

环、自环、缺失依赖和重复 ID 均返回 `INVALID`。每个输入都把一个合法独立节点放在前面，服务器仍未收到该工作流的目标 SQL。真实 CLI 对自环也输出 `INVALID`，退出码为 1。

指定的六节点失败案例使用逆序输入。B 在 MySQL 返回 1054（`UNKNOWN_COLUMN`）。A、C、E 为 `SUCCESS`，B 为 `FAILED`，D、F 为 `BLOCKED`。服务器按 A、C、E、B 共收到四条查询，A 只出现一次。D 记录 `blocked_by=["B"]`，F 记录 `blocked_by=["D"]`，故可追溯 F ← D ← B。B 和 C 同时失败时，MySQL 分别返回未知字段和未知表，D、E、F 阻塞，F 记录 D 和 E 两条边。根失败和独立失败分别由 E3-06 和 E3-08 覆盖。E3-08 的独立语法故障没有中断另一条依赖链。

### 2.2 中间结果与反馈实测

专项使用项目的 `isolated_mysql()` 创建临时实例。在临时初始化数据中为部门 3 增加一名员工，再使用仅可更新该演示部门表的临时账号调整部门名称。两次运行用相同的工作流对象、同一执行器和同一 SQL 模板，只有临时库数据改变。

| 运行 | 前置 SQL 实际返回 Engineering ID | 后置 `:department_id` | 后置 COUNT(*) | 服务器接收 |
| --- | ---: | ---: | ---: | --- |
| 变更前 | 1 | 1 | 2 | A、B |
| 变更后 | 3 | 3 | 3 | A、B |

E3-05 验证两个前置结果汇聚。E3-09/10/11/12/17 分别验证空结果、缺字段、多行、截断与 NULL。五个案例中前置 SQL 为 `SUCCESS`，绑定节点失败并记录各自原因，均未进入执行器，绑定节点的后继被阻塞。重复列名和不支持类型由单测覆盖。真实工作流另行验证整数 9、Decimal 12.50、日期 2025-01-02 和文本 `O'Reilly 50% 中文 :unused` 从上游查询返回后在下游完整回读。既有 MySQL 集成测试还验证了反斜杠、重复占位符和模板内百分号。

| 执行条件 | 实测反馈 | 原始码、来源和阶段 | 证据 |
| --- | --- | --- | --- |
| 查询成功，包括空集 | SUCCESS | 无错误码，mysql / execution | 实验一、实验三 |
| 字段不存在 | UNKNOWN_COLUMN | 1054，mysql / execution | E3-06/07、六节点专项 |
| 表不存在 | UNKNOWN_TABLE | 1146，mysql / execution | 实验一、多分支专项 |
| 语法错误 | SYNTAX_ERROR | 1064，mysql / execution | E3-08、实验一 |
| 服务端执行超时 | TIMEOUT | 3024，mysql / execution | 50 ms 服务器限制专项、实验一 |
| 权限不足 | PERMISSION_ERROR | 1142，mysql / execution | E3-16、实验一 |
| 连接拒绝 | CONNECTION_ERROR | 2003，driver / connection | 临时未监听端口专项、实验一 |
| 安全校验失败 | SAFETY_ERROR | 无错误码，validator / validation | E3-18、实验一 |
| 上游结果无法绑定 | 本地绑定原因 | `execution=null`、`feedback=null`，无数据库错误码 | E3-09/10/11/12/17 |

### 2.3 Benchmark 与人工核验

仓库中 [实验三协议](experiment_3_protocol.md#L17) 的 E3-01 至 E3-16 与 JSON 一一对应，另有 E3-17（NULL）和 E3-18（安全拒绝）。验收材料中没有第二份独立的历史 16 项清单，因此按仓库协议核对。18 个案例均具有目标说明、执行定义和依赖、工作流状态、节点状态、计划与执行器调用顺序、提交数。失败和阻塞节点可从状态映射得到，非法图用整体状态和校验原因记录。通用通过逻辑位于 `evaluate_case`。

参考查询出现在 E3-01、03、04、05、07，共 7 个节点/轮。其余 13 个案例可核对结构或故障断言，其中 E3-02、E3-08 等包含成功查询，但缺少独立结果断言。手工根据 [演示数据](../data/init_demo.sql#L26) 核验了以下的期望和值域。

- E3-01 的员工数为 7。
- E3-03 的工程部门 ID 为 1，该部门最大员工 ID 为 2，对应 Bo。JSON 中 C、B、A 的逆序输入仍须先执行 A。
- E3-04 的工程员工数为 2，平均工资为 `(6200.50 + 8400.00) / 2 = 7300.25`。地区合计为 East 4199.90、West 3050.25、North NULL。地区求和的参考 SQL 与任务 SQL 写法相近，人工用原始演示行独立核算。
- E3-05 全表最小年龄为 24，部门 1 且年龄大于 24 的员工仅 Bo。两个绑定应分别为 1 与 24。
- E3-07 的 B 访问不存在的列，D 依赖 B，F 依赖 D 和 E。A、C、E 和独立 G 仍可执行。E3-12 的源查询有三行，保留一行后标记截断，后继必须拒绝标量绑定。

## 3. 实验结果汇总

### 3.1 环境、命令与证据

分支 `experiment/multi-sql-workflow`，开工时 Git 工作树干净，实验三元数据亦为 `git_dirty=false`。Windows x64，Python 3.13.9，uv 0.12.22，隔离 MySQL Server 8.0.31。实用版本为 SQLAlchemy 2.0.59、PyMySQL 1.2.4、SQLGlot 28.10.1、Pydantic 2.14.4、python-dotenv 1.2.4、pytest 9.2.0。可选 OpenAI 2.54.0 已安装。实验一和实验三未调用模型，实验二使用 MockLLM。依赖范围见 [pyproject.toml](../pyproject.toml)，锁定文件见 [uv.lock](../uv.lock)。

使用工作区内已有虚拟环境与 uv 缓存，以 `--offline --no-sync` 避免重新安装。MySQL 集成测试从独立临时实例获取进程级连接参数，关闭 dotenv 加载。实验一至三按原入口给定 `--repetitions 3`。专项脚本只在隔离实例中调整演示数据和启用服务器通用日志，每次结束关闭该实例。正式数据库、原服务、旧实验日志和 Git 分支均保持原状。

```powershell
$env:UV_CACHE_DIR = Join-Path (Get-Location) '.uv-cache'
uv run --offline --no-sync python -m pytest -m "not mysql"
uv run --offline --no-sync python -m app.evaluation.feedback_experiment --repetitions 3
uv run --offline --no-sync python -m app.evaluation.decision_experiment --repetitions 3
uv run --offline --no-sync python -m app.evaluation.workflow_experiment --repetitions 3
uv run --offline --no-sync python logs/experiment_3/validation-20261221-bc2dd00/audit_mysql.py
```

| 项目 | 实测结果 | 证据 |
| --- | --- | --- |
| `uv run --offline --no-sync python -m pytest -m "not mysql"` | 115 通过，8 个 MySQL 用例按标记另跑 | [unit.txt](../logs/experiment_3/validation-20261221-bc2dd00/unit.txt) |
| `python -m pytest -m mysql`，隔离连接参数 | 8 通过，115 个非 MySQL 用例按标记排除 | [专项终端记录](../logs/experiment_3/validation-20261221-bc2dd00/audit_mysql_final.txt) |
| 实验一 `app.evaluation.feedback_experiment` | 10 类 × 3，30/30，退出 0 | [终端](../logs/experiment_3/validation-20261221-bc2dd00/feedback.txt) · [案例表](../logs/experiment_1/0e662e5c-a5ae-427c-a163-ee5f75705f1b/experiment_results.csv) · [轨迹](../logs/experiment_1/0e662e5c-a5ae-427c-a163-ee5f75705f1b/execution_traces.jsonl) |
| 实验二 `app.evaluation.decision_experiment` | 14 类 × 3，42/42，退出 0 | [终端](../logs/experiment_3/validation-20261221-bc2dd00/decision.txt) · [案例表](../logs/experiment_2/76540cf7-7b27-4caf-a77b-bfe0db97b885/experiment_results.csv) · [轨迹](../logs/experiment_2/76540cf7-7b27-4caf-a77b-bfe0db97b885/execution_traces.jsonl) |
| 实验三 `app.evaluation.workflow_experiment` | 18 类 × 3，54/54，退出 0 | [终端](../logs/experiment_3/validation-20261221-bc2dd00/workflow.txt) · [汇总](../logs/experiment_3/7e9df82a-e20b-4e47-87ee-cddc9ae8e2be/experiment_summary.json) · [案例表](../logs/experiment_3/7e9df82a-e20b-4e47-87ee-cddc9ae8e2be/experiment_results.csv) |
| 实验三明细 | 54 条工作流轨迹，156 条合法图节点记录 | [元数据](../logs/experiment_3/7e9df82a-e20b-4e47-87ee-cddc9ae8e2be/experiment_metadata.json) · [工作流 JSONL](../logs/experiment_3/7e9df82a-e20b-4e47-87ee-cddc9ae8e2be/workflow_traces.jsonl) · [节点 CSV](../logs/experiment_3/7e9df82a-e20b-4e47-87ee-cddc9ae8e2be/task_results.csv) |
| 补测与对账 | MySQL 专项、CLI、评价反例与三轮重算 | [专项脚本](../logs/experiment_3/validation-20261221-bc2dd00/audit_mysql.py) · [专项输出](../logs/experiment_3/validation-20261221-bc2dd00/audit_mysql_final.txt) · [对账脚本](../logs/experiment_3/validation-20261221-bc2dd00/audit_logs.py) · [对账输出](../logs/experiment_3/validation-20261221-bc2dd00/audit_logs.txt) |

原有测试和三个实验入口无意外失败。专项脚本前两次运行在验收脚本自身的通用日志字节类型处理、客户端错误来源断言处停止。修正脚本后从新实例完整重跑，保留了 [首次记录](../logs/experiment_3/validation-20261221-bc2dd00/audit_mysql.txt) 与 [第二次记录](../logs/experiment_3/validation-20261221-bc2dd00/audit_mysql_verified.txt)。专项最终退出 0 表示通过正向检查并复现了四个已知缺陷。未使用真实 LLM、正式数据库或第二个 MySQL 版本。标准实验三的 105 次提交未逐条从服务器通用日志独立重计，专项的目标查询则直接对照了服务器记录。证据存放在项目忽略跟踪的 `logs/` 中。

### 3.2 实验三评价指标与口径

三轮的节点终态、执行顺序、绑定值、阻塞边、转换序列和确定性指标一致。每轮合法工作流平均墙钟耗时为 82.48、77.03、78.99 ms。这里的毫秒数使用本次生成的日志，聚合时排除参考查询和日志写入。

| 指标 | 本次实测 | 当前口径及审查意见 |
| --- | ---: | --- |
| 实验案例通过率 | 54/54（100%） | 预期故障或非法图满足断言时可 PASS。P1-02 表明轨迹错误仍可能漏判。 |
| Workflow Validation Accuracy | 54/54（100%） | 对预期合法与非法工作流判定二分类，含 9 次非法图。 |
| Dependency Compliance Rate | 45/45（100%） | 按合法工作流计，通过所有已记录 RUNNING 事件核对上游成功和实际调用序列。非法图为不适用。轨迹完整性仍需补验。 |
| State Match Rate | 156/156（100%） | 预期和实际节点 ID 并集为分母，非法图没有节点终态，分母贡献为 0。 |
| Parameter Binding Accuracy | 24/24（100%） | 检查期望与实际参数名并集及值。无绑定时无分母贡献。真实日期等类型的评价缺陷见 P1-03。 |
| Failure Propagation Accuracy | 27/27（100%） | 只计预期或实际发生阻塞的工作流，比较阻塞集合。传播边和根因未纳入此判定。 |
| Node Execution Success Rate | 93/156（59.62%） | 预期合法图的全部计划节点为分母，含 30 个失败及 33 个阻塞。该比例衡量计划节点最终成功情况。 |
| Workflow Success Rate | 15/45（33.33%） | 45 次预期合法运行中，15 次所有节点成功，另有 27 次部分失败和 3 次整体失败。 |
| Result Correctness | 21/21（100%） | 仅计可对照参考结果的节点。无参考和参考不可评价不进该分母，配置了参考却不可评价会使案例判定失败。 |
| Average Workflow Latency | 79.50 ms | 45 次预期合法工作流的单调墙钟时间平均值，含图验证、本地处理、连接与等待时间。 |
| Blocked Task Count | 33 | 来自工作流节点终态，与节点表和 JSONL 一致。 |
| Submitted SQL Count | 日志口径 105 | 108 次执行器调用，其中 3 次为 E3-18 的本地校验拒绝。系统从 `execution` 阶段推断提交，真实服务器口径见 P1-01。参考查询和会话控制语句未计入。 |

分母为零时返回 JSON `null`。现有单测验证了全非法图分组的适用性，专项另验了空聚合。计划节点成功率、查询结果正确率和案例通过率回答三个不同问题。按本次日志可另算已标记提交节点中的成功比例 `93/105 = 88.57%`，该派生值仍受提交计数口径约束。

### 3.3 日志和可复现性

- 元数据记录实验 ID、Python/MySQL 版本、Git 提交与脏状态、数据及 Benchmark SHA-256、重复次数与配置。哈希已与文件重算一致。
- 工作流轨迹有工作流 ID、运行 ID、案例/实验 ID、重复序号、依赖图、计划拓扑顺序、实际执行器调用顺序、节点绑定、原始数据库错误消息与错误码、分类来源和阶段、状态轨迹、原因、`blocked_by`、最终状态、调用次数、提交计数和墙钟时间。节点 CSV 保存预期和实际终态及参考比较原因。预期拓扑与调用顺序需通过 `case_id` 与哈希锁定的基准文件关联。
- 用 `experiment_id / workflow_id / run_id / task_id` 对账了 54 条案例、54 条轨迹和 156 条节点记录，并对照终端 PASS 与汇总。实验一、二的 30 条及 42 条记录也通过终端、CSV 与 JSONL 关联检查。工作流 CLI 轨迹有运行 ID 与节点 ID，CLI 的独立调用未赋实验 ID。
- 九个新生成的实验数据日志经过本机已配置凭据值的匹配检查，未发现长度至少 8 的已知值。另核对了 CLI 轨迹不含本次真实临时数据库密码。现有脱敏仅替换已知值，绑定值、SQL 与错误文本可能含其他敏感业务数据，见 P2-03。

## 4. 问题清单

未发现足以推翻本次真库专项结果的 P0。以下 P1 会影响实验四的正式验收或比较基线。

| 优先级 | 问题、位置与原因 | 实验影响及复现 | 建议修改 |
| --- | --- | --- | --- |
| P1-01 | **提交数与服务器接收数混淆。** [SQLExecutor._execute](../app/database/sql_executor.py#L101) 在 `cursor.execute` 前进入 execution，[WorkflowExecutor.run](../app/workflow/workflow_executor.py#L63) 把该阶段当作已提交。单 SQL 的 [Orchestrator.run](../app/agent/orchestrator.py#L67) 同样根据阶段推断。 | 专项用 UTF-8 上游返回含中文标量，下游会话使用 ASCII。PyMySQL 编码失败，来源为 client，无服务器错误码。两个节点均被计为提交，`mysql.general_log` 只收到上游一条。会偏移失败率和调度实验中的 I/O 对照。 | 明确区分进入目标调用、驱动已发出请求及服务器接收可证实三个层级。在客户端编码失败时记录未提交，对发送结果不确定的情况显式标记。研究用的服务器接收指标以隔离实例侧观测校准，覆盖两个执行路径。 |
| P1-02 | **评价通过时缺少状态轨迹与传播边的完整性保证。** [dependency_compliance](../app/evaluation/workflow_experiment.py#L61) 检查已有 RUNNING 事件与调用顺序，[evaluate_case](../app/evaluation/workflow_experiment.py#L85) 以阻塞集合代替因果依据。 | 对真实六节点失败输出复制后删除 D 的所有事件、清空 D 的 `blocked_by`。状态仍为 BLOCKED，合规率、传播判定和案例判定均为真。此操作只针对评价输入，原始实测 D/F 的轨迹与边正确。 | 以每个计划节点为单位校验唯一完整轨迹、合法边、前序成功、终态和提交条件。独立根据图与前驱终态推导阻塞边，在评价中检查根因可追溯。对非法图同时断言空事件、空调用及零提交。 |
| P1-03 | **原生类型可正确执行但可能被基准判错。** [ExpectedWorkflow.bindings 和 evaluate_case](../app/evaluation/workflow_experiment.py#L41) 使用 JSON 任意值，再直接与数据库原生值做 Python `==` 比较。 | 专项中的真实 Decimal 12.50 和日期 2025-01-02 均成功传递并回读。评价侧以 JSON 字符串记录两值时，四个绑定仅匹配 2 个，案例 FAIL。直接相等还会把数值 1 与布尔 true 等同。 | 在评价层定义有类型的预期值表示，将预期和观测值按相同规则归一化并比较。覆盖 Decimal、日期、文本和数值/布尔类型区别。执行侧继续使用驱动原生值。 |
| P1-04 | **意外异常会中止整个工作流。** [WorkflowExecutor.run](../app/workflow/workflow_executor.py#L52) 捕获 `BindingError`，但调用执行器、分类和构造返回值时缺少异常边界。[SQLExecutor.execute](../app/database/sql_executor.py#L24) 的模板校验和驱动模板转换位于现有 try 之前。 | 通过节点执行器覆盖接口给 A 注入意外 `RuntimeError`，`run()` 向外抛异常，应继续的独立 I 在服务器无提交，也没有可记录的工作流终态。正常数据库错误路径已通过真实专项，本项证据为接口异常注入。 | 在验证与执行交界处明确预期本地异常，转换为带来源的节点失败并传播。对不可恢复错误保留已有节点轨迹和明确的运行级错误，区分业务节点失败与执行框架错误。 |
| P2-01 | **标准基准的独立结果断言和实验故障覆盖有限。** [基准 JSON](../data/workflow_benchmark.json)、[实验协议](experiment_3_protocol.md#L17) 和 [WorkflowCase](../app/evaluation/workflow_experiment.py#L53)。 | 查看 18 个 `expected.references`，仅五个案例非空。自环、工作流超时/连接异常、多分支失败、数据变更及端到端原生类型专项均在标准基准之外。这些已验证能力无法从基准 54 次 PASS 单独推断。 | 给含有实质输出的成功分支增加独立参考。把已有专项固化为可重复选择的实验组，分别汇报结构正确性、故障行为和结果覆盖。 |
| P2-02 | **结构非法输入缺少同一种日志终态。** [load_workflow](../app/workflow/input.py#L7) 对文件形态直接调用 `.get()`，[CLI 异常处理](../app/cli.py#L141) 在进工作流前输出错误并返回 2。重复 ID 的图日志还会因依赖字典键重复而丢失输入中同 ID 的两条定义。 | 用缺必填 SQL 的 JSON 或非对象列表元素调用 CLI。根据源码路径，结构异常在构造工作流时退出，无工作流 INVALID 轨迹。以重复任务 ID 运行 E3-15，轨迹保留拒绝原因，依赖映射只能保留每个键的一项。 | 明确区分 JSON/Schema 输入拒绝与合法 Schema 内的 DAG 无效。为前者记录结构化校验事件，对后者保留足以重现错误的任务索引与输入摘要。 |
| P2-03 | **脱敏覆盖与预期日志字段有限。** [ExperimentLogger.redact](../app/utils/logger.py#L12) 替换配置的字符串值，[log_workflow](../app/utils/logger.py#L37) 和 [评价记录](../app/evaluation/workflow_experiment.py#L223) 保留 SQL、绑定值和原始错误，未保存预期顺序及完整判定原因。 | 本次未发现已知凭据。检查同一运行的 JSONL 和节点 CSV，复核预期顺序须回查原基准，原始绑定和错误会直接保存。脱敏能力的判断来自源码，未用真实敏感业务数据做试验。 | 增加预期顺序、断言失败项和可评价覆盖数。对外共享时选用字段或按字段掩码，受控原始日志保留关联键及必要的诊断信息。 |
| P2-04 | **客户端墙钟超时反映等待预算。** [run_bounded](../app/utils/deadline.py#L9) 使用后台线程，等待超时后没有 join 或取消保证。[SQLExecutor](../app/database/sql_executor.py#L45) 另有服务端和网络超时。 | 源码可见调用者可先返回，底层操作依靠其超时收尾。已验证的是服务端 3024 路径。未在正式负载下测量客户端超时后的收尾延迟、连接数或后续节点与未收尾操作重叠。 | 实验四单独对齐工作流计时、连接占用和取消/确认策略，验证工作单元实际释放后调度器才回收资源预算。 |
| P3 | **工作流配置和展示用词可收敛。** [CLI 参数](../app/cli.py#L48) 顶层说明仅写单条 SQL，[WorkflowExecutor 构造函数](../app/workflow/workflow_executor.py#L15) 接受含单 SQL 修正与重试属性的完整 `RunConfig`。 | `workflow-run` 使用有效的 SQL 超时和行上限。仅阅读默认配置可能误以为工作流会执行修正和重试。标准实验元数据明确关闭，真实 CLI 用例证实可独立执行。 | 同时注明单条 SQL 与工作流入口。为下一阶段逐步明确工作流的配置边界，并核对架构文档、实验协议与实际计数口径。 |

## 5. 最终验收结论

**CONDITIONAL PASS（有条件通过）。** 实验三的固定 DAG、状态转换、数据驱动的结果传递和选择性失败传播均有真实 MySQL 证据。实验一和实验二的三轮结果一致。54/54 是此次基准断言的通过率。服务器级提交计量、传播轨迹校验和参考结果覆盖仍有表中所列缺口。实验四可开展复用设计，正式对照实验应在修复 P1 并重新验收后启动。

## 6. 下一阶段建议

1. 直接复用 `Workflow`、`SQLTask`、`ParameterBinding`、DAG 验证、标量参数解析及单次只读 SQL 执行和反馈模型。保留本轮顺序调度作为比较基线。
2. 并行调度前，明确就绪队列的所有权、状态事件和上游快照的同步边界、数据库连接预算、超时回收、冲突的终态写入及因果日志。为评价增加独立的服务器提交证据与完整轨迹检查。
3. 当前系统在 MySQL 8.0.31、固定只读演示数据和顺序执行范围内具备稳定的多 SQL 工作流执行能力。正式进入并行对照前，为节点意外异常、客户端超时收尾及类型期望建立可回归的专项。
4. 科研结论应复核三项证据链。使用独立参考及覆盖分母支持结果正确性，使用服务器可观测事件支持提交计量，使用状态事件及依赖边支持失败传播。修复后重跑相同基准与本报告专项，记录版本、哈希和计数定义。
