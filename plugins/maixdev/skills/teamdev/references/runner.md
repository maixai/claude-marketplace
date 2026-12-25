# 受控测试命令

Main 负责登记、撤权和核对。`maixdev:teamdev-test-runner` 核对登记、独立预检、前台执行本轮授权批次、分析证据并写一份指定报告。执行器只写机器凭据和脱敏结果，不修改任务状态，不解除冻结，不代替宿主权限检查。以下默认适用于 `schema: 2`；旧任务见末节。

## 运行前

1. Main 和 Runner 核对用户批准的范围、工作区、当前修改和输入清单，阅读命令会执行的脚本、依赖和配置。只准执行可前台跟踪、允许强制终止的命令；不得后台化、脱离进程组、启动托管范围外的服务、借 Shell 改源码或切换工具绕过拒绝。执行器继承当前环境，不是沙箱。先核实解释器、可执行文件与环境；不传密钥，不运行未审查的项目代码。
2. `baseline`、`red`、`verify`、`final` 都按[运行状态协议](runtime.md)登记。每个批次只对应一个阶段、范围、输入版本和授权边界。优先合并兼容的原生调用，禁止 Shell 拼接、后台并行或未登记的调度脚本。纯浏览器交互不用本执行器；混合检查在同一报告引用真实交互证据。
3. Main 在 `work` 请求中只授权 `verification/<请求编号>/<阶段>.md`，派发前用一次 `authorize-batch` 固定全部命令、检查项、预算、停止方式、副作用和清理边界。即使只有一条命令也不使用 `authorize-command`。每项固定 `id`、非空参数数组 `argv`、工作区内规范绝对目录 `cwd` 及目录身份、正有限秒数 `timeout`、`kind`、`capture` 和 `requires`。后者只引用前项，表示依赖项均正常退出且返回零，不代表业务放行。请求和命令编号均为 1–128 位英文字母、数字、下划线或连字符，以字母或数字开头；只有命令编号还允许点。
4. 分开核实工具接受的超时参数上限、实际前台持续时间和意外后台化后能否凭真实任务 ID 跟踪、停止并核实终态。一次转后台的时刻不代表参数硬上限；仅参数可传也不证明能持续监督。先核实宿主能跟踪的前台上限。`host_timeout` 不得超过该上限，且须覆盖 `batch_budget`、60 秒停止余量和已核实的启动与交付余量（至少 5 秒）。超限先拆批；单条放不下或上限未知则阻塞。停止方式须允许原执行器对核实的本轮私有进程组发送 `SIGKILL` 并等待回收。
5. 首次只读准备不运行命令。正式轮次 Main 按[交接协议](coordination.md)只派发一次，登记真实宿主任务 ID。Runner 只发一次 ACK。仅 v2 结束接单短轮，收到同一请求的 `ACK_COMMITTED` 后再继续；v1 不等此通知。两者均用 Bash 前台调用[只读查询](runtime.md#只读查询) `runtime.py pending`。这是唯一的登记查询入口，不用 Read、Grep、Glob 或其他方式查 `state.json`，不调用 `apply`。区分 `pending.task_id`（宿主任务 ID）与顶层任务 ID。旧任务核对 `command`，不要求新任务字段。新任务核对计划与输入指纹、检查项和报告路径；纯浏览器请求核对 `interaction`，命令批次核对 `batch_sha256`、命令顺序、依赖、目录、超时、采集约定和预算。
6. 查询结果不代替原交接材料或执行器校验。按获准清单预检实际参数、采集规则和清理条件，不从摘要猜测内容，不自行改命令或重算新摘要试跑。登记未确认时按交接协议处理，既不启动也不发布拒绝凭据。

### 特权批次预检

需要以 root 启动命令或强制回收其他 UID 的后代时，先按[运行状态协议](runtime.md#可选的-root-批次授权)单独登记整批。仅对本轮 v2 root 批次，业务启动前先确认 `acked=true`、`frozen=false`，角色绑定和 `pending.batch.privilege` 的 `mode=root`、批准引用 `approval_ref`、任务属主 `uid` 和登记的 `gid` 等字段与交接一致。无此字段即普通批，不从命令或系统权限推定授权。登记不符先交 Main 核清，不探测、不启动、不拒批。

确认登记后，允许普通账号在宿主许可内用前台只读 Bash **仅核对时限和自身真实、有效 UID/GID**。以下模板限本批对象、固定参数，逐个替换为已核实并安全引用的单个参数。只用可信工具，逐项限时，不超过本轮截止点。异常或权限等待立即通知 Main，不用 `progress` 或 `checkpoint` 续期。冻结或超期立即停，不启动、不补拒、不写报告。

#### 先核对时限与自身身份

启动前的 `pending.deadline` 是同次 Linux 启动的单调时钟绝对秒数，不是剩余秒数或墙上时间。`pending` 不返回 `boot_id`；由 Main 交接非敏感的本次启动标识。用以下可信解释器以普通身份限时读取时钟，不提权、不执行业务。第一项须与交接一致，第二项是当前单调秒数。

```bash
/usr/bin/python3 -I -B -c 'import time; from pathlib import Path; print(Path("/proc/sys/kernel/random/boot_id").read_text().strip(), time.monotonic())'
```

剩余时间 = `pending.deadline` 减当前单调秒数。宿主前台每项超时取短上限与扣除操作余量后剩余时间的较小值，预留复核和调用时间。时间不足、启动标识不符或无法确认时立即停，交 Main，不调用两入口、不写报告。分别用 `id -ru`、`id -u`、`id -rg`、`id -g` 查自身真实和有效 UID/GID。身份不明或不符交 Main，不查其余对象、不启动、不拒批。

#### 账号、文件与现场

时限有效且四项非零并匹配登记后，才允许独立检查其余对象。Main 的观察不能代替核实。确认整批获准以 root 执行，审查插件、解释器、可执行文件、测试代码、依赖、工作目录和环境，明确涉及的 UID、可停止的进程树和外部副作用。宿主须能跟踪前台 sudo 调用；启动预算须包括提权和重复预检。

Read 不支持 `/proc` 进程文件、受保护内容返回 `EACCES` 是预期边界，本身不等于预检失败。直接用下列普通身份的元数据、策略和 `/proc` 检查，不是绕过。禁止读取 `/etc/sudoers` 或测试账号 HOME 内容、执行交接脚本、试跑 sudo 或业务命令、修改文件或权限、换工具绕过宿主或 OS 的实际拒绝。

- 用 `id -- '<测试账号>'` 对照批准的身份。用 `stat -c '%F %u:%g %a %d:%i %h' -- '<绝对路径>'` 或 `ls -ldn -- '<绝对路径>'` 只查 HOME 本身和暂存物的类型、属主与权限，不加尾斜杠，不跟随链接。预期不存在时，先核实父目录，再用 `stat` 不解引用地查末项；只有 `ENOENT` 表示缺失，拒绝访问、其他错误或悬空链接均不能算缺失。
- 仅对本批明确获准读取的普通文件，核实规范绝对路径、可信父目录、各级无符号链接、单一硬链接、类型和预期身份后，才用 `sha256sum -- '<文件绝对路径>'` 比对批准的 SHA-256。拒绝链接、设备和 FIFO；不确定或漂移即停，不扩大读取范围。
- 按测试账号的数字 UID 分别用 `pgrep -U '<UID>'` 和 `pgrep -u '<UID>'` 查真实、有效 UID，必要时用 `ps -U '<UID>' -u '<UID>' -o pid,ppid,ruid,euid,stat` 核对。`pgrep` 返回 0 有匹配，1 仅表示可见范围内无匹配，其他值是错误。可见性受限或不明不能证明无残留；有冲突不自行清理。

#### 进程身份与解释器

以普通账号用可信的绝对路径解释器执行以下固定探针。先检查自身及获准的跨 UID 样本（示例为 PID 1，须核实其 UID 不同），只取 `/proc/self/status`、`/proc/1/status` 和相应 `stat` 的身份字段。确认 PID 可枚举、UID 符合预期、父 PID、进程组、会话和启动时刻可解析，启动标识非空且回收所需的 `/proc/thread-self/children` 可读、探针无子进程（所有布尔值均为 `True`）。样本不保证未来进程可见，执行器仍须逐个核实。

```bash
/usr/bin/python3 -I -B -c '
import os
from pathlib import Path
proc = Path("/proc")
entries = os.listdir(proc)
for name in ("self", "1"):
    p = proc / name
    uid = next(s.split()[1:3] for s in (p / "status").read_bytes().splitlines() if s.startswith(b"Uid:"))
    raw = (p / "stat").read_bytes()
    pid = raw.split(None, 1)[0].decode()
    fields = raw.rsplit(b")", 1)[1].split()
    print(pid, pid in entries, *map(int, uid), *map(int, fields[1:4]), int(fields[19]))
print(bool((proc / "sys/kernel/random/boot_id").read_bytes().strip()), (proc / "thread-self/children").read_bytes().split() == [])'
```

外层 `run-batch` 在调用 sudo **之前**就检查 pidfd。对可信外层候选和固定内层 `/usr/bin/python3` 分别以普通账号运行以下独立、短命、无子进程的探针（同一路径只需一次）。只对自身打开 pidfd 并以信号 0 检查，关闭后只在探针自身设置 subreaper；禁止发送实际信号或控制其他进程。

```bash
/usr/bin/python3 -I -B -c '
import ctypes, os, signal, sys
print(sys.executable, sys.version.split()[0])
fd = os.pidfd_open(os.getpid())
try:
    signal.pidfd_send_signal(fd, 0)
finally:
    os.close(fd)
if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
    sys.exit("subreaper unavailable")
print("pidfd and subreaper available")'
```

要求探针正常退出且结果符合预期。若 PATH 默认 `python3` 不支持，启动前选用已验证的绝对路径（如[前台执行](#前台执行)示例的 `/usr/bin/python3`），不能先调用执行器试错，也不能替换固定内层。在获准报告中记录实际解释器路径、版本和各项精简结果，不粘贴完整策略或进程信息。

#### 非交互 sudo 策略

普通账号只用 `/usr/bin/sudo -n -l` 列策略，不执行任何提权命令。核对当前账号、主机、目标 root 及完整命令：固定 `/usr/bin/python3 -I -B`、本版 `runner.py` 的规范绝对路径、`run-root-batch`、任务绝对路径、请求编号、角色代次、批摘要，以及执行器运行时追加的证据目录设备号和 inode。必须能证明现有免密范围覆盖这两个动态尾参。

无冲突的 `(ALL : ALL) NOPASSWD: ALL` 可满足策略这一项。仅退出 0、不相关的免密项或仅覆盖固定参数均不足。不能证明时按下节拒绝，禁止预创建目录、猜值、试跑或改策略。

#### 执行或拒绝前复核

v2 root 批次在 `run-batch` 或 `reject-batch` 二选一前，重新调用同一 `runtime.py pending`，复核绑定、批摘要、授权、ACK、冻结和剩余时限，再查同次启动的单调时钟。这不是 ACK 补查，不重复 ACK、不轮询。即使预检开始时未超期，也必须用刚查到的 `pending.deadline` 重新计算余量。复核失败、冻结或超期、时间不足交 Main，不调用两入口、不写报告、不续期。启动前的 `pending.deadline` 不适用于批终态后的报告期。

预检通过后，Runner 仍以普通账号调用 `run-batch`，不得自行加 `sudo` 或直接调用内部入口。仅插件核对登记、输入和证据目录身份后用 `/usr/bin/sudo -n -u root -- /usr/bin/python3 -I -B` 启动同一脚本的内部入口。执行器重新核对真实和有效 UID、sudo 来源 UID/GID、授权、批摘要和目录身份，再按原屏障放行。若 sudo 拒绝、环境不符或其他启动步骤失败，不降级、不重试、不补发拒绝凭据。

这套协议约束已有的系统权限，不隔离能篡改插件、状态和证据的同账号进程。不要为普通账号可改写的脚本或通用解释器配置免密提权规则。`sudo` 可改变环境和命令搜索路径，特权批应使用核实过的绝对路径；不可假定普通账号的环境会保留。参见 [sudo 手册](https://www.sudo.ws/docs/man/sudo.man/)。

## 预检拒绝（仅 v2 命令批次）

ACK 已登记后，Runner 独立核对整批的执行与清理条件，包括夹具和后代。登记仍有效、未冻结且未超期时，**在任何业务命令、同批浏览器交互和报告写入之前**，以普通账号前台二选一：条件满足则按下节执行；明确不能安全启动且从未尝试启动，才按以下模板调用一次 `reject-batch`。拒绝入口不依赖 pidfd，不提权。

```bash
python3 -I -B '<插件绝对路径>/scripts/teamdev/runner.py' reject-batch '<任务绝对路径>' '<请求编号>' '<角色代次>' '<批摘要>'
```

- 与 `run-batch` 使用同一批授权，竞争同一份首次发布权。退出码 `0` 只表示已发布拒绝凭据：`.batch.json` 为 `stopped`，原因为 `preflight_rejected`，所有成员均为同原因的 `not_run`，不启动业务命令。随后只写指定报告，列拒绝依据、未执行项、副作用核查范围、谁需处理及重新授权条件。
- Main 核对真实宿主终态、执行器退出、无写入者和外部副作用、拒绝凭据和报告，确认没有成员凭据、结果或执行检查点。用 `finish` 的 `blocked` 或 `need-info` 结案，不传 `interaction_ref`。即使同批包含浏览器项，`usable` 也为空。拒绝不算测试失败或通过，不因正常拒绝重建角色。
- 退出码 `2`、缺凭据、身份或目录冲突、启动情况不明时立即交 Main 冻结清查。不得把 `reject-batch` 当作 `run-batch` 失败后的补救命令，也不得在拒绝后用同一请求试跑。若发布后写报告前中断，按退出证明处理，不补造报告。

## 前台执行

以下是 Bash 参数模板。将每个占位符替换为已核实并正确引用的单个参数，代次为正整数。仅在预检通过时，Runner 对整个批次调用一次 `run-batch`。特权批次使用预检通过的外层解释器绝对路径，普通批次仍可用原 `python3`。命令只从登记读取，不追加命令文本、参数或目录。

```bash
/usr/bin/python3 -I -B '<插件绝对路径>/scripts/teamdev/runner.py' run-batch '<任务绝对路径>' '<请求编号>' '<角色代次>' '<批摘要>'
```

- 执行器在 `verification/<请求编号>/` 排他发布 `.batch.json`。每个成员先由 `pending` 变为 `claimed`，再建立 `<命令编号>.json` 的 `starting` 凭据、独立会话与进程组。保存 `running` 凭据并重新核准状态后才释放启动屏障。`running` 不证明命令已启动。认领和释放时有限等待根锁，持续冲突不放行。Monitor 正常换代的短暂空窗本身不是撤权信号。
- `batch_hard_deadline` 从登记批意图起算，`deadline` 取本项开始加超时与批次截止的较早者。两者使用同次 Linux 启动的单调时钟，包含启动和采集耗时。长命令按真实进展由 Main 登记 `checkpoint`，换项重新核对 ID、序号和截止点。报告期按[运行状态协议](runtime.md)另记 `progress`，不得延长执行期限。
- 每项都要排空两路管道，确认组长退出且无残余后代，回收并发布结果和终态后才执行下一项。正常退出非零且证据完整时继续独立项；依赖不满足则跳过该项并记 `not_run(dependency)`。启动失败、信号退出、超时、撤权、残留、输入漂移或采集损坏均停止后续执行。已认领项不能退回未启动。
- 终端只返回计数、有限异常 ID、摘要和相对证据位置。退出码 `0` 表示完整遍历且全部正常返回零，`1` 表示完整遍历且至少一项非零，`2` 表示不完整或控制异常，包含依赖未执行。退出码不能证明业务通过或预期 RED。宿主意外后台化时，立即回传并保存真实命令任务 ID，跟踪其终态；无法跟踪则冻结，不凭角色返回推断退出。

### 特权批次的证据

- 普通账号创建或核对 `0700` 请求目录。特权执行器重开同一设备和 inode 的目录，不能另建或接管别的目录。只对自己排他新建的临时机器文件，在发布前通过打开的文件描述符执行 `fchown`，归还给登记的 UID/GID，保持 `0600`。不按路径改属主，不修补已发布文件，不改变报告写入协议。
- 仅特权批次的 `.batch.json` 和成员凭据增加 `executor_euid` 与 `evidence_uid`。前者在执行时必须为 `0`，后者为登记的普通 UID。`reject-batch` 不提权，两个字段都为普通 UID，且不生成成员凭据或结果。`cancel-batch` 只更新取消意图，保留原执行器身份。
- Runner 和 Main 直接以普通账号核对目录、机器文件的属主和模式、凭据身份、摘要链及实际文件清单，按原 `results` 入口分页。读不到或不一致即阻塞，不提权读取，也不由 Main 改权限。字段本身不能替代对活体进程、宿主终态和回收的核实。

## 采集与分页查证

按实际入口和版本支持的输出约定登记 `capture`，不要按项目语言或工具名选择。`test` 只接受 `json-lines` 或 `text-lines`，指定一路逐例事件流，另一路只作诊断。`build` 仅采集构建状态及受控诊断，不能把测试降格为构建。按[验证要求](validation.md)核对独立预期集合、尝试次数、套件结束、断言位置和差异码。只有总数、缺目标终态、缓存复用、未知格式或无法安全留证时交回 Main，不自动读取其他报告或追加转换器。

`event_bytes` 限每行，`buffer_bytes` 至少能同时容纳两路各一条最大事件，`output_bytes` 限每条命令的脱敏 JSONL 总字节。只保留批准的标识、事实和差异码，不外发参数、任意输出、堆栈或动态名称。超限、半行、写入失败等使 `capture_status=incomplete`，不能把已回收当作证据完整。执行器收尾时只发布一次 `<命令编号>.results.jsonl`。命令和批摘要分别按 `json.dumps(command, sort_keys=True, allow_nan=False)` 和同样处理的整个 `spec` 计算 SHA-256，UTF-8、无换行；机器文件和报告摘要按最终原始字节计算。

### 登记 `capture`

Main 先对照原生输出样例、预期清单和实际调用条件，核准安全标识、映射、字面量、限额及脱敏范围。`approval_ref` 指向这次批准，不能用示例值代替审批。以下对象均须提供示例中的全部字段，不加额外字段；可空字段显式填 `null`。三个限额均为正整数，数值仅为示意。`rules` 可为空数组；禁止动态脚本、正则或从项目加载解析器。

以下两个测试示例对应同一个计划项：`id=check-1`，`kind=test`，`command` 等于当前命令 ID，`cases` 只有 `{"suite":"stock","test":"case-1","attempts":1}`。示例字段名、事件值和标记代表假设已核实的原生输出，不要求目标项目采用它们。

**逐行 JSON**：`stream` 选 `stdout` 或 `stderr`。`mapping` 仅查顶层键。`event_key` 和 `case_key` 必填非空字符串。只有单套件时 `suite_key` 可为 `null`；只有能按身份和不重叠的起止顺序编号时 `attempt_key` 可为 `null`。不读细节时 `detail_key` 可为 `null`。`events` 逐个把原生 `value` 和 `level` 映射为内部 `event`。层级用 `suite`、`case`、`diagnostic`；只有原生协议明确以用例键有无区分层级时才用 `either`。拒绝重复键、未知事件、同层多义映射和清单外标识。

```json
{
  "format": "json-lines", "stream": "stdout", "approval_ref": "review-1",
  "limits": {"event_bytes": 4096, "output_bytes": 65536, "buffer_bytes": 16384},
  "mapping": {
    "event_key": "state", "suite_key": "group", "case_key": "name",
    "attempt_key": null, "detail_key": "message",
    "events": [
      {"value": "opened", "level": "either", "event": "begin"},
      {"value": "ok", "level": "either", "event": "pass"},
      {"value": "bad", "level": "either", "event": "fail"}
    ]
  },
  "rules": [
    {"stream": "stdout", "check_id": "check-1", "test_id": "case-1", "event": "detail",
     "match": "contains", "token": "stock mismatch", "code": "LOW", "source": "ref-1"}
  ]
}
```

只有 `mapping` 能决定结构化流中的 `begin/pause/resume/pass/fail/skip`。本模式下 `rules` 只允许 `detail/cached/diagnostic/build_error`，不能覆盖结构化终态。`stream` 指定规则所在通道；`check_id`、`test_id` 指向已批准检查和用例，套件或通用诊断的 `test_id` 为 `null`。`token` 为非空、有界且不敏感的固定文本。`match` 可为 `exact`、`prefix` 或 `contains`，后两者只用于非控制事件。`detail` 要求事件流、唯一用例以及同一条记录内的 `source` 位置和专属 `token` 同时命中，才记预审 `code`；不能唯一归属时不可据此认定预期失败。不匹配位置的规则将 `source` 设为 `null`。不能靠规则顺序消解歧义，诊断流不能补造用例或套件终态。

**逐行文本**：`stream` 同上，`mapping=null`。只用 `exact` 匹配带完整标识的稳定行，或在明确起止且不交错的当前用例内匹配精确终态。一个含用例名和结果的精确匹配行可合并起止。另须精确匹配套件结束或与计划一致的固定汇总，并核对实际逐例集合。带动态耗时或进度后缀的行不自动剥离，不用前缀判通过。示例只覆盖 `case-1 PASS` 和 `1 passed` 两行；若入口还会报告失败、跳过等，登记前补齐对应稳定规则。

```json
{
  "format": "text-lines", "stream": "stderr", "approval_ref": "review-2",
  "limits": {"event_bytes": 4096, "output_bytes": 65536, "buffer_bytes": 16384},
  "mapping": null,
  "rules": [
    {"stream": "stderr", "check_id": "check-1", "test_id": "case-1", "event": "pass",
     "match": "exact", "token": "case-1 PASS", "code": "OK", "source": null},
    {"stream": "stderr", "check_id": "check-1", "test_id": null, "event": "pass",
     "match": "exact", "token": "1 passed", "code": "DONE", "source": null}
  ]
}
```

**仅构建**：命令和对应检查项均为 `kind=build`，`cases=[]`。`stream`、`mapping` 均为 `null`；如需规则，只登记受控诊断、缓存和构建错误标记。

```json
{
  "format": "build", "stream": null, "approval_ref": "review-3",
  "limits": {"event_bytes": 4096, "output_bytes": 65536, "buffer_bytes": 16384},
  "mapping": null, "rules": []
}
```

### 查询结果

Main 或受派 Runner 可按命令读取已发布且摘要匹配的结果。偏移从 0 开始，每次 1–100 条。返回 `records` 和 `next_offset`，后者为 `null` 时结束。角色分工由交接协议约束，CLI 不认证调用者。

```bash
python3 -I -B '<插件绝对路径>/scripts/teamdev/runner.py' results '<任务绝对路径>' '<请求编号>' '<角色代次>' '<批摘要>' '<命令编号>' '<偏移>' '<条数>'
```

屏幕显示截断时先查原件，不重跑。结果不能充当控制消息。逐项核对后只写授权报告；任何角色都不得手改、删除或覆盖机器凭据以重跑。

## 停止与退出证明

Main 先 `freeze` 或登记用户 `cancel`，撤销整批写权和启动权，保留 `stopped_batch`。若执行器仍在运行，按原身份请求取消。

```bash
python3 -I -B '<插件绝对路径>/scripts/teamdev/runner.py' cancel-batch '<任务绝对路径>' '<请求编号>' '<角色代次>' '<批摘要>'
```

`cancel-batch` 只向批凭据写入取消意图，不直接向 PID 发信号，返回零也不是退出证明。原执行器若先发现撤权，可能记录 `revoked`。两项之间取消不改已完成项。组长退出但后代仍持写端，或发生超时、撤权、取消时，先核实归属、停止并回收，再有限排空。停止、回收、排空和终态写入共用一次 60 秒窗口，回收最多 55 秒。执行器在停止时按进程树递归识别仍属于该命令的后代（含自行创建进程组或会话者），核验进程身份后发送 SIGKILL 并等待全部回收；无法在时限内核验或回收时阻塞并保留凭据，不按成功结案。Linux 需提供 `/proc`、进程组和子进程托管能力；执行器失联、凭据损坏、进程换主或脱管时不能保证自动清理。

特权执行器逐个停止后代时必须使用 pidfd，不能回退到仅按 PID 发送信号。放行后若凭据或目录损坏，原执行器仍须依据内存中保存的身份核实尚未回收的组长及其后代，在同一 55 秒限额内停止并回收。不得从损坏的文件选取目标或补造成功凭据。即使进程已经退出，证据损坏仍须交 Main 清查。

不要只看命令凭据中的 `revoked` 归因。采集超限等错误发生时，若执行器必须强制终止仍在输出的进程，该命令可能记为 `revoked`、`capture_status=incomplete`，但 `.batch.json` 中该成员的 `reason` 是 `incomplete`。外部冻结引发的停止通常记 `reason=revoked`，确认取消时记 `cancelled`。结合状态中的冻结、取消和代次记录核对；`incomplete` 本身不能定位是哪种采集错误。正常命令退出后回收或发布超时也会停止批次，不另开停止窗口。已证实回收但证据不完整时，只能据实交付缺口并由 Main 按 `blocked` 等非完整结果处理，不能判通过。

已派发但没有 `.batch.json` 时，Main 须冻结请求。缺文件不证明未执行，不能直接结案、`withdraw` 或重发。冻结后 Runner 不得启动 `run-batch`、补做 `reject-batch` 或补写报告。只有当前登记会话的 Main 独立核实整批从未尝试启动、宿主已终止且无副作用后，才可按[未启动批次归档](runtime.md#未启动批次归档)执行 `archive-unstarted`，不生成拒绝凭据。已尝试启动或情况不明时保留现场，按[恢复规则](coordination.md)人工清查并取得所需确认。用户已取消时只清查归档，不恢复。

1. Main 和 Runner 逐项核对批次和成员的身份、顺序、摘要、`boot_id`、`executor` 与 `child` 的 PID、父进程、`start_ticks`、PGID 和会话 ID、截止点及终态。`starting`、`running`、`cancel_requested`、缺失或损坏的记录不能证明退出。已启动项只有 `exited`、`cancelled`、`revoked`、`timed_out` 或 `residual` 且包含整数 `exit_code` 和 `group_empty: true` 才有回收证据。`residual` 仅表示组长退出后仍有存活的后代（包括已脱离原进程组或会话的后代），即使组长退出码为零也按异常处理。已退出但尚未回收的僵尸进程不算残余写入者。若仅有僵尸进程，执行器回收后按正常流程完成采集。
2. 对照批凭据核查 `not_run` 原因和时序，确认无相应命令、结果和临时文件，含悬空链接。中断时 `pending` 尾项须在有效批凭据、已撤权、执行器和宿主已退出且现场无冲突时才可认定未启动。`claimed` 无凭据或批意图损坏须人工清查，不能推定未运行。`stopped` 不可作整批完整取证。
3. 对照宿主终态和实际文件，含未跟踪、删除、测试、快照及判定配置，确认无残余写入，另查浏览器及外部副作用。必要时仅对本任务获准停止的确切宿主任务使用 `TaskStop`，不得按旧 PID 猜测目标。停止成功、列表消失和超时都不是退出证明。
4. 从要求停止起 60 秒内不能证明退出，或缺少有效任务 ID、凭据或工具时，保留现场，列出未决对象并阻塞自动调度。按[恢复规则](coordination.md)交 Main 人工核对，不能以新请求或重建绕过；用户主动取消绝不自动恢复。

## 旧任务兼容

仅 `schema: 1` 沿用 `authorize-command` 和单命令凭据，不迁移、不混用批次字段。Runner 执行 `run`，Main 撤权后用 `cancel` 登记取消意图。命令原始输出仍直达前台，不信任其中的仿造凭据。旧入口退出码 `0` 表示正常返回零且已回收，`1` 表示非零或异常停止，`2` 表示参数、授权、凭据或执行异常。照旧核实单命令凭据、宿主终态、回收和副作用。

```bash
python3 -I -B '<插件绝对路径>/scripts/teamdev/runner.py' run '<任务绝对路径>' '<请求编号>' '<角色代次>' '<命令编号>'
python3 -I -B '<插件绝对路径>/scripts/teamdev/runner.py' cancel '<任务绝对路径>' '<请求编号>' '<角色代次>' '<命令编号>'
```
