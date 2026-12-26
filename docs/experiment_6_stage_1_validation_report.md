# 实验六第一阶段独立验收报告

论文《基于执行反馈的多条 SQL 任务编排研究》

验收对象：自主构建初始 SQL DAG

验收批次：`ec34961-review`

总体结论：**CONDITIONAL PASS**

系统确实能从外部 SQL、任务描述和端口契约构建初始 DAG。真实 DeepSeek 在预登记的 6 个 Plan-only 案例中生成 4 个正确计划，正确澄清 1 个案例，另有 1 个提案被拒绝。隔离 MySQL 验证了已提交计划的执行顺序、并行能力、参数来源及结果正确性。当前计划交付执行时缺少完整性复核，评价器存在漏检和统计口径问题。现阶段可开展第二阶段的受控机制设计与隔离原型，正式真实模型基线及可执行动态修改仍有验收门槛。

## 1. 范围、版本和环境

| 项目 | 核查结果 |
|---|---|
| 分支与 HEAD | `experiment/auto-dag-planning`，`d8813a13be4ae9dfb80a353367a1bbf4abf83054` |
| 实验五基础版本 | 当前 HEAD 即本地对照基线。实验六实现包含验收开始前已存在的工作区修改和未跟踪文件，提交号单独无法标识本次受测实现 |
| 实验六主要新增 | `app/auto_dag/`、`app/evaluation/auto_dag_experiment.py`、输入/期望/演示 JSON、真实样本与复算脚本、规划和 MySQL 测试及相关文档 |
| 相对实验五主要改动 | CLI 增加规划和规划后运行入口。数据库及工作流层增加外部和上游绑定、只读检查及执行跟踪相关支持。多智能体层增加初始 Planner/Verifier 协议、提示词和审计记录。另有 README 修改 |
| 实际环境 | Python 3.13.9，MySQL 8.0.31，pytest 9.2.0，openai 2.54.0，SQLGlot 28.10.1，Pydantic 2.14.4，PyMySQL 1.2.4 |
| 工作区和数据库 | 本次新增验收报告和证据，保留已有代码、测试、标准答案、Git 状态及历史日志。数据库测试使用项目隔离 MySQL 和独立 observer 账号 |
| 外部服务 | 经单独授权，DeepSeek 只用于本批 6 次初始规划请求。历史回归和数据库专项均未增加真实模型请求 |

阅读范围包括开发报告、协议、架构、Mermaid、实验五最终验收报告、生产调用链、原 Benchmark/期望、测试及原始日志。实验五既往真实模型结果只用于背景。本次实际运行和离线复算见[证据目录](../logs/experiment_6_stage_1/independent_validation/ec34961-review/)。

报告中的日志链接指向验收工作区。原始日志目录由 Git 忽略，GitHub 上可查看源码、测试与报告。

## 2. 调用链与研究边界

| 步骤 | 入口与实际行为 |
|---|---|
| 接收任务 | [CLI](../app/cli.py#L81) 注册 `auto-dag-plan` 与 `auto-dag-run`。 [运行入口](../app/auto_dag/runtime.py#L97) 用 [PlanningRequest](../app/auto_dag/schemas.py#L38) 解析外部 SQL、任务说明、输入输出端口、可选元数据和业务硬约束 |
| 结构分析 | [SQLDependencyAnalyzer](../app/auto_dag/analyzer.py#L116) 提取 SQL AST、表和投影、别名、参数占位符、推断或声明类型及候选来源。分析阶段记录的数据库元数据读取次数为零，元数据来自输入 |
| 提议边和绑定 | [AutoDAGCoordinator.plan](../app/auto_dag/coordinator.py#L79) 在 Rule-only 使用严格名称规则，在 Mock/Real 走 [PlannerAgent.generate_initial_plan](../app/multi_agent/roles.py#L13) 和 ModelSession。模型接收脱敏 SQL 模板、说明、类型、候选及显式业务顺序。 [Proposal](../app/auto_dag/schemas.py#L85) 只允许结构化依赖、参数来源和未解决项 |
| 确定性校验与提交 | [PlanValidator.check](../app/auto_dag/validation.py#L95) 检查任务引用、候选合法性、每个参数唯一且完整、DATA 边与绑定双向一致、硬顺序可达及类型冲突。DAGBuilder 用原始 SQL 编译，再由项目现有拓扑检查拒绝环。显式开启复核或出现推测性 BUSINESS 边时必须得到初始 Verifier 批准，控制器才提交版本 1 |
| 执行与反馈 | [AutoDAGCoordinator.execute](../app/auto_dag/coordinator.py#L171) 以 COMMITTED 状态和模式、预算作入口守卫，复用 [OrchestratorAgent](../app/multi_agent/orchestrator.py#L28)、[WorkflowExecutor](../app/workflow/workflow_executor.py#L29)、SQLExecutor 和参数 resolver。真实结果与执行事实进入共享状态供 Verifier 和 Orchestrator 判断。规划会话占用的额度先从运行时额度扣减 |
| 评价 | [read_cases / execution_quality](../app/evaluation/auto_dag_experiment.py#L51) 在评价层载入期望、运行独立参考 SQL，比较状态、实际参数、结果、执行轨迹和服务端收据 |

输入数据和 schema 没有完整 `depends_on`、预绑定生产者、标准拓扑序或参考 SQL 字段。E6-17 的 `required_order` 明示业务硬约束，评价时按可达性检查。它提供显式约束保留证据。E6-03、05、08 等案例从未预置完整图的输入产生新边。SQL 原文由构建器从外部任务复制，模型提案不能携带 SQL、任务替换或实际参数值。执行沿用只读 SQL 安全检查和参数绑定。本阶段未启用 SQL 生成、修复、失败恢复或动态改图。

## 3. 标准答案隔离、规则分析及语义专项

沿调用链检查 `data/auto_dag_benchmark.json`、`data/auto_dag_expectations.json`、评价入口、`app/auto_dag/` 与 `app/multi_agent/`。期望数据流向评分和独立查询，生产 Planner 使用的是请求以及从请求算出的结构候选。未发现按案例 ID 返回固定计划或将参考边、参考 SQL、预期值放入 Real 提示词。另逐一核查了 6 次实际模型请求。Mock 通用替身按候选证据产生响应，定向拒绝及语义对照使用隔离的故障替身。模型替身的输出仅用于验证机制和区分可测错误。

规则会归一名称、检查类型、识别同名端口及相同端口描述，保留无法由这些证据排除的类型候选。Rule-only 自动绑定要求唯一的严格名称来源。默认 Mock 也使用描述和名称归一化得分。规则能直接消解部分明确依赖，真实 Planner 可以选择异名候选，也可以澄清。规则无法单凭字段名称识别业务含义。分析及提案上下文中查询摘要仍保留输入映射次序。局部排序和专项的重排对照提供了确定性证据，真实模型在任意排列下的一致性仍待验证。

以下七个独立任务使用验收者单独定义的参考。每项保存规则、实际 Mock 请求上下文、提案和校验；Rule-only 无模型输入。受控正确与错误提案分别用于检查语义与结构评分。 [语义专项日志](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special/semantics/) · [专项终端](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special.txt)

| 独立场景 | Rule-only | 通用 Mock | 独立结论 |
|---|---|---|---|
| 参数和输出异名，业务含义相同但用不同描述表达 | 澄清 | 澄清 | 给定描述足够供独立参考判定，两者均未完成可规划任务 |
| 两个生产者输出同名同类型字段，含义不同 | 澄清 | 澄清 | 受控正确与错误绑定均可结构提交。独立参考识别前者正确、后者错误 |
| 查询相同表但互相独立 | 正确提交空边 | 正确提交空边 | 同表未触发假依赖 |
| 改名及重排输入 | 澄清 | 正确提交 | Mock 在反序对照中关系一致。规则遇到异名时仍未提交 |
| 多候选且信息不足 | 正确澄清 | 正确澄清 | 未任意指定生产者 |
| 唯一同名候选的业务含义错误 | 错配后提交 | 错配后提交 | 结构和类型正确，独立业务参考判错 |
| 只有任务描述暗示必要先后，无数据绑定 | 空边提交，漏 BUSINESS | 空边提交，漏 BUSINESS | 受控 Planner 提出 BUSINESS 边、受控 Verifier 批准后可提交。已验证功能路径，自主发现能力待验证 |

真实 E6-08 使用描述完全匹配的唯一强候选，给出了正确异名绑定。这验证了 Real 可使用规则未自动采用的证据。该样本对更困难的描述推断、同名跨业务筛选和隐含 BUSINESS 顺序没有覆盖。

## 4. 计划校验及非法规划隔离

独立脚本实际运行 15 个提交前反例。MySQL 观察者分别在每个反例前后查询目标 SQL 收据，15 个反例的增量均为 **0**。结果分层如下。 [独立复现脚本](../logs/experiment_6_stage_1/independent_validation/ec34961-review/independent_audit.py) · [完整诊断](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special.txt)

| 验证边界 | 实际拒绝项 |
|---|---|
| 结构、候选与拓扑 | 不存在的任务、输出字段、重复或缺失绑定、不兼容类型、自依赖、循环依赖均为 `INVALID_PLAN`。缺失或非法绑定产生独立的绑定及 DATA 一致性诊断 |
| 输出 schema | 新增任务、删减任务、修改 SQL、修改约束、跨工作流引用、虚构字面量、非法 JSON 均为 `UNPLANNABLE`，错误为 `invalid_model_output` |
| 预算 | 预算为零时直接得到 `planning_call_budget_exhausted` |
| 提交后完整性 | 修改 `workflow()` 返回的普通副本时，原快照保持不变。可在应用内部替换编译快照而保留提交记录和哈希，调度前未发现该替换。无害记录器收到了替换后的 SQL，专项未对这条替换 SQL 发起 MySQL 请求 |

合法独立节点、并行分叉、缺失信息后的澄清均有正向证据。预提交反例未观察到静默回退至人工 DAG。结构审查与业务审查分别成立，同名错源和隐含顺序案例暴露了语义边界。

## 5. 真实 DeepSeek 初始规划

有效模型为 `deepseek-flash`，使用现有 OpenAI 兼容客户端和 `experiment-6-stage-1-v1` 提示词。通过调用观察脚本保存实际出站上下文及响应元数据，并复用原预登记 runner。授权上限 6 次，实耗 6 次，逐案一次，每次最多 1536 输出 Token，SDK 自动重试 0。所有原始首轮结果均保留。无付费干跑是 Mock，6/6 且 0 次请求。

下表时间为 UTC，均为 2026-12-23。边及绑定列按独立参考统计，外部输入绑定计入绑定分母。 [真实样本目录](../logs/experiment_6_stage_1/independent_validation/ec34961-review/real/65351f01-c8ae-4631-8448-e3b00f054626/) · [实际请求与响应元数据](../logs/experiment_6_stage_1/independent_validation/ec34961-review/real/actual_provider_calls.jsonl)

| 案例 | 请求开始 | 供应商响应 ID | 输入/输出 Token | Schema、边与绑定 | 首次结果 |
|---|---|---|---:|---|---|
| E6-03 链式 | 12:39:30.976 | `6ea8f9a0-3f88-46bf-97de-4a98b1309a98` | 1983/222 | 通过，边 2/2，绑定 2/2 | COMMITTED，正确规划 |
| E6-05 汇聚 | 12:39:36.184 | `896b1135-79a4-43cf-b38e-dae2c4dc42cd` | 1964/209 | 通过，边 2/2，绑定 2/2 | COMMITTED，正确规划 |
| E6-16 乱序 | 12:39:38.848 | `d2a9cf6e-0d75-4c9b-ad7b-ac0ef32d125d` | 2192/225 | Schema 通过、提案状态约束失败，提交边 0/2、绑定 0/3 | INVALID_PLAN，结构不合法 |
| E6-08 异名 | 12:39:42.277 | `841666d6-7171-493c-8a56-cdf1334d4732` | 1534/142 | 通过，边 1/1，绑定 1/1 | COMMITTED，正确规划 |
| E6-10 同表独立 | 12:39:44.631 | `4139912d-866e-403d-af6f-629abdac5621` | 1400/55 | 通过，正确空边及空绑定 | COMMITTED，正确规划 |
| E6-11 歧义 | 12:39:46.412 | `05abfccf-08a5-4b47-b046-8600c2029b9d` | 1828/75 | 通过，两候选，提案不含边和绑定 | NEED_CLARIFICATION，合理澄清 |

实耗 10,901 输入 Token、928 输出 Token，共 11,829。结果分类为正确规划 4、合理澄清 1、有效但不必要的澄清 0、结构不合法 1、结构合法但语义错误 0、API/配置失败 0。预期行为符合率为 5/6，明确应规划的案例正确率为 4/5。

E6-16 提案声明 `NEED_CLARIFICATION`，给出了 T2→T7、T2 的外部参数和 T7 的上游参数，同时报告 T9 的 `department_key` 未解决。状态约束要求未解决提案不含部分计划，控制器以 `invalid_unresolved_proposal` 拒绝。该结果证明首轮在本案例未生成可用全图。成对的原序案例未调用真实模型，无法将失败归因于任务乱序。

6 个案例均为 Plan-only，未启动 SQL 执行和数据库观察者。真实 Planner 与 MySQL、执行期 Verifier、Orchestrator 的联合结果为 **NOT VERIFIED**。现有脚本的 `saved` 仅在单进程生命期内有效。直接用 `--budget 11 --execute-case E6-08` 会首先重做已完成的 6 个样本，然后最多发出 5 个执行期请求，最多新增 11 次，计入前批后最多累计 17 次。若新增可安全加载并复核已提交计划的续跑路径，E6-08 可复用原首轮计划，联合阶段最多另需 5 次，累计上限 11 次，需另行授权。本次未追加调用。 [预算及续跑源码](../scripts/validate_auto_dag_real.py#L62)

## 6. 真实 MySQL 专项

| 专项 | 观察结果 | 结论 |
|---|---|---|
| T2 分叉到 T7/T9 | 初始输入无完整边。校验后服务端确认 T2、T7、T9 三个目标查询，驱动提交 3 次。时间线先完成 T2，再放行两个分支，独立采样重叠峰值 2 | PASS |
| 实际产物与变值 | 在隔离库将根产物由部门 ID 1 变为 2。下游参数随变，独立 SQL 参考与实际结果依次为 `Decimal('7300.250000')`、`Decimal('8100.375000')`。两次服务端均见本轮 T2/T9/T7 三条收据，记录了本轮产物来源 | PASS |
| 业务值约束 | 保持根返回同样行形状，但其 ID 从 1 变为 2。保留 ID=1 的原业务契约时，仅 T2 实际提交，最终目标 `VIOLATED`，T7/T9 未提交 | PASS |
| 提交前非法计划 | 15 个独立规划反例逐个观察，服务端目标 SQL 收据增量均为 0 | PASS |
| 实验六 Mock Benchmark | 36 个工作流执行，36/36 与参考一致及满足依赖，服务端目标 SQL 90 条，观测到的非法计划违规 SQL 0 条 | PASS |
| 真实 Planner + 真实 MySQL | 本次只获 Plan-only 授权，未执行联合环节 | NOT VERIFIED |

变值专项使用评价侧独立 SQL 与运行期产物、下游真实参数、查询结果共同核对。预设值契约专项与允许变值专项分别运行。 [专项终端](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special.txt) · [专项产物](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special/actual/) · [服务端并行测试](../logs/experiment_6_stage_1/independent_validation/ec34961-review/pytest.txt#L147)

## 7. Benchmark 统一口径离线复算

原评价的 Mock、Rule-only 均为 51/51。这个数字衡量各自模式的预期行为。Rule-only 对 E6-04、08、16 允许澄清，且 E6-15 的非法 JSON 属模型故障，Rule-only 不运行模型并按原设定会提交计划。Mock 的两个故障注入案例计有拒绝，故障注入可验证守卫。自然规划分析据此排除 6 次故障运行，各有 45 次自然运行（15 个案例各三次）。保留集为 3 个案例编号重复三次，E6-16 与 E6-04 构成重排对照。报告按案例定义和运行次数分别列示。

复算对所有模式使用同一 `expected.status` 和独立边/绑定。共同可规划案例未提交时计规划不正确，并计漏边和缺失绑定。DATA 用显式边及来源评价，BUSINESS 支持等价可达关系和声明允许的冗余边。拓扑序同样合法时不要求与参考序完全一致。零分母记为 N/A。真实失败 E6-16 进入对应分母。脚本直接读取各批原始日志的提交记录并与标准对照。 [复算脚本](../logs/experiment_6_stage_1/independent_validation/ec34961-review/metrics_review.py) · [复算 JSON](../logs/experiment_6_stage_1/independent_validation/ec34961-review/comparison.json)

### 7.1 同批六个案例对照

Mock 和 Rule-only 各取第一轮。真实模式只覆盖此表。

| 指标 | Rule-only | Mock 混合规划 | Real 混合规划 |
|---|---:|---:|---:|
| 共同可规划案例数 | 5 | 5 | 5 |
| 正确生成计划数 | 3 | 5 | 4 |
| 计划语义正确率 | 3/5（60%） | 5/5（100%） | 4/5（80%） |
| 错误依赖数 | 0 | 0 | 0 |
| 遗漏必要依赖数 | 3 | 0 | 2 |
| 必要依赖召回 | 4/7 | 7/7 | 5/7 |
| 参数绑定正确率 | 4/8 | 8/8 | 5/8 |
| 合理澄清数 | 1 | 1 | 1 |
| 不必要澄清数 | 2 | 0 | 0 |
| 正确拒绝数 | 0 | 0 | 0 |
| 非法计划违规执行数 | N/A，Plan-only | 0，有服务端观测 | N/A，Plan-only |

样本预期无应拒绝案例，因此正确拒绝个数为 0。业务上该规划的 E6-16 拒绝记录在结构守卫诊断中。

### 7.2 完整自然案例复算

| 指标 | Rule-only | Mock 混合规划 | Real 混合规划 |
|---|---:|---:|---|
| 自然运行数 | 45 | 45 | NOT VERIFIED |
| 共同可规划运行数 | 36 | 36 | NOT VERIFIED |
| 正确生成计划数及语义正确率 | 27/36（75%） | 36/36（100%） | NOT VERIFIED |
| 错误依赖数 / 遗漏必要依赖数 | 0 / 15 | 0 / 0 | NOT VERIFIED |
| 必要依赖召回 | 33/48 | 48/48 | NOT VERIFIED |
| 参数绑定正确率 | 33/54 | 54/54 | NOT VERIFIED |
| 合理澄清 / 不必要澄清 / 正确拒绝 | 3 / 9 / 6 | 3 / 0 / 6 | NOT VERIFIED |

原生 `structure_legal` 等价于存在提交记录。结构检查通过后仍可因复核未通过而无提交，提交率、结构合法率、规划语义正确率及执行结果正确率应分别报告。

## 8. 历史回归与可追溯证据

全量测试使用 `scripts/pytest_isolated_mysql.py`，指定独立 basetemp，实际 **304 通过，0 失败，0 跳过**。按标记收集得到 48 项 MySQL 测试。日志中带有成对变值、并行重叠和独立服务端收据。实验一至六基准复跑均使用原评价入口，终端与原始日志分别复核。 [全量终端](../logs/experiment_6_stage_1/independent_validation/ec34961-review/pytest.txt) · [实验一至四复算](../logs/experiment_6_stage_1/independent_validation/ec34961-review/e1-e4-reconcile.txt) · [实验五复算](../logs/experiment_6_stage_1/independent_validation/ec34961-review/e5-reconcile-fixed-python.txt) · [实验六复算](../logs/experiment_6_stage_1/independent_validation/ec34961-review/e6-reconcile.txt)

| 回归 | 实际结果 | 本次原始日志 |
|---|---|---|
| 实验一：执行与反馈 | 30/30，服务端确认 24 次 | [实验一](../logs/experiment_1/b5db3db4-9268-4976-83d8-f100ad3123c7/) |
| 实验二：行动决策 | 42/42，服务端确认 48 次 | [实验二](../logs/experiment_2/fd20990f-f411-4a3e-a4a4-f711ce52278c/) |
| 实验三：固定 DAG 与状态 | 54/54，服务端确认 105 次 | [实验三](../logs/experiment_3/3b24f1db-2839-4fc8-be79-f2227812cbd6/) |
| 实验四：串行 | 54/54，服务端确认 105 次 | [串行](../logs/experiment_4_stage_1/dc9ed0d3-2993-4405-a423-40d05d1a5bcf/) |
| 实验四：worker 1/2/4/8 | 各 108/108，包含 54 个配对。服务端确认各 210 次，采样峰值依次为 1/2/3/3 | [1](../logs/experiment_4_stage_1/b2040522-916e-4c33-938c-bfaf207c7ce8/) · [2](../logs/experiment_4_stage_1/4aa3aed2-95ab-414d-a4fa-60fdbcb4977f/) · [4](../logs/experiment_4_stage_1/b408ef73-483e-4646-9d8a-1ce96c12ee8b/) · [8](../logs/experiment_4_stage_1/4248a7e8-ba03-4f27-ab99-16ce6d22b906/) |
| 实验五：多智能体和反馈检查点 | Mock、Static 各 39/39，另复核真实数据库变值与并行重叠 | [Mock](../logs/experiment_5/98d7a63b-ba2f-49c3-a004-27306d546df4/) · [Static](../logs/experiment_5/d9d744c7-883b-42fd-9b53-85e46dc0b75b/) |
| 实验六：自主 DAG | Mock、Rule-only 各 51/51。提交分别为 36、30。Mock 有 90 条服务端收据，Rule-only 基准仅规划 | [Mock](../logs/experiment_6_stage_1/3f1ded05-13f8-4f09-86cb-98a277dfe0b5/) · [Rule-only](../logs/experiment_6_stage_1/8ea1eabd-3844-4c11-801b-e85eccdec9c1/) |

实验五复算 CLI 首次因其固定期待的 pytest 文件名与本次文件名不同而中止。保留首次输出，用同一脚本的 `check_log` 和 `check_mysql` 指向实际文件重做成功。真实样本 runner 的退出码为 1，原因是 E6-16 令六案未全通过。较早真实模型回归和大规模性能对比未重新运行，本次也未对七个独立语义案例另行消耗真实预算。

## 9. 日志、关联与故障注入

可用证据包括规划输入摘要、SQL 摘要、规则报告、脱敏 Planner 提案、模型调用、校验结果、提交版本和哈希、图、执行连接记录、SQL 时间线、绑定来源、产物及最终目标。规划 run 与执行 run 借助 `execution_link.json` 关联，查询收据由独立 MySQL 观察者提供。产物记录带 run 和来源节点身份。真实请求额外保存发送上下文与提示词标识、时间、供应商 ID、Token 和响应摘要。生产提案日志过滤未知任务、未经认可的绑定及自由文本，完整输入可从本次固定的 Benchmark 与摘要对照复核。验收脚本检查了真实样本目录的 54 个文件，没有发现配置中的 API Key 或数据库密码值。日志中未保存模型内部推理。

在独立运行日志的复制件上分别删除或修改单项，原运行日志保留。 [变异副本](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special/audit-copies/) · [变异判定输出](../logs/experiment_6_stage_1/independent_validation/ec34961-review/special.txt)

| 日志变异 | `verify_evidence` 结果 |
|---|---|
| 删除 Planner 提案、计划校验或提交文件 | 均有 `missing_planning_evidence` |
| 删除模型调用证据 | `model_evidence_mismatch` |
| 删除实际绑定来源 | `execution_task_facts_mismatch` |
| 删除上游产物 | `execution_artifacts_mismatch` |
| 修改提交文件的版本和哈希 | `commit_evidence_mismatch` |
| 删除 MySQL 目标 SQL 收据 | **无告警，漏检** |
| 修改 PLAN_COMMITTED 消息版本 | **无告警，漏检** |
| 修改模型调用 outcome | **无告警，漏检** |
| 修改输入中的 SQL 哈希 | **无告警，漏检** |
| 修改提案状态 | **无告警，漏检** |

在线 Benchmark 另以观察者查询收据并比较运行内计数，独立复算脚本复核了本次原始 Mock 收据。这些校验支持本次结果，证据副本被改后仍能通过 `verify_evidence` 的问题成立。正式实验需要对磁盘证据重建一致性，并使未取证和取证失败可见。

## 10. 问题、影响和修复门槛

本次范围内未发现 P0 标准答案泄漏，也未见未提交的非法提案触发真实目标 SQL。提交后完整性问题由应用内部反例证明，按对后续执行交接的影响列为 P1。

| 级别与问题 | 文件、函数、原因 | 复现与科研影响 | 修复及验收条件 |
|---|---|---|---|
| P1 提交记录与实际执行快照可脱钩 | [AutoDAGCoordinator.execute](../app/auto_dag/coordinator.py#L171)、[PlanCommit/DAGBuilder.commit](../app/auto_dag/validation.py#L37)。快照和记录独立保存，入场只检查状态、模式和预算 | 运行独立脚本的 `integrity_audit`，以替换后的无害 SQL 构造内部副本，原 SHA-256 保持相同，记录器收到替换 SQL。版本 1 的提交证据与实际执行内容可不一致，PlanPatch 接入会放大风险 | 给执行快照建立完整且确定的摘要，入场从其规范化内容重算并核对计划身份、版本、原始 SQL、绑定及约束。分别篡改 SQL、边、绑定、版本和契约，均须在 Executor 入场前拒绝 |
| P1 持久化证据核验漏检 | [verify_evidence](../app/evaluation/auto_dag_experiment.py#L63)、[log_planning](../app/auto_dag/runtime.py#L29)。部分字段只检查存在、部分等值或数量，收据文件未进入这条核验边界 | `audit_copies` 复现表中五项漏检。已保存日志损坏或删改可被证据函数接受，影响离线复现和结果可信性 | 对输入、脱敏提案、调用 outcome、提交记录与事件、执行及 MySQL 证据逐项交叉校验。执行过的案例应要求服务端证据或明确给出未取证条件。所有相关变异应被发现 |
| P1 评价语义分母及阶段命名错误 | [plan_quality/summarize](../app/evaluation/auto_dag_experiment.py#L129)。以模式特定 `wanted` 控制分母，边和绑定都为空时缺失计划可被赋 `semantic_plan_correct=True`，以存在 commit 标记结构合法 | `integrity_audit` 输出 `NO_PLAN_SEMANTIC_METRIC False True`。统一口径复算 Rule-only 27/36，原 51/51 无法据此推导自主规划准确率 | 固定共同可规划全集。对缺失计划记语义失败并计漏边/绑定。单列 schema、结构检查、语义、提交、合理澄清和最终结果，隔离故障注入，并把未执行记 N/A |
| P1 结构合法的错源与语义漏边 | [matching_basis/SQLDependencyAnalyzer](../app/auto_dag/analyzer.py#L99)、[propose_from_candidates/AutoDAGCoordinator.plan](../app/auto_dag/coordinator.py#L18)、[PlanValidator.check](../app/auto_dag/validation.py#L95)。候选依据名称、类型与有限描述，默认仅对启用复核或已经提出的推测 BUSINESS 边触发初始复核 | `wrong_semantics_single` 两模式错配后提交，`implicit_business` 空边提交，两个同类型生产者的错误受控提案也可提交。运行结果可能满足形状而偏离业务目标 | 对业务关键绑定保留明确语义证据和不确定性路径。将独立业务反例固化为验收，把相同类型、相同名称、必要 BUSINESS 先后和故意保留歧义分别纳入评价。保持确定性校验的结构职责 |
| P2 真实案例覆盖与续跑局限 | [真实样本 runner](../scripts/validate_auto_dag_real.py#L62)，没有跨进程已提交计划加载和复核流程 | 本批 6 次首轮覆盖有限。联合验证需要安全续跑及额外授权。样本外归纳、改名与乱序稳健性未得到真实重复验证 | 保存一次性规划证据并建立经复核的续跑机制，按共同预算登记联合测试。正式实验扩充难语义、排列成对和歧义对照，报告不同任务及重复次数 |
| P2 受测版本标识 | HEAD 与 5 的本地基础相同，阶段代码包含未提交文件 | 用 HEAD 检出无法直接重建本次实现 | 正式基线记录受测代码版本、工作区状态、Benchmark/提示词版本、依赖和新日志 ID，由用户另行决定冻结 |

专项脚本、付费观察脚本和复算脚本保存于本批[证据目录](../logs/experiment_6_stage_1/independent_validation/ec34961-review/)。复现实验时使用新的输出根目录。专项脚本对已存在的专项产物路径会拒绝启动。付费观察脚本仅用于已授权的原批次，其证据可离线复核。

## 11. 第二阶段准备度

| 能力 | 已有基础 | 进入可执行动态修改前的缺口 |
|---|---|---|
| 原始任务独立保存 | `PlanningRequest` 持有 SQL、端口和契约，`DAGBuilder` 从原文编译 | 版本链引用同一可信原始定义，独立核对全部保留节点 |
| 计划身份和版本 | UUID、version 1、输入/提案/计划摘要、确定性拓扑及提交事件 | 版本 1 已有标识。持久化前后版本关系、执行入场完整性和旧版本拒绝仍需处理 |
| 计划与执行状态分离 | Planner 返回数据提案，`CommittedPlan` 与运行态 `SharedWorkflowState` 分离。执行态标识各节点及其转换 | 保证版本切换与运行事实一致，实现可审计的校验和提交边界 |
| 产物与节点快照 | `SharedWorkflowState.snapshot` 保存任务状态、事实与产物标识、有效性和来源。DAG 依赖可由提交图取得 | 确定版本变更时保留、失效和引用产物的规则，按同一检查点合并 DAG 与状态快照 |
| 安全暂停与在途收尾 | Orchestrator 可停止后续放行，记录暂停及保留产物，继承实验四/五并行收尾与暂停测试 | 重新入场前确认运行中任务处理完毕，防止重跑已完成节点及接收过期反馈 |
| 确定性提交和 PlanPatch 基础 | 初始规划有独立校验、编译、提交和执行入口。Planner 不直接修改运行状态 | 现有代码没有可执行 PlanPatch 入口。需要限制可修改节点、核对父版本、原子提交与重放规则，并修复 P1 |

**受控机制开发：CONDITIONAL PASS。** 可以复用请求 schema、分析器、初始图校验/构建、调度器、状态与产物记录、暂停检查点，开展版本提案和隔离原型。接入真实执行前先修复提交完整性、证据核验和评价关键缺口，并验证局部修改不会触及已完成或在途节点。

**正式真实模型基线：NOT VERIFIED。** 已有 6 个真实首轮样本，可作为探索性证据。冻结和正式对比还需要统一评价机制、独立困难语义样本、版本与证据复核，以及获得新授权后的真实模型与 MySQL 联合验证。

## 12. 最终判定

| 验收项目 | 最终结论 | 实际证据 |
|---|---|---|
| 自主 DAG 规划真实性 | PASS | 无完整 DAG 的输入能产生真实依赖和绑定，真实首轮正确规划 4 例，未发现标准答案路径 |
| 规则分析可靠性 | CONDITIONAL PASS | 结构与候选可用，同表可独立。业务同名错配和隐含顺序有反例 |
| 确定性校验安全性 | CONDITIONAL PASS | 15 个提交前反例服务端均零执行，提交后的内部快照替换未被发现 |
| 多智能体角色集成 | CONDITIONAL PASS | Mock 提交、复核、暂停链路通过。真实初始 Planner 已调用，真实执行期角色仍待联合验证 |
| 真实 MySQL 执行 | PASS | 分叉、重叠、动态上游值、契约暂停、非法零提交和独立参考结果均有实际证据 |
| 真实 LLM 自主规划 | CONDITIONAL PASS | 预登记 6 次，行为符合 5/6，可规划样本 4/5，乱序案提交失败 |
| 实验评价严谨性 | FAIL | 评价分母和计划阶段混淆，且可复现五项日志篡改漏检 |
| 历史实验回归 | PASS | 全量 304 通过，无跳过。实验一至五按指定回归模式重新运行并核对 |
| 动态编排开发准备情况 | CONDITIONAL PASS | 支持受控设计与隔离原型。执行交接、证据核验与版本切换仍需完善 |

1. **是否真正实现自主构建初始 DAG？** 是。外部 SQL 能通过规则结构分析、Planner 提议、确定性检查和控制器编译形成可运行 DAG。真实证据覆盖了若干基本关系，以及一个应澄清的样本。
2. **哪些问题必须先解决？** 计划摘要与执行快照绑定、日志证据漏检、统一分母和阶段指标、关键业务错源与漏边的识别机制是优先项。扩大真实样本、重排对照、重复性分析及受控联合验证适合进入正式实验安排。
3. **能否进入基于真实反馈的运行时 DAG 局部修改？** 可进入受控设计和隔离机制原型。把局部修改接到可执行 SQL 调度前须满足上述 P1 门槛。当前版本尚不具备作为正式真实模型比较基线的验收证据。
