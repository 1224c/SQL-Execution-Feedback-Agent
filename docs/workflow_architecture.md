# 实验三 · 多条 SQL 工作流架构

```mermaid
flowchart TD
    W[Workflow 与显式依赖] --> G[Kahn 拓扑验证]
    G -->|非法| V[INVALID · 0 次执行器调用]
    G -->|合法| S[本轮状态与结果存储]
    S --> D{前置是否均成功}
    D -->|失败或阻塞| B[BLOCKED · 保存直接阻塞节点]
    D -->|均成功| P[READY 到 RUNNING · 解析标量]
    P -->|绑定失败| F[FAILED · 工作流原因]
    P -->|成功| E[SQLExecutor · 校验和驱动绑定]
    E --> A[analyze · 真实执行反馈]
    A --> R[更新状态与结果存储]
    B --> N[继续遍历计划]
    F --> N
    R --> N
    N --> L[运行结果与日志]
    L --> C[评价侧执行参考 SQL]
```

| 组件 | 职责 |
| --- | --- |
| `workflow/schemas.py` | 定义工作流、任务、标量绑定、状态事件及运行结果 |
| `workflow/input.py` | 从单个工作流定义或案例集合读取执行定义 |
| `workflow/dependency_graph.py` | 验证任务 ID、依赖、绑定来源和模板参数名，计算拓扑顺序 |
| `workflow/state_manager.py` | 限制状态转换并记录带 UTC 时间的原因 |
| `workflow/parameter_resolver.py` | 从成功的前置结果提取可绑定的原生标量 |
| `workflow/workflow_executor.py` | 顺序驱动节点，维护本次运行的结果字典并传播失败 |
| `database/parameters.py` | 定位 SQL 模板的命名参数及映射 PyMySQL 参数格式 |
| `evaluation/workflow_experiment.py` | 读取预期值，执行案例并输出指标与记录 |

## 顺序与状态

Kahn 算法从入度为零的节点开始。多个节点在同一时刻可选时，优先选择 JSON 输入中位置靠前的节点。移除当前节点的边后，新就绪节点按同一规则参与选择。全图有环、缺失任务、重复 ID 或不合法的绑定声明时返回 `INVALID`，执行器调用数为零。

合法任务初始化为 `PENDING`。所有前置节点成功后进入 `READY`，再转到 `RUNNING` 解析参数，最终为 `SUCCESS` 或 `FAILED`。存在失败或阻塞的前置节点时，从 `PENDING` 转到 `BLOCKED`。终态没有出边，后代沿 `blocked_by` 可逐级追溯。独立节点继续执行。

| 字段 | 口径 |
| --- | --- |
| `planned_order` | 全部合法节点的静态拓扑顺序 |
| `actual_order`、`executor_calls` | 进入 SQLExecutor 的节点，包括在执行器本地校验阶段被拒绝的节点 |
| `submitted_sql_count` | 已到达驱动目标查询调用点的节点数，连接、校验和绑定失败不会增加该数值 |
| `feedback` | SQLExecutor 原始结果经统一规则分类。依赖阻塞和参数失败记录在节点失败字段中 |

## 标量传递与只读安全

`WorkflowExecutor.run(workflow)` 在每次调用时创建新的内存结果字典，以任务 ID 保存成功的 `ExecutionResult`。绑定来源必须是明确声明的直接依赖，查询结果需要完整、恰好一行、目标列唯一且值非空。失败原因包含空结果、多行、截断、缺失列、重复列名、NULL 或不支持的值类型。上游空集保留执行成功状态。

`SQLExecutor.execute(sql, timeout, params=...)` 对原始 SQL 模板使用既有只读 AST 校验。命名参数只能填入允许的值表达式位置。模板格式转换依据 SQLGlot 词法位置，PyMySQL 单独接收值元组并完成数据类型转换与转义。已有无参数 SQL API 仍可直接使用。会话继续限制为只读，并保持原有超时、流式截断与 SQL 模式检查。

## 研究边界

实验三验证固定 DAG 的基础机制。每个节点最多调用一次执行器，SQL 由外部提供，图与调度规则固定。每个节点用独立的数据库连接及读事务，生产级一致快照、结果物化、并行执行和全局预算分配属于后续工作。静态调度阶段可复用图验证、状态事件、参数解析及单次 SQL 执行；动态编排阶段可依据同一结构化反馈研究恢复策略。
