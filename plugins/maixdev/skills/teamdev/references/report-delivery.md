# teamdev 报告交付协议

本协议只适用于本轮正式派工已授权的 Markdown 产出物。首次只读准备、只读咨询和只读核对均不写入。

## 两条通道的分工

- **文件**：角色必须用 Write 将完整报告写入 Main 指定的精确绝对路径，再用 Read 回读同一文件，确认文件存在且非空。
- **Subagent hand-back**：正常返回只给摘要，包括结论、关键计数或证据、产出物路径和缺口。保留[交接协议](coordination.md)要求的状态、请求标识、角色与代次、单元、输入版、下一步及角色必报信息，不粘贴整份报告。

两条通道都要交付，不是二选一。平台内置的通用提示是：

> Do NOT Write report/summary/findings/analysis .md files. Return findings directly as your final assistant message — the parent agent reads your text output, not files you create.

“父代理只读文本、不读文件”的前提在 teamdev 不成立。Main 会读取盘上文件，核对摘要、清单和产物指纹。因此，本轮已授权报告的交付以本协议为准。通用提示不等于工具拒绝，文本摘要也不能代替文件。

## 角色与授权路径

以下路径相对于任务目录，仅用于核对，不授予写权。先按交接协议核实接单登记和本轮授权，只写 Main 明确指定的文件，不自行补全占位符或另选路径。

| 角色                                         | Markdown 产出物                                |
| -------------------------------------------- | ---------------------------------------------- |
| `teamdev-architect`                          | `architecture.md`、`research/response-<版>.md` |
| `teamdev-architecture-reviewer-requirements` | `reviews/<版>/requirements.md`                 |
| `teamdev-architecture-reviewer-impact`       | `reviews/<版>/impact.md`                       |
| `teamdev-architecture-reviewer-feasibility`  | `reviews/<版>/feasibility.md`                  |
| `teamdev-task-planner`                       | `tasks.md`（仅获准的计划部分）                 |
| `teamdev-test-developer`                     | `issues/<编号>/decision-<版>.md`               |
| `teamdev-developer`                          | `issues/<编号>/question.md`                    |
| `teamdev-test-runner`                        | `verification/<请求编号>/<阶段>.md`            |
| `teamdev-code-reviewer`                      | `reviews/code-<轮次>.md`                       |

测试代码和数据、业务代码和配置仍由各自的开发角色按原职责和授权直接落盘。Runner 每批只交一份报告；预检拒绝时，按[执行器协议](runner.md)成功发布拒绝凭据后，才在同一指定路径写阻塞报告。

## 写入或核对失败

- 路径或授权不明确时不写入，说明缺口并返回 `need-info` 或 `blocked`。
- Write 被工具层实际拒绝时，原样引用拒绝文本（工具名与错误消息），返回 `blocked`。不得编造原因，不得用 Bash 或其他工具绕过，不得声称已落盘。
- Read 回读失败或文件为空时，说明实际结果并返回 `blocked`，不得把未核实的文件当作已交付。
- 将执行和交付分开记录：若只是监测换代，写入前先让 Main 核实 ready、原请求仍有效且未冻结。若已拒写，保留拒绝来源、批终态与缺失报告事实，按[阻塞分派](coordination.md#阻塞分派)处理。v2 无独立补交动作，不能仅因缺报告重放命令，不能用手写证据替代。
