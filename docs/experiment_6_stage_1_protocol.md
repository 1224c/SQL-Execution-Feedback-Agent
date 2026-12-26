# 实验六第一阶段 · 实验协议

本实验控制相同的外部 SQL、数据种子和执行引擎，分别观察规则对照、Mock 规划以及获准后真实模型规划。评价答案与参考 SQL 独立保存。输入数组的顺序可打乱，规划依据须来自声明、AST 或任务描述。 [输入集](../data/auto_dag_benchmark.json) · [评价定义](../data/auto_dag_expectations.json)

| 组别 | 案例 |
| --- | --- |
| 图形结构 | E6-01 单节点、02 独立节点、03 链、04 分叉、05 汇聚、06 菱形、07 独立多链 |
| 来源与语义 | E6-08 参数异名、09 外部输入、10 同表独立、11 多候选、12 缺生产者、13 类型冲突 |
| 故障挑战 | E6-14 循环依赖、15 非法 JSON。单列统计 |
| 稳定性及约束 | E6-16 输入乱序、17 外部硬顺序 |
| 保留集 | E6-06、07、16，不提供给生产 Planner 作示例 |

## 指标与分母

| 指标 | 口径 |
| --- | --- |
| 案例符合率 | 全部运行。明确预期的拒绝或澄清可以通过 |
| 结构合法率、规划语义正确率 | 前者为全部运行中成功提交的比例，后者以预计应生成有效初始图的案例为分母 |
| 必要依赖精确率与召回率 | 精确率以预期可规划案例的实际边数为分母。召回以必要边数为分母。DATA 逐边核对，业务顺序按可达性核对。额外合法冗余须在评价侧声明，单独计量 |
| 参数绑定正确率 | 规划以评价侧声明的必要绑定为分母。运行以已调用节点的必需参数为分母，对照实际外部值与上游原生结果 |
| 节点覆盖 | 分别以全部请求节点和已提交计划原始节点为分母 |
| 正确与不必要澄清 | 分别以期望澄清案例及其他案例为分母。Rule-only 模式单独定义其能力预期 |
| SQL 成功、依赖与目标正确 | 按有执行证据的轮次分别计量。目标正确要求 Agent 支持结论与独立参考匹配，合法计划、MySQL 成功与目标支持各自记录 |
| 实际接收与违规执行 | 在隔离 MySQL 的 `general_log` 按目标标签和会话对账。记录实际接收、驱动响应、执行器调用和未提交计划的目标 SQL 违规次数。独立参考查询排除在目标 SQL 计数之外 |
| 系统开销 | 分阶段记录规则分析、规划、校验、构建、语义审查、SQL 与整体耗时。区分模型替身与真实请求。无供应商用量时 Token 记录为不可用 |

## 运行与数据隔离

日常 CLI 的运行模式使用 `.env` 中的 MySQL 连接。下面的基准在 `PATH` 中寻找 `mysqld` 并启动项目独立实例。`plan-only` 不启动 MySQL。

```powershell
uv run python -m app.cli auto-dag-plan --file data/auto_dag_demo.json --agent-mode mock
uv run python -m app.cli auto-dag-run --file data/auto_dag_demo.json --agent-mode mock --scheduler dag_parallel --max-workers 4
uv run python -m app.evaluation.auto_dag_experiment --mode mock --repetitions 3
uv run python -m app.evaluation.auto_dag_experiment --mode rule --plan-only --repetitions 3
uv run python scripts/pytest_isolated_mysql.py -v -s
uv run python scripts/validate_auto_dag_real.py
```

保存 Mock 与 Rule-only 两轮命令的标准输出后，可把两个文件传给 `scripts/reconcile_auto_dag_experiment.py`。该脚本重新从公开结构证据复算计划哈希、前置发布时序、目标 SQL 会话和乱序配对，不连接数据库或模型。

## 真实模型小样本预登记

`scripts/validate_auto_dag_real.py` 默认只走无付费的 Mock 干跑并检查 Real 配置。真实计划样本固定选择 E6-03、05、16、08、10、11，覆盖链、汇聚、乱序、异名、同表独立与歧义。每案至多一次初始规划请求，共至多 6 次。使用同一个全局预算包装器，单次最多 1536 个输出 Token，SDK 重试为零，遇连接错误或超时停止。

新增预算授权后，`--allow-paid-requests --budget 6` 只做规划。额外明确授权时，可用 `--budget 11 --execute-case E6-08` 在隔离 MySQL 执行一条已通过计划评价的工作流，附加阶段包含原有运行时计划审查、检查点与最终审查。11 次尝试的输出上限合计 16896 Token，输入用量另由提供商返回。预算不足、计划不合法或前置样本未完成时不启动完整执行。实验五此前的预算属于历史实验，本轮未使用。
