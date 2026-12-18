# Fiber Integration Tests — Agent Guide

本仓库使用 Python / pytest 验证 Fiber Network Node（FNN）在 CKB 上的通道、付款、发票、路由、Watchtower 和 CCH 行为。指导原则：**先让人看懂并确认用例，再维护自动化；测试保持简单、直接、易维护。**

## Case preferences

本项目只做黑盒的长期自动化回归。设计用例前先读本节，不符合的不要生成。

- 测试层：真实构建的节点，通过公开接口（RPC、CLI、P2P）和运维操作（启停、升级、备份、删除或恢复数据目录）驱动。
- 每条用例必须写得出三件事：怎么用公开接口和运维操作搭出前置条件；从外部观察什么（返回值、查询到的状态、链上交易、余额）；要等多久、能否稳定重复。
- 不要生成：仅重复产品自带单元测试或进程内测试、在真实节点黑盒层无新增可观察行为的点；依赖内部函数、私有状态、向被测节点植入测试专用钩子或改写被测二进制的点；依赖无公开观察或对端收发屏障的精确竞争时序的点。
- **恶意/异常 P2P 对端边界**：使用并按需扩展项目指定的 [gpBlockchain/fiber · p2p-tap](https://github.com/gpBlockchain/fiber/tree/p2p-tap) 作为对端，通过公开 P2P 协议向未修改的真实被测 `fnn` 节点发送构造或异常消息（并配合公开 RPC、CKB 链/只读 RPC 代理做双端观察；同步屏障只能来自公开查询或对端可控收发，不读取被测节点私有状态），属于本项目认可的黑盒长期回归方式，不违背禁止改写被测二进制的原则。当 `p2p-tap` 尚缺对应消息注入或拦截观测能力时，按第 3、4 节门禁先在 G1 呈交用例设计与最小扩展方案由用户确认，获准后再进入对端实现、自动化与 CI 对齐；对未获准扩展对端工具、无稳定外部判据、已有覆盖或超出当前范围的分支，分别按实际原因标为 `[not_applicable]` 或待决项。
- 从 PR 到用例：先说清外部可见的行为在哪些版本和部署上会变。改动的代码只有旧数据才走得到时，给出升级路径，并在用户实际能创建的变体上覆盖同样的行为。
- 优先用运维手段构造内部条件：对端丢数据或回滚数据、等待期间重启、断开重连、长时间离线、另一个健康的对端、在途资金。
- 预期结果写用户会报告的现象（资金取得回、通道不卡死、其他通道不受影响），不写内部状态迁移。
- **双端验证**：涉及双方的场景，测试分析和用例设计必须分别写清我方（操作方）与对方（对端）的预期，自动化必须分别断言双方的可观察结果。即使只有一方操作，也要独立验证对端哪些行为应改变、哪些应保持不变，不以我方 RPC 返回或本地状态代替对端验证。
- 涉及资金时，按同一通道或付款分别核对双方应得、实收和待结算的金额。单方放弃通道、离线或丢失数据时，重点验证对端能否独立退出并取回应得资金。本地记录消失不代表通道已在链上关闭或双方已收到退款。
- **作恶节点缺陷判定**：当测试场景中存在 Fiber 节点作恶（例如广播已被撤销的旧承诺交易）时，作恶节点自身后续出现的异常（如状态卡死、持续报错日志、无法通过 RPC 清理等）不视为 bug 或上游 issue，只关注诚实（不作恶）节点的资金安全与状态机是否正常。
- 每条用例标明耗时；编译期写死的超时没法从外部调短，如实写出等待时间。

## 1. 工作范围与现有状态

- 修改前检查 Git 状态，保留已有暂存、未暂存和未跟踪内容；只处理当前请求涉及的文件。
- 每次只推进一个接口、一组连贯行为或一份评审文档的一个阶段；完成后交接，不自动扩展到其他模块。
- 先用 `rg` 定位，再读最近的 `AGENTS.md`、相关评审文档、反馈、映射测试和必要的源码片段或 diff。避免全仓库内容转储。
- 对新用例、评审、映射维护和 PR 测试影响分析使用 `$ai-test-agent`。没有评审或映射工作流的普通单元测试修改按原有风格处理。

### 提交前规范审核

任何编码 agent 在执行 `git commit` 前，或收到提交前审核请求时，都按[提交前审核清单](.agents/skills/fiber-precommit-review/SKILL.md)审核完整暂存区。支持项目技能的客户端可加载 `fiber-precommit-review`；没有技能运行器时，直接打开链接按 Markdown 正文执行，无需安装插件。

对 pull request diff 的 `/review` 使用[PR 评审清单](.agents/skills/fiber-py-pr-review/SKILL.md)，技能名为 `fiber-py-pr-review`。不要用提交前清单代替 PR diff 评审。

通用提示语：「请读取仓库根目录的 `AGENTS.md`，按提交前审核清单审核暂存区，只报告结论和依据。」只有结论为「可提交」且提交内容仍与已审快照一致时才放行；「需修改」或「待确认」时先停止提交。审核通过不等于用户授权提交或推送。

## 2. 两份事实来源与目录约定

| 位置 | 职责 |
| --- | --- |
| `reviews/` | 全仓库集中存放可供人工判断的行为用例，可按模块分子目录 |
| `reviews/review-feedback.md` | 记录人工纠正意见、涉及的用例 ID 和可复用约束 |
| `test_cases/` | 可执行测试；测试附近的 `TEST-MAP` 注释是映射事实来源 |
| `framework/` | 节点生命周期、RPC 客户端、环境与通道/付款辅助方法 |
| `scripts/check_test_map.py` | 检查评审 ID、代码映射、孤儿映射和重复评审 ID |
| `docs/references/` | API、测试模式及背景资料；按需阅读 |

`ai-test-agent` 中的 `suites/<suite>/` 是独立项目的通用布局。本仓库沿用已有的 `test_cases/`，检查器已支持此目录；更新文档或新增映射不触发目录迁移。

- Devnet 测试：`test_cases/fiber/devnet/<category>/test_<feature>.py`。
- CCH 测试：`test_cases/fiber/cch/`；框架测试：`test_cases/framework/`。
- Testnet / Mainnet 测试保留在各自现有目录，只在当前用例确有需要时运行。
- 测试代码只收需要长期维护、可重复运行的回归用例及其必要支持。一次运行产生的测试日志、节点日志、终端输出或 pytest HTML/XML 报告留在本地或作为 CI 产物，不随代码提交。固定测试输入与预期不是运行记录。
- 同类用例优先放进已有功能目录，通过 `python -m pytest <目录>` 或项目已有的 Makefile/CI 入口运行。不为某批用例另写脚本来编排测试集群、枚举或串行调用用例；节点生命周期复用框架。新增分类按第 7 节核对收集范围与 CI 接入。
- 旧测试不批量补 ID、不搬目录；仅在当前范围接入评审映射。
- 不新增覆盖率台账、审批状态字段或内部 ID 链。映射数量按需计算，不维护第二份清单。

## 3. 用例评审契约

每个独立可观察行为使用一个稳定 ID，如 `RPC-01`；该 ID 同时就是 Test Point ID。使用下面的精确表头与行格式：

```markdown
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `RPC-01` | - [ ] 提交有效请求 | 返回结果并产生一次预期副作用 | 正常请求失败或被重复处理 | P0 |
```

- 每行自包含，写清必要前提、操作和可观察结果；同一操作和判断依据能证明的相关字段合并描述。
- 场景列以任务复选框开头。新用例从 `- [ ]` 开始；存在匹配的 `TEST-MAP` 时使用 `- [x]`。复选框只表示映射存在，不表示人工确认或测试通过。
- 优先级：`P0` 为阻断发布的核心行为，`P1` 为重要失败与边界，`P2` 为低影响边缘情况。
- 产品行为不明确时，在预期结果中写 `待确认：<decision>`；别把当前实现或一次失败当成产品契约。
- 修改措辞、预期或优先级时保留 ID；仅为新的独立行为新增 ID。
- 文件路径、实现步骤、证据和运行记录放在表外。表内只用场景复选框显示自动化状态。
- 参数、状态或协议缩写影响理解时，在表前简述接口输入、状态流转和观察方式。
- 创建或实质修改用例行、记录纠正反馈时，按需阅读 skill 的 `references/review-cases.md`。

## 4. 强制人工确认门禁

对每一批新增、删除或实质修改的用例行：

1. 先编辑完整的本批变更行。
2. 展示这些行，然后停止；该轮仅交接评审，不修改这些行对应的自动化。
3. 等待用户对当前行集的明确确认；未指定对象的“继续”不视为确认。
4. 根据纠正意见更新文档，并在 `reviews/review-feedback.md` 记录相关 ID 与纠正内容。预期发生实质变化时，再次展示并等待确认。
5. 确认后，下一阶段才生成或同步对应的测试输入、步骤、断言和映射。

本批未变化且已确认的用例仍可进入自动化阶段。只修改文档不等于代码已对齐；本次只更新指导文档时，不顺带重写评审行或测试。

## 5. TEST-MAP 与自动化同步

在已确认用例对应的测试附近使用 Python 原生注释；下例仅展示注释位置，不是待实现的占位测试：

```python
# TEST-MAP: RPC-02
def test_missing_parameter(...):
    ...
```

- 无匹配注释：未自动化，场景使用 `- [ ]`；有匹配注释：已映射，使用 `- [x]`。
- 注释引用未知用例 ID 属于孤儿映射；同一 ID 出现在多条评审行中属于重复 ID，应在相关范围修正。
- 一个用例有多处映射时，逐一检查对应测试；别因找到第一处就忽略其余输入或断言。
- 增删映射时，同一变更中同步场景复选框。用例预期变更经确认后，同步所有相关测试，而非只替换注释。
- 维护现有映射、实现已确认用例或分析 PR 时，按需阅读 skill 的 `references/automation-maintenance.md`。
- 运行 `python3 scripts/check_test_map.py`；仅在要求全量自动化的范围与检查范围一致时加 `--require-complete`。
- 当前检查器扫描项目级范围，检查 ID 与映射关系，**不校验复选框或断言语义**。这些仍需检查 diff 和对应测试；退出码 0 不代表测试行为通过。

## 6. Fiber 测试框架与代码风格

继承关系：`unittest.TestCase → CkbTest → FiberTest → FiberCchTest`；`SharedFiberTest` 继承 `FiberTest`。

| 基类 | 环境生命周期与适用场景 |
| --- | --- |
| `FiberTest` | CKB 在类级初始化；Fiber 节点在 `setup_method` / `teardown_method` 创建和清理。适合需要独立 Fiber 状态、强关和重启等场景 |
| `SharedFiberTest` | CKB / Fiber 环境在类内共享，`teardown_class` 清理。适合复用拓扑的路由、费率、付款参数测试；留意状态污染 |
| `FiberCchTest` | 在 Fiber 基础上提供 BTC / LND 跨链环境；使用前检查其额外依赖 |

- 新增或扩展 Fiber 场景时，先在同功能目录和已有映射中找旧用例。操作和判断依据相同，优先在旧用例补输入或断言；判断依据不同，保留独立测试方法，优先并入已有测试类。合并时保留原有断言、Case ID 和映射，实质调整预期仍按第 4 节确认。
- 多条用例的节点配置兼容时，优先用 `SharedFiberTest` 复用类内节点及稳定拓扑，减少 CI 里逐方法启停 Fiber 的开销。共享节点不等于共享业务状态：需要独立通道或发票时单独创建，每条用例都应能单跑、换序运行。将旧类切换为共享前要核对其全部方法；确需全新数据目录、互斥配置或故障会影响其他用例时，保留 `FiberTest` 隔离。
- 在项目标准配置下，用例应直接运行并执行核心断言，无需手动设置额外环境变量。用例本身以及调用的 fixture、辅助方法都不得在缺变量时失败、跳过或提前返回。环境变量若仅作可选覆盖，未设置时仍须完整验证同一行为。
- 常用对象：`self.node`、`self.fiber1`、`self.fiber2`、`self.udtContract`；检查当前基类和配置，不假设整个链状态逐方法重置。
- 复用 `open_channel`、`send_payment`、`send_invoice_payment`、`wait_payment_state`、`wait_invoice_state` 等已有方法，先核对真实签名。
- 额外节点使用 `self.start_new_fiber(self.generate_account(...))`。共享拓扑可在 `setUp()` 中用类级 `_channel_inited` 守卫，节点保存在 `self.__class__.fiberN`；拓扑成功建立后再设置守卫。
- 金额使用 Shannon：`1 CKB = 100000000 Shannon`；RPC 中按接口要求使用 `hex()`。调用 `open_channel` 时传 UDT 使用 `udt=...`，避免与费用位置参数混淆。
- 每个功能或 PR 回归使用一个文件或类，方法命名为 `test_<scenario>`；文件顶部简短注明行为或 PR。
- 测试文件按功能或可观察场景命名，例如 `test_channel_reconnect_after_restart.py`，不要以 PR 或其编号命名（如 `test_pr1234_channel_reconnect.py`）。需要追溯 PR 时写在文件头注释。此项适用于新增或重命名的测试文件，不要求批量改名历史文件。
- 测试按准备、操作、等待、断言线性展开。只有逻辑确实复用时才抽取辅助方法，优先复用框架而非新增抽象。
- 本文件专用等待使用有上限的循环、明确间隔和超时失败信息；优先使用匹配语义的现有 `wait_*`。避免无限重试和仅靠长时间 sleep 判断成功。
- 断言 RPC 结果、通道状态、余额、付款结果及副作用；仅当错误文本本身是契约时断言具体措辞。只要求调用失败时可用 `pytest.raises(Exception)`。
- 被测操作的重试、断线恢复或最终失败本身是测试目标时，别让辅助方法的自动重试掩盖问题。
- 空实现、跳过或只有日志的测试不算行为验证；映射注释存在也不改变这一点。

### 可读性与公共方法

- 不为复用辅助方法而继承具体 `Test*` 测试类，也不通过把继承的测试方法设为 `None` 来阻止收集。测试继承框架基类或不含测试方法的场景 fixture。
- 节点启停/升级、通道查询、链上消费和资金核对等通用能力放进 `framework/`；`framework` 不反向导入 `test_cases`。复用时显式传入节点、付款 hash 和通道，不依赖某条用例的隐式状态。
- 场景 fixture 只保留环境生命周期及本场景的观察和预期核对；断言使用清楚的动作名称。节点用 `sender`、`relay`、`receiver` 等角色名，拓扑用完整名称，避免 `p/m/r`、`D/T/TF` 等缩写堆叠。
- 用例必须让人不跳转辅助方法就能看清网络与资金流：在测试方法开头标注简短拓扑，并直接写出 `open_channel` 的两端、出资/资产、公私属性，以及发票、付款金额/路由、结算、取消和强关操作。注释描述实际代码，不用拓扑名称代替建图过程。
- 公共方法可复用查询、等待、节点启停和结果核对；`assert_*`、`wait_*`、快照和场景准备方法不得暗中创建通道、发起/重发付款或结算发票。宁可在用例中保留清楚的业务步骤，也不为去重增加读者必须追踪的包装层。
- 按长期回归维护，沿用项目 pytest、构建配置和稳定 Case ID；不加入 PR 专用分支、一次性运行脚本或验收台账。重构时保持场景、资金断言和跳过原因；需要执行验证时选择代表场景，不默认扩大运行范围。
- 保持线性步骤、短辅助方法和一致格式；不为减少几行重复增加多层继承、包装器或配置协议。移动公共方法时同步迁移调用方，删除旧实现。
- 仅做格式、命名或保持行为不变的重构时，直接改代码并做静态检查；聚焦回归按当前用户要求执行。不新增 review 文档或扩写重复的实现说明。只有场景或预期变化才重新评审，既有 Case ID 保持稳定。


- 风格整理按“拓扑 → 开通道及容量 → 发票与付款 → 故障操作 → 结果断言”的顺序组织。复用机械性查询和等待，不把业务步骤藏进准备函数，也不机械复制大块无关逻辑。
- 用户要求“先调代码风格”或“不运行用例”时，只编辑代码并检查语法、格式和映射；不启动节点、不执行 pytest（包括收集），已有运行应停止，未完成运行不计为通过。再次运行须有用户明确要求。
- 对代码风格的认可不等于允许执行测试、提交或推送；按当前约定保留本地修改，不自动更新远端 PR。

### 已知运行时与稳定性约束

- **`CHECK_CHANNELS_INTERVAL` 构建差异**：Fiber `crates/fiber-lib/src/fiber/network.rs` 中的 `CHECK_CHANNELS_INTERVAL` 在 `debug_assertions` 下为 `3s`、`release`（`not(debug_assertions)`）下为 `60s`（CI 使用 `release` 构型 `download/fiber/current/fnn`）。依赖 `CheckChannels` 或 `MaintainChannelTlcs` / `progress_close_v2` 周期触发的断言（如协作关闭重启重播与收口），等待窗口必须覆盖 `release` 的 `60s`（如 `90s`–`120s`），切勿按本地 `debug` `fnn` 的 `3s` 写死较短超时（如 `10s`）。
- **`tentacle 0.7.8` 与 Linux `TIME_WAIT`**：Fiber 自 `v0.11.0-rc2` 之后的 `develop`（Fiber PR #1836）起升级至 `tentacle 0.7.8`，监听套接字默认关闭 `SO_REUSEADDR`。Linux 下若对端连入某节点 P2P 端口后该监听节点先停或原地重启复用端口，可能触发约 `60s` `TIME_WAIT` 导致 `AddrInUse` panic；跨用例应单调递增端口偏移，需要重启的节点优先作为出站建连方（或先停发起方、重启前检查端口可绑定）。
- **失败开通道记录清理**：断言持久化的失败开通道记录（`list_channels({"only_pending": True})` 中 `channel_outpoint` 为 `None`）前，先等待该 `channel_id` 从 `list_channels({"include_closed": True})` 中消失，以确认 `on_channel_actor_stopped` 已完成清理。
- **Biscuit 鉴权 `10ms` 超时**：Fiber `crates/fiber-lib/src/rpc/biscuit.rs` 将 `DEFAULT_BISCUIT_AUTH_MAX_TIME` 写死为 `10ms`（`biscuit-auth` 按 `Instant::now()` 判定）。高负载配合多节点 `libfaketime`（`FAKETIME_NO_CACHE=1`）时可能触发瞬态 `-32999 Unauthorized: Biscuit authorization timed out`，属环境/调度超时，切勿在 RPC 客户端或 `rpc()` 辅助函数中静默重试掩盖。

## 7. PR 影响分析与最小验证

1. 明确被测源码仓库、实际基准和目标提交；对已定位的源码 diff 分析，不硬编码 `develop` 或旧源码路径。
2. 将变更落到对应功能目录：通道生命周期、付款/路由、连接、发票、图/gossip、Watchtower 或 CCH。
3. 从相关评审 ID 查找全部映射测试，判断现有预期与断言是否仍适用。需要新增、删除或实质修改用例时，回到人工确认门禁。
4. 先运行最小确定性或聚焦测试，再运行映射检查；聚焦测试通过且范围有必要时，才扩大到一个相关套件。

在仓库根目录使用项目现有 Python 环境执行，例如：

```bash
# 已有单条 devnet 用例（会启动本地节点）
python -m pytest test_cases/fiber/devnet/open_channel/test_funding_amount.py::FundingAmount::test_funding_amount_ckb_is_zero -v -s

# 映射检查，不启动节点
python3 scripts/check_test_map.py

# 仅当范围确有需要时运行 Makefile 已列出的测试目录
make fiber_test
```

- 运行前检查当前 Python 环境、所需节点二进制、端口和数据目录；保留无关运行环境。
- **Hosted Watchtower 使用 `release` 构型 `fnn`**：运行 `test_cases/fiber/devnet/watch_tower/` 中的 Hosted Watchtower 套件时，应使用与 CI 一致的 `release` 构型 `fnn`（`download/fiber/current/fnn`）。未优化 `debug` 构型的 `scrypt` 密钥派生耗时显著增加（可超过 `30s`），会超过 `test_cases/fiber/devnet/watch_tower/_hosted_wallet.py` 与 `test_hosted_watchtower_udt_settlement.py` 等处硬编码的 `30s` 启动端口等待超时。
- **CKB 版本与 Fiber PR #1842 要求**：Fiber PR #1842（`c693541d`，`v0.11.0-rc2` 之后合入 `develop`）要求 CKB 节点版本 `>= v0.209.0`（`get_live_cell` 需返回 `block_hash` 供通道公告校验）。在本仓库仍固定 `ckb 0.202.0`（见 `download.py`、`prepare.sh`、`Makefile` 与 `framework/test_node.py`）期间，若搭配包含该提交的较新 `fnn`（如 `develop` 或后续 `v0.11.0` 版本），会触发 `DeferredChannelAnnouncementVerification` 导致路由图同步超时；测当前 `v0.11.0` 基线需使用 `v0.11.0-rc2`，或将 CKB 升级至 `>= v0.209.0`。
- 新测试放入现有分类时检查 pytest 发现规则；新增分类需检查 `Makefile` 的显式目录列表及相关 CI，不假设全目录自动接入。
- 文档专用改动检查内容、链接与 diff，并运行映射检查即可；无需启动节点或跑完整 devnet。
- 映射检查发现既有问题时，区分原有问题与本次回归，不跨范围修改其他评审文档。
- 仅在用例需要时访问实时网络，重试有界；持续不可用时报告残余风险。CI 默认只检查一次，持续等待需用户明确要求。
- 报告实际命令、关键原始输出和退出码；区分未运行、环境失败、断言失败与成功，不把收集成功当成执行成功。

## 8. 按需参考与简短交接

### 外部背景资料

- **合约**：[nervosnetwork/fiber-scripts](https://github.com/nervosnetwork/fiber-scripts)。查阅 Fiber 链上合约，包括 `funding-lock`、`commitment-lock`，以及合约测试和部署资料。
- **节点代码**：[nervosnetwork/fiber](https://github.com/nervosnetwork/fiber)。查阅 FNN 实现、RPC 与 P2P 协议文档，分析被测行为及 PR 影响。
- **P2P 测试**：[gpBlockchain/fiber · p2p-tap](https://github.com/gpBlockchain/fiber/tree/p2p-tap)。本项目指定的恶意/异常 P2P 对端参考分支，用于经公开 P2P 协议驱动未修改的真实被测 `fnn` 节点（见上文 `## Case preferences`）；具体测试扩展与使用方法以该分支代码为准。

分析前确认实际使用的仓库、分支或提交，以及节点二进制和合约版本；区分上游节点实现与 `p2p-tap` 测试分支的差异，不把测试专用行为当作上游协议契约。只读取当前用例所需内容，不因补充资料自动克隆、切换或更新这些仓库。

### 本仓库参考

- [API 与辅助方法](docs/references/api-reference.md)
- [测试模式](docs/references/test-patterns.md)
- [Lightning / Fiber 概念](docs/references/lightning-concepts.md)
- [历史覆盖缺口分析](docs/references/gap-analysis.md)：仅作候选线索，使用前核对当前源码、评审与测试，不在本文件维护容易过期的缺口列表。

交接只报告相关字段，省略无关项，不重复未变化的用例表：

```text
Scope: 本次接口、行为、文档或 PR
Changed cases: ID 与预期变化
Added automation: 按相同原因或判断依据分组，单列例外
Coverage: 已映射/已评审；未映射 ID（映射不等于通过）
Verification: 命令 -> 关键原始输出及退出码
Residual risk: 待确认、人工项、环境限制或无
Next gate: 需要确认的具体行集或下一步操作
```
