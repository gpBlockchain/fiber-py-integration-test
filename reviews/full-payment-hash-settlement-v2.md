# Full payment hash settlement — v1/v2 合并评审

评审范围：两个 PR 共同改变的“通道版本选择 → 链上完整 hash 结算 → 监控核对和旧资产兼容”行为链；已确认设计沿用；本轮统一迁移评审与既有测试映射，不代表全量自动化或整个 PR 可合并。

当前回归以已部署且兼容 v0.9.1 的 commitment-lock 为前提，不回装旧合约。H32V2-22/23/26 的三种升级窗口只保留历史评审，不再自动化。H32V2-21/27 的映射仅对应 CURRENT_DEV 在现行合约上的开通、结算和合作关闭，不验证合约切换；H32V2-19 仍在同一合约上比较两个节点版本的费用和 witness 宽度。

2026-09-24 增量范围：分析并针对性验证 #1656 从 `8b95af3` 到 `348c064` 的**新通道特性准入**。下文其余行保留旧版设计，不能据此声称新版全 PR 已重新确认或测试通过；受影响但未纳入本批行变更的分支列在「增量影响与待续」。

2026-09-28 增量范围：以已合并的 #1656 最终 head `5d300785947b41e291d96a3b3f65540d6b0b2670` 为输入，仅分析**独立 Watchtower 注册位图 RPC → 持久化 → 重启后结算**。兼容版本只取已打 tag 的 `v0.9.1`；本批实质修改 H32V2-12，新增 H32V2-37/39，撤回未确认的 H32V2-38。下面原有其他行及历史执行记录不升级为最终 head 证据。H32V2-12/37/39 已获本轮明确确认，随后同步对应自动化；复选框仅表示映射存在。

合并规则：以v2的Spec、树和稳定H32V2 ID为骨架，吸收v1的完整升级矩阵、精确边界和恢复窗口；保留v2新增负例及对照。原v1文档迁移完成后移出reviews，v1/v2合并前的历史快照只保留在本地分析目录，不随本仓库提交，也不作为本评审的入库证据。01～25保留ID，新增26（已上链首次settle前升级）、27（合作关闭）。旧H32映射按实际测试路径迁入H32V2；未实现与部分覆盖均保留，不用迁移状态代替执行通过。合并不是实施授权，历史执行和旧版B结论不自动适用于本版。

## 固定输入

- [fiber PR #1656](https://github.com/nervosnetwork/fiber/pull/1656)：base tip / merge-base `9a561b3e7b786001488b61303a0663d9f4f22259`；head `8b95af3ab2caac570eba3be8e30f9157f95a4869`。
- 本批兼容旧节点只取官方 [`v0.9.1` tag](https://github.com/nervosnetwork/fiber/releases/tag/v0.9.1)，对应对象 `9a561b3e7b786001488b61303a0663d9f4f22259`；PR 最终 head 仍作为被测候选源码，不作为旧版节点版本数据。
- #1656 本轮最新快照：base tip `c5b700915b3a5ae872f759cf1b7209e4d1e7cf00`，merge-base 仍为 `9a561b3e7b786001488b61303a0663d9f4f22259`，head `348c064f6c8c842fd30b14cbaf6ffd376c64a8c0`；旧 head→新 head 的原始准入 diff、PR JSON 和全量变更文件索引在 `.ai-test-agent/current/pr1656-20260924-admission/`。测试项目 HEAD 为 `a69ea9a1877f2bbaa76854fb405629a961cc8d31`，并有未提交改动；产品 checkout 未切换，工作区既有改动未处理。
- #1656 最终快照（2026-09-28 查询）：PR 已于 2026-09-25 合并；base tip / merge-base `0438c9be489f25e3910aba0c5eea863cb6adf6bb`，head `5d300785947b41e291d96a3b3f65540d6b0b2670`，merge commit `2bb02374ed44a1baf80d30ab8cca37c30deceaf0`；45 个变更文件。本轮测试项目 HEAD `a69ea9a1877f2bbaa76854fb405629a961cc8d31`，相关评审文件原有未提交改动保留。产品 `fiber/` checkout 不切换，仅 fetch 对象并按 commit 读源码；本机 current fnn 仍为 `8b95af3`，故未执行最终 head devnet。
- [fiber-scripts PR #30](https://github.com/nervosnetwork/fiber-scripts/pull/30)：base tip / merge-base `cbf2bc2cb02d2a774468b72cee4ab7cfd690b727`；head `dba3b36e72512e780d89bcd6868ba6fc29c0f892`。
- 测试项目 HEAD：`8cd29c31a99d8097f0876e48a88dd64a430c7a3e`，已有未提交测试、框架、pytest 配置和二进制；不能仅用 HEAD 代表测试输入；本 PR 以提交内容本身作为固定的测试输入声明。
- 原始 PR JSON、review comments、一次 CI 快照、merge-base→head diff 及变化文件原文只保留在本地分析目录，不随本仓库提交。节点分析使用 `git show <head>:<path>` 导出，不切换当前 checkout；合约复用既有 checkout。未用 controlled pr_workflow 状态机：采用显式双仓库原始材料包和原生独立 B 调用，隔离等级按 `isolation_unverified` 报告。

## 变更说明

- 2026-09-24 本批准入变化：旧 head 在特性缺失时为新通道选择 Legacy；新 head 对普通/外部资金的本地开通和入站 OpenChannel 均要求双方支持完整 hash，否则拒绝且不创建本端待开通记录；成功协商仍使用 58 字节 V1。`accept_channel` 还复核已保存的特性，防止旧 Legacy 待接受记录被接受。源码依据：[new network.rs](https://github.com/nervosnetwork/fiber/blob/348c064f6c8c842fd30b14cbaf6ffd376c64a8c0/crates/fiber-lib/src/fiber/network.rs)、[new network tests](https://github.com/nervosnetwork/fiber/blob/348c064f6c8c842fd30b14cbaf6ffd376c64a8c0/crates/fiber-lib/src/fiber/tests/network.rs)、[RC changelog](https://github.com/nervosnetwork/fiber/blob/348c064f6c8c842fd30b14cbaf6ffd376c64a8c0/CHANGELOG.md)。这是当前实现与 RC 声明，不把旧测试通过视为新版证据。

- 合约：旧版仅 57 字节 args、85 字节 TLC/20 字节 hash；新版保留 Legacy，并新增严格 58 字节/feature=1、97 字节 TLC/32 字节 hash；后续派生 cell 保留版本。
- 节点：新增可选 feature 位、开通时固定版本，持久化到通道/开通/监控记录；普通和外部 funding、容量和费率计算、内置/独立 Watchtower 统一使用版本。
- 核对：只有身份准确的链上消费证据携带错误完整原像时，才从 Unknown 改成失败处理；发起端/中继不等到期。旧前缀键记录不因此获得精确身份可信度。
- 相邻影响：默认自动接受出资99→100 CKB；真实旧库使用 bincode，新增 serde 默认字段并不单独证明旧库可读。合约升级与节点升级须分开测试。
- 相对现存 `136ab285` 节点源码副本，当前 head 的额外变更在网络测试、Bruno 余额/出资断言和 perf 初始化；业务分析仍以当前完整 PR diff 为准。
- PR body 中的历史测试通过数字不是本次执行结果；当前 CI 仅作外部上下文；节点CI快照仅返回93项中的前30项，合约返回1/1，不据此宣称所有检查通过。没有运行 devnet、Rust 或产品测试。
- 未读/未分析：`.superpowers` 和 docs/superpowers 内计划/自评报告不作为产品依据；完整路由/MPP/CCH、性能极限、部署 checksum 可复现构建及迁移具体实现尚未分析。新增文档不宣称覆盖这些分支。

## 2026-09-24 增量影响与待续

- 本批更新新节点的新通道准入设计（H32V2-02/03/33～36）。02/03 的旧 Legacy 成功断言已调整；33/34/36 新增映射。现有 Python 夹具不能关闭新节点自身的特性，02/33/34 对该输入仍只是部分覆盖；35 的历史 Legacy pending 无公开 RPC 构造路径，保持未映射。复选框只表示映射存在，不代表语义覆盖或执行通过。2026-11-08 使用 `704a14e` 聚焦执行：01/02/03/33/36 通过；34 在旧发起端未出现预期失败记录，TxAbort/终态目标尚未满足。03 只验证断连清理分支，仍有效的原请求特性固定分支未覆盖。

- 2026-11-12：fiber [#1736](https://github.com/nervosnetwork/fiber/pull/1736) 已合入并包含在钉死的 `v0.10.0-rc3`（`7c8b0e26`，含 merge `59c25efa`），关闭 [#1697](https://github.com/nervosnetwork/fiber/issues/1697)。拒绝非法入站 OpenChannel 时发送带原因的 TxAbort，发起方进入失败终态。已移除 `test_new_node_rejects_legacy_inbound_open` 上因该缺陷所加的 skip。发起方改用 `list_channels(only_pending=true)` 查询失败记录：AbortFunding 后 ChannelActorState 会被删除，只有 `only_pending` 才会从 ChannelOpenRecord 合成 Closed/`FUNDING_ABORTED` 与 `failure_detail`。本端关闭 `CHANNEL_V2` 的入站方向仍缺夹具，覆盖仍为部分。
- 存量 Legacy 与混合版本：新准入不等于存量通道不能重建。2026-09-28 人工确认 H32V2-07/14～18/21/27 的修订后，21/27 的建链矩阵已改为旧旧 Legacy、新新 V1；07 的 V1 四项保留映射。先前收集时跳过的 11 项 Legacy 方法已恢复映射与 14～18 的勾选：现在都先由旧版 victim 建好通道，再在同一存储上启动新版，且断言通道身份、outpoint、余额、承诺 hash 和 ready 状态不变，不在新版与旧版之间新开 Legacy。H32V2-17 的普通原像/超时对照使用两个官方旧节点预建；其余仅前缀坏原像场景仍依赖关闭特性的对抗构建作为预建对端，因此尚不能等同于“两个官方旧节点预建后对端升级为可注入坏原像的构建”。后者的旧库读取已实测失败，详见夹具验证记录。19/20/28～32 及相应 Python 测试中的同类过时前提仍需逐一处理。
- 前一批聚焦执行见 [`reports/pr1656-20260928-legacy-admission/verification.md`](../reports/pr1656-20260928-legacy-admission/verification.md)，本次存量夹具的运行与限制见 [`fixture-verification.md`](../reports/pr1656-20260928-legacy-admission/fixture-verification.md)。H32V2-21/27 四个调整后的方法及 H32V2-07 的四个 V1 方法已在前一批通过；本次聚焦执行不代替全套兼容性复跑。
- [RC changelog](https://github.com/nervosnetwork/fiber/blob/348c064f6c8c842fd30b14cbaf6ffd376c64a8c0/CHANGELOG.md) 现明确“需新数据库、旧库升级待后续迁移”，与 H32V2-05 旧预期有冲突；`CommitmentContractVersion` 改为校验位图及存储 schema 变化需要单独的数据库兼容切片。本轮不把旧库解码失败直接定性为当前 RC 缺陷，也不修改 05。
- 历史未打 tag 的中间 head 曾出现 `commitment_contract_version`，后续候选改为十六进制 `commitment_contract_features`；这不是本批官方 `v0.9.1`→最终 head 的字段更名。`v0.9.1` 和最终 PR base 均无旧字段，最终 head 新增位图；费用/容量、witness builder、核对与 Watchtower 其他变更暂只完成文件索引。未做全 PR 覆盖判断。
- 本机 `download/fiber/current/fnn --version` 自报 `fnn Fiber v0.9.1 (8b95af3 2026-09-17)`，其源码对象并非官方 `v0.9.1` tag，故不作为本批兼容旧节点。隔离 checkout `.build/pr1656-head-src` 构建的 `fnn --version` 为 `348c064`，聚焦执行结果与命令记录在 `reports/pr1656-20260924-admission/`；这些仅是历史快照，不作为本批版本或执行证据。
- 独立 B 设计评审依据原始 PR JSON、旧→新 diff、新 head 源码和当前评审完成，隔离级别 `isolation_unverified`。B 指出：原 02 映射预期相反；普通/外部/入站/accept 分支合并过宽；存量 Legacy 不能用已有 V1 重建测试替代；03 与多条混合版本测试前提过时；入站正向、本端缺特性、旧旧对照缺口。本批采纳拆分为 02/33/34/35/36、收窄 03 和 SPEC-01/02；存量 Legacy 与其他行留待下一切片。B 的发现是设计/证据问题，不当作产品缺陷。
- B 的一次有界复核还指出旧树的“重连后新建 57 字节通道”结论、入站本端缺特性矩阵，以及把旧库不兼容写成必然事实；已分别更正为新版拒绝、H32V2-34 双向缺特性、当前 RC 不支持旧库升级。未再扩大评审范围。
- 本批 CHANNEL_V2 设计复核发现：`704a14e` 的入站 OpenChannel 校验失败路径仅记录错误和调试事件，未见发送 TxAbort 或使发起方进入失败终态。H32V2-34 的 TxAbort/终态断言沿用用户明确提出的目标行为，目前是待实现或待验证的差异，不作为该提交已实现的事实；自动化阶段须分别观察接收方拒绝与发起方终态。

## 2026-09-28 独立 Watchtower 增量影响

- 最终 head 的 `create_watch_channel` 用 `commitment_contract_features` 十六进制位图：`0x0` 为 Legacy，`0x1` 为完整 hash；省略字段默认 `0x0`，不支持的位在写入 store 前被拒。节点转发事件携带协商位图，store 记录位图，监控构造/解析结算 witness 按记录位图选择布局。依据：[JSON 参数](https://github.com/nervosnetwork/fiber/blob/5d300785947b41e291d96a3b3f65540d6b0b2670/crates/fiber-json-types/src/watchtower.rs)、[RPC 校验](https://github.com/nervosnetwork/fiber/blob/5d300785947b41e291d96a3b3f65540d6b0b2670/crates/fiber-lib/src/rpc/watchtower.rs)、[监控 store](https://github.com/nervosnetwork/fiber/blob/5d300785947b41e291d96a3b3f65540d6b0b2670/crates/fiber-lib/src/store/store_impl/mod.rs)、[监控结算](https://github.com/nervosnetwork/fiber/blob/5d300785947b41e291d96a3b3f65540d6b0b2670/crates/fiber-lib/src/watchtower/actor.rs)。这是源码行为，不等于本轮运行通过。
- 确认前的 H32V2-12 映射测试曾断言旧字段 `commitment_contract_version == "V1"`，并用“新节点 + 旧节点新建 Legacy 通道”作对照；最终 head 要求新通道双方支持完整 hash，该拓扑会在开通阶段被拒。确认后已调整为：新新节点建立 V1；Legacy 由旧旧节点先建立真实通道，再向新版独立 Watchtower 发送省略位图的旧客户端请求；两条路径均观察重启与连续两笔链上结算。此处记录变更缘由，不把映射等同于执行通过。
- [官方 `v0.9.1` tag](https://github.com/nervosnetwork/fiber/releases/tag/v0.9.1) 的 `CreateWatchChannelParams` 和事件转发均没有 `commitment_contract_version` 或新位图字段；它只能作为省略字段的 Legacy 客户端对照。旧 V1 字段滚动升级场景来自未打 tag 的中间构建，不属于本轮版本数据，因此撤回 H32V2-38；这不表示已证明该场景的产品行为。未分析内置 Watchtower、多通道并发、旧数据库迁移及其他 PR 分支。
- 独立 B 设计复核（只读原始 base→head diff、客户端源码和现有映射，未执行节点；隔离级别 `isolation_unverified`）指出：store 键同时含 node_id 与 channel_id；当前单 TLC 测试未覆盖派生结算，且付款终态受 `FIBER_ASSERT_ONCHAIN_TLC_QUERY` 门控。已采纳：将 V1 主路径保留 H32V2-12，`v0.9.1` Legacy 注册独立为 H32V2-39，H32V2-37 固定同一身份且用真实结算而非不存在的公开读取 RPC 作 oracle；自动化阶段需显式启用终态查询或提供等价付款结果 oracle，并先证实注册响应成功再强关。B 曾指出的未打 tag 旧 V1 字段风险已按版本范围移出本批。旧 bincode watch 记录升级另属 H32V2-05，不由 `serde(default)` 推论可读。跨通道并发隔离需要至少两条监控记录同一恢复窗口，保留待续，不从本批顺序单通道测试推出。
- 2026-11-08 `704a14e` 聚焦运行：新节点真实注册请求携带 `channel_features="0x1"`，旧字段断言在结算前触发 KeyError；该提交的 `CreateWatchChannelParams`、事件转发和 RPC 校验均使用 `channel_features`，`0x2` 在写入前被拒。下方 H32V2-12/37/39 按当前节点接口更新字段名；此运行未验证重启与结算。依据：[JSON 参数](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-json-types/src/watchtower.rs)、[事件转发](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/event_handler.rs)、[RPC 校验](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/rpc/watchtower.rs)。

## 输入和观察约定

TLC 为条件付款。Legacy/V1 指链上 witness 布局，不等同节点软件版本；hash 算法为 CKB Blake2b 或 SHA256。args 的第56字节是首次/派生状态，V1 第57字节才是feature。CKB 金额单位 Shannon，1 CKB=100000000 Shannon；UDT 数额读取 output_data，不与capacity混算。

成功以真实交易 committed、指定 outpoint 消费、收款净额、付款/TLC 终态证明；交易构建、日志和 RPC 返回成功都不足。坏原像输入取任意 preimage，计算摘要后仅修改声明 hash 的尾12字节；不求解160位碰撞。对端提供异常输入，本端保持正常实现。若普通 RPC/已有 Python 夹具不支持该输入，记录夹具缺口并待确认，不通过新 Rust 包装测试或改产品实现绕过。

## Spec

### SPEC-01：协商决定布局
Condition: 新节点作为本地发起方或入站接收方建立新通道，覆盖普通资金、external funding 和入站 OpenChannel；本端/对端可能声明或缺少 `CHANNEL_V2`。旧节点之间的 Legacy 开通不受新节点准入规则约束。
Expected: 双方都声明 `CHANNEL_V2` 时，新节点可建立 V2 通道，其结算保留完整 32 字节 payment hash；任一方缺失时，新节点拒绝该新通道且不创建本端待开通记录或 funding 交易。入站拒绝还应向发起方发送带 `CHANNEL_V2` 不兼容原因的 TxAbort，使待开通通道进入失败终态。已存在 Legacy 通道的重建与结算不属于新建准入。
Observable: 双方支持时真实承诺 args 为 58 字节、结算条目为 97 字节且可付款结算；缺失时本地 RPC 拒绝或入站请求被拒，本端 pending/open record 与链上 funding outpoint 均无新增；入站拒绝后发起方收到 TxAbort、离开 NegotiatingFunding 并记录失败原因。此处布局证据不单独证明独立 nonce 会话。
Basis: [#1677 config.rs — 默认声明 CHANNEL_V2](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/fiber/config.rs)；[#1677 ChannelFeatures — V2 包含完整 hash](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-types/src/channel.rs)；[#1677 network.rs — 新通道准入](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/fiber/network.rs)。TxAbort 与发起方终态是用户纠正后的目标行为，当前提交的入站拒绝路径尚无对应实现证据。
Source: explicit
Testing: required

### SPEC-02：待接受版本固定
Condition: 新节点已接收并保存双方支持 `CHANNEL_V2` 的 OpenChannel，尚未手动 accept，之后会话特性发生改变；另有历史 Legacy 待接受记录作为拒绝边界。
Expected: 候选：仍有效的 V2 原请求沿用接收时特性；断连已清理原请求时识别请求失效，不把重发请求当原请求；历史 Legacy 待接受记录即使存在也在 accept 时拒绝，且拒绝先于删除该记录。
Observable: 原 temporary_channel_id 生命周期、accept 的结果及原请求形成的承诺布局；Legacy 拒绝后本端 pending 记录仍在且没有通道/funding 副作用。
Basis: [crates/fiber-lib/src/fiber/network.rs — PendingOpenChannel / required_new_channel_features / require_channel_v2 / on_accept_channel](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/fiber/network.rs)
Source: observation
Testing: required

### SPEC-03：持久化与旧库两步兼容
Condition: 新版本通道重启；或把 v0.9.1 的真实旧库先交本机 CURRENT_DEV 校验年代下限，再经 v0.10.1 恢复原通道并完成链上结清清理，最后由原目录升级至 CURRENT_DEV。
Expected: 已存全哈希布局重启不降级。原始 v0.9.1 库低于 CURRENT_DEV 支持的最低年代，CURRENT_DEV 的预检和实际启动均应因库版本被拒；v0.10.1 从刚被拒的同一目录迁移后保留原 Legacy 通道并可完成付款与链上兑付，结清并清理标志后两端原目录可升级至 CURRENT_DEV、归档旧通道并新开 V2 通道双向付款。
Observable: 两次非零退出及库版本诊断、未开放的 RPC；旧 checkpoint 不变；v0.10.1 从被拒目录读回双方的原 ID、funding、余额和最新承诺，继续双向付款和链上结算；结清清理后 CURRENT_DEV 启动原目录、旧 ID 退出运行时、双方钱包无额外变化且新 V2 通道双向付款成功。待接受请求不得静默变成已出资通道。
Basis: [CI 所用 develop 快照对过旧数据库的判断](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-store/src/migration.rs#L292-L310)；[PR #1746 已结清 V1 归档规则](https://github.com/nervosnetwork/fiber/blob/703ec1ccfe6ed1ccf00d7448bdbddebdd9964902/crates/fiber-store/src/migrations/mig_20261113_v2_only.rs#L155-L163)；[旧通道与开通记录](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-types/src/channel.rs)；[旧版监控记录的读写](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/store/store_impl/mod.rs)。
Source: inference
Testing: required

### SPEC-04：双布局原像验证
Condition: 资金与签名有效，分别按 Legacy 或 V1 构造结算，算法为 CKB Blake2b 或 SHA256。
Expected: V1 验证完整 32 字节，Legacy 保留 20 字节规则；V1的前缀相同尾部不同原像被拒绝，未确认的坏交易不触发节点兑现或立即失败，正常超时仍可用。
Observable: 交易 committed 或验证失败、原 cell 是否仍 live、收款是否发生。
Basis: [contracts/commitment-lock/src/main.rs — resolve_htlc_layout / preimage_matches / auth](https://github.com/nervosnetwork/fiber-scripts/blob/dba3b36e72512e780d89bcd6868ba6fc29c0f892/contracts/commitment-lock/src/main.rs)
Source: observation
Testing: required

### SPEC-05：布局边界拒绝
Condition: 锁 args 长度/feature byte 非法，或合法 args 与 witness 条目布局不匹配，或部分结算的派生输出改变版本。
Expected: 只接受 57 字节 Legacy 或 58 字节且末字节 0x01 的 V1；跨布局、截断 witness 和错误派生输出版本均拒绝，无资金移动。
Observable: CKB 脚本验证结果与原 cell 未花费；不依赖错误文案。
Basis: [contracts/commitment-lock/src/main.rs — resolve_htlc_layout / preimage_matches / auth](https://github.com/nervosnetwork/fiber-scripts/blob/dba3b36e72512e780d89bcd6868ba6fc29c0f892/contracts/commitment-lock/src/main.rs)
Source: observation
Testing: not_tested — 由 fiber-scripts 的 Rust 合约测试覆盖（本仓库是 Python 集成测试，无法为 commitment lock 签名，也不写 Python→cargo 包装）

### SPEC-06：派生 cell 连续结算
Condition: V1/Legacy 含多个待处理 TLC，首次只兑付其中一个，随后继续兑付。
Expected: 派生 cell 保持原版本，剩余 TLC、资产数额和顺序正确；最终余额按实际手续费守恒。
Observable: 父子 outpoint 消费链、args/witness、CKB capacity 或 UDT data、付款与关闭终态。
Basis: [contracts/commitment-lock/src/main.rs — resolve_htlc_layout / preimage_matches / auth](https://github.com/nervosnetwork/fiber-scripts/blob/dba3b36e72512e780d89bcd6868ba6fc29c0f892/contracts/commitment-lock/src/main.rs)；[crates/fiber-lib/src/watchtower/actor.rs — try_settle_commitment_tx / reconcile_settlement_witness / build_settlement_tx](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/watchtower/actor.rs)
Source: observation
Testing: required

### SPEC-07：超时与撤销保持可用
Condition: 升级合约上 Legacy/V1 发生逐TLC无原像超时、允许条件满足后的最终余额sweep仍含未逐笔解锁TLC，或已撤销承诺惩罚。
Expected: 对应锁定期前拒绝、达到协议条件后可回收；撤销按撤销路径处理而非假装逐 TLC 成功；最终sweep消费最后cell时为剩余TLC形成精确无原像记录，不因没有逐条unlock遗漏收尾。
Observable: 链上接受/拒绝、资金接收者、未被误标成功的付款。
Basis: [contracts/commitment-lock/src/main.rs — resolve_htlc_layout / preimage_matches / auth](https://github.com/nervosnetwork/fiber-scripts/blob/dba3b36e72512e780d89bcd6868ba6fc29c0f892/contracts/commitment-lock/src/main.rs)；[crates/fiber-lib/src/watchtower/actor.rs — try_settle_commitment_tx / reconcile_settlement_witness / build_settlement_tx](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/watchtower/actor.rs)
Source: inference
Testing: required

### SPEC-08：Watchtower 注册传播
Condition: V1 新新通道向独立 Watchtower 注册 `channel_features="0x1"`；真实 Legacy 通道由两个 `v0.9.1` 节点先建立，再由该 tag 客户端省略该字段，或由持有该真实通道注册密钥/快照、相同认证 node_id 的直接 RPC 客户端显式送 `"0x0"` 注册；独立监控重启后链上结算。V1 与 Legacy 各自独立验证。
Expected: V1 保留完整 hash 布局，Legacy 按旧布局；注册位图持久化，重启不依赖重新注册，首笔和后继派生结算均使用原通道布局，资金与付款结果正确。新节点与旧节点之间不以新开 Legacy 通道构造对照。
Observable: 透明 RPC 入参/响应、重启前后注册次数及进程身份、承诺 args、每次实际消费的 witness 布局和收款/付款结果。
Basis: [704a14e JSON 参数](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-json-types/src/watchtower.rs)；[704a14e RPC 校验](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/rpc/watchtower.rs)；[5d30078 监控存储](https://github.com/nervosnetwork/fiber/blob/5d300785947b41e291d96a3b3f65540d6b0b2670/crates/fiber-lib/src/store/store_impl/mod.rs)；[5d30078 结算构造](https://github.com/nervosnetwork/fiber/blob/5d300785947b41e291d96a3b3f65540d6b0b2670/crates/fiber-lib/src/watchtower/actor.rs)
Source: observation
Testing: required

### SPEC-16：独立监控注册位图边界
Condition: 独立 Watchtower 对同一已认证 node_id + channel_id 已保存有效 V1 监控记录，再收到结构完整但位图为不支持的 `"0x2"` 的 `create_watch_channel` 请求。
Expected: 不支持的位图被拒且不创建/覆盖监控记录；原记录继续按 V1 布局结算。
Observable: RPC 拒绝结果和原记录后续真实链上结算布局。公开 RPC 无监控记录读取方法，不以日志或不可用的读取接口代替链上 oracle。
Basis: [704a14e RPC 校验 — from_bits 在 store 写入前检查 `channel_features`](https://github.com/nervosnetwork/fiber/blob/704a14ea11cdf4a3d1799076e6aaa0f3ca4251b1/crates/fiber-lib/src/rpc/watchtower.rs)
Source: inference
Testing: required

### SPEC-09：精确结算身份
Condition: 监控匹配原承诺快照和实际输入 outpoint 的结算，包括revocation_data=None、链上空TLC快照S0但pending S1已有TLC的窗口，以及相同hash前缀对照。
Expected: 仅经原承诺 witness hash 验证的快照、准确 TLC 身份和算法参与结算；无关交易/快照不改变付款，无效原像不进入有效 preimage 库；已匹配的S0即使为空仍可回收余额，不重新误选S1。
Observable: 目标/对照付款状态、链上消费链和可观测 preimage；缺少读取库的观测点须补夹具，日志不算证明。
Basis: [crates/fiber-lib/src/watchtower/actor.rs — try_settle_commitment_tx / reconcile_settlement_witness / build_settlement_tx](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/watchtower/actor.rs)；[crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs — resolve_onchain_tlc / collect_onchain_timeout_settled_tlcs](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs)
Source: observation
Testing: required

### SPEC-10：精确坏原像不再悬挂
Condition: Legacy 链上消费已形成 Exact 记录，preimage 只匹配前 20 字节，完整 hash 不匹配，TLC尚未到期；要求整个付款最终Failed时明确无重试机会。
Expected: 本次核对即进入失败处理，不再等待 TLC expiry；无重试机会的付款发起端最终失败，中继向上游传播失败，received侧不fulfill；这不代表追回已花链上资金。
Observable: 在到期前的有界核对窗口观察付款/上下游 TLC 终态且无成功原像。
Basis: [crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs — resolve_onchain_tlc / collect_onchain_timeout_settled_tlcs](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs)
Source: observation
Testing: required

### SPEC-11：弱证据不得触发失败
Condition: 只有旧 prefix-keyed 记录、身份/算法不符，或只有本地已知原像而没有精确链上消费证明。
Expected: 不把弱证据等同 Exact 坏原像消费；旧记录只有完整 hash 正确时才可 fulfill，否则保持未知；普通无原像超时保留到期条件。
Observable: 目标及同前缀对照 TLC 不被误 fulfill/fail；到期前后对照。
Basis: [crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs — resolve_onchain_tlc / collect_onchain_timeout_settled_tlcs](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs)
Source: observation
Testing: required

### SPEC-12：核对幂等
Condition: 同一精确坏原像结算已确认且无重试机会，分别在失败通知完成前、处理完成后重启并反复扫描。
Expected: 通知前崩溃后恢复原失败处理；已处理TLC不重复计账、不重新挂起，付款终态及余额稳定，无关TLC不受影响。
Observable: 重复观察前后的 TLC、付款结果、余额和上游处理次数。
Basis: [crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs — resolve_onchain_tlc / collect_onchain_timeout_settled_tlcs](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/onchain_tlc_reconcile.rs)；[crates/fiber-lib/src/watchtower/actor.rs — try_settle_commitment_tx / reconcile_settlement_witness / build_settlement_tx](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/watchtower/actor.rs)
Source: inference
Testing: required

### SPEC-13：容量与费用匹配版本
Condition: 按协商版本构造承诺/结算，shutdown args 短于或长于承诺 args，资产为 CKB 或 UDT。
Expected: 容量下限使用 max(shutdown args,57/58)；承诺费按真实交易长度，结算 witness 每条 V1 TLC 比 Legacy 多12字节；扣占用后的预留恰好覆盖两倍承诺费通过该校验、少1 Shannon失败；短锁CKB自动预留99/100 CKB，不混同费用校验下限；普通/外部/接收开通与0/1/多TLC结算均验证。
Observable: 独立按实际序列化交易长度与链上输入输出计算费用；开通边界及结算 committed。
Basis: [crates/fiber-lib/src/fiber/channel.rs — settlement_tlc_to_witness / occupied_capacity / build commitment](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/channel.rs)；[crates/fiber-lib/src/fiber/fee.rs — checked_calculate_commitment_tx_fee / check_commitment_reserved_fee](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/fee.rs)；[crates/fiber-lib/src/watchtower/actor.rs — try_settle_commitment_tx / reconcile_settlement_witness / build_settlement_tx](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/watchtower/actor.rs)
Source: observation
Testing: required

### SPEC-14：自动接受默认值
Condition: 双方节点均声明完整 hash 特性；接收方未配置自动出资或显式配置零，收到满足自动接受阈值的 V1 开通请求。
Expected: 默认出资100 CKB；显式零禁用自动接受且允许后续手动接受。
Observable: node_info、真实 funding 出资、pending 到 ChannelReady 的变化。
Basis: [crates/fiber-lib/src/fiber/config.rs — MIN_OCCUPIED_CAPACITY / auto_accept_channel_ckb_funding_amount](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/config.rs)
Source: observation
Testing: required

### SPEC-15：仅升级链上合约的兼容性
Condition: 保持节点进程与数据不变，通过原 type-id 更新合约代码 cell；旧承诺或派生 cell 仍存活。
Expected: 升级不改变已协商版本；分别验证新开通后实际settle、原签名承诺升级后广播、已上链首次settle前升级、派生cell期间升级、既有和新通道合作关闭。实际settle执行升级后的live代码；合作关闭仅是相邻回归。
Observable: PID、进程启动时间和持续存活；原outpoint/签名承诺；升级确认、输入锁code_hash/hash_type、直接dep或展开dep-group指向的live代码数据哈希；真实settlement和扣费净余额。
Basis: [contracts/commitment-lock/src/main.rs — resolve_htlc_layout / preimage_matches / auth](https://github.com/nervosnetwork/fiber-scripts/blob/dba3b36e72512e780d89bcd6868ba6fc29c0f892/contracts/commitment-lock/src/main.rs)；[crates/fiber-lib/src/fiber/channel.rs — settlement_tlc_to_witness / occupied_capacity / build commitment](https://github.com/nervosnetwork/fiber/blob/8b95af3ab2caac570eba3be8e30f9157f95a4869/crates/fiber-lib/src/fiber/channel.rs)；项目 review-feedback 中“不重启”“需要测链上交互”的原始要求
Source: inference
Testing: required

## 测试树

<!-- TEST-TREE-BEGIN -->
- 选择与持久化
  - 新节点本地发起
    - H32V2-01 [primary] -> SPEC-01：双方支持时普通/外部资金开通 V2 并结算
    - H32V2-02 [primary] -> SPEC-01：本端或对端缺特性时普通开通拒绝且无副作用
    - H32V2-33 [primary] -> SPEC-01：本端或对端缺特性时外部资金开通拒绝且无副作用
  - 新节点入站接收
    - H32V2-34 [primary] -> SPEC-01：本端或对端缺特性时入站 OpenChannel 拒绝且无待接受记录
    - H32V2-36 [primary] -> SPEC-01：双方支持时入站请求经手动接受建立 V2 并结算
    - H32V2-03 [primary] -> SPEC-02：已接收 V2 原请求的版本固定或断连失效
    - H32V2-35 [primary] -> SPEC-02：历史 Legacy 待接受记录在 accept 时拒绝
    - [pending] H32V2-35 夹具 — 正常入站路径已拒绝 Legacy，需能注入仅存于内存的历史 pending 或等价可观察状态；旧库升级在当前 RC 不受支持，不能将旧库启动失败替代 accept 拒绝。
  - [unanalysed] 存量 Legacy 通道重建与结算 — 需旧版先建立通道、确定新版数据库迁移/加载策略后验证，不以新增 V1 重建测试替代。
  - H32V2-04 [primary] -> SPEC-03：V1 原库重启
  - H32V2-05 [primary] -> SPEC-03：原始 v0.9.1 库在 CURRENT_DEV 被年代门槛拒绝，经 v0.10.1 恢复兑付并结清清理后，原目录升级至 CURRENT_DEV 归档旧通道并新开 V2 付款。
- 合约验证和资金回收
  - H32V2-06 [primary] -> SPEC-04：有效原像兑付
  - H32V2-07 [primary] -> SPEC-04：前缀有效尾部错误
  - [pending] 布局边界拒绝（SPEC-05） — 由 Rust 合约测试负责：56/59 字节 args、58 字节未知 feature 掩码、跨布局 witness、截断 witness 及派生输出版本篡改都需可签名的合约测试构造；本仓库 Python 无法为 commitment lock 签名，"假 cell"路径既不可运行也无法把拒绝归因到布局校验，故本评审不设该场景。
  - H32V2-09 [primary] -> SPEC-06：连续结算与资产
  - H32V2-10 [primary] -> SPEC-07：无原像超时
  - H32V2-11 [primary] -> SPEC-07：v0.10.1 V2 撤销证据随惩罚方原地升级到 CURRENT_DEV 后仍可惩罚；双方 CURRENT_DEV 直接惩罚对照保持
- 监控与核对
  - 独立 Watchtower 注册与恢复
    - H32V2-12 [primary] -> SPEC-08：V1 位图传递、持久化及重启后连续结算
    - H32V2-39 [primary] -> SPEC-08：Legacy 省略/显式零位图注册及重启后连续结算
    - H32V2-37 [primary] -> SPEC-16：未知位图拒绝且不覆盖监控记录
    - [not_applicable] 未打 tag 的旧 V1 字段客户端 — 本轮版本数据仅使用 `v0.9.1`，该 tag 的注册请求省略版本字段，不构造旧字段滚动升级场景。
  - H32V2-13 [primary] -> SPEC-09：消费链与精确身份
  - H32V2-24 [primary] -> SPEC-09：首次RAA前正确空快照仍可回收
  - H32V2-25 [primary] -> SPEC-07：最终余额sweep收尾剩余TLC
  - H32V2-14 [primary] -> SPEC-10：发起付款坏原像失败
  - H32V2-15 [primary] -> SPEC-10：中继坏原像失败传播
  - H32V2-16 [primary] -> SPEC-10：接收侧坏原像收尾
  - H32V2-17 [primary] -> SPEC-11：弱证据与超时对照
  - H32V2-18 [primary] -> SPEC-12：重复扫描和重启
- 费用与配置
  - H32V2-19 [primary] -> SPEC-13：版本化容量费用边界
  - H32V2-20 [primary] -> SPEC-14：默认与零自动接受
- 不停机合约升级
  - H32V2-21 [primary] -> SPEC-15：升级后新通道开通并实际强关结算
  - H32V2-22 [primary] -> SPEC-15：升级前签名承诺升级后兑付
  - H32V2-23 [primary] -> SPEC-15：派生cell存活期间升级
  - H32V2-26 [primary] -> SPEC-15：已上链原始承诺首次settle前升级
  - H32V2-27 [primary] -> SPEC-15：升级前后通道合作关闭相邻回归
- 混合版本 MPP 与长链路（本轮新增行，待 B 设计复核）
  - H32V2-28 [primary] -> SPEC-01：混合版本 MPP 正常链下完成
  - H32V2-29 [primary] -> SPEC-10：混合版本 MPP 单片链上结算不提前完成
  - H32V2-30 [primary] -> SPEC-11：多跳混合版本下跨版本失败传播
  - H32V2-31 [primary] -> SPEC-09：同付款分片分属两版时的独立核对
  - H32V2-32 [primary] -> SPEC-10：多跳混合版本下完整原像结算的成功传播
- 观测/实施限制
  - [pending] 待接受特性变化（H32V2-03） — 调整后的映射只证明可达的一半：断连后原 temporary_channel_id 从 only_pending 消失、accept 被拒且不建通道；旧测试关于重连后新建 57 字节通道的断言已移除。主预期（V1 特性在接收时固定、有效原请求 accept 时复用）仍不可观测：`list_channels` 不暴露协商特性，参考实现断连即清理待接受记录。重连后的新 Legacy 请求由 34 单独判断。
  - [pending] watchtower 持久观测点 — 对抗对端已能发出仅前缀有效的链上消费（见测试落地边界），但仍读不到节点持久化的 preimage/settlement store 与 snapshot/revocation_data，13/17/24 只能按链上结果与 TLC/付款终态判定，日志不作为证据。
  - [unanalysed] 独立 Watchtower 同时监控多通道的重启隔离 — 本批 12/39 仅证明各自单通道的注册/结算；并发时相邻记录不串扰需同一恢复窗口双通道对照，后续单独展开。
  - [pending] 待接受请求的重启可见性（H32V2-05 [ref] -> SPEC-03） — v0.9.1 原库在 CURRENT_DEV 首先被版本门槛拒绝；v0.10.1 能恢复已出资通道并完成链上结清，结清后 CURRENT_DEV 归档旧通道。未接受的请求不得变成已出资通道，但重启后是否仍可接受未另定契约；监控仍只按公开行为验。
  - [not_applicable] 首次RAA前的空快照S0（H32V2-24） — 对端可用 `drop_raa` + `submit_commitment_transaction` 广播更早的空承诺，本端回收余额已写入用例。
  - [pending] 混合版本 MPP/长链路 — 28～32 行已补齐最关键的混合版本子集（链下 MPP、单片链上结算、多跳坏原像失败传播、分片级核对、多跳完整原像成功传播）；32 已收紧为精确单次结算增量、在途余额归零（按 `tlc["status"].values()` 判态）及存续两跳新付款探针，不再保留旧弱断言；MPP 路由的极端分支（原子 MPP 部分成功语义、重组、性能极限、CCH）仍未展开；长链路反向（上游 Legacy→下游 V1）仍缺，需另立 ID。
  - [unanalysed] 未知必选P2P特性与所有外部资金中断窗口 — 超出所选布局协商和结算链。
  - [unanalysed] 合约二进制可复现构建 — 尚未验证源码、部署文件、checksum的一致性。
<!-- TEST-TREE-END -->

## 待评审用例

复选框仅表示对应TEST-MAP存在，包含仅覆盖部分矩阵的测试；无映射行保持未勾选（本评审只收 Python 集成测试场景；01～07、09～31 有映射）。迁移优先复用原H32测试；资产覆盖以 xUDT 为准（本仓库没有独立的 UDT 夹具），xUDT 用例计入其覆盖。本轮把 07/08/10/11/13/14/15/16/17/18/19/24/25 的映射补入新文件并同步勾选，迁移缺口与映射变更随本 PR 的测试 diff 一并核对，旧测试历史结果与本轮未执行的 devnet 测试都不自动授予v2执行通过。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `H32V2-01` | - [x] 两端声明 `CHANNEL_V2`，分别通过普通资金和外部资金开通新通道，保留至少一笔已承诺未完成TLC，强关后才释放原像完成链上付款 | 承诺 args 为58字节且 feature=0x01，TLC 条目97字节且记录完整32字节hash；付款与链上结算成功 | 双方构造不一致或仅普通开通路径升级 | P0 |
| `H32V2-02` | - [x] 新节点通过普通开通 RPC 向缺少 `CHANNEL_V2` 的对端发起，或新节点自身不声明 `CHANNEL_V2` 而向支持它的对端发起 | RPC 拒绝；本端无新增待开通记录/通道，链上无新增该请求的 funding 消费或广播 | 缺特性的新通道仍以弱 hash 布局建成，或拒绝后遗留待开通/资金副作用 | P0 |
| `H32V2-03` | - [x] 新节点收到双方声明 `CHANNEL_V2` 的原请求且关闭自动接受；原请求仍有效时会话特性变化后手动接受，另检查断连清理后的原 temporary_channel_id | 有效原请求沿用接收时 V2 特性并形成 58/97 布局；已清理的原请求被识别为失效，不把重新发起的请求替代验证 | accept 时重新协商或错认请求导致两端承诺不一致 | P1 |
| `H32V2-04` | - [x] V1通道已有已签名承诺与待处理TLC，双方节点及内置Watchtower用各自原库重启后广播原承诺 | 原channel_id、余额及最新签名承诺哈希保持一致；58/97布局不降级，原TLC正确链上结算 | 版本丢失使重启后 witness 被错解 | P0 |
| `H32V2-05` | - [x] v0.9.1 留下已用 Legacy 通道、未接受请求及监控 checkpoint；先验原库副本直升 CURRENT_DEV 被拒，再由 v0.10.1 打开刚被拒的目录完成双向付款、显式足量 final_expiry_delta 持单的强关链上原像领款与双端无条件清标，最后双端原目录预检并升级到 CURRENT_DEV、新开 V2 通道双向付款（预计 10–25 分钟） | CURRENT_DEV 对原始 v0.9.1 库预检和启动均报年代过旧、RPC 未就绪且原 checkpoint 不变；v0.10.1 恢复原通道并按 57/85 字节 Legacy 布局链上兑付、待接受请求未出资，双端无条件清标 Closed 且原付款终态正确；CURRENT_DEV 迁移启动成功，旧 Legacy ID 与原 pending_id 退出运行时、原历史付款/发票仍可查回且钱包无额外变动，新开 V2 通道双向付款成功 | 把任意启动错误当正确拒绝、依赖环境变量跳过清标导致升版失败，或用删空重建冒充旧库升级 | P0 |
| `H32V2-06` | - [x] V1 通道含有效原像 TLC；分别使用两种算法和 offered/received 条目，并覆盖双方承诺方向 | 完整 hash 匹配的结算上链，指定收款者到账，付款成功且原像正确 | hash 长度变化导致正常兑付失败或付错人 | P0 |
| `H32V2-07` | - [x] 两个旧节点预建并保留 Legacy 通道、两个新节点建立 V1 通道；令承诺 hash 等于已知原像摘要但仅修改末尾字节，其他签名和输入有效，分别提交两版结算并覆盖两种算法及两种条目方向 | Legacy保留前缀验证行为；V1拒绝消费、原cell仍live且无收款；本端不记录兑现或立即失败收尾，保留正常超时路径；不以新旧节点新建通道构造 Legacy | V1 仍仅检查20字节或只修复一个分支 | P0 |
| `H32V2-09` | - [x] 分别在Legacy/V1及CKB/xUDT通道保留两笔不同金额TLC，先兑付一笔，再兑付剩余一笔和最终余额 | 派生cell保持原版本及剩余TLC；两笔只各付一次，最终无待结算资产，余额扣实际手续费后守恒 | 首次成功但派生布局丢失导致后续资产卡住 | P0 |
| `H32V2-10` | - [x] 旧旧节点开 Legacy 通道、新新节点开 V1 通道；分别强关含 offered/received 无原像 TLC 的承诺，在合约要求的到期条件前后提交回收 | 到期/承诺延迟条件未满足时拒绝，满足后按协议正确退款；付款不因无原像回收变Success | 动态偏移读错expiry或超时被提前放行 | P0 |
| `H32V2-11` | - [x] 两个 v0.10.1 节点建立 V2 通道并付款撤销前一承诺，仅惩罚方原地升级到 CURRENT_DEV；v0.10.1 对端回滚 store 广播已撤销承诺（预计 5–15 分钟）；同文件双方 CURRENT_DEV 直接惩罚对照保持 | 惩罚方升级后保留原通道 ID、funding 与内置监控撤销证据，无需重建监控；对端已撤销的 58 字节承诺上链后被 CURRENT_DEV 惩罚交易消费确认，惩罚方实收金额符合账本扣除实际链费且通道 Closed 无待结算标志，不记作普通 TLC 付款 | 节点从 v0.10.1 原地升级到 CURRENT_DEV 后丢失既有撤销证据，导致已撤销承诺逃过内置监控惩罚 | P1 |
| `H32V2-12` | - [x] 两个支持特性的新节点建立V1通道，向独立监控注册`channel_features="0x1"`并确认RPC成功；监控持久化后单独重启，强关含两笔已承诺TLC的通道并沿派生cell逐笔结算 | 重启后无需重新注册；承诺args为58字节，两笔已确认结算条目均按97字节布局、完整hash核对，链上收款和付款结果正确 | 旧字段断言失效；注册成功却丢失位图、重启后降级或派生结算错版 | P0 |
| `H32V2-13` | - [x] 同通道两笔TLC前20字节相同但完整hash不同，仅一笔在非零解锁索引被结算；沿派生cell继续扫描并重启；另以未消费被监控outpoint的同前缀交易及不匹配快照作负对照 | 只更新精确证据指向的TLC；另一笔跨索引变化、派生扫描与重启仍待处理，直至自身兑现或超时；无关交易/快照不改变状态，无效原像不成为可用原像 | 前缀碰撞或错误快照污染付款状态 | P0 |
| `H32V2-14` | - [x] 两个旧节点预建 Legacy 通道并保留原状态供升级后本端继续处理；付款尚未到期且无重试机会，Legacy对端以仅前缀有效原像完成该付款精确TLC的已确认消费，本端取得证据并核对 | 到期前有界核对窗口内付款Failed、目标TLC移除；不返回成功原像，其他链上项结算后通道收尾；不宣称追回已付链上资金；待确认：旧库恢复夹具能否保留通道身份与待处理TLC | 发起端无限保持Inflight，或用新旧节点新建通道代替存量 Legacy | P0 |
| `H32V2-15` | - [x] 旧旧节点预建并保留下游 Legacy 通道，升级后 A 经诚实中继 B 向 C 付款；下游 Legacy 对端以仅前缀有效原像确认消费精确TLC，尚未到期、上游可通信且A无重试机会 | B在到期前向原上游TLC传播失败并移除相应入站/出站项，A最终Failed；B不缓存或传播错误原像为成功，不宣称追回已付链上资金；待确认：旧库恢复夹具能否保留下游通道 | 中继资金继续被上游锁定，或用新旧节点新建通道代替存量 Legacy | P0 |
| `H32V2-16` | - [x] 旧旧节点预建的存量 Legacy 通道在升级后进入链上关闭核对，received TLC仍未收尾且其他结算条件满足；监控持有该TLC身份准确、已确认的仅前缀匹配而完整hash错误原像消费证据 | received TLC按失败消费收尾且不fulfill；其他received TLC不受影响；待确认：旧库恢复夹具能否保留通道和监控身份 | 接收侧被遗漏或错误公开原像，或用新旧节点新建通道代替存量 Legacy | P1 |
| `H32V2-17` | - [x] 旧旧节点预建并保留 Legacy 通道；分别仅有旧prefix记录且无原像/坏原像/完整hash正确原像、Exact身份或算法不符、仅本地已知原像；另设Exact无原像TLC做到期前后对照 | 弱证据不触发本次新增的立即失败；旧记录完整hash正确的目标成功、同前缀其他目标不被成功或失败处理；Exact无原像offered TLC继续遵守到期条件；待确认：涉及新版节点处理的分支如何恢复原通道数据 | 为消除悬挂而误杀未被精确消费的TLC，或用新旧节点新建通道代替存量 Legacy | P0 |
| `H32V2-18` | - [x] 旧旧节点预建并保留 Legacy 通道；异常原像花费已确认且付款无重试机会，分别在失败通知完成前和处理完成后重启升级后的本端，再重复扫描同一花费；保留无关未结算TLC | 恢复后完成原TLC失败通知和移除、付款最终Failed；已处理目标不重复计账或重新挂起，无关TLC保持自身状态；待确认：旧库恢复夹具能否保留通道和通知状态 | 崩溃丢失失败通知、重复计账或误结算其他TLC，或用新旧节点新建通道代替存量 Legacy | P1 |
| `H32V2-19` | - [x] Legacy/V1分别经普通、外部注资、接收开通路径检查预留边界，覆盖短/长shutdown lock和CKB/UDT；充足预留分别强关结算0、1、多笔已承诺TLC | 按真实cell占用与交易长度计算；短锁CKB自动预留Legacy/V1分别99/100 CKB；扣占用后的预留恰好两倍承诺费通过该费用校验、少1 Shannon失败；充足时真实结算确认，V1每TLC witness增加12字节，锁参数等差异另计 | 预留仍按57字节或漏算每TLC新增12字节 | P1 |
| `H32V2-20` | - [x] 双方声明完整 hash 特性，接收方使用默认配置、短 shutdown lock 和充足 CKB，收到满足自动接受阈值的 V1 请求；再以显式自动出资 0 的新接收方作对照 | 默认自动出资 100 CKB，V1 通道双方达到 ChannelReady 且保持 V1 布局；链上支出按实际出资与矿工费核对；显式 0 时请求保持待接受，手动接受后可用 | 默认出资不足、零配置未禁用自动接受，或把缺失完整 hash 特性的 Legacy 请求误作可接受 | P0 |
| `H32V2-21` | - [x] 原进程持续运行中确认type-id合约升级；升级后仅以旧旧组合新开 Legacy、以新新组合新开 V1，分别覆盖普通/外部注资，通道就绪后强关并链上结算 | funding确认且双方ChannelReady；旧旧保持Legacy、新新采用V1；承诺与settle均确认，settle实际执行升级后代码且资金到账，节点全程不重启；新旧组合的新开通道拒绝由02/34验证 | 仅开通或合作关闭成功却没有执行新版commitment-lock，或将新旧新开失败误判为升级回归 | P0 |
| `H32V2-22` | - [ ] 保留升级前Legacy通道已签名但尚未广播的原承诺，节点不停机升级合约后分别由本端/对端正常强关；覆盖无TLC对照及至少两笔已承诺未完成TLC的有效原像/到期退款、CKB/xUDT，以升级后新建V1作对照 | 原承诺经兼容依赖解析广播确认且未被换成新签承诺；后续settle实际执行新代码，多笔TLC沿派生cell逐次结算且全部资金正确到账；内置Watchtower本端最终Closed并清除结算等待，无需重启 | 原承诺依赖失活、升级后强关失败或链上结束而节点仍等待 | P0 |
| `H32V2-23` | - [ ] Legacy至少两笔TLC先在旧合约结算一笔，保留派生cell，节点不停机升级合约，再以有效原像或到期退款处理剩余项；覆盖CKB/xUDT并用升级后新建V1连续结算作对照 | 同一派生outpoint被新代码正确消费，Legacy/V1各自保持布局，剩余收款/退款准确且无重复或遗留应结算cell | 仅原始承诺兼容但中间结算状态不兼容 | P0 |
| `H32V2-24` | - [x] Legacy/V1通道尚无撤销记录，远端仍持有效的空TLC快照S0，pending S1已有TLC；在首次RAA前广播S0并由监控回收 | 延迟条件满足后按原承诺witness hash选中S0，保留有效空TLC清单并实际确认余额结算、资金到账；不误选S1、不等待S1到期、不因空清单跳过提款 | 正确空快照被当成不存在，双方本金卡住 | P0 |
| `H32V2-25` | - [x] 旧旧节点开 Legacy 通道、新新节点开 V1 通道；承诺仍含未逐笔解锁 TLC，在最终余额 sweep 所需条件已满足后一次消费最后承诺 cell，随后核对付款及上下游状态 | 最后一格cell被消费时，仍未逐笔解锁的TLC必须形成精确无原像消费证据；按实际发生的路径判定（逐笔索引unlock会收缩清单，0xfe/0xff余额sweep保留清单并一次消费），但两笔TLC都要在各自应失败的时间条件满足后收尾，不得悬挂；上游失败传播、通道关闭，且不把sweep标作付款成功 | 最后cell已花费但未逐条unlock的TLC继续悬挂 | P1 |
| `H32V2-26` | - [ ] Legacy承诺在旧合约下已上链且首次settle尚未发生，节点持续运行中升级合约再结算；覆盖本端/远端承诺、CKB/xUDT、有效原像及到期退款，并以升级后新建V1作对照 | 首次及后续settle引用升级后的live代码并确认，布局保持原版本、金额正确，无遗留应结算cell且全程不重启 | 只测升级后广播或中间派生状态，遗漏已上链原始承诺升级窗口 | P0 |
| `H32V2-27` | - [x] 旧旧节点在升级前建立 Legacy 通道；不停机升级合约后，在该存量通道及升级后旧旧新建 Legacy、新新新建 V1 通道完成待处理付款，再由任一方合作关闭，覆盖CKB/xUDT | 合作关闭确认且funding已花费，双方收款与余额扣费一致、原进程最终Closed；不以新旧节点新建 Legacy；此项为相邻回归，不算执行新版commitment-lock证据 | 遗漏原有通道合作关闭，或把关闭状态当链上到账/合约执行 | P0 |
| `H32V2-28` | - [x] CURRENT_DEV 付款方发显式足量 final_expiry_delta 的两片持单，经直达 v0.10.1 收方的 V2 边，以及经 v0.10.1 桥节点到同一收方的 V2→存量 Legacy（v0.9.1 升级至 v0.10.1）路径抵达；两片均已提交后才结单（预计 4–10 分钟） | 结单前无原像；两个不同入边各有一片、合计足额。结单后 Success/Paid、原像正确，两路逐方余额只变一次，中继差额等于费用；事后从原 funding 强关的两笔已确认承诺分别验出 58 字节全哈希和 57 字节 Legacy 布局 | 假混合路由，或少一片、多扣一片仍报成功 | P0 |
| `H32V2-29` | - [x] 同一 CURRENT_DEV + v0.10.1 混合拓扑另付一笔显式足量 final_expiry_delta 的两片持单；隔离 v0.10.1 桥节点，强关并确认直连 V2 分片，收方凭原像领取；另一条入边是同一笔款的原 Legacy（预计 8–20 分钟，开始前核对扣裕量后的到期窗口） | 标准配置无条件等待：原像可得前不成功；从直连原承诺的已确认消费验出全 hash 分片和正确原像后 CURRENT_DEV 付款方 Success 且原像匹配，Legacy 片仍锁定、未多付。到期前恢复桥节点后，另一片按原金额正好到账一次、发票 Paid；直连按链上净额扣链费、桥路按通道余额与中继费对账，收尾强关 B–R 原 funding 验出 57 字节 Legacy 布局 | 把付款成功误当第二片到账、因环境变量门控跳过核对，或第二片并非真实 Legacy 布局 | P0 |
| `H32V2-30` | - [x] 至少三跳链路混用 V1/Legacy（上游 V1→下游 Legacy 及反向）；付款未到期且发起端无重试机会，下游 Legacy 对端以仅前缀有效原像完成该跳精确 TLC 的已确认消费 | 中继按下游通道版本识别精确身份，在到期前跨版本向上游传播失败；各跳通道保持可用、余额不被错误扣减；发起端最终 Failed 且不获得成功原像 | 跨版本长链路中继悬挂或把错误原像当成功传播 | P0 |
| `H32V2-31` | - [x] 同一 payment_hash 的分片分属 V1 与 Legacy 通道；Legacy 片被仅前缀匹配的坏原像链上消费，同付款的另一 V1 片为已承诺未结算 TLC，另有既未兑现也未到期的分片作对照 | Legacy 片按失败处理且不写入可用原像；同一坏原像不能消费 V1 片（完整 32 字节不匹配、原 cell 仍 live、无收款）；未到期且无精确证据的分片继续等待，不被该证据失败或成功处理。不可达组合已排除：同一 hash 既在 V1 被完整原像兑现、又在 Legacy 被前缀原像消费需要 160 位第二原像，不列为预期。待确认：MPP 是否允许部分成功及付款整体终态 | 混合布局下精确身份/弱证据判定串通道，或一片证据误杀/误完成其他分片 | P1 |
| `H32V2-32` | - [x] CURRENT_DEV 付款方经 CURRENT_DEV 第一中继的两条新 V2 边到 v0.10.1 第二中继，再经由 v0.9.1 升级至 v0.10.1 的末跳 Legacy 原通道到 v0.10.1 收方；发显式足量 final_expiry_delta 持单（只发一次、无重试），三跳均锁定同一笔原款，末跳强关后以正确完整原像领取（预计 8–20 分钟） | 标准配置无条件等待：由 v0.10.1 第二中继完成末跳 Legacy 链上对账，独立核对 57/85 字节消费、完整 32 字节 hash 与收方实收；未到期即把同一原像传至 CURRENT_DEV 付款方并 Success，存续两跳四侧余额精确按已承诺金额及费用只结一次、在途归零，且经存续两跳新发探针付款成功 | 换成全 V2 路、仅验余额方向掩盖金额错误，或跳过上游传播与存续可用性验证 | P0 |
| `H32V2-33` | - [x] 新节点通过外部资金开通 RPC 向缺少 `CHANNEL_V2` 的对端发起，或新节点自身不声明 `CHANNEL_V2` 而向支持它的对端发起 | RPC 拒绝且不返回可签名的 funding 交易；本端无新增待开通记录/通道，链上无新增该请求的 funding 消费或广播 | 外部资金路径绕过准入，或拒绝后留下可被提交的资金交易 | P0 |
| `H32V2-34` | - [x] 缺少 `CHANNEL_V2` 的旧节点向新节点发送入站 OpenChannel；再由支持该特性的对端向自身关闭该特性的新节点发送同类请求，分别观察接收方记录与发起方通道状态 | 两种缺失方向均被接收方新节点拒绝；接收方不新增待接受记录/通道，也不触发自动接受或 funding 广播；新节点向发起方发送含 `CHANNEL_V2` 不兼容原因的 TxAbort，发起方离开 NegotiatingFunding、记录失败终态和原因 | 入站缺特性时绕过准入，或接收方只写日志、让发起方无限等待 ChannelReady | P0 |
| `H32V2-35` | - [ ] 新节点在待接受集合已有一个历史 Legacy 请求时，对其原 temporary_channel_id 调用 accept_channel | accept 被拒，原 pending 记录不被删除，不建立通道或广播 funding 交易；该历史请求如何构造见树中的夹具待办 | 已保存的弱布局请求绕过新准入，或拒绝前删除记录造成状态丢失 | P1 |
| `H32V2-36` | - [x] 双方声明 `CHANNEL_V2`，支持该特性的对端向新节点发送入站 OpenChannel，关闭自动接受后由新节点手动 accept 并保留一笔待结算 TLC | 原请求被接受并达到 ChannelReady，承诺 args 为 58 字节且 TLC 条目为 97 字节；强关后该 TLC 链上结算及付款成功 | 拒绝策略误伤合法入站开通，或手动接受丢失 V2 布局 | P0 |
| `H32V2-37` | - [x] 对同一已认证node_id和channel_id已有有效V1监控记录时，发送结构完整但`channel_features="0x2"`的`create_watch_channel`请求，再触发原记录真实链上结算 | RPC拒绝未知位，原监控记录保持V1布局并继续正确结算，不被覆盖或新建错误版本记录 | 未知位被当成Legacy/V1接受，或拒绝前覆盖既有监控数据 | P1 |
| `H32V2-39` | - [x] 两个`v0.9.1`节点先建立真实Legacy通道；该tag客户端省略`channel_features`注册，另用持有旧通道密钥/快照及相同认证node_id的直接RPC客户端显式送`"0x0"`注册，分别确认成功；监控单独重启后，对各通道两笔已承诺TLC依次作首笔和派生cell结算 | 两种注册输入均持久保留Legacy；重启不重新注册，承诺args为57字节，两笔已确认结算条目均按85字节布局，链上收款和付款结果正确 | 省略字段默认值或显式零位图处理错误，使存量Legacy资金无法连续结算 | P0 |
<!-- TEST-CASES-END -->

## 合并后的范围约束

- 升级21/22/23/26/27共用硬前提：先建立真实旧部署状态，再在同一type-id上确认代码替换；节点全程原进程运行、不清库、不换二进制。PID之外保留启动时间与连续存活，依赖刷新不得用重启掩盖。允许哪些在线刷新操作仍待决定，不降低不重启要求。
- 实际合约验收必须消费commitment cell，不用funding确认、创建承诺输出或合作关闭替代。21/22/23/26使用CKB与xUDT；21兼顾无TLC/有效原像/到期退款，含TLC时保留已承诺未完成项。升级前仅创建Legacy样本；V1对照仅在新版代码生效后创建，绝不要求旧合约执行V1。
- 本仓库的 UDT 资产统一为 xUDT，xUDT 用例计入资产覆盖；一般费用用例 19 仍覆盖 UDT 容量。
- 03与24产品期望明确，pending指场景可达性/夹具，不是将正确版本或S0余额回收变成可选结果。暂不执行的既有反馈继续有效；普通撤销路径不替代首次RAA前S0。
- 11先核对已有SETTLE-16映射的具体版本/资产范围；只补必要差异，不重复实现或宣称该旧映射自动覆盖H32V2-11。11 现收窄为两个 58 字节 V2 布局撤销惩罚场景（不再覆盖已移除的 Legacy 57 字节撤销）：一是 `v0.10.1` 建 V2 通道并撤销旧承诺后，仅惩罚方原地升级到 `CURRENT_DEV` 对回滚的 `v0.10.1` 对端完成链上惩罚（按精确链费方程核对实收净额）；二是双方 `CURRENT_DEV` 直接建立 V2 通道并完成撤销惩罚。
- 优先级保留v1核心门槛：10超时与20默认自动接受恢复P0。05已确认须迁移，待开通请求重启后的处理结果仍待决定；不将迁移失败当成功。25最终sweep的角色/时序已按建议口径确认：最后一格cell被消费时剩余TLC必须形成精确无原像证据、不得悬挂；最后一格由逐笔索引unlock还是0xfe/0xff余额sweep消费属实现选择，不作为产品预期。

## 测试落地边界

- 优先沿用 SharedFiberTest 和既有 commitment witness 工具；用例自行建通道，强关后不复用已破坏状态。原库升级/重启按需要使用独立生命周期。
- 既有 compatibility 下的通道、持久化、独立监控、派生资产、旧库与真实合约升级测试原位复用；当前映射、独立覆盖判断与实际执行分开记录在迁移报告。既有暂停、夹具删除和待确认决定继续有效；映射迁移不自动补全旧测试缺失的资产、版本和时序矩阵。
- 合约原生 Rust 测试提供设计依据；不向本 Python 仓库添加 Rust 文件或 Python 调 cargo 包装。异常交易可在现有 Python CKB 接口上构造，是否具备完整签名/对端输入能力需在 G1 明确。
- 自动化阶段先最小确定性 witness/断言测试，再选单条已确认的 devnet；运行前固定真实 fnn/合约身份、端口、数据目录与 Python 环境。框架 CURRENT_DEV 默认路径不代表它必然就是本次 head。
- 对抗对端（本轮新增夹具）：`gpBlockchain/fiber` 的 p2p-tap debug RPC 已并入 head `8b95af3`（本地分支 `p2p-tap-full-payment-hash`：合并 `869b4469` + 仅测试用 preimage 钩子 `c857ad39`），产物 `download/fiber/attack-full-payment-hash/fnn`，来源与 SHA-256 见同目录 `provenance.env`；`FIBER_TEST_DISABLE_FULL_HASH_FEATURE=1` 时协商 Legacy，`FIBER_TEST_ALLOW_FULL_HASH_MISMATCH=1` 时该对端的 watchtower 也会构造 V1 全哈希不匹配结算。诚实路径不变（`event_handler` 传 `force=false`），`framework/test_fiber.py` 只新增该二进制入口与按节点注入环境变量。
- 已在本机 devnet 实际执行的用例：11（Legacy 旧证据方向 `test_legacy_revoked_commitment_is_punished_by_head_watchtower` 与 V1 方向 `test_v1_revoked_commitment_is_punished_by_head_watchtower`，本地日志 `report/h32v2-runs/revoked-commitment-11.log`，未随仓库提交，2 passed in 1250.82s）、21（`test_full_hash_channels.py::test_upgrade_then_settle_committed_tlc_with_new_code`，666.16s）、19（`test_commitment_fee_boundary_is_version_aware`、`test_xudt_witness_width_and_settlement_are_versioned`，后者的 CKB witness 宽度断言在内）、28（`test_full_hash_mixed_mpp.py::test_mixed_version_mpp_completes_offchain`，80.79s）。**其余新增/合并的用例仍未执行 devnet**：attack-fnn 批次（07/14/15/16/17/18）、时间跳跃批次（10/25/17 的精确身份等）、03、09/12/13 的 xUDT 与多笔矩阵、22/23/24/26/27 的新增 xUDT 变体、29~31。任何"已映射"都不等于执行通过，未执行项按未验证处理。
- 2026-10-14 PR #110 定向维护记录（独立于上面的历史快照）：H32V2-28/29 改用旧旧节点预建 Legacy 桥接通道、保留原库升级参与节点、再新建 V1 直连的可达拓扑；保留原付款及链上断言。当前本机 `v0.9.1 (9a561b3)` → `v0.10.0-rc1 (2ba4b25)` 上，28 单条聚焦测试 `1 passed in 100.32s`，29 单条聚焦测试 `1 passed in 95.77s`；因此上段“29～31 未执行”仅是此前快照，当前仍未执行的是 30/31。独立代码复核对 28/29 均判为 partial：28 未直接观察仅收到一片时的窗口；29 只验证 V1 片链上结算，Legacy 片后续终态及反向 Legacy 链上结算未覆盖。映射与单次通过不等于整行全部分支完成。
- 本轮验证命令：`python3 scripts/check_test_map.py`（已入库评审文件中 31 行用例、31 行有映射；退出码 1 由既有 `PMP-01..05` 与 `SETTLE-01` 孤儿映射导致，两者都引用未随本仓库提交的其他评审文档）与 `venv/bin/python -m pytest test_cases/fiber/devnet/compatibility/ --collect-only -q`（退出 0，49 项）。v2结构检查调用已安装skill中的 `check_test_design.py --root <本仓库> --review reviews/full-payment-hash-settlement-v2.md --json`。无 `--require-complete`，本轮不是全量自动化门禁。

## 历史 B 设计复核与未决事项

此前v2的B结论仅针对合并前25行，不沿用作本次设计通过。合并版已完成一次独立B复核和一次定向修订复核（isolation_unverified）；补回22的多笔连续结算和16的Legacy关闭核对前提，两项均已解决。仅设计复核，不是G2或实施批准。该复核结论只保留在本地分析目录，不随本仓库提交。原始PR和源码证据仍复用固定版本；本轮没有重新查询PR、CI或运行节点。

1. 原 27 行、15条Spec和升级共用矩阵沿用已确认版本；本轮新增的 28～31（混合版本 MPP/长链路）已按 G1 展示并获人工确认，随后进入自动化，设计独立于原B复核，ID与产品预期保持不变，确认不等于测试通过。H32V2-08（非法布局拒绝）已按"只保留 Python 集成测试场景"移出本评审，改由 fiber-scripts Rust 合约测试负责。
2. 旧库采用直接读取还是迁移；支持旧库最终恢复付款/结算的预期不放宽。
3. 03 仍无映射（缺版本观测点，且断连会清理待接受记录）；24 与异常原像输入已用新建对抗对端实现；读 watchtower 持久 preimage/settlement store 的观测点仍缺，重签仍不可行（Python 不能为 commitment lock 重签）。
4. 允许的不重启在线依赖刷新。（25最终sweep的角色/时序已确认，见上节。）

安装的v2检查器未扫描本仓库test_cases，结构诊断不当作映射覆盖；项目检查器继续报告既有PMP孤儿映射。合并版验证与变更 diff 只在本地分析目录保留，不随本仓库提交；原v2报告属于旧快照，不作为合并版新鲜证据。
