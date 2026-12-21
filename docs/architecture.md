# 系统架构

```mermaid
flowchart TD
    CLI["CLI 接收已有 SQL"] --> O["Orchestrator 管理单条 SQL 任务"]
    O --> V["SQL Validator 校验"]
    V --> Q["Executor 执行只读查询"]
    Q --> F["Feedback Analyzer 分类"]
    F --> D["Decision Maker 决策"]
    V -->|拒绝| D
    D -->|RETRY| V
    D -->|REPAIR 且工具可用| R["读取 Schema，调用 SQLRepairer"]
    D -->|REPAIR 且工具关闭或缺失| T
    R -->|合格候选| V
    D -->|ACCEPT 或 TERMINATE| T["RunResult 和完整轨迹"]
    R -->|修正失败| T
    T --> B["Benchmark 独立比较参考结果"]
```

## 边界与接口

| 组件 | 主要接口 |
| --- | --- |
| `connection` | `make_engine` 建立 SQLAlchemy/MySQL 连接，`check_database` 探测版本 |
| `schema_reader` | `SchemaReader.read(timeout)` 反射表名、字段类型和主键，返回文本 |
| `sql_validator` | `validate_sql(sql, database)` 返回解析树或拒绝理由 |
| `sql_executor` | `SQLExecutor.execute(sql, timeout)` 返回 `ExecutionResult` |
| `feedback_analyzer` | `analyze(result)` 将原始结果和 MySQL 错误映射为 `Feedback` |
| `decision_maker` | `DecisionMaker.decide` 处理策略、反馈类别和剩余预算 |
| `sql_repairer` | `SQLRepairer.propose` 组织修正输入并校验 JSON 提案 |
| `orchestrator` | `Orchestrator.run(initial_sql, task_description, strategy)` 返回 `RunResult` |
| `benchmark_runner` | `BenchmarkRunner.run(cases, strategies, repetitions)` 配对实验并落盘 |

单次调用先执行 `SQLExecutor.execute`，然后按需用 `analyze` 获得分类反馈。闭环调用由 `Orchestrator.run` 使用同一执行接口，把分类反馈交给 `DecisionMaker`。只有获得 `REPAIR` 且修正工具可用时才调用 `SQLRepairer`。真实 SDK 属于 `repair` 可选依赖，实验二用 `MockLLM` 走同一提案接口。

实验一与实验二各自保留入口和判定条件。两者从 `experiment_setup.py` 复用临时 MySQL、故障执行器与反馈匹配，输出分别落在 `logs/experiment_1` 与 `logs/experiment_2`。

## 执行与安全

查询和修正提案都使用 MySQL 方言 AST 校验。不能解析或不能验证为只读的 SQL 在本地终止。通过校验后提交原始文本，保留 SQL 语义和 MySQL 原始错误。Benchmark 的语法案例选择了能通过 SELECT 结构检查、由 MySQL 8.0 拒绝的负数 LIMIT。

执行器设置 MySQL 会话级 `max_execution_time`、锁等待上限，并开启只读事务。不支持超时变量的服务端会收到兼容性终止结果。部署时仍须使用数据库级 SELECT 最小权限。[MySQL 会话变量](https://dev.mysql.com/doc/refman/8.0/en/server-system-variables.html#sysvar_max_execution_time) · [MySQL 只读事务](https://dev.mysql.com/doc/refman/8.0/en/set-transaction.html)

PyMySQL 的无缓冲游标保留前 `MAX_ROWS` 行并多探测一行，截断时丢弃连接。直接关闭带未读记录的流式游标会先读完这些记录。[PyMySQL 游标文档](https://pymysql.readthedocs.io/en/latest/modules/cursors.html)

单次 I/O 有数据库或 SDK 的超时，墙钟预算同时限制调用者等待。若 Windows 调度、第三方驱动或远程服务延迟响应，后台 I/O 可能在任务结束后短暂收尾。超时不会安排下一次执行或修正。数据库侧有独立期限，客户端返回超时不等同于服务端确认取消。

反馈分类为确定性规则。每次尝试都保存在 `attempts`。新轨迹中 `feedback.stage` 区分 validation（本地安全检查）、connection（连接）、session（会话设置）和 execution（执行用户查询）。`feedback.source` 区分 validator、driver、mysql、client 或 unknown。`submitted=true` 表示已到达驱动执行目标查询的调用点，收到服务端响应还要核对来源和错误码。`total_attempts` 统计这些提交，校验和连接失败仍保留尝试记录。旧日志缺少来源字段时无法仅凭 submitted 确认提交。

修正调用故障、不可用状态与候选信息附在触发 `REPAIR` 的尝试记录中。关闭修正时记录 `repair_disabled`，缺少可用工具时记录 `repair_unavailable`，两者均保留原始执行反馈并以终止状态返回。LLM 错误写入 `repair_error`。`repair_count` 统计向修正器发起的调用，`retry_count` 统计实际进入执行器的重试，`final_sql` 保存最后处理的 SQL。

## 将来接入多条 SQL

工作流可复用 `SQLExecutor`、`Feedback`、`DecisionMaker` 和 `SQLRepairer`，也可将 `Orchestrator.run` 作为一个独立执行单元。外层可维护任务 ID 与 `run_id` 的对应关系，使用 `case_id` 和 `experiment_id` 关联评价记录。参数绑定可在执行器的驱动调用处单独扩展，当前接口接收完整 SQL。上游结果由外层工作流传递，当前行集带 `truncated` 标记，只有完整结果才适合作为默认输入。依赖识别、调度和全局预算由后续编排层负责。
