# 运行操作

仅 Main 调用 [状态脚本](../../../scripts/teamdev/runtime.py) 的 `apply`。先按[交接协议](coordination.md)核实宿主、真实会话 ID、用户授权、退出与业务证据；脚本只校验可机械核对的字段、时序、路径和凭据，不判定设计获批、测试通过或宿主已经退出。拿不到真实 ID 或无法核对来源时停下，不猜、不伪造 Hook 事件。角色、Monitor 和测试执行器都不得代 Main 变更状态。

## 入口和返回值

在 Linux 下使用插件本次注入的 `CLAUDE_PLUGIN_DATA` 绝对目录。若调用环境没有继承该值，只在本次调用中传入与 Hook 相同的已核实目录，不改全局设置。脚本路径取实际插件资源根。每次只传一个 JSON 对象；示例中的路径、ID、证据和修订号都是占位值。用安全 JSON 序列化，单引号定界的输入块终止行不能出现在数据里。不得拼接业务参数作为命令。

```bash
python3 -I -B '<插件绝对路径>/scripts/teamdev/runtime.py' apply <<'TEAMDEV_JSON'
{"action":"init","session_id":"S1","expected_revision":0,"workspace":"/work/product","task_dir":"/docs/maixdev/teamdev/order-01"}
TEAMDEV_JSON
```

- `init` 在确认需求、文档根和目标位置后执行。先按入口解析路径，再传规范绝对路径；`workspace` 是已存在的同一工作区根，`task_dir` 必须尚不存在，末段用小写英文短名、连字符和唯一字母数字后缀。不要预建末级目录。初始 `phase=requirements`、`revision=1`、角色代次为 1，未启动监测。
- **每次变更**都传 `action`、`task_dir`、真实 `session_id`、整数 `expected_revision`（当前 `revision`），下文只列附加字段。成功返回更新后的完整 JSON，修订号加一。只摘录必要字段，不把运行记录全量转发。失败退出码 2，标准错误有简短原因。拒绝、超时或结果不明先查 `status` 和现场，不能自动用新修订号重放。
- `.runtime/state.json` 为唯一控制记录；`CLAUDE_PLUGIN_DATA/teamdev-v1/` 仅存身份观察和所有权索引。脚本锁定该目录、核验会话与代次、原子替换记录。跨文件操作中断后可能出现状态与索引不一致，必须阻塞并保留现场；不得手改文件、删除锁或另选数据根。排他范围限同插件数据根和规范工作区，不是系统沙箱。

## 只读查询

以下操作不需修订号，不建目录、不取写锁、不启动团队。只查已确认的范围。

**单请求登记核对**必须使用独立入口 `runtime.py pending`，不是 `apply` 的动作。Main 或正式轮次的 Runner 用 Bash 前台调用，只传本轮任务绝对路径和请求编号，不需要 `CLAUDE_PLUGIN_DATA`。示例中的路径和编号须替换为实际交接值。

```bash
python3 -I -B '<插件绝对路径>/scripts/teamdev/runtime.py' pending <<'TEAMDEV_JSON'
{"task_dir":"/docs/maixdev/teamdev/order-01","request_id":"baseline-1"}
TEAMDEV_JSON
```

- 成功返回一个 JSON 对象。顶层是任务、会话、阶段、修订号、`request_id` 及该角色的 `bound_agent_id`、`current_generation`。`pending` 直接是这一条登记；`pending.task_id` 是启动后登记的宿主任务 ID。`files` 只列精确授权路径，`frozen` 为布尔值。旧记录没有的 `entry_revision` 不补造。
- 活跃批次的 `pending.batch` 包含 `batch_budget`、`host_timeout` 和有序 `commands`。每项列出编号、目录、超时、类型、依赖、完整命令的 `command_sha256` 及 `capture` 的格式、通道与限额。原始参数、采集规则、证据和冻结原因不回显。交接和登记中的标识（含 `input_id`）、路径及检查编号必须不含密钥。
- 请求不在 `pending` 时退出码为 `2`，标准错误为 `teamdev: request not pending`，不回查历史。查询失败或输出不完整时不据此授权，按[交接协议](coordination.md)处理。

下列只读操作仍由 Main 通过 `apply` 调用：

- `{"action":"candidates","base_dir":"/docs/maixdev/teamdev"}`：只列已确认文档根直接子目录下有记录的 `task_dirs`。不跟随链接；根不存在返回空数组。多个候选让用户选，不全盘搜索。
- `{"action":"status","task_dir":"/docs/maixdev/teamdev/order-01"}`：返回最后一次提交的状态（不含内部校验和）。查 `phase`、`unit`、`events`、`approval`、`pending`、`history`、`recoveries`、`retries`、`route_checks` 和 `monitor`，对照版本化文档及 `tasks.md`。这些只是记录，不是在线或已通过证明。记录缺失、损坏或路径变化不得自行初始化覆盖。
- `observation` 加 `session_id, agent_id`：返回本会话真实 `SubagentStart` 观察的 `session_id, agent_id, agent_type`，缺失即不能绑定。
- `stamp` 加 `task_dir, files`：`files` 为非空的精确绝对文件名数组，返回 `files`（路径到 SHA-256，缺失为 `null`）及总 `fingerprint`。不展开目录和模式。每轮重新枚举实际变更、未跟踪项和删除项，以前后清单并集核验。只覆盖获准非敏感文件；不同版本分别留存，不以指纹代替测试结论。

## 登记任务清单

新建任务使用 `progress.version=1` 记录逐项断点；不能仅凭批次版本 `schema=2` 判断。旧记录没有顶层 `progress` 时，保持原有操作，不添加字段、不重新登记或改写旧清单。请求内的 `progress` 和命令 `checkpoint` 只用于交接和计时，不代表任务完成。

1. Planner 按[任务模板](../templates/tasks.md)写入一个初始修订 `<!-- teamdev-progress: 0 -->`、连续的 `## U01 标题` 等单元、各自的依赖行和 T1–T3，再写 `## 最终验收` 下的 F01–F04。所有复选框保持未选，禁止重复、漏项或附加其他格式的复选框，包括代码示例。使用受限 Markdown，除模板的单行版本、依赖标记外不写原始 HTML；每个任务都必须在可见正文中。
2. Main 逐项核实与批准方案相符，检查实际依赖和顺序。对核对过的 `tasks.md` 原始字节取 SHA-256。在 `plan → baseline` 或复用基线的 `plan → test` 上，除原有字段外传 `tasks_sha256`（该文件的摘要，不是项目输入总指纹）。不符合格式、摘要不符时停止，按计划权限退回修订。不得把 `tasks.md` 加入项目测试输入。
3. 交接后由[进度模块](../../../scripts/teamdev/progress.py)维护复选框和文件头修订。文件头表示**最近一次计划登记或勾选变化的修订**，不跟随请求、监测等每次状态写入。批次与证据查控制记录和报告。保持独占，勿同时用外部编辑器改动计划；脚本锁只能串行化配合持锁的操作。

## 逐项提交与同步

已登记清单时，每个任务满足[完成判据](validation.md)即提交一次 `task-complete`。使用每次变更的四个公共字段，再传 `item`、`decision`、非空 `evidence`（核实本轮业务结论的脱敏依据）及下表指定字段。不要附带 `phase`、`unit`、角色消息字段或下一阶段计划。脚本根据当前阶段和轮次检查顺序、冻结资产、证据原件及交接身份；业务是否达标由 Main 判定，不能照抄示例判通过。

| `item` | 当前阶段 | `decision` | 额外字段 |
| ------ | -------- | ---------- | -------- |
| `U01-T1` | `red` | `pass` | `batch_refs`，同下文推进所需的完整证据。此处 `pass` 指判别力成立，不是要求 RED 命令返回零。 |
| `U01-T1` | `red`，已批准免新增 RED | `not-applicable` | `not_applicable`，值为原批准引用。仍须冻结已有资产。 |
| `U01-T2` | `develop` | `pass` | `request_id`，本次进入该阶段后最后一次已派发的 Developer 正式工作请求，须完整交付且文件未变。 |
| `U01-T2` | `red`，已有行为满足 | `no-change` | `counterexample_ref`，T1 已提交且存在实测对照，之后直接进 `verify`。 |
| `U01-T2` | `develop`，无需修改 | `no-change` | `no_change_ref`，本轮未派发正式工作且入口文件未变。 |
| `U01-T3` | `verify` | `pass` | `batch_refs`，当前单元全部验证依据。 |
| `F01` | `final` | `pass` | `batch_refs`，最终全量依据。 |
| `F02` | `final` | `pass` | 无；`evidence` 指向基线和 AC 对账结论。 |
| `F03` | `final`，用户决定不审 | `pass` | `user_ref`，明确决定的交互依据。 |
| `F03` | `code-review` | `pass` | `user_ref`、当前审查的 `request_id`、选修处理结论 `resolution_ref`。有待修项先返工，不提前登记。 |
| `F04` | `summary` | `pass` | `summary_sha256`，已核对非空总结的原始字节摘要。停监测后提交，提交后不再改总结。 |

例如 U01 的业务交付已核实，单独提交 T2：

```json
{"action":"task-complete","task_dir":"/docs/maixdev/teamdev/order-01","session_id":"S1","expected_revision":55,"item":"U01-T2","decision":"pass","request_id":"U01-dev-1","evidence":"decisions/u01.md#implementation"}
```

使用真实的当前单元 ID。核对 `progress.completed` 中该项的决定和依据，并确认 `tasks.md` 对应行已变为 `[x]`。再按下文提交 `phase`，原有字段仍须提供，包括与已提交决定一致的 `batch_refs`、`counterexample_ref` 或 `not_applicable`。当前单元 T3 通过后按 `progress.units` 顺序选择首个尚未完成的单元；全部通过才进 `final`。F01、F02 各自提交后等用户决定；选审查先进入 `code-review`，不审则直接提交 F03。两条路径都在 F03 后才进 `summary`。

### 同步失败或异常退出

运行时先提交 `.runtime/state.json`，再原子替换 `tasks.md` 并回读。**调用失败不代表尚未提交。** 查 `status`，对照 `progress.units`、`progress.completed`、`progress.invalidated`、当前 `phase`、`unit`、在途请求及原件，按 `progress_status` 处理：

- `synced`：清单已是目标版本。按当前 `progress.completed` 的键数统计已完成项，总数为 `progress.units` 的单元数 × 3 + 4。用 `pending`、本轮 `history`、阻塞原因及 `progress.invalidated` 区分执行中、阻塞、失效和未开始。若当前项已提交，只准备下一步；上次命令没有返回也不能重派。尚未提交的项先查本轮交付，再决定补核验还是继续工作。
- `pending`：状态已提交，文档仍是可核实的上一版。按[恢复协议](coordination.md)确认身份、文件及证据有效后，当前所有者用 `sync-progress`（只传四个公共字段）补同步；跨会话由正常 `resume` 接管并同步。重新查 `status` 确认一致，不要再次提交原操作。
- `conflict` 或 `invalid-evidence`：计划、清单或依据不能核实。先停止派工，检查变化、影响和副作用。不要手改勾选、复制旧文件覆盖现场或凭勾选跳过验收。需要返工时按原阶段规则重新打开相应工作；无法确定安全范围时交用户决定。

**中断后既欠同步又丢失验收依据时**，`status` 可能只显示 `invalid-evidence`。核实清单仍是 `progress.before_sha256` 对应的原文件、旧执行已退出且依据确实不可恢复后，不补勾：

1. 同会话直接处理返工。跨会话仅在正常 `resume` 的核验条件均满足时，额外传 `defer_progress:true`，只接管并暂缓写清单，不能据此派工。若清单已同步则不传此字段。
2. 用原协议允许的返工 `phase`，另传 `reopen_ref` 说明证据损坏、影响和处置依据。例如当前在 `red`，T1 依据已丢失，可带新 `plan`、`evidence`、`reopen_ref` 重开 `red`。必须确实撤销失效决定并通过其余证据核验，才能直接写入返工后的清单。不能借 `reopen_ref` 向前推进或重放命令。无法安全返工时保留现场并报告。

自动补写只适用于所有权索引完整、计划正文未变且可确认上次写入位置的活动任务。已取消或关闭不补写。`status` 本身不修改状态或文件。

## 阶段与文件

`phase` 操作加 `phase`（目标阶段）、`evidence`（非空的版本、指纹和事实依据引用）。仅在对应业务门槛真正通过、无未结请求或待恢复路由后推进。启用逐项进度时，先完成当前项的独立提交和清单同步，再提交 `phase`；阶段切换本身不算任务通过。正常顺序如下。

```text
requirements → design → review → approval → plan → baseline
baseline → test → red → develop → verify → test（下一单元）或 final
final → code-review（仅用户同意）→ summary；不审则 final → summary
```

- 设计修订回 `design`，需求变动回 `requirements`，清除当前批准与冻结依据。首轮必须审查；人工修订后仅在用户明确不重审且无已知 Major 时可从 `design` 直接到 `approval`。进入 `plan` 必传 `approval`，引用实际人工批准和同版设计指纹。进入 `baseline` 表示 Main 接管计划。
- 进入 `test` 必传 `unit`，包括修订同一单元时。`baseline` 或 `test` 用 `protect` 加 `files` 登记全部受保护项目文件（含共置测试、数据、辅助文件、快照、判定配置，逐项列绝对路径，可先登记待建文件）。保护累积，不得漏列非典型文件名。`red → develop` 时冻结，已有行为经有效反例对照可 `red → verify`。`verify` 或 `final` 可回 `develop` 修业务；修测试从 `test` 重开；用户选修的审查项也重开 `test`，重新验证。交接发现冻结内容变化不得继续。
- `main-files` 加 `files` 整体替换 Main 精确清单（空数组撤权，每次切阶段清空）。只列任务目录内本人负责的 Markdown，如 `requirements.md`、`decisions/`、`snapshots/` 中的独立文件和 `summary.md`。新计划交接后由脚本独占同步 `tasks.md`，不把它加入 `main-files`，不由 Main 或角色手工编辑。只有不含逐项协议的旧任务才沿用原有交接后写入方式。各版快照与历史原件不得覆盖。Main 不写角色目录或项目文件。
- 正式请求的 `files` 也必须是绝对文件名数组。Architect 在 `design` 写 `architecture.md` 和 `research/` 下指定产物；三名 Reviewer 在 `review` 各写 `reviews/<版本>/<requirements、impact 或 feasibility>.md`；Planner 在 `plan` 写 `tasks.md`；测试作者在 `test` 只写已保护项目文件及 `issues/<编号>/decision-<版>.md`；Developer 在 `develop` 只写未受保护的业务文件及 `issues/<编号>/question.md`。Runner 在 `baseline/red/verify/final` 只写 `verification/<请求编号>/` 内的指定 Markdown，JSON 凭据只归执行器。Code Reviewer 在 `code-review` 写 `reviews/code-<轮次>.md`。
- 新文件由角色先说明用途，Main 核实归属和范围，测试资产先 `protect`，再 `add-files` 加 `request_id, files`；通知角色复核后再写。目录、模式不能放行；身份、阶段、只读、保护规则优先于清单。遇到符号链接、硬链接别名、路径漂移或身份冲突即停。Hook 对合法编辑不输出额外授权，对违规编辑输出 `deny`。它不覆盖 Bash、其他写工具或同用户进程；仍须核对实际变更。

## 一次派发

以首次 Architect 只读准备为例，先 `phase` 到 `design`。以下各步用刚返回的 `revision`，不得复制过期值。请求 ID 在同一任务内永久唯一，用 1–128 位英数字、下划线或连字符，首位英数字。`step` 是逻辑步骤，重试、跨会话和重建不得换号清零；它和 `unit`、命令 ID 可额外含点。`role` 一律用入口列出的完整类型。

```json
{"action":"request","session_id":"S1","expected_revision":2,"task_dir":"/docs/maixdev/teamdev/order-01","request_id":"ready-A1","role":"maixdev:teamdev-architect","step":"design-v1","mode":"ready","input_id":"需求快照及内容标识"}
```

1. `request` 预登记 `request_id, role, step, mode, input_id`。`mode=ready` 仅首次只读准备；`mode=work` 须已有绑定且另传 `files`，只读工作传空数组。预登记 `dispatched=null`，`deadline` 用有限最大值占位，不启动接单计时。除三名架构 Reviewer 可各有一个并发请求外，同一时刻只开一个请求。
2. 没有有效监测时按下节启动并确认。最后一步 `dispatched` 加 `request_id`，随后立即实际派发。拿到真实宿主本轮执行 ID 后 `launched` 加 `request_id, task_id`。首次 `Agent` 按启动结果核对。用 `SendMessage` 复唤时，先按[投递核对](coordination.md#sendmessage-投递核对)确认 `success=true`、`resumedAgentId` 匹配且确实启动了本轮，失败、排队或不明均不能据此 `launched`。没有单独的宿主任务 ID 时，只有已核实该宿主对该后台角色复用同一任务 ID 且无旧执行，才可沿用已证实的映射。终态按 `task-id` 和本次成功调用的 `tool-use-id` 对账；后者不代替 `task_id`，也不是新增的 `apply` 字段。不得猜测、用显示名替代或跨会话套用。无法建立映射就明确阻塞，不无限等待；无写入的准备轮可在收齐真实终态及 ID 后补登记。未派发的意图可 `withdraw` 加 `request_id, evidence`，已派发不得撤单重放。
3. **消息公共字段**：`request_id, role, generation, agent_id, input_id, evidence`，其中 `generation` 取 `pending[request_id].generation`，`agent_id` 核对宿主真实来源，`evidence` 为本次新事实的脱敏引用。首次就绪核对启动结果、观察与返回后执行 `bind` 加消息公共字段，就绪请求到此结束。之后新建 `work` 请求，重复步骤 1、2，向已绑定 ID 派发。
4. 正式接单、进展分别 `ack`、`progress` 加消息公共字段。真实 `ack` 登记前不得写入或运行命令。仅 `SendMessage` 中经 Main 核实的新事实可算进展，重复不顺延。正式请求通过 `finish` 加消息公共字段、`outcome`（`complete`、`blocked` 或 `need-info`）和下述退出字段结案并撤权。结果先到可直接核实结案；`complete` 表示交接完成，不代替业务通过。对照 `history` 忽略迟到通知。
   v2 Runner 的 `ack` 只提交一次。收到原 ACK 消息并核实接单短轮已结束，Main 以最新 `revision` 提交，再按[交接协议](coordination.md#runner-的交接边界)回读、发送 `ACK_COMMITTED`。它是对原请求的通知，不是 `apply` 动作，不新增 `launched`、`progress` 或批准。发送通知仍须核对投递结果，已登记 `ack` 不证明这条通知已送达。提交结果不明时先查 `pending` 和 `history`，不重放。不要用短轮终态提交 `finish`。
5. **退出字段**：`task_id` 必须匹配本轮宿主 ID，`terminal` 和 `side_effects` 分别引用已核实的终态及现场、副作用检查。含授权命令时另按版本提供执行与回收证明；直通时加 `peer_exit` 引用另一端的终态。不能把停止请求或超时写成终态。

特殊请求：

- `review` 首审冻结后，Reviewer 用 `mode=consult-readonly`，附 `evidence` 引用冻结记录，不传写清单。接收者自动取 Architect 的绑定，核实 `peer_id, peer_generation`。Reviewer 向 Main 确认后才单向提问；共享 120 秒确认、从派发起 600 秒总期限。结案后用 Architect 原 ID 和 `mode=check-route` 发独立只读核对，结果须直接回 Main 并 `finish` 为 `complete`，才解除 `route_checks`。
- `check-route` 超时先 `freeze`、核实退出后 `exit`。若收到 `blocked` 或 `need-info`，带齐退出字段的 `finish` 只记录失败并冻结，仍留在 `pending`；不重复 `exit`，不直接换请求重试。确认非用户取消后，按下文 `restore` 用同一 Architect ID 重试一次。再次失败也必须先证实退出，再 `rebuild` 退役旧 ID。始终沿用本次核对的 `step`，累计最多两次重建；超限就阻塞。此时 `review` 阶段仅允许替代 Architect 只读 `ready`、`bind`，再单独 `check-route`，不能派写任务。手动续作、换代或绑定均不解除路由门禁，须核实当前绑定的结果确实回到 Main 才可 `finish` 为 `complete`。
- Runner 按下节登记。新建任务一律 `schema=2`，沿用原索引目录，索引、状态必须同版。已有 `schema=1` 任务不迁移：仍按原阶段顺序、每条命令一个 `work`，`authorize-command` 加 `request_id, stop_method, command`，其中 `command` 恰有 `id, argv, cwd, timeout`，退出时传 `command_id, command_exit, no_writers`，冻结保留 `stopped_command`。下节新增字段仅用于 v2，两个版本不得混用。

## v2 阶段计划与 Runner 批次

`phase` 进入 `baseline/red/verify/final` 时另传 `plan`。以下为附加字段示意；实际用独立的批准清单，不能从本次输出反推。`conditions` 引用已核实的环境、各项 AC、独立预期、入口、判据和授权条件。`files` 列全部有关项目文件（含缺失项、测试、配置），不列进度文档；`dirs` 列所有命令目录。脚本转换为文件摘要和目录身份映射，返回 `phase_revision`、`scope` 和 `unit`，全局两阶段为 `project/null`。测试项逐项列 `suite,test,attempts`，构建和浏览器项 `cases=[]`，浏览器项 `command=null`。

```json
{"phase":"baseline","evidence":"approval-v1","tasks_sha256":"替换为已核对的初始清单摘要","plan":{"input_id":"v1","files":["/work/product/asset"],"dirs":["/work/product"],"conditions":"approved-plan-v1#checks","checks":[{"id":"AC1","command":"unit","kind":"test","cases":[{"suite":"core","test":"case-a","attempts":1}]},{"id":"AC2","command":"package","kind":"build","cases":[]}]}}
```

1. `request` 用 `mode=work`、同一 `input_id`、唯一新文件 `verification/<请求编号>/<阶段>.md` 的绝对路径，不得 `add-files`。纯浏览器请求另传 `interaction:[检查编号]`，只含浏览器项，不登记命令；混合批次不传 `interaction`，在 `checks` 中列浏览器编号。先读[受控执行](runner.md)，禁止附密钥。
2. 派发前一次 `authorize-batch` 传 `request_id, checks, commands, batch_budget, host_timeout, stop_method, effects_ref`。`checks` 为非空检查编号数组，须包含每条命令负责的全部项。`commands` 按顺序列 `id, argv, cwd, timeout, kind, capture, requires`，即唯一编号、固定非空字符串数组、计划内规范绝对目录、有限正秒数、计划类型、采集约定和前置命令编号数组。`batch_budget` 不超获批总秒数，`host_timeout` 不超核实的宿主上限且至少比批预算多 65 秒（含 60 秒停止期，实际启动与交付需要更多时据实增加）。`effects_ref` 定位副作用、停止、清理和证据范围。返回 `pending[请求编号].batch` 和 `batch_sha256`，不得替换或追加。
3. 按原流程一次 `dispatched`、`launched`、`ack`，命令批次的 `ack, checkpoint, progress, finish, exit` 在消息公共字段外均传同一 `batch_sha256`。`finish, exit` 传 `task_id, terminal, side_effects, report_sha256`（缺报告时明确 `null`，不能 `complete`）；命令批次另传 `command_exit, no_writers` 引用批执行器、各成员及后代退出清查，不传旧 `command_id`。含已执行的浏览器项时另传 `interaction_ref` 引用真实交互、截图等证据。按[预检拒绝](runner.md)发布整批拒绝凭据后，正常结案须有非空报告，`command_exit` 说明拒绝操作终态和命令未运行的依据；只用 `blocked` 或 `need-info`，不传交互证据，整批没有可用项。报告摘要一律按原始字节计算。`complete` 只表示取证完成，正常非零仍由 Main 逐项核验，未执行或缺失结果不能记全。
4. `checkpoint` 传 `command_id, ordinal, seconds`（序号从 1 起）；核对当前认领项、运行凭据和批次硬期限，换项重新登记。批终态后可直接结案，或用 `progress` 转入报告期，诊断截止为终态后 600 秒，仅凭新增实证再续一次，最晚终态后 1200 秒；首次通知已过期就立即诊断，不能以 `grace` 延长。纯交互仍按普通请求计时。
5. 向前推进的 `phase` 另传 `batch_refs`，例如 `[{"request_id":"B1","report_sha256":"替换为原始字节摘要","check_ids":["AC1","AC2"],"decision_ref":"decisions/v1#B1"}]`。每项恰有一个当前入口下的有效来源。`red → verify` 另传 `counterexample_ref`。`final → code-review → summary` 两次传同一组引用，每次复核终版。全局返工显式给出责任 `unit`。

### 可选的 root 批次授权

仅在用户已批准整批命令、依赖和副作用以 root 执行后，由普通账号的 Main 在 `authorize-batch` 中增加以下字段。示例仅为附加字段，`approval_ref` 必须替换为真实且不含敏感内容的批准引用。

```json
{"privilege":{"mode":"root","approval_ref":"decisions/test-environment#root-batch"}}
```

- 只能传这两个键。不得传 `null`、指定 UID/GID、给单个成员加权限或在派发后补授权。只需部分命令使用 root 时，先拆批。`argv` 登记实际命令，不以 `sudo` 启动成员。
- 登记程序核对调用者和任务属主，自动在 `batch.privilege` 中写入普通账号的 `uid`、`gid`。四个字段一起进入 `batch_sha256`，由原有 ACK 和后续消息绑定。`runtime.py pending` 在 `pending.batch.privilege` 原样返回四个字段。没有该字段即没有特权授权，普通批次不补默认值，不改变原摘要。
- 授权不授予系统权限。执行前按[特权批次预检](runner.md#特权批次预检)确认现有授权、身份和环境。`freeze` 保留原 `stopped_batch`，不能用另一个身份重新启动。核验检查点、退出清单与历史时，除原有校验外还要核对特权凭据的 `executor_euid`、`evidence_uid` 及机器文件实际属主和权限。预检拒绝不是 root 执行记录。

### v2 返工与补验

启用逐项进度时，先核实依赖和额外影响，按[失效规则](validation.md)回退对应阶段，`evidence` 说明原因和范围。`develop` 已提交 T2 但尚未进 `verify` 时，重做实现用同阶段 `phase=develop` 和 `reopen_ref`，不直接重派。确认失效项已从 `progress.completed` 移入 `progress.invalidated`，相应复选框已恢复为 `[ ]`。保留仍有效的独立单元，完成返工后跳过这些单元。计划外影响未查清时不推进；需要重规划时按原审批路径重新交接新清单，保留旧版依据。

- 首次 `baseline → test` 后，状态保留 `baseline_ref`（`phase_revision, plan_sha256, input_stamp`）、`baseline_refs`（原 `batch_refs`）及 `events` 中对应的改动前计划。业务改动后禁止重新执行 `baseline` 冒充改动前状态。若退回需求或设计并重新审批、排期，进入 `plan` 后可直接申请 `phase=test`，除 `unit, evidence` 外，原样传 `baseline_ref`、以 `baseline_refs` 原值传 `batch_refs`，另传 `baseline_scope, scope_ref`。首次排期不得走这条路径。
- `baseline_scope` 按重新批准的范围列出全部仍需比对改动前行为的 `files, dirs, checks, conditions`，格式同进入基线时的 `plan`，但不传 `input_id`。文件、目录和检查只能取原范围或其子集，检查定义及条件不得变。`scope_ref` 引用 Main 逐项比对新旧计划、环境、输入变更及新增能力的依据。脚本复核原输入清单指纹、原批引用和所有原件，不拿当前工作区重新计算改动前内容。原件变动或范围有缺口必须阻塞并回设计核实。沿用基线不清除已处理单元、保护清单和重试计数，也不免重新执行当前单元和终版验证。
- `verify → test` 更换 U 时须交齐当前 U 的 `batch_refs`。修订同一 U 的测试或退回业务修改时不假造通过引用；从全局阶段回退只能指定已有 U。`baseline/red/verify/final` 无在途请求、无待恢复事项且原批准仍有效时，可带新的 `plan` 和 `reopen_ref` 同阶段重开（有 Runner 恢复记录时另见下节）；即使输入相同也不能复用旧入口的引用，不清重试计数。基线只能在项目未改时重开。审批、终版、冻结资产、环境或额外未跟踪项有变化时，先核查变更并按完整范围返工。
- 仅在原 `blocked/need-info` 已查清退出、故障已解除、条件与副作用不变且重新获准时，用同一 `step`、新请求号，在 `request` 增加 `supplements:[{"request_id":"B1","check_ids":["AC2"],"reason":"decisions/v1#repaired"}]`。补批只能承担所列缺项，原批可引用范围见 `history.B1.exit.usable`，不能覆盖完整旧失败。缺报告时不给原批任何可用项；整批取证完整但业务仍有疑问时，不能挑选重跑。补验报告逐项对照两批；推进的 `batch_refs` 分列每批的可用项，未解冲突交 Main，不得靠换 ID 掩盖。
- 纯文档 U 只免新增 RED 命令。进入 `plan` 时另传 `first_unit` 和 `exemptions:[{"unit":"U01","files":["/work/product/notes"],"approval_ref":"approval#docs","preservation_ref":"plan#unchanged"}]`，明确文档路径和保留行为。首个 U 获豁免时，进入 `plan` 同时传非空 `existing_tests` 项目路径数组，且至少一项实际存在；否则阻塞并回设计核实。进入 `test` 前先 `protect` 核实原有测试。此 U 进入 `red` 仍登记完整输入，`checks:[]`，不派空请求；`red → develop` 传 `not_applicable`，值须等于该 U 的 `approval_ref`。新增、修改或漏列保护清单均不得靠豁免推进，Developer 只可写获批文档及原授权问题单。其他阶段不能用空清单。

### 有待恢复工作时返工

先看 `pending`、`route_checks` 和 `recoveries`。有未结请求或待核路由先对账，不能靠重开绕过。仅当唯一待恢复工作是 v2 Runner 的命令批次，且已核清旧执行、写入与副作用时，才可在正常 `phase` 参数之外传 `recovery_request_id`（原故障工作请求号）、非空 `reopen_ref` 和 `evidence`，说明返工原因、影响与核查依据。纯浏览器请求不适用。

- 来源必须是本次恢复对应的最近一次已派发工作，不是 `ready` 绑定、未派发撤单或早期已完成的批次。按[未启动批次归档](#未启动批次归档)处理的请求不参与来源排序，也不能替代原故障请求。旧记录没有来源编号时，按 `finished_revision` 核对工作历史、原入口、步骤、批摘要和退出证据。经人工清查的旧批次须核对原确认、身份、进程、写入者、外部副作用和原件清单；缺文件本身不证明未执行。若在 `dispatched` 后、`launched` 前中断，原宿主任务 ID 缺失，只有未接单、无执行痕迹且已完成独立人工清查并确认接管时，才可用该归档申请返工；不能补造 ID 或复用为采集结果。来源不清或原件变化就停止，不手改状态。
- **同阶段重开**：`baseline/red/verify/final` 仍须满足原重开条件并传新 `plan`。新入口重新取证，保留原恢复来源、`step`、恢复和重建次数；再次重开和跨会话接管也不重置。新请求号仍用同一步骤，只有恢复工作正常结案或合法退回上游返工才能解除限制。重建次数已用完时不得再自动重建。
- **跨阶段返工**：仅 `red → test`（同单元）、`verify → test/develop`（同单元）、`final → test/develop`（指定已有单元）。即使首项尚未验收也可以返工。原恢复标记随返工一同失效，事件保留来源和依据，不删除历史或重置计数。`verify → test` 换单元是推进，不能走该路径。不得用返工参数提交验收、向前推进或关闭任务。

## 监测与期限

- `monitor-start` 无附加字段，返回新 `monitor_generation`，尚未 ready。按[交接协议](coordination.md)启动同代 Monitor 和一次性后台计时任务。只在收到同代真实就绪时 `monitor-ready` 加 `monitor_generation, task_id, timer_id, duration`，后者是实际有效秒数，最多 1800；登记起 30 秒内未确认按失败处置。确认后取消计时任务。监测任务 ID 与角色任务 ID 分开。
- 预期停止或续接用 `monitor-stop`，异常用 `monitor-failed`，均传 `monitor_generation, evidence` 并在宿主核实退出。脚本不启动或停止宿主工具。人工审批、无待办、总结或取消时关闭。异常最多重启一次。续接前先处理所有到期请求，再 `monitor-start`、确认就绪；不重置业务截止点。只处理当前活动代次、请求和截止点对应的事件。
- `monitor-reset` 仅限当前登记会话的 Main。先核实真实会话身份，不得借用会话 ID；核实上次故障已处置、监测任务、计时任务及相关进程均无残留，并取得用户对本次重置的明确确认。脚本不鉴别实际调用者，也不证明退出。
  - 任务须未取消、未关闭，`monitor` 为 `null`，`pending` 全空（包括未派发和冻结的请求）。只有确认从未派发的意图可按原协议 `withdraw`；其余请求正常对账，不得清空记录绕过检查。
  - 除变更公共字段外，必须且只能传 `evidence`（核实及处置依据）和 `user_confirmation`（本次用户确认的引用）。两项都须为非空白文本，不能含 U+0000 至 U+001F 的字符。
  - 成功时仅将 `monitor_failures` 清零，向 `events` 追加 `event=monitor-reset`、原计数 `previous_failures` 和两项依据，不自动启动监测。需要派工时，仍须 `monitor-start`，收到同代真实 Monitor 的 `ready` 后登记 `monitor-ready`，再派发。
- `boot_id` 是 Linux 本次系统启动标识，时间是同次启动的单调时钟绝对秒。派发后 120 秒未确认、确认或有效进展后 600 秒无更新需诊断，非自动判死。只读调研确无新事实且已到期，最多一次 `grace` 加消息公共字段，说明依据，再给 600 秒。长命令用 `checkpoint` 加消息公共字段和有限正数 `seconds`，脚本按本轮 `running` 凭据的硬期限截断。无确认、无进展、已到期均不能直接复制请求重试。时钟回退、启动标识变化或无法核实时写入阻塞，保留原期限对账。

## 冻结、恢复与关闭

1. 用户取消立即 `cancel` 加 `evidence`，停止监测和派工，核对所有在途对象，不恢复。技术异常先 `freeze` 加 `request_id, evidence`，撤销写权和启动权，保留 `stopped_batch`（v1 为 `stopped_command`）及 `stop_deadline`。按批准范围停止确切执行。60 秒不能证明退出、凭据异常、缺有效任务 ID 或无法跟踪时明确阻塞，不重建。
2. `exit` 加 `request_id` 和全部退出字段；只读准备失败时已观察到的 ID 另传 `agent_id` 退役。用户取消的请求在这一步归档。直通失败确认双方退出后用 `end-consult` 加 `request_id, evidence`，按上文核对路由；路由不明转人工恢复。
3. 已证实非用户取消、已退出且完成现场核对后，`restore` 加 `request_id, not_cancelled:true, evidence`，再用**同一逻辑步骤、新请求 ID、原角色 ID** 恢复一次。再次失败须重新冻结并证实退出，才可用相同字段 `rebuild`，退役旧 ID、增加代次，重新 `ready`、`bind`、派工。尚未绑定的失败准备不能假造原 ID。每角色每未结步骤累计最多两次重建；查看 `recoveries, retries`，不能换号绕过。
4. 人工 `resume` 仅在原会话确已失效或系统启动、时钟变化并已对账时使用。普通同会话继续直接核对现有状态。传新 `session_id`、原 `expected_revision, task_dir, workspace, previous_session_id`，`owner_exit` 引用旧会话退出依据，`evidence` 引用审批、文件、执行和阶段复核，`exits` 按所有已派未结请求 ID 索引，每项含 `request_id, not_cancelled:true` 和全部退出字段。若未取得宿主执行 ID，所在项另传独立人工进程清查 `process_audit`，身份无法确证则不得继续。命令凭据异常须按下节专门处理。脚本归档未结记录，保留期限和累计次数，更新会话、监测及角色代次；重新核实就绪并绑定，不复用旧 ID，不重放已产生副作用的步骤。
5. 正常 `close` 前，在 `summary` 写完并检查 `summary.md`、停止监测、核清全部执行。启用逐项进度时，先登记 F04，复核总结内容未变、清单已同步且所有必需项均完成，再关闭。`cancelled` 只做退出清查和关闭，不补齐完成项。关闭的任务只读，不复活。受阻或审批等待不是完成，不用 `close` 绕过核验。

### 未启动批次归档

仅当前登记会话的 Main 可用 `apply` 动作 `archive-unstarted`。适用于已派发、已登记宿主任务 ID 和 ACK、仍在 `pending` 且已冻结的 v2 Runner `work` 命令批次。它替代的是本次未启动请求的 `exit` 和重试登记，不是 `resume`，也不适用于取消、纯浏览器请求或已发布的预检拒绝。

1. 先查 `status` 和单请求登记，核实实际会话、工作区、系统启动、阶段、角色绑定、代次和原批授权。查宿主终态、工具调用记录和现场，确认从未尝试 `run-batch`、`reject-batch` 或同批浏览器操作。缺文件、超时、停止通知或 Runner 单方陈述都不够；尝试过启动、痕迹可能丢失或无法核实时，保留现场并阻塞。
2. 请求不得有进展、执行检查点、终态摘要、报告期或退出记录。报告授权时登记的祖先目录必须仍是原目录。`verification/<请求编号>/` 可不存在；若存在，须为真实私有目录（`0700`），只允许空目录或原授权的 `<阶段>.md` 普通文件。批意图、成员凭据、结果、临时文件、链接及其他条目均阻塞。已有报告必须核实来源及内容与未启动事实一致，不得删除或补写任何文件来满足条件。
3. 除四个变更公共字段外，传消息公共字段 `request_id, role, generation, agent_id, input_id, evidence`，以及 `task_id`（本轮宿主 ID）、`batch_sha256`（原 `stopped_batch` 摘要）、`report_sha256`（报告原始字节摘要，缺失显式传 `null`）、`not_cancelled:true`、`process_state:"absent"`。`evidence` 引用未启动的独立依据；另传 `terminal`（宿主真实终态）、`process_audit`（执行器、成员及后代清查）、`no_writers`（现场文件及写入者核查）、`side_effects`（浏览器和外部副作用核查）。各项依据须为可复查的非空脱敏引用，不能只填结论。不要传 `outcome` 或执行结果。
4. 核对 `history[请求编号].outcome` 为 `abandoned-unstarted`，原冻结原因、期限、授权和 ACK 仍在，`unstarted` 保存清查依据和文件清单。该请求没有 `exit`，不计入 `batch_refs`、补验或验收，不改变阶段、角色、`recoveries` 或 `retries`。需要继续时，先核实原绑定可用、输入及授权有效，再用同一逻辑步骤、新请求号重新登记并授权，不能复用旧请求或绕过重建上限。

### 已取消任务的人工归档

已 `cancel` 但跨会话、重启或同会话丢失凭据导致无法正常 `exit`、`close` 时，仅可 `archive-cancelled`，不能 `resume`。必须先核实旧会话已退出（同会话时核实已取消的调度和旧执行全部终止）、用户明确确认只归档、无未决进程和外部操作。附 `workspace, previous_session_id, owner_exit, evidence, user_confirmation, exits`，含义同人工续作；当前调用者的 `session_id` 仍传真实值。`exits` 逐请求提供 `request_id` 和全部退出字段，不传 `not_cancelled:true`。异常凭据另按下节补证。脚本对照原会话、工作区、任务索引及修订号，不向核对者转移任何绑定。只将旧请求归档为 `cancelled`、退役角色、关闭任务并释放原索引，不启动监测、重派或复活角色。

### v2 批次退出和人工清查

`finish`、`exit` 核对真实宿主终态、批执行器和已启动成员的退出、凭据和目录项。`freeze` 后有效的批意图只允许已决定前缀和未认领 `pending` 尾项；未启动项不得有任何凭据、结果或临时痕迹。已认领但凭据缺失、执行中断、批意图损坏、派出却不知是否启动，均不得仅凭没有文件、停止通知或执行器消失结案。缺结果但回收已证实可记阻塞，不能 `complete`。手工核实旧宿主、每个进程身份和后代、目录、写者、外部副作用，原件不变，不操作旧 PID。

对凭据身份、终态、退出码和进程组回收均已核实的 `finished/stopped` 批次，`progress`、`finish`、`exit` 遇到同号 PID 时只读核对同次开机的 `start_ticks`。仅启动时刻不同才能排除原进程；原身份仍在或无法核实时阻塞。这不替代宿主终态核对。未终态和人工清查不适用该例外，不得凭旧 PID 操作进程。

仅在用户明确确认后，`resume` 或 `archive-cancelled` 顶层传 `user_confirmation`。`exits` 内每个命令批次，除前述消息公共字段和 v2 退出字段外，均传旧 `boot_id`、`identity_audit`、独立 `process_audit`、`process_state:"absent"` 以及两个映射：

- `command_digests`：全部命令编号到各自授权对象的规范摘要。批次和命令摘要用 Python `json.dumps(obj, sort_keys=True, allow_nan=False).encode()` 的 SHA-256；保留数值类型，批次原像是 `batch` 或 `stopped_batch`。
- `inventory`：请求目录内每个文件名到原始字节 SHA-256，包括 `.batch.json`、每条 `<命令编号>.json`、`<命令编号>.results.jsonl`、`<阶段>.md` 和所有异常目录项。预期文件不存在也必须列出，值为 JSON `null`。例如某个缺件的字段为 `"unit.results.jsonl":null`。可用 `stamp` 取得逐文件值。脚本核对可读批凭据和各命令凭据；同次开机任何登记 PID 尚在、身份不明、链接或目录冲突时都阻塞。开机变化依赖独立清查，不能用新系统上同号 PID 推断旧进程。人工记录只用于退出对账，不作通过凭据。

### 跨会话核验尚未结案的 v2 命令批次

在完成上述人工清查、取得本次用户确认后，Main 逐项核对原报告内容，不能用文件非空代替报告完整。仅未冻结、同次系统启动、时钟未回退、原输入与目录未变、无异常文件且证据充分的批次，可在 `resume` 的 `exits[请求编号]` 内显式指定 `outcome`：

- `blocked`：只用于已发布完整预检拒绝凭据并交付阻塞报告的批次。拒绝不产生可用检查项。
- `complete`：只用于有完整报告并满足正常采集结案条件的批次，正常非零仍须查明业务结果。必须核对所有必需交互证据，不从命令记录推定浏览器已操作。

复核通过才归档相应结果，不额外消耗故障重建次数，也不自动通过业务验收。显式复核失败就保留原状态、查明差异，不得去掉字段盲重试。没有可靠报告或需按原故障流程恢复时不传 `outcome`，仍走人工清查与限次恢复。`archive-cancelled` 不使用本机制。

### v1 命令凭据损坏或未终态时如何补证

`exit` 和 `finish` 始终要求原执行器的正常终态证明。仅限人工 `resume` 或 `archive-cancelled`：若命令凭据缺失、原件无法解码，或仍为 `starting`、`running` 等非终态，先单独向用户说明缺口并完成下列核实。不能把旧凭据当作退出证明，不能修改或删除原件。未获明确确认、执行仍存活、身份不明、任务或路径冲突、进程组与副作用未排除时必须阻塞。

- 顶层 `user_confirmation` 提供用户明确确认本次人工处置的交互依据，不能用布尔值。`owner_exit`、`evidence` 仍必需。每个异常项除原退出字段（含 `command_exit, no_writers, side_effects`）外，还要给出下列内容。所有依据均为可复查的脱敏引用，不能只填结论。
- `role, agent_id, generation, input_id` 对应原请求；`boot_id` 是旧执行的启动标识；`command_sha256` 是旧 `command` 或 `stopped_command` 的摘要，即对 Python `json.dumps(command, sort_keys=True, allow_nan=False).encode()` 计算 SHA-256，不加换行。`identity_audit` 引用独立核对原任务、角色、命令、进程身份的记录。
- `receipt_sha256` 填原 `verification/<请求编号>/<命令编号>.json` 文件**原始字节**的 SHA-256 十六进制值（可用 `stamp` 的 `files` 单项，不用总指纹）；确实缺失填字符串 `missing`。指向其他任务的凭据、链接、身份冲突、重复键或读权限错误均不能当作缺失处理。
- `process_audit` 引用对旧执行器、子进程、后代、进程组及脱管写入的独立人工清查，全部排除后才传 `process_state:"absent"`。同次启动仍能看到已登记 PID 时脚本拒绝，包括疑似复用；不凭旧编号发信号。PID 消失本身不算退出，仍需核实文件、浏览器和外部副作用。
- 脚本保存 `history[请求编号].exit` 中的原件摘要、`receipt_condition` 与核对依据。人工归档不代表命令通过，不会补写执行凭据。
