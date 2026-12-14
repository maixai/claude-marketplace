# MaixDev

Maixai 用于构建产品的软件开发 Harness

## 团队开发：teamdev

需要独立架构评审、逐单元测试先行和进度记录时，手动调用：

```text
/maixdev:teamdev 为订单增加取消操作，已发货订单不能取消。
/maixdev:teamdev status
/maixdev:teamdev resume
/maixdev:teamdev resume order-cancel-01
```

### 方案评审与批准

```mermaid
flowchart TD
    accTitle: teamdev 方案评审与批准
    accDescr: 三名审查者并行评审同一版方案。重大问题解决后，由你明确批准最终版本，团队才能拆分任务。
    scope([你确认目标、范围和验收标准]) --> design[架构师拟定方案]
    design --> parallel[三人并行独立评审]
    parallel --> coverage[核对需求覆盖]
    parallel --> impact[排查业务影响]
    parallel --> feasibility[验证可行性]
    coverage & impact & feasibility --> review[汇总意见，解决并复核重大问题]
    review --> decision{你审阅方案}
    decision -->|要求修改| revise[架构师修订方案]
    revise -.->|你要求复审| parallel
    revise -.->|你不要求复审| decision
    decision -->|明确批准当前版本| plan([拆分业务单元])

    classDef default fill:#edf5ff,stroke:#257de0,color:#142f50
    classDef user fill:#fff2e6,stroke:#e76624,color:#602b10,stroke-width:2px
    class scope,decision user
```

### 逐单元开发与验收

```mermaid
flowchart TD
    accTitle: teamdev 逐单元测试先行与全量回归
    accDescr: 测试作者、开发者和验证者分工协作。当前单元通过后才开始下一个，全部通过后再做全量回归。代码审查和修复由你选择。
    baseline([采集测试基线]) --> tests[测试作者写测试]
    tests --> check[验证者检查测试能否抓错]
    check -.->|不能| tests
    check -->|能，冻结测试| implement[开发者实现功能]
    implement --> verify[验证者独立验收]
    verify -.->|实现有误| implement
    verify -->|通过，进入下一单元| tests
    verify -->|全部单元通过| regression[验证者做全量回归]
    regression -->|验收通过| choice{要审查代码吗？}
    choice -->|是| review[独立代码审查]
    review -.->|你选定修复项| fix[修复并重验该单元]
    fix --> regression
    choice -->|否| done([交付总结与记录])
    review -->|不修复| done

    classDef default fill:#edf5ff,stroke:#257de0,color:#142f50
    classDef user fill:#fff2e6,stroke:#e76624,color:#602b10,stroke-width:2px
    class choice user
```

团队不会自动提交或发布。

`status` 只读查看进度，不启动团队。任务默认保存在 `<工作目录>/documents/maixdev/teamdev/<任务标识>/`，使用同一 `docs_base_dir` 配置。退出后用 `resume` 选择任务，也可指定名称或原绝对目录。不要与未结束的 fastdev 或其他写任务交错修改同一工作区。

首版面向 Linux 上的 Claude Code 交互式终端（目标基准 2.1.346），需要 Python 3、插件 Hook、后台角色、消息和监测权限。主会话保持当前模型；架构师用 Fable，开发与执行测试用 Sonnet，其余用 Opus。前端验收还需要名为 `chrome-devtools` 的 MCP 服务。缺失必要能力时会报告阻塞，配置本身不证明运行可用。

只在任务需要时启动监测。角色未及时确认或进度停滞会触发检查，不直接判失败。无法证实旧执行已退出时暂停，避免重复写入。宿主进程退出或不能接收事件时需人工续作。Write/Edit 保护用于防误改，不是系统沙箱；插件启用时若检查程序无法运行或超时，也可能阻塞其他写入。

## 快速开发：fastdev

调用 `/maixdev:fastdev`，说明你要开发的功能或修复的问题：

```text
/maixdev:fastdev 为订单增加取消操作，已发货订单不能取消。
```

```mermaid
flowchart TD
    accTitle: fastdev 设计评审、开发模式与验收
    accDescr: 按需评审设计，再由你选择测试先行或普通开发。两种模式都要回归验收，通过后你可以选择代码审查和修复项。
    scope([你确认目标、范围和验收标准]) --> gate{需评审设计？}
    gate -->|是| design[独立评审设计草案]
    design --> approve([你明确批准设计])
    gate -->|否| constraints[记录设计约束和免审理由]
    approve & constraints --> mode([你选择开发模式])
    mode -->|测试先行| tests[测试作者先写用例]
    tests --> implement[开发者实现并验证]
    implement -->|下一组| tests
    mode -->|普通开发| normal[开发者完成业务实现和必要测试]
    implement -->|各组通过| verify[开发者回归测试，主会话核对证据]
    normal --> verify
    verify -->|验收通过| choice{要审查代码吗？}
    choice -->|是| review[独立代码审查]
    review -->|你批准修复| fix[按原模式修复，重新验收受影响项]
    choice -->|否| done([交付结果])
    review -->|不修复| done
    fix -->|通过| done

    classDef default fill:#edf5ff,stroke:#257de0,color:#142f50
    classDef user fill:#fff2e6,stroke:#e76624,color:#602b10,stroke-width:2px
    class scope,approve,mode,choice user
```

## 模型档位

Main 使用当前会话模型，fastdev 不切换它。建议架构级、跨模块任务在会话开始时选择 Opus 或 Fable；日常修复使用 Sonnet 通常足够。

四个子角色使用固定档位，与会话模型相互独立：

| 角色 | 模型档位 | 用途 |
| --- | --- | --- |
| design-reviewer | `opus` | 实现前的架构、接口与约束评审 |
| developer | `sonnet` | 业务实现、回归与浏览器验收 |
| test-developer | `opus` | 独立测试设计与测试争议裁决 |
| reviewer | `opus` | 独立代码审查 |

四个角色都不设置 effort，使用模型默认值。模型别名的实际解析取决于宿主、套餐和 `availableModels` 设置；本插件不保证所有环境都提供这些档位。

## 架构设计评审

命中以下任一条件时，Main 会在实现前起草 `design.md`，并派发只读的 design-reviewer：

- 跨模块或公共 API 变更
- 数据模型、schema 或迁移
- 权限、认证或安全边界
- 新增依赖、框架或基础设施
- 并发、性能或容量约束
- 破坏性兼容变更
- 用户明确要求

design-reviewer 独立检查需求覆盖、架构与职责、接口契约、约束、备选方案、可测试性和风险，findings 直接返回 Main，由 Main 保存到 `design-review.md` 并交用户裁决。评审通过不等于用户批准；只有用户明确批准设计版本后，才会进入测试先行或普通开发。未命中上述条件时，Main 在需求记录中写明简短设计约束和不评审理由。

## 检索配置

安装或启用时，按原生配置提示填写 `context7_api_key` 和 `tavily_api_key`。两项均为必填敏感配置，仅用于插件自带 Context7、Tavily 的请求头认证；不要在聊天中提供 Key。完成配置不代表服务已连接，工具可用性会在任务准备时另行检查。

网页查证优先用 Tavily；搜索不可用时在已有授权内改用 `WebSearch`，读取不可用时改用 `WebFetch`，只处理受影响能力或 URL。首次切换会简要说明原因与实际渠道；这不免除 Tavily API Key 必填要求，也不代表备用工具已获授权或没有费用。权限拒绝、明确禁用或禁止外发时不会换渠道绕过。空结果不自动触发降级；`WebFetch` 提取可能有损，未提到不等于不存在，关键事实仍须有可复核正文。

## 文档目录

通过配置项 `docs_base_dir` 指定文档目录，默认是任务开始时工作目录下的 `documents`。每个任务的需求、进度和验收结果保存在独立目录中：

```text
<工作目录>/documents/maixdev/fastdev/<任务标识>/
```

## 继续已有任务

提供原任务文档目录即可续作：

```text
/maixdev:fastdev 继续 /workspace/shop/documents/maixdev/fastdev/order-cancel-01/ 的任务。
```
