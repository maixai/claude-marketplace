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

- `{"action":"candidates","base_dir":"/docs/maixdev/teamdev"}`：只列已确认文档根直接子目录下有记录的 `task_dirs`。不跟随链接；根不存在返回空数组。多个候选让用户选，不全盘搜索。
- `{"action":"status","task_dir":"/docs/maixdev/teamdev/order-01"}`：返回最后一次提交的状态（不含内部校验和）。查 `phase`、`unit`、`events`、`approval`、`pending`、`history`、`recoveries`、`retries`、`route_checks` 和 `monitor`，对照版本化文档及 `tasks.md`。这些只是记录，不是在线或已通过证明。记录缺失、损坏或路径变化不得自行初始化覆盖。
- `observation` 加 `session_id, agent_id`：返回本会话真实 `SubagentStart` 观察的 `session_id, agent_id, agent_type`，缺失即不能绑定。
- `stamp` 加 `task_dir, files`：`files` 为非空的精确绝对文件名数组，返回 `files`（路径到 SHA-256，缺失为 `null`）及总 `fingerprint`。不展开目录和模式。每轮重新枚举实际变更、未跟踪项和删除项，以前后清单并集核验。只覆盖获准非敏感文件；不同版本分别留存，不以指纹代替测试结论。

## 阶段与文件

`phase` 操作加 `phase`（目标阶段）、`evidence`（非空的版本、指纹和事实依据引用）。仅在对应业务门槛真正通过、无未结请求或待恢复路由后推进；先提交再同步进度。正常顺序如下。

```text
requirements → design → review → approval → plan → baseline
baseline → test → red → develop → verify → test（下一单元）或 final
final → code-review（仅用户同意）→ summary；不审则 final → summary
```

- 设计修订回 `design`，需求变动回 `requirements`，清除当前批准与冻结依据。首轮必须审查；人工修订后仅在用户明确不重审且无已知 Major 时可从 `design` 直接到 `approval`。进入 `plan` 必传 `approval`，引用实际人工批准和同版设计指纹。进入 `baseline` 表示 Main 接管计划。
- 进入 `test` 必传 `unit`，包括修订同一单元时。`baseline` 或 `test` 用 `protect` 加 `files` 登记全部受保护项目文件（含共置测试、数据、辅助文件、快照、判定配置，逐项列绝对路径，可先登记待建文件）。保护累积，不得漏列非典型文件名。`red → develop` 时冻结，已有行为经有效反例对照可 `red → verify`。`verify` 或 `final` 可回 `develop` 修业务；修测试从 `test` 重开；用户选修的审查项也重开 `test`，重新验证。交接发现冻结内容变化不得继续。
- `main-files` 加 `files` 整体替换 Main 精确清单（空数组撤权，每次切阶段清空）。只列任务目录内本人负责的 Markdown，如 `requirements.md`、`decisions/`、`snapshots/` 中的独立文件、交接后的 `tasks.md` 和 `summary.md`。各版快照与历史原件不得覆盖。Main 不写角色目录或项目文件。
- 正式请求的 `files` 也必须是绝对文件名数组。Architect 在 `design` 写 `architecture.md` 和 `research/` 下指定产物；三名 Reviewer 在 `review` 各写 `reviews/<版本>/<requirements、impact 或 feasibility>.md`；Planner 在 `plan` 写 `tasks.md`；测试作者在 `test` 只写已保护项目文件及 `issues/<编号>/decision-<版>.md`；Developer 在 `develop` 只写未受保护的业务文件及 `issues/<编号>/question.md`。Runner 在 `baseline/red/verify/final` 只写 `verification/<请求编号>/` 内的指定 Markdown，JSON 凭据只归执行器。Code Reviewer 在 `code-review` 写 `reviews/code-<轮次>.md`。
- 新文件由角色先说明用途，Main 核实归属和范围，测试资产先 `protect`，再 `add-files` 加 `request_id, files`；通知角色复核后再写。目录、模式不能放行；身份、阶段、只读、保护规则优先于清单。遇到符号链接、硬链接别名、路径漂移或身份冲突即停。Hook 对合法编辑不输出额外授权，对违规编辑输出 `deny`。它不覆盖 Bash、其他写工具或同用户进程；仍须核对实际变更。

## 一次派发

以首次 Architect 只读准备为例，先 `phase` 到 `design`。以下各步用刚返回的 `revision`，不得复制过期值。请求 ID 在同一任务内永久唯一，用 1–128 位英数字、下划线或连字符，首位英数字。`step` 是逻辑步骤，重试、跨会话和重建不得换号清零；它和 `unit`、命令 ID 可额外含点。`role` 一律用入口列出的完整类型。

```json
{"action":"request","session_id":"S1","expected_revision":2,"task_dir":"/docs/maixdev/teamdev/order-01","request_id":"ready-A1","role":"maixdev:teamdev-architect","step":"design-v1","mode":"ready","input_id":"需求快照及内容标识"}
```

1. `request` 预登记 `request_id, role, step, mode, input_id`。`mode=ready` 仅首次只读准备；`mode=work` 须已有绑定且另传 `files`，只读工作传空数组。预登记 `dispatched=null`，`deadline` 用有限最大值占位，不启动接单计时。除三名架构 Reviewer 可各有一个并发请求外，同一时刻只开一个请求。
2. 没有有效监测时按下节启动并确认。最后一步 `dispatched` 加 `request_id`，随后立即实际派发。拿到真实宿主本轮执行 ID 后 `launched` 加 `request_id, task_id`。核对启动结果与宿主任务通知的 `task-id`；若复唤只返回 `resumedAgentId`，只有已核实该宿主对该后台角色复用同一任务 ID、本轮确实恢复了该绑定且无旧执行时，才可沿用已证实的映射。不得猜测、用显示名替代或跨会话套用。无法建立映射就明确阻塞，不无限等待；无写入的准备轮可在收齐真实终态及 ID 后补登记。未派发的意图可 `withdraw` 加 `request_id, evidence`，已派发不得撤单重放。
3. **消息公共字段**：`request_id, role, generation, agent_id, input_id, evidence`，其中 `generation` 取 `pending[request_id].generation`，`agent_id` 核对宿主真实来源，`evidence` 为本次新事实的脱敏引用。首次就绪核对启动结果、观察与返回后执行 `bind` 加消息公共字段，就绪请求到此结束。之后新建 `work` 请求，重复步骤 1、2，向已绑定 ID 派发。
4. 正式接单、进展分别 `ack`、`progress` 加消息公共字段。真实 `ack` 登记前不得写入或运行命令。仅 `SendMessage` 中经 Main 核实的新事实可算进展，重复不顺延。正式请求通过 `finish` 加消息公共字段、`outcome`（`complete`、`blocked` 或 `need-info`）和下述退出字段结案并撤权。结果先到可直接核实结案；`complete` 表示交接完成，不代替业务通过。对照 `history` 忽略迟到通知。
5. **退出字段**：`task_id` 必须匹配本轮宿主 ID，`terminal` 和 `side_effects` 分别引用已核实的终态及现场、副作用检查。含授权命令时另传 `command_id, command_exit, no_writers`，脚本还要核对本轮真实凭据、命令指纹、终态与进程组回收；直通时加 `peer_exit` 引用另一端的终态。不能把停止请求或超时写成终态。

特殊请求：

- `review` 首审冻结后，Reviewer 用 `mode=consult-readonly`，附 `evidence` 引用冻结记录，不传写清单。接收者自动取 Architect 的绑定，核实 `peer_id, peer_generation`。Reviewer 向 Main 确认后才单向提问；共享 120 秒确认、从派发起 600 秒总期限。结案后用 Architect 原 ID 和 `mode=check-route` 发独立只读核对，结果须直接回 Main 并 `finish` 为 `complete`，才解除 `route_checks`。
- `check-route` 超时先 `freeze`、核实退出后 `exit`。若收到 `blocked` 或 `need-info`，带齐退出字段的 `finish` 只记录失败并冻结，仍留在 `pending`；不重复 `exit`，不直接换请求重试。确认非用户取消后，按下文 `restore` 用同一 Architect ID 重试一次。再次失败也必须先证实退出，再 `rebuild` 退役旧 ID。始终沿用本次核对的 `step`，累计最多两次重建；超限就阻塞。此时 `review` 阶段仅允许替代 Architect 只读 `ready`、`bind`，再单独 `check-route`，不能派写任务。手动续作、换代或绑定均不解除路由门禁，须核实当前绑定的结果确实回到 Main 才可 `finish` 为 `complete`。
- Runner 每条命令单独一个 `work` 请求。派发前 `authorize-command` 加 `request_id, stop_method, command`，其中 `command` 恰有 `id, argv, cwd, timeout`，分别是单段编号、固定非空字符串数组、工作区内规范绝对目录、有限正秒数。先读[受控执行](runner.md)。禁止附密钥。未跟踪的执行不得交接。

## 监测与期限

- `monitor-start` 无附加字段，返回新 `monitor_generation`，尚未 ready。按[交接协议](coordination.md)启动同代 Monitor 和一次性后台计时任务。只在收到同代真实就绪时 `monitor-ready` 加 `monitor_generation, task_id, timer_id, duration`，后者是实际有效秒数，最多 1800；登记起 30 秒内未确认按失败处置。确认后取消计时任务。监测任务 ID 与角色任务 ID 分开。
- 预期停止或续接用 `monitor-stop`，异常用 `monitor-failed`，均传 `monitor_generation, evidence` 并在宿主核实退出。脚本不启动或停止宿主工具。人工审批、无待办、总结或取消时关闭。异常最多重启一次。续接前先处理所有到期请求，再 `monitor-start`、确认就绪；不重置业务截止点。只处理当前活动代次、请求和截止点对应的事件。
- `boot_id` 是 Linux 本次系统启动标识，时间是同次启动的单调时钟绝对秒。派发后 120 秒未确认、确认或有效进展后 600 秒无更新需诊断，非自动判死。只读调研确无新事实且已到期，最多一次 `grace` 加消息公共字段，说明依据，再给 600 秒。长命令用 `checkpoint` 加消息公共字段和有限正数 `seconds`，脚本按本轮 `running` 凭据的硬期限截断。无确认、无进展、已到期均不能直接复制请求重试。时钟回退、启动标识变化或无法核实时写入阻塞，保留原期限对账。

## 冻结、恢复与关闭

1. 用户取消立即 `cancel` 加 `evidence`，停止监测和派工，核对所有在途对象，不恢复。技术异常先 `freeze` 加 `request_id, evidence`，撤销写权及命令授权，保留 `stopped_command` 和 `stop_deadline`。按批准范围停止确切执行。60 秒不能证明退出、凭据异常、缺有效任务 ID 或无法跟踪时明确阻塞，不重建。
2. `exit` 加 `request_id` 和全部退出字段；只读准备失败时已观察到的 ID 另传 `agent_id` 退役。用户取消的请求在这一步归档。直通失败确认双方退出后用 `end-consult` 加 `request_id, evidence`，按上文核对路由；路由不明转人工恢复。
3. 已证实非用户取消、已退出且完成现场核对后，`restore` 加 `request_id, not_cancelled:true, evidence`，再用**同一逻辑步骤、新请求 ID、原角色 ID** 恢复一次。再次失败须重新冻结并证实退出，才可用相同字段 `rebuild`，退役旧 ID、增加代次，重新 `ready`、`bind`、派工。尚未绑定的失败准备不能假造原 ID。每角色每未结步骤累计最多两次重建；查看 `recoveries, retries`，不能换号绕过。
4. 人工 `resume` 仅在原会话确已失效或系统启动、时钟变化并已对账时使用。普通同会话继续直接核对现有状态。传新 `session_id`、原 `expected_revision, task_dir, workspace, previous_session_id`，`owner_exit` 引用旧会话退出依据，`evidence` 引用审批、文件、执行和阶段复核，`exits` 按所有已派未结请求 ID 索引，每项含 `request_id, not_cancelled:true` 和全部退出字段。若未取得宿主执行 ID，所在项另传独立人工进程清查 `process_audit`，身份无法确证则不得继续。命令凭据异常须按下节专门处理。脚本归档未结记录，保留期限和累计次数，更新会话、监测及角色代次；重新核实就绪并绑定，不复用旧 ID，不重放已产生副作用的步骤。
5. 写完总结、停止监测且所有执行已对账后 `close`（`summary` 或 `cancelled` 阶段），释放登记。关闭的任务只读，不复活。受阻或审批等待不是完成，不用 `close` 绕过核验。

### 已取消任务的人工归档

已 `cancel` 但跨会话、重启或同会话丢失凭据导致无法正常 `exit`、`close` 时，仅可 `archive-cancelled`，不能 `resume`。必须先核实旧会话已退出（同会话时核实已取消的调度和旧执行全部终止）、用户明确确认只归档、无未决进程和外部操作。附 `workspace, previous_session_id, owner_exit, evidence, user_confirmation, exits`，含义同人工续作；当前调用者的 `session_id` 仍传真实值。`exits` 逐请求提供 `request_id` 和全部退出字段，不传 `not_cancelled:true`。异常凭据另按下节补证。脚本对照原会话、工作区、任务索引及修订号，不向核对者转移任何绑定。只将旧请求归档为 `cancelled`、退役角色、关闭任务并释放原索引，不启动监测、重派或复活角色。

### 命令凭据损坏或未终态时如何补证

`exit` 和 `finish` 始终要求原执行器的正常终态证明。仅限人工 `resume` 或 `archive-cancelled`：若命令凭据缺失、原件无法解码，或仍为 `starting`、`running` 等非终态，先单独向用户说明缺口并完成下列核实。不能把旧凭据当作退出证明，不能修改或删除原件。未获明确确认、执行仍存活、身份不明、任务或路径冲突、进程组与副作用未排除时必须阻塞。

- 顶层 `user_confirmation` 提供用户明确确认本次人工处置的交互依据，不能用布尔值。`owner_exit`、`evidence` 仍必需。每个异常项除原退出字段（含 `command_exit, no_writers, side_effects`）外，还要给出下列内容。所有依据均为可复查的脱敏引用，不能只填结论。
- `role, agent_id, generation, input_id` 对应原请求；`boot_id` 是旧执行的启动标识；`command_sha256` 是旧 `command` 或 `stopped_command` 的摘要，即对 Python `json.dumps(command, sort_keys=True, allow_nan=False).encode()` 计算 SHA-256，不加换行。`identity_audit` 引用独立核对原任务、角色、命令、进程身份的记录。
- `receipt_sha256` 填原 `verification/<请求编号>/<命令编号>.json` 文件**原始字节**的 SHA-256 十六进制值（可用 `stamp` 的 `files` 单项，不用总指纹）；确实缺失填字符串 `missing`。指向其他任务的凭据、链接、身份冲突、重复键或读权限错误均不能当作缺失处理。
- `process_audit` 引用对旧执行器、子进程、后代、进程组及脱管写入的独立人工清查，全部排除后才传 `process_state:"absent"`。同次启动仍能看到已登记 PID 时脚本拒绝，包括疑似复用；不凭旧编号发信号。PID 消失本身不算退出，仍需核实文件、浏览器和外部副作用。
- 脚本保存 `history[请求编号].exit` 中的原件摘要、`receipt_condition` 与核对依据。人工归档不代表命令通过，不会补写执行凭据。
