# SQL-Execution-Feedback-Agent

本项目用于《基于执行反馈的多条 SQL 任务编排研究》。实验一和二提供单条 SQL 执行、反馈分类和规则决策。实验三加入固定 DAG 和状态管理。实验四第一阶段在同一执行接口上提供串行基线与有界 DAG 并行调度。输入是外部已生成的 MySQL 查询，工作流依赖由实验设计者指定。

查询是否执行成功由数据库反馈给出，查询结果是否正确由 Benchmark 使用独立的参考结果评价。SQL 修正是单条闭环的可选辅助操作。实验三每个节点最多调用一次执行器，依赖和 SQL 在工作流运行期间固定。

## 安装与配置

需要 Python 3.11+ 和 MySQL 8.0+。以下命令在项目根目录运行，示例使用 Windows PowerShell。

```powershell
uv sync
Copy-Item .env.example .env
```

没有 uv 时可使用标准虚拟环境。以下直接调用虚拟环境中的 Python，无需修改 PowerShell 脚本执行策略。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install . --group dev
```

使用 venv 时，将后续命令开头的 `uv run python` 改为 `.\.venv\Scripts\python.exe`。已经设置的环境变量优先于 `.env`。请勿提交包含凭据的 `.env`。

### 初始化 MySQL 演示库

使用有建库权限的管理员账户打开 MySQL 客户端。

```powershell
mysql --host=127.0.0.1 --port=3306 --user=root --password --default-character-set=utf8mb4
```

从项目根目录打开客户端后执行下面的命令。脚本用于新演示库，运行一次即可。替换示例口令，并按实际客户端地址调整账户 Host。

```sql
SOURCE data/init_demo.sql
CREATE USER 'sql_agent_reader'@'127.0.0.1' IDENTIFIED BY '替换为实际强密码';
GRANT SELECT ON sql_agent_db.* TO 'sql_agent_reader'@'127.0.0.1';
```

在 `.env` 填写以下连接信息。Agent 应使用**只有目标实验库 SELECT 权限**的账户。SQL 解析和只读事务只是防御层，不能代替 MySQL 权限隔离。请使用独立实验库。

```dotenv
DB_HOST=127.0.0.1
DB_PORT=3306
DB_USER=sql_agent_reader
DB_PASSWORD='替换为实际强密码'
DB_NAME=sql_agent_db
DB_CHARSET=utf8mb4
```

```powershell
uv run python -m app.cli check-db
```

### 启用或关闭辅助修正

基础安装支持单次执行、规则决策、重试和 Mock Repair。需要调用真实模型时安装可选依赖，再按所用服务商填写 `.env`。使用 venv 时可执行 `pip install ".[repair]"`。

```powershell
uv sync --extra repair
```

启用真实修正后，带 `uv run` 的命令使用 `uv run --extra repair python`，保留环境中的 SDK。

```dotenv
LLM_API_KEY=
LLM_BASE_URL=
LLM_MODEL=
LLM_TEMPERATURE=0
LLM_TIMEOUT=60
REPAIR_ENABLED=true
```

兼容服务填写服务商提供的 API Base URL 和模型 ID。使用 OpenAI 官方接口时可留空 `LLM_BASE_URL`，由 SDK 采用其默认地址。该接口只接收 SQL、任务描述、字段结构和错误反馈等修正上下文。使用非本地服务时，选择适合发送到该服务的实验 SQL 和任务描述。

设置 `REPAIR_ENABLED=false` 或在 `run`、`benchmark` 命令中传入 `--no-repair`，可以保留反馈决策和有限重试，同时关闭修正调用。产生 `REPAIR` 决策时，轨迹保留请求，任务以 `repair_disabled` 终止，`repair_count` 为 0。未配置可用 SDK、模型或密钥时对应 `repair_unavailable`。`--max-repairs 0` 继续表示决策层的修正预算为零。

## 执行与实验

### 实验一 · SQL 执行与反馈获取

在项目根目录运行以下命令。需要 PATH 中有 MySQL 8 的 `mysqld`。脚本在本机随机端口启动临时实例，加载项目自带的演示数据，结束后关闭实例并清理临时目录。无需配置 .env 或模型。

```powershell
uv run python -m app.evaluation.feedback_experiment --repetitions 3
```

每轮包含九个目标场景和一条本地拒绝对照。按终端给出的目录打开 `logs/experiment_1/<实验ID>/experiment_results.csv`，再用 run_id 对照同目录的 JSONL。PASS 表示实际反馈符合预期，故意触发错误也可通过。检查阶段、来源与错误码，尤其比较 syntax（MySQL 1064）、validation（校验器拒绝，未提交）、connection（驱动 2003，未提交）。timeout 将服务端上限设为 50 ms，客户端等待上限为 5 秒，只接受真实 3024。permission 使用仅可读取 department 的临时账户查询 employee。仅 semantic 独立比较参考查询，预期 correct 为 False，其余留空。

### 实验二 · 执行反馈驱动的行动决策

沿用实验一的临时 MySQL 环境，运行以下命令。

```powershell
uv run python -m app.evaluation.decision_experiment --repetitions 3
```

每轮 14 组。打开终端显示的 `logs/experiment_2/<实验ID>/experiment_results.csv`，按行比较预设行动 expected、实际行动 actual、反馈 feedback 和决策原因 reasons。用 run_id 在同目录 JSONL 中查看 SQL、错误来源和每一步行动。PASS 要求反馈、来源、行动序列、修正和重试次数、最终状态均符合预设。按通过任务数除以总任务数计算符合率，终止也可能符合预期。

先看 recovered 与 disconnected。首次都访问未监听端口，前者重试改回有效端口，后者仍使用故障端口。再比较 timeout_default、timeout_short 和 timeout_retry，服务端超时均为 50 ms。默认终止，允许重试但剩余时间不足 5 秒也终止，预算充足则仅重试一次。未知类别用真实 MySQL 1242 触发。修正请求由本地 Mock 返回固定提案并在 MySQL 重执行，测试目标是规则决策与动作落实，模型质量和语义正确性另行评价。

### 实验三 · 多条 SQL 任务依赖与状态管理

使用当前 `.env` 的只读数据库运行一个工作流。输出包含工作流最终状态、节点状态、绑定参数、计划及实际顺序。工作流全部成功时退出码为 0，部分失败、失败或非法时为 1，配置或读取错误为 2。轨迹存入 `logs/workflow_runs/<运行ID>/workflow_traces.jsonl`，目录前缀可用 `LOG_DIR` 配置。

```powershell
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001
```

在独立临时 MySQL 上运行科研 Benchmark。完整实验共有 18 个案例，也可以用 `--case-id` 指定案例。命令不需要安装 `repair` 可选依赖。

```powershell
uv run python -m app.evaluation.workflow_experiment --repetitions 3
uv run python -m app.evaluation.workflow_experiment --case-id E3-07 --repetitions 3
```

实验输出存入 `logs/experiment_3/<实验ID>/`。先读 `experiment_summary.json`，再按 `run_id` 查 `experiment_results.csv`、`task_results.csv` 与 `workflow_traces.jsonl`。`experiment_metadata.json` 保存环境、案例与初始化脚本哈希。

示例的上游从 MySQL 查询工程部门 ID，下游的人数和平均工资查询用 `:department_id` 接收该值。前置节点失败时，依赖分支进入 `BLOCKED`，无关节点继续。拓扑顺序和绑定规则见[工作流架构](docs/workflow_architecture.md)，完整场景和指标见[实验三协议](docs/experiment_3_protocol.md)。

### 实验四第一阶段 · 固定 DAG 静态调度

用当前 `.env` 的只读数据库执行同一工作流。默认调度器为 `serial`，有效并发数为 1。并行模式默认 4，也可设为任意正整数。串行命令传入大于 1 的并发数时返回配置错误。

```powershell
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler serial
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler dag_parallel --max-workers 2
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler dag_parallel --max-workers 4
uv run python -m app.cli workflow-run --file data/workflow_benchmark.json --workflow-id workflow_001 --scheduler dag_parallel --max-workers 8
```

在隔离的临时 MySQL 上运行调度验证。指定 `dag_parallel` 时，每个案例都会配对执行串行基线。两种策略的日志可通过 `case_id` 和 `repetition` 对照。并行案例核对节点集合、依赖、状态、反馈、绑定、结果与线程槽位上限。串行案例仍核对精确顺序。

```powershell
uv run python -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3
uv run python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers 4 --repetitions 3
uv run python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers 2 --case-id E3-07 --repetitions 3
```

单工作流输出包含参考拓扑顺序、调度提交顺序、执行器调用顺序、完成顺序和观测峰值。实验输出位于 `logs/experiment_4_stage_1/<实验ID>/`，汇总表记录策略对照，JSONL 保留每个节点的状态、时间和并发变化。`max_workers` 在每轮内约束目标 SQL 的在途数。客户端等待到期后单列收尾耗时，确认原查询已退出才复用容量。收尾未确认时，本轮停止接纳新 SQL。详见[调度架构](docs/scheduling_architecture.md)。

[调度架构和字段定义](docs/scheduling_architecture.md) · [实验四第一阶段报告](docs/experiment_4_stage_1_report.md)

### 实验五 · 多智能体 SQL 编排

输入是外部提供的 SQL DAG、任务目标与可选检查点。检查点先读取真实节点反馈，再决定是否释放后继。需要调整时保存产物与结构化建议，等待人工处理。日常 CLI 使用当前 `.env` 的数据库配置。

```powershell
uv run python -m app.cli agent-workflow-run --file data/agent_workflow_benchmark.json --workflow-id agent_008 --agent-mode mock
uv run python -m app.cli agent-workflow-run --file data/agent_workflow_benchmark.json --workflow-id agent_008 --agent-mode static
uv run python -m app.cli agent-workflow-run --file data/agent_workflow_benchmark.json --workflow-id agent_008 --agent-mode real --scheduler dag_parallel --max-workers 4
```

真实模式使用本地 `.env` 的 `LLM_API_KEY`、`LLM_MODEL` 和 `LLM_BASE_URL`，需安装 `repair` 可选依赖。DeepSeek 可使用 `https://api.deepseek.com` 与 `deepseek-flash`。真实 Agent 请求每次最多 512 个输出 Token，SDK 重试为零。运行预算由 `--max-model-calls` 和 `--max-agent-rounds` 控制。下面的真实专项使用隔离数据，三场景合计最多 14 次请求，遇到连接或超时失败即停止。

```powershell
uv run python -m app.evaluation.agent_orchestration_experiment --mode mock --repetitions 3
uv run python -m app.evaluation.agent_orchestration_experiment --mode static --repetitions 3
uv run python scripts/validate_agent_real.py logs/experiment_5/real-small-sample
```

SQL 执行成功、列与类型契约满足、整体目标支持分别记录。需要确认目标完成的输入应声明可验证的值级业务约束。缺少相关证据时，模型模式在最终审查保持 UNKNOWN 或请求澄清。静态模式仍按原 DAG 执行。

[多智能体架构](docs/multi_agent_architecture.md) · [实验五协议](docs/experiment_5_protocol.md) · [实验五最终验收](docs/experiment_5_final_validation_report.md) · [DeepSeek API 文档](https://api-docs.deepseek.com/)

### 实验六第一阶段 · 从外部 SQL 自主构建初始 DAG

`auto-dag-plan` 只分析、规划、校验并导出 DAG。`auto-dag-run` 在通过后复用原执行器与反馈检查点。输入文件声明 SQL、参数和结果契约，外部实值由驱动绑定。两条命令均支持 `rule`、`mock` 与配置好的 `real` 模式。

```powershell
uv run python -m app.cli auto-dag-plan --file data/auto_dag_demo.json --agent-mode mock
uv run python -m app.cli auto-dag-run --file data/auto_dag_demo.json --agent-mode mock --scheduler dag_parallel --max-workers 4
uv run python -m app.evaluation.auto_dag_experiment --mode mock --repetitions 3
uv run python -m app.evaluation.auto_dag_experiment --mode rule --plan-only --repetitions 3
uv run python scripts/validate_auto_dag_real.py
```

日常执行命令使用当前 `.env` 的 MySQL，基准使用隔离实例。真实模型专项默认干跑，需明确授权新的调用预算才会发送付费请求。

[初始 DAG 构建架构](docs/auto_dag_planning_architecture.md) · [实验六协议](docs/experiment_6_stage_1_protocol.md) · [实验六验收](docs/experiment_6_stage_1_report.md)

### 单条查询和策略对照

先运行一条有效查询。CLI 返回读取的行、完成状态和执行轨迹。

```powershell
uv run python -m app.cli run --sql "SELECT name, age FROM employee WHERE age > 25" --strategy direct
```

在模型配置完成后，使用一个缺失字段的查询触发真实反馈修正。

```powershell
uv run --extra repair python -m app.cli run --sql "SELECT name, employee_age FROM employee WHERE age > 25" --task-description "查询年龄大于 25 岁的员工姓名和年龄" --strategy feedback_repair
```

运行六个案例的完整对照实验。

```powershell
uv run --extra repair python -m app.cli benchmark --file data/benchmark.json --strategies direct,feedback_repair
```

可以重复传入 `--case-id` 选择多个案例，并调节重复次数与修正预算。

```powershell
uv run --extra repair python -m app.cli benchmark --case-id case_002 --case-id case_003 --strategies direct,feedback_repair --max-repairs 2 --repetitions 3
uv run python -m app.cli benchmark --strategies direct
```

| 配置 | 默认值 | 含义 |
| --- | --- | --- |
| `REPAIR_ENABLED` | true | 允许装配可用的修正工具 |
| `MAX_REPAIRS` | 3 | 每个任务允许的模型修正调用次数 |
| `MAX_RETRIES` | 1 | 每个任务允许的暂时性错误重试次数 |
| `MAX_TIMEOUT_RETRIES` | 0 | MySQL 3024 超时重试子限额，同时受 MAX_RETRIES 限制，且剩余预算需覆盖一次 SQL_TIMEOUT |
| `SQL_TIMEOUT` | 5 秒 | 每次数据库执行的墙钟等待预算，超时后最多再等待 2 秒确认收尾 |
| `TASK_TIMEOUT` | 90 秒 | 整体任务等待预算，含执行、Schema 和模型调用 |
| `LLM_TIMEOUT` | 60 秒 | 模型单次调用上限，进一步限制于剩余任务时间 |
| `MAX_ROWS` | 1000 | 最多保留的结果行数，另外探测一行判断是否截断 |
| `MIN_REPAIR_CONFIDENCE` | 0.6 | 接受修正提案所需的最低模型自报置信度 |
| `LOG_DIR` | `logs` | 执行轨迹和实验统计输出目录 |

`run` 查询成功退出码为 0，任务终止为 1。CLI 配置或运行异常为 2。Benchmark 完成后返回 0，各案例的终止结果进入统计。

## 模块与调用关系

```text
app/
├── cli.py, config.py, schemas.py
├── database/   连接、Schema、校验、单次执行
├── agent/      反馈分类、规则决策、单条控制器、可选修正
├── workflow/   依赖图、节点状态、参数解析和串行／并行调度
├── evaluation/ 实验入口、共用环境、基准与指标
└── utils/      超时、序列化与日志
data/           演示库和基准案例
tests/          单元与 MySQL 集成测试
docs/           架构与实验协议
```

| 目录 | 职责 |
| --- | --- |
| `app/config.py`、`app/schemas.py` | 环境配置，查询、反馈、修正提案和实验记录结构 |
| `app/cli.py` | 组装数据库、Agent 和实验模块，输出 JSON |
| `app/database/` | 管理连接，读取列和主键元数据，校验和流式执行 SQL |
| `app/agent/` | 分类反馈，执行决策，组织 Schema 与执行错误来请求修正，维护预算和轨迹 |
| `app/evaluation/` | 配对运行两种策略，独立执行参考 SQL，比较结果并计算指标 |
| `app/utils/` | I/O 等待预算、序列化和日志 |
| `data/`、`tests/`、`docs/` | 演示数据、测试和实验协议 |

CLI 把初始 SQL 交给控制器。控制器先校验输入，执行器也对独立调用执行安全校验。反馈分类优先使用 MySQL 错误码并保留原始信息。规则决策根据反馈和预算选择接受、重试、请求修正或终止。控制器只在需要且具备可用工具时读取 Schema 并请求修正。修正提案通过安全校验后才能执行。Benchmark 在评价侧运行参考 SQL。

### 从 Python 调用单条执行单元

```python
from app.agent.feedback_analyzer import analyze
from app.agent.orchestrator import Orchestrator
from app.config import Settings
from app.database.sql_executor import SQLExecutor

settings = Settings.load()
sql = "SELECT name, age FROM employee WHERE age > 25"
executor = SQLExecutor(settings.db, settings.run.max_rows)

# 单次执行取得原始结果，再独立分类。
raw = executor.execute(sql, timeout=settings.run.sql_timeout)
feedback = analyze(raw)

# 单条闭环，由控制器维护行动与预算。此例关闭修正调用。
config = settings.run.model_copy(update={"repair_enabled": False})
agent = Orchestrator(executor.execute, config, database_name=settings.db.name)
run = agent.run(sql)
```

单次接口返回查询行、阶段、来源、错误码、原始消息、耗时和截断标记。闭环接口另外返回 `attempts`、实际提交与重试次数和最终状态。下一阶段的编排层可用 `run_id` 关联自己的任务标识，并按工作流的预算选择调用方式。

### 输出与指标

- `logs/execution_traces.jsonl` 每行记录一个任务及其动作、错误类别与原始码、耗时和已知 Token 用量。日志保存结果摘要。CLI 单条执行仍会显示实际查询行。
- `logs/experiment_results.csv` 按实验 ID 和策略追加汇总，每次实验可通过同一 ID 与轨迹关联。
- 执行成功率衡量查询能否完成，结果正确率衡量可评价任务是否匹配参考答案。修正成功率按成功修正数除以模型修正尝试数计算。其余列记录平均重试、平均修正、平均整体耗时、平均可计量 Token 用量和终止率。空白指标表示分母为零。详见[实验协议](docs/experiment_protocol.md)。

## 测试

```powershell
uv run python -m pytest -m 'not mysql'
$env:RUN_MYSQL_TESTS = '1'
uv run python -m pytest -m mysql
Remove-Item Env:RUN_MYSQL_TESTS
```

MySQL 集成测试使用同一演示库及只读账户，覆盖连接、Schema、真实错误代码、截断和 Mock LLM 驱动的真实 SQL 重执行。测试不调用外部模型。配置模型后，可用前面的缺失字段命令验证真实 API。

本次交付已在独立 MySQL 8.0.31 实例上通过完整测试。修正链路使用 Mock LLM，通过填写 `.env` 的模型配置可验证实际模型服务。

## 常见问题

| 反馈 | 检查方式 |
| --- | --- |
| 连接失败或超时 | 先运行 `check-db`。核对服务状态、端口、主机和超时配置。 |
| 1044、1045 或 1142 | 核对密码、账户 Host 和对演示库的 SELECT 授权。 |
| 1054 或 1146 | 核对字段、表名和数据库名。使用 `feedback_repair` 可观察模型修正过程。 |
| `SAFETY_ERROR` | 检查是否为单条可解析的 SELECT。校验禁止跨库、加锁、文件写入、会话变量、提示和未允许的函数。若服务器启用 `ANSI_QUOTES` 或 `NO_BACKSLASH_ESCAPES`，当前实现会拒绝执行。 |
| 1193 或 3024 | 1193 表示服务端不支持所需会话变量，执行会停止。3024 为 MySQL SELECT 超时，默认终止。 |
| `invalid_llm_response` 或 HTTP 401/404 | 核对服务地址、模型 ID 和凭据。模型须返回符合约定的 JSON 对象。 |
| 正确率低于执行成功率 | 查看轨迹的 `evaluation_reason`；查询可以执行成功但返回不同数据。 |

架构、接口和后续复用点见[架构说明](docs/architecture.md)。
