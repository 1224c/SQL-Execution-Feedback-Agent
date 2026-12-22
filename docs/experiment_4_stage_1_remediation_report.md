# 实验四第一阶段 · 修复与重新验收

**结论为 PASS。** 给定静态 DAG 上的外部只读 SQL 已通过功能、回归、隔离 MySQL 专项和独立对账。可以将这版作为动态任务编排研究的静态对照组。当前证据支持功能正确性和每工作流的目标查询并发约束，性能加速与动态恢复机制需要另设实验。

## 版本与复现起点

分支为 `experiment/static-scheduling`，修复前 HEAD 为 `ab793a2b4c848b46ef64281d2dc074a71c3f1757`，实验三基线标签解引用后为 `bc2dd00e4e983102c9a9b04f04b2c9ea405e16ab`。初始工作区仅有两份未跟踪的历史验收报告。复验在该 HEAD 的本地修复工作树上运行。原验收报告、历史日志和实验三标签均保留。 [实验三原验收](experiment_3_validation_report.md) · [实验四原验收](experiment_4_stage_1_validation_report.md)

| 修复前的反例 | 修复后证据 |
| --- | --- |
| `max_workers=1`，A 暂停于驱动，客户端超时后 A、B 同时出现在 MySQL 进程列表，服务器实测峰值 2 | 同样的锁和 Event 下，A 原会话确认退出，服务器只接收 B，采样峰值 1。A 的后台线程在外层返回时仍存活，恢复后写入被拦截 |
| 保留合法状态轨迹，把成功链调用区间改成 C→B→A，旧评价仍通过 | 受控反例连同任务记录一起倒转调用区间，真实 MySQL 链另做同类反向评估，两个入口共享审核并拒绝该时间线 |
| UTF-8 上游成功，ASCII 下游编码失败，两次调用都计作提交，服务器只接收一条 | 工作流记录 2 次调用、2 次进入驱动、1 次确认接收。单 SQL 同类编码失败记录 1 次调用、1 次进入驱动及零次计入提交 |
| 单 SQL 适配器异常抛出，工作流串行 READY 计时随访问顺序变化 | 单 SQL 结构化终止，节点内部异常局部传播。串行与并行都从满足依赖的单调时刻量等待 |

旧代码复现保存在 [baseline audit](../logs/experiment_4_stage_1/remediation-base-ab793a2/audit.txt)。修复后专项定义见 [真实 MySQL 回归](../tests/test_mysql_remediation.py) 和 [调度回归](../tests/test_static_scheduling.py)。

## 计量与超时专项

| 层级 | 采集及分母 |
| --- | --- |
| 调度 | 每轮 `peak_concurrency` 从执行器调用的单调开始、结束事件扫线计算。`executor_calls` 的分母只含真正调用执行器的节点。阻塞、参数解析失败和无效图计零。调用区间包括取消确认 |
| 底层工作 | `worker_pending` 和 `cleanup_worker_pending` 是一次调用返回时的两个独立快照。`driver_calls` 计进入目标 `cursor.execute` 的调用。目标写入状态为 `not_sent`、`unknown`、`sent` 或 `server_confirmed` |
| 驱动发送与确认 | `submitted_sql_count` 和单 SQL 的 `total_attempts` 汇总 `sent` 与 `server_confirmed`。`server_confirmed_count` 单列目标查询响应，`unknown_send_count` 单列进入写入但写出状态不明。收到错误响应也可证明服务器接收 |
| MySQL 在途与接收 | 专项用仅限标记目标 SQL 的 `information_schema.PROCESSLIST` 采样峰值，以同一隔离实例的 `mysql.general_log` 盘点接收及会话 ID。观测、控制连接、会话初始化和参考 SQL 均在目标查询的分母之外 |

客户端预算到期就关闭该执行的写入入口。已经进入写入的请求按可能占用数据库容量处理，直到获得终结并完成底层调用，或确认原会话退出。收尾等待预算为 2 秒，`cleanup_time_ms` 单记其实际耗时，工作流总时长涵盖收尾等待。确认失败时，本轮停止新查询入场，已运行节点各自收尾。下表实测采用单工作流限额。详细流程见[调度架构](scheduling_architecture.md)。

| 真实 MySQL 场景 | 配额 | 外层峰值 | 服务端采样峰值 | 调用 / 进入驱动 / 服务器接收 | 判定 |
| --- | ---: | ---: | ---: | --- | --- |
| A 在发送边界暂停 | 1 | 1 | 1 | 2 / 2 / 1 | 5 次非空采样只见 B。A 为客户端 TIMEOUT、`not_sent`、`session_gone`，收尾 29.86 毫秒，B 成功，A 的后继阻塞 |
| A 已发且被元数据锁阻塞 | 1 | 1 | 1 | 2 / 2 / 2 | 65 次非空采样依次见 A 和 B。A 收尾为 `session_gone`，确认耗时 41.67 毫秒，然后 B 推进 |
| 两个独立根持表锁的受控重叠 | 2 | 2 | 2 | 2 / 2 / 2 | 两个不同 MySQL 会话同时在途，解锁后均成功、检查原会话已回收 |
| 下游 ASCII 编码失败 | 1 | 1 | 未采样 | 2 / 2 / 1 | `TYPE_ERROR` 由客户端产生，下游 `not_sent` |
| 注入控制确认失败 | 1 | 1 | 未采样 | 1 / 1 / 1 | `unconfirmed`，独立待执行 B 无调用，依赖 A 的 C 阻塞 |
| 注入写入未知结果 | 1 | 1 | 未采样 | 1 / 1 / 0 | `unknown_send_count=1`，独立控制确认旧会话退出 |
| 自环及参数或安全校验拒绝 | 1 | 0 | 未采样 | 0 / 0 / 0 | 自环无事件和目标接收，参数及安全拒绝为 `validation` |
| 连接拒绝、字段错误、校验拒绝汇聚 | 4 | 3 | 未采样 | 4 / 2 / 2 | MySQL 1054、驱动 2003、Validator 拒绝分层保留，汇聚三条阻塞边，独立 G 成功 |

隔离库将 `Engineering` 从 ID 1 改到 ID 3，使用同一图和执行器重跑。两个下游的绑定同时从 1 更新为 3，汇聚结果从 `(2, 6)` 变为 `(2, 8)`，与独立参考一致。标准用例与专项覆盖空结果、多行、NULL、缺列、截断及多分支失败。MySQL 原生定点小数、日期、整数和含引号、反斜线、中文及 `%` 的文本通过绑定回读。布尔类型用受控评价精确检查，防止 Python 将 `True` 与 `1` 判为相等。

## 问题逐项关闭

| 原条目 | 修复、代码位置与证据 | 状态 |
| --- | --- | --- |
| 四 P0-01 | [写入生命周期](../app/database/query_lifecycle.py) 与 [SQLExecutor 收尾](../app/database/sql_executor.py) 关闭写入、控制连接终止并核验、失败后封存容量。真实 MySQL `late`、`sent`、`overlap`、`unconfirmed` | 关闭 |
| 四 P1-01 | [工作流审核](../app/evaluation/workflow_audit.py) 将每一步连接到单调时间线，逐边核验成功发布。真实与受控逆序负例、删除阻塞轨迹、清空阻塞原因和伪造峰值均被拒绝 | 关闭 |
| 四 P1-02 | [执行证据模型](../app/schemas.py) 与 [工作流汇总](../app/workflow/workflow_executor.py) 使用 I/O 记录。专项 `encoding`、`uncertain`、`precheck`、`multifail` 与实验一真实数据库错误 | 关闭 |
| 四 P1-03 | [单 SQL Orchestrator](../app/agent/orchestrator.py) 和 [SQLExecutor](../app/database/sql_executor.py) 返回来源为 `client` 的内部错误，日志仅保留诊断类型。单 SQL 适配器异常、工作线程异常和真实原始错误码回归 | 关闭 |
| 四 P1-04 | [工作流上下文](../app/workflow/workflow_executor.py) 分开记录满足依赖和调度 READY。两个根节点且配额 1 的串行及并行回归验证同一计时口径 | 关闭 |
| 四 P2-01 | [运行元数据及评价](../app/evaluation/workflow_experiment.py) 保存版本、配置、命令、哈希及分母。1/2/4/8 槽位受控 Barrier、60 轮混合图及上述 MySQL 专项归档 | 关闭 |
| 四 P2-02 | [共享日志](../app/utils/logger.py) 保留类型、形状、判定失败项、参考哈希和比较理由。独立对账核验结果引用及事件。共享日志省略原始行和值，重新比较内容需使用合成基准重跑 | 关闭于共享证据范围 |
| 四 P3 | [架构](scheduling_architecture.md) 更新三层并发与确认机制，[原开发报告](experiment_4_stage_1_report.md) 标为历史 | 关闭 |
| 三 P1-01 | [单 SQL 计数](../app/agent/orchestrator.py) 与 [工作流计数](../app/workflow/workflow_executor.py) 均采用 I/O 证据。两个入口共享 `encoding` 专项，连接失败与阶段校验亦做对账 | 关闭 |
| 三 P1-02 | [串行评价入口](../app/evaluation/workflow_experiment.py) 复用严格审核，校验完整状态轨迹、阻塞边和非法图零调用。负例覆盖删除节点轨迹、阻塞原因、虚假峰值 | 关闭 |
| 三 P1-03 | [绑定期望类型](../app/evaluation/binding_expectations.py) 解码 JSON 类型并作严格比对，真实原生值和布尔反例通过 | 关闭 |
| 三 P1-04 | [调用封装](../app/workflow/schedulers/base.py) 和 [图运行](../app/workflow/workflow_executor.py) 保证节点失败局部传播。调度错误携带部分轨迹，CLI 记录事件。测试包含适配器异常、独立节点和不完整调度器 | 关闭 |
| 三 P2-01 | [扩充基准](../data/workflow_benchmark.json) 加至每轮 30 个独立参考节点。专项把自环、连接断开、数据变更、原生类型和多分支失败固化为可选择测试 | 关闭 |
| 三 P2-02 | [CLI](../app/cli.py) 输出结构输入错误事件及文件哈希。非法 DAG 结果的 `input_tasks` 保留重复 ID 的任务声明。非法输入隐私与自环零接收均覆盖 | 关闭 |
| 三 P2-03 | [日志](../app/utils/logger.py) 与 [评价记录](../app/evaluation/workflow_experiment.py) 保存预期顺序与失败项，移除原值、原 SQL 与驱动错误消息。测试向绑定和 MySQL 错误放入未配置的敏感字符串，检查共享日志 | 关闭于共享证据范围 |
| 三 P2-04 | [有界收尾](../app/database/sql_executor.py) 区分等待和取消，用 MySQL `late`、`sent`、`unconfirmed` 专项校准 | 关闭 |
| 三 P3 | [实验三协议](experiment_3_protocol.md) 与 [CLI](../app/cli.py) 明确单 SQL 和工作流用途与配置。默认串行兼容调用方式保留 | 关闭 |

## 命令、环境和结果

Windows，Python 3.13.9、pytest 9.2.0、MySQL 8.0.31。将本机 MySQL 8 的 `bin` 加入 `PATH`。验收启动自有进程、独立数据目录和随机端口，用临时只读账户运行 SQL。只有专项观察者在隔离库写种子数据、加锁并开启接收日志。测试子进程禁用 `.env`，注入隔离库设置。工作流标准基准为 SQL 等待 5 秒、最多保留 1000 行，截断专项保留 1 行，定时故障专项将服务器执行上限设为 50 毫秒。工作流修复和重试关闭。实验二修复动作使用固定 Mock 回复，随后执行真实 SQL。

```powershell
$env:PATH = 'D:\mysql\mysql-8.0.31-winx64\bin;' + $env:PATH
$env:PYTHONUTF8 = '1'
$env:PYTHON_DOTENV_DISABLED = '1'
$evidence = 'logs/experiment_4_stage_1/remediation-final'
New-Item -ItemType Directory -Path $evidence -Force | Out-Null
$python = '.venv/Scripts/python.exe'
& $python scripts/pytest_isolated_mysql.py -v -s *> "$evidence/full_pytest_acceptance.txt"
& $python -m app.evaluation.feedback_experiment --repetitions 3 *> "$evidence/feedback_experiment.txt"
& $python -m app.evaluation.decision_experiment --repetitions 3 *> "$evidence/decision_experiment.txt"
& $python -m app.evaluation.workflow_experiment --repetitions 3 *> "$evidence/workflow_experiment.txt"
& $python -m app.evaluation.scheduling_experiment --scheduler serial --repetitions 3 *> "$evidence/scheduling_serial.txt"
foreach ($limit in @(1, 2, 4, 8)) {
    & $python -m app.evaluation.scheduling_experiment --scheduler dag_parallel --max-workers $limit --repetitions 3 *> "$evidence/scheduling_$limit.txt"
}
& $python scripts/reconcile_static_scheduling.py $evidence --pytest-log full_pytest_acceptance.txt *> "$evidence/reconcile_acceptance.txt"
```

| 文件 | SHA-256 |
| --- | --- |
| `data/init_demo.sql` | `7e92e07b328993654c47a93b29566ed410547db3152128c3e29743bd4dee5a01` |
| `data/benchmark.json` | `03539ed0a97397bfdbc1851f90497ca68fde90c19fe021746619aed1055e85cc` |
| `data/workflow_benchmark.json` | `9db89c24b271d6e54a6ab3187e448aaa3a071f76798fc53d070707d23d30a076` |
| `uv.lock` | `8eb6aeca9058493daa92e7426883bf93c79f359ab85482c073cb2a84611e17dc` |

全量 pytest 为 **175 通过、0 失败、0 跳过**，耗时 15.13 秒。驱动边界注入、连接锁和收尾专项均在隔离的真实 MySQL 上运行。 [全量测试原始日志](../logs/experiment_4_stage_1/remediation-final/full_pytest_acceptance.txt)

| 验收项 | 三轮结果 | 执行器 / 驱动 / MySQL 响应 | 标准峰值 | 配对一致 |
| --- | ---: | --- | ---: | ---: |
| [实验一](../logs/experiment_1/54c868f3-a2bf-4c83-aac8-52089fb725c7) | 30/30 | 27 / 24 / 24 | 不适用 | 不适用 |
| [实验二](../logs/experiment_2/e8cc13e7-a320-47a4-a9de-be2a5f090170) | 42/42 | 57 / 48 / 48 | 不适用 | 不适用 |
| [实验三默认串行](../logs/experiment_3/92f015b5-2ce2-4ab7-b5df-179645f4edf7) | 54/54 | 108 / 105 / 105 | 1 | 不适用 |
| [实验四 serial](../logs/experiment_4_stage_1/2b6f8f0a-c1af-4fa1-854a-ac8cbae438a3) | 54/54 | 108 / 105 / 105 | 1 | 不适用 |
| [实验四并行 1](../logs/experiment_4_stage_1/d8eb14cd-8295-4b9a-b36d-0a3519824012) | 108/108 | 216 / 210 / 210 | 1 | 54/54 |
| [实验四并行 2](../logs/experiment_4_stage_1/5b5c9d80-c072-4c8a-8c93-b6db251a6dc1) | 108/108 | 216 / 210 / 210 | 2 | 54/54 |
| [实验四并行 4](../logs/experiment_4_stage_1/ef542da4-c05e-48b4-b6e4-58831be47120) | 108/108 | 216 / 210 / 210 | 3 | 54/54 |
| [实验四并行 8](../logs/experiment_4_stage_1/0714fd67-b450-4691-ad99-fda86d8e52d0) | 108/108 | 216 / 210 / 210 | 3 | 54/54 |

四组配对行包含各 54 次串行和并行。每种策略每个配置均有 45 个合法图通过依赖审核、9 个无效图零调用、24/24 绑定匹配、90/90 参考结果一致。90 个参考来自每轮 18 案例中的 14 个案例，覆盖 31 个成功节点位置中的 30 个，留下截断的源结果用于验证下游拒绝绑定。实验三的 156/156 状态、27/27 传播、45/45 依赖合规及 33 个阻塞在三轮日志中确定复现，参考拓扑和提交、开始、完成顺序均正确。标准用例无发送未知。标准峰值只反映基准的实际 DAG 和执行器区间。宽度受控 Barrier 分别达到 1/2/4/8，60 次混合 DAG 得到 30 次完全成功与 30 次预期局部失败，核验了无重复调用、终态齐全、结果隔离和跨层推进。

独立对账脚本直接扫描 JSONL 调用边界和上游发布时刻、复算峰值及调用数、按 MySQL 会话 ID 对照服务器接收，并核对终端、CSV、JSONL 与汇总。标准基准报表的服务器响应数来自驱动观测。专项使用隔离 MySQL 一侧的接收记录校准这一口径。原始命令输出和路径索引位于 [验收日志](../logs/experiment_4_stage_1/remediation-final)，独立对账位于 [reconcile_acceptance.txt](../logs/experiment_4_stage_1/remediation-final/reconcile_acceptance.txt)。

## 适用范围

当前限额以单次工作流为单位。控制连接和连接初始化可产生额外会话，多个工作流同时执行时没有进程级协调。客户端与服务端的采样来自不同层，真实服务器重叠的受控峰值验证到 2，受控调度器槽位验证到 8。结果来自一台隔离 MySQL 8.0.31，服务端的并发证据采用锁控制与进程列表抽样。原生类型、故障行为及因果证据可复现。后续的工作流级快照、请求跨实例路由、动态改图、自动恢复、LLM 编排、分布式调度及性能结论各需独立实验。
