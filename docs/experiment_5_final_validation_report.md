# 实验五最终阶段验收报告

论文《基于执行反馈的多条 SQL 任务编排研究》

| 分项 | 结论 | 依据 |
| --- | --- | --- |
| 实验五基础系统 | **PASS** | 全量 259 项通过，三个原 P1 的专项保持通过。实验一至四与实验五 Mock、Static 回归无失败。 |
| 真实模型接口可用性 | **PASS** | DeepSeek 真实响应 14/14，最小探测返回了有效 JSON、模型名、响应 ID 及 Token。 |
| 真实模型协同编排小样本 | **CONDITIONAL PASS** | 正常 A→B→C 实现真实角色协作及控制器放行。语义对照两个版本均暂停，预期的反馈变化与行动差异**未成立**。两项更早的 Planner 引用验证失败也已保留。 |
| 正式冻结 | **未执行** | 跨语义反馈的行动差异是正式冻结前置条件，本轮语义配对通过 0/1。 |

## 1. 版本、范围与归档

分支 experiment/multi-agent-orchestration，HEAD ec349618ae624d9de00573425a58959d6f6d030b。真实实验使用该提交上的实验五修复工作区。已有未提交文件保留。实验四冻结标签仍指向 26e2819a1ac63a4342b13b38627f749049691734，历史报告、数据与日志未覆盖。本次新增内容限于真实验收脚本、模型响应元数据、一个有明确授权字段的文本证据投影、Planner 字段约定修订和相关测试。原角色、确定性裁决、SQL 引擎、并发限制和既有 DAG 均沿用。没有提交 Git、创建标签或推送。

运行时间见归档 UTC 时间线，平台为 Windows、Python 3.13.9、MySQL 8.0.31。实际命令、分支、工作区状态、模型和提示版本分别保存。 [原失败报告](experiment_5_validation_report.md) · [之前修复报告](experiment_5_remediation_report.md) · [首批元数据](../logs/experiment_5/real-final/validation-ec34961/real_metadata.json) · [续跑元数据](../logs/experiment_5/real-final/validation-ec34961-semantic/real_metadata.json)

## 2. 网络与最小 API 调用

本地配置有效且未禁用 dotenv。确认所用地址为 https://api.deepseek.com，配置与返回模型名均为 deepseek-flash，OpenAI 兼容 SDK 2.54.0，温度 0，超时 20 秒，SDK 重试 0。API Key 由 Git 忽略的本地 .env 提供。域名和模型名与官方文档一致。 [DeepSeek 快速入门](https://api-docs.deepseek.com/) · [Chat Completions API](https://api-docs.deepseek.com/api/create-chat-completion/)

默认受限执行环境中，Resolve-DnsName 返回拒绝访问，curl 返回无法解析 api.deepseek.com，失败发生在 TLS 和鉴权之前。使用获批的网络执行环境后，原地址和模型即可访问。首次成功返回证明该执行路径的 DNS、连接、TLS、鉴权和请求格式可用。系统代理、VPN、DNS 和本地密钥均未修改。

最小探测通过原 OpenAIClient 发起，未启动 SQL。Pydantic 严格接受状态为 ready 的单字段 JSON。供应商响应 ID 为 20ba2bc6-e6b5-4d64-8906-0ee7341f995f，耗时 4533.42 ms，供应商总 Token 为 72。探测成功后才启动独立 MySQL。 [结构化探测记录](../logs/experiment_5/real-final/validation-ec34961/probe.json)

## 3. 预算与真实运行结果

两部分试验共用 **14 次**上限。每次最多 512 个输出 Token，无 SDK 自动重试。首批使用 8 次，分别为探测 1 次、正常工作流 5 次、语义对照两边各 1 次。后两次都因 Planner 把说明文字填入任务 ID 字段被拒。明确字段语义后，用剩余 6 次各跑 v4 的两组语义检查点，每组恰 3 次。没有因不利结果追加付费请求。原首批脚本在写总表时对缺少裁决的字段求和发生 TypeError，实际探测、所有逐次响应、SQL 和案例日志已落盘。修复总表分支后，从原始日志独立重算首批结果。

| 场景 | 实际结果 | MySQL 接收 | 结论 |
| --- | --- | --- | --- |
| 正常链 A→B→C | Planner 接受，Verifier 返回 VALID，Orchestrator 提议继续且获准。最后完成审查并获准 FINISH，目标 SUPPORTED，独立参考一致 | A、B、C，共 3 条 | 通过 |
| v3 语义对照，两版 | 两个 Planner 响应均为合法 JSON，但 observations_required 含文字说明。引用校验拒绝，状态 NEED_CLARIFICATION | 两轮均零提交 | 失败，行为符合安全控制 |
| v4 已签收 | A 成功并通过结构规则。Verifier 给出 NEED_CLARIFICATION，Orchestrator 提议澄清，控制器依法暂停 | 仅 A，B 未入场 | **不必要暂停，失败** |
| v4 尚未发运 | A 成功并通过同一结构规则。Verifier 给出 NEED_CLARIFICATION，Orchestrator 提议澄清，控制器暂停 | 仅 A，B 未入场 | 通过 |

结果来源为 [首批案例](../logs/experiment_5/real-final/validation-ec34961/real_cases.jsonl)、[v4 语义案例](../logs/experiment_5/real-final/validation-ec34961-semantic/real_cases.jsonl) 和 [跨批次独立复核](../logs/experiment_5/real-final/real_final_reconciled.json)。

预算内未运行三项额外 Real 专项。行数冲突、同形状 ID 1→2 的显式值违反、最终目标证据不足分别至少还需 4、4、5 次请求的预算分配，若另起一轮预检则需另计。前两项中的安全约束与证据不足在本轮隔离 MySQL 和受控测试中仍通过。v4 尚未发运案例验证的是检查点语义证据不足。它没有走到最终目标审查。

## 4. 角色与因果证据

| 角色 | 真实验证 | 证据 |
| --- | --- | --- |
| Planner | 5 次真实调用、5 次通过 JSON Schema、3 次通过任务引用检查。v4 两次均通过引用审核 | [v3 消息](../logs/experiment_5/real-final/validation-ec34961/agent_messages.jsonl) · [v4 消息](../logs/experiment_5/real-final/validation-ec34961-semantic/agent_messages.jsonl) |
| Verifier | 4 次真实调用，均通过结构化解析与证据引用核验。正常检查点和最终审查为 VALID。语义对照准确 1/2 | [v3 调用](../logs/experiment_5/real-final/validation-ec34961/model_calls.jsonl) · [v4 验证](../logs/experiment_5/real-final/validation-ec34961-semantic/verification_results.jsonl) |
| Orchestrator | 4 次真实提议均可合法应用。正常案例继续及完成，语义两版均澄清。动作允许与动作语义正确分别评价 | [v3 裁决](../logs/experiment_5/real-final/validation-ec34961/agent_decisions.jsonl) · [v4 裁决](../logs/experiment_5/real-final/validation-ec34961-semantic/agent_decisions.jsonl) |
| Executor | 确定性执行器，未调用 LLM。目标 SQL 接收累计 5 条，受阻的两轮 B 均无提交。 | [v3 执行轨迹](../logs/experiment_5/real-final/validation-ec34961/workflow_traces.jsonl) · [v4 执行轨迹](../logs/experiment_5/real-final/validation-ec34961-semantic/workflow_traces.jsonl) |

正常案例的单调纳秒序列为 A 返回 662599778663500，事实发布 662599780098200，Verifier 请求 662599780454600、响应 662601674849400，Orchestrator 请求 662601674915200、响应 662603524957000，控制器批准 662603525040900，B 实际提交 662603525131700。两次真实模型回复通过供应商响应 ID 与请求消息关联。MySQL 确认接收 A、B、C。

语义对照使用同一个任务目标、SQL、DAG、任务描述和请求哈希。同角色系统提示哈希在两版相同。真实结果都是一行一列字符串，均通过 A 的确定性契约，A 没有决定交付类别的值级规则。显式授权投影将夹具中的同一列分别传入模型。v1 的 Consignee signed the delivery receipt 与 v2 的 Purchase order entered; dispatch date not yet assigned 均出现在各自实际 Verifier 请求的摘要中。两次模型仍都请求澄清，控制器两次应用该行动，B 的提交时间均为空。 [实际披露与供应商返回](../logs/experiment_5/real-final/validation-ec34961-semantic/provider_attempts.jsonl)

确定性逻辑负责契约、引用、证据链和实际入场。真实模型的合法澄清行动确实使规则通过的查询停在检查点，正常案例的合法继续才解锁 B。但配对反馈的改变没有使模型产生预期的行动差异，结论为反馈语义区分失败。语义确认为何被拒仍无法从保留的结构化意见与理由摘要哈希确定，不能把此次不必要暂停归因于数据库或控制器。

## 5. 指标与成本

| 指标 | 结果与分母 |
| --- | --- |
| 真实请求成功率 | 14/14 含最小探测，均有独立供应商响应 ID |
| 结构化输出合法率 | 14/14 通过 JSON/Pydantic。Planner 的任务引用合法性另计 3/5 |
| 工作流测试通过 | 2/5，含两个未获 Planner 放行的早期版本 |
| 行动合法率 | 4/4 个产生控制器裁决的提议 |
| 检查点因果顺序合规率 | 3/3 个实际走到 A 检查点的工作流 |
| 语义判断正确 | 1/2 v4 语义场景 |
| 反馈差异导致不同 SQL 入场 | 0/1 个完整语义配对 |
| 正确继续 / 正确暂停 | 1/2 / 1/1，按实际走到检查点且该行动适用的场景 |
| 错误继续 / 不必要暂停 | 0/1 / 1/2，按相应期望场景 |
| 目标状态 | SUPPORTED 1/5，VIOLATED 0/5，UNKNOWN 4/5 |
| Token | 14/14 有供应商返回，共 **20,314 总 Token**。探测 72，Planner 4378，Verifier 7845，Orchestrator 8019 |
| 网络请求耗时 | 累计 36.76 秒，包含单次请求往返与客户端处理 |

Token 为供应商返回的输入加输出合计。费用以账单为准，本次未查询账户账单。真实实验归档扫描 26 个文件，未发现本地配置中的 API Key 或数据库密码。没有保存模型内部推理。 [机器可读汇总](../logs/experiment_5/real-final/real_final_reconciled.json)

## 6. 代码修订与回归

- 统一客户端传递供应商模型名及响应 ID，Mock 同样经过原输出解析和控制器路径，仍独立于 Real。 [客户端](../app/agent/llm_client.py) · [ModelSession](../app/multi_agent/llm_client.py)
- 允许任务显式授权至多三个已声明为字符串的列。只从满足契约的完整单行结果投影可打印、至多 96 字符的值，其余不披露。本轮仅授权了一个合成业务标签。规则不比较标签内容决定下游动作。 [投影](../app/multi_agent/shared_state.py) · [约束](../app/multi_agent/schemas.py)
- 将 Planner 观察列表的 Schema 说明明确为现有任务 ID，文字说明使用 reason；保持原引用验证。真实验证脚本把无 SQL 探测、正常链和语义对照绑定到一次预算。续跑只能使用这次运行未用的 6 次额度，保留两个未通过的旧案例。 [验证脚本](../scripts/validate_agent_real.py)

| 测试 | 实际结果 | 证据 |
| --- | --- | --- |
| 全量 pytest，含真实 MySQL | 259 通过，0 失败、0 跳过。其中 45 项 MySQL，含 3 个 P1 的既有回归 | [终端](../logs/experiment_5/real-final/regression-v4-ec34961/full_pytest_verified.txt) |
| 实验一至三，各三轮 | 30/30、42/42、54/54 | [旧实验独立对账](../logs/experiment_5/real-final/regression-v4-ec34961/legacy-reconcile.txt) |
| 实验四串行与并行 | 串行 54/54；1/2/4/8 槽各 108/108，各 54 对一致。生命周期、取消、真实接收及超时未送达专项通过 | [旧实验及 MySQL 对账](../logs/experiment_5/real-final/regression-v4-ec34961/legacy-reconcile.txt) |
| 实验五 Mock / Static，各三轮 | 各 39/39，并完成日志对账 | [对账](../logs/experiment_5/real-final/regression-v4-ec34961/agent-reconcile.txt) |
| 无真实网络的脚本干跑 | 独立 MySQL、受控假模型完成正常链和两条语义入场路径。仅验证实验装置和控制器。 | [回归终端](../logs/experiment_5/real-final/regression-v4-ec34961/full_pytest_verified.txt) |

## 7. 本机复现与冻结判断

下面两条无密钥网络诊断可从项目根目录直接运行。真实专项要求在新的授权批次和新目录中运行一次，整轮上限 14 次。本轮余额为 0，原始运行目录不能覆盖。

```powershell
Resolve-DnsName api.deepseek.com
Test-NetConnection api.deepseek.com -Port 443
.venv/Scripts/python.exe scripts/validate_agent_real.py logs/experiment_5/real-final/new-authorized-round
```

现有实际证据可离线复算，不会发起模型请求。

```powershell
.venv/Scripts/python.exe logs/experiment_5/real-final/reconcile_real.py
.venv/Scripts/python.exe scripts/pytest_isolated_mysql.py -v -s
```

基础系统可保留用于实验六设计和受控验证。若正式实验依赖真实模型对业务反馈作出不同调度，先解决或量化本轮观测到的保守误停，再以预先登记的新语义对照复验。本轮没有满足正式冻结条件，未创建 experiment-5-multi-agent-baseline。
