# 被封禁通道对端停止图同步用例

## 导读

- **这个改动要做什么**：持有活跃通道的对端触发 gossip 封禁后仍会保持 P2P 连接（以保障既有通道与付款），但节点会丢弃该对端发来的全部 gossip 消息。本改动让节点在封禁期间不再选择该通道对端执行主动或被动图同步，并在触发封禁时立即中止其正在进行的主动/被动同步会话、释放同步名额给健康对端，解封后自动恢复同步资格。
- **行为变化**：改动前，已封禁的通道对端仍会长期占用主动或被动图同步槽位，同时其所有同步回包被直接丢弃，导致健康对端无法接管名额、图传播受阻或主动同步单轮卡死约 400 秒；改动后，封禁生效时立即释放同步槽位并改选健康对端恢复图同步，解封后该通道对端重新具备同步资格。改动适用于包含 [nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828) 之后、合入 [nervosnetwork/fiber#1926](https://github.com/nervosnetwork/fiber/pull/1926) 的节点部署。
- **最怕出什么问题**：
  - 通道对端被封禁后未释放被动同步槽位，健康出站对端无法接管，导致受测节点错过新节点/新通道公告；
  - 通道对端在封禁期内断连重连后仍被选为主动同步对端，挤占唯一主动同步槽位并阻塞健康对端完成同步；
  - 停止图同步时误断开通道对端或破坏既有通道的正常付款与余额守恒；
  - 封禁期满后该通道对端永久失去图同步资格，无法恢复同步新消息。
- **能测到什么**：在本地 CKB devnet 上使用未修改的 `release` 构型真实 `fnn`，通过公开配置（`gossip_policy`、主动/被动同步目标数）与公开 JSON-RPC（`open_channel`、`update_channel`、`send_payment`、`connect_peer`、`disconnect_peer`、`list_peers`、`list_channels`、`graph_nodes`、`graph_channels`），端到端验证：
  - 被动同步满槽场景下通道对端触发封禁后，立即释放槽位给健康出站对端并恢复图传播，同时既有通道保持连接、付款与双端余额守恒，解封后恢复同步；
  - 主动同步满槽场景下已封禁通道对端断连重连后不被选为主动同步对端，健康对端可立即完成同步，解封后该通道对端恢复主动同步资格。
- **测不到的**：
  - 正在进行中的 `ActiveGet` 会话中途收到封禁违规并中止同步 actor、以及未达封禁阈值时不中止主动同步（本地 devnet 主动同步通常在几十毫秒内完成，无公开同步屏障可在 `ActiveGet` 在途窗口稳定触发封禁；属纯内部 actor 状态迁移，已由上游单元测试 `test_ban_stops_active_syncing_and_frees_the_slot` 覆盖）；
  - 延迟重试 `UpdatePeerFilter` 期间对端恰好被封禁而不启动被动同步（依赖内部 `PeerFilterProcessor` 退出竞争与 500ms 内部重试窗口，无法通过公开接口稳定构造；已由上游单元测试 `test_filter_update_does_not_start_passive_syncing_with_banned_peer` 覆盖）。
- **新旧版本节点兼容性评估**：[nervosnetwork/fiber#1926](https://github.com/nervosnetwork/fiber/pull/1926) 仅调整本地内存中的同步对端筛选逻辑与本地同步会话中止行为，不改动 P2P 协议消息格式、RPC 契约、配置结构或持久化数据库 schema。新节点在封禁旧版通道对端时仅本地停止向其拉取/释放本地槽位，不发送未知消息，旧节点既不报错也不断连，通道与付款完全兼容；封禁期满后恢复发送既有标准同步请求，滚动升级无破坏性影响。

依据：[nervosnetwork/fiber#1867](https://github.com/nervosnetwork/fiber/issues/1867) · [nervosnetwork/fiber#1926](https://github.com/nervosnetwork/fiber/pull/1926)（`bd7dc6a7d2d198588d341fd2bece9d9f5f1bb5a0`）· [gossip.rs](https://github.com/nervosnetwork/fiber/blob/bd7dc6a7d2d198588d341fd2bece9d9f5f1bb5a0/crates/fiber-lib/src/fiber/gossip.rs) · [gossip_policy.rs](https://github.com/nervosnetwork/fiber/blob/bd7dc6a7d2d198588d341fd2bece9d9f5f1bb5a0/crates/fiber-lib/src/fiber/gossip_policy.rs) · [gossip/tests.rs](https://github.com/nervosnetwork/fiber/blob/bd7dc6a7d2d198588d341fd2bece9d9f5f1bb5a0/crates/fiber-lib/src/fiber/gossip/tests.rs)

## 需要你决定

无。

## 用例

在本地 CKB devnet（CKB `>= v0.209.0`）上使用正式 `release` 构型 `fnn` 与公开 JSON-RPC 执行。受测节点 `observer` 将主动同步目标数设为 `1`，通过配置 `gossip_policy`（`ban.threshold=50`、`inbound_channel_update={interval_ms: 60000, burst: 2}`）与通道对端 `banned_peer` 快速连续发送 6 次公开通道 `update_channel` 触发真实封禁；健康对端 `healthy_peer` 与 `banned_peer` 相互隔离，仅通过各自挂载的探针节点公告验证实际图同步归属。单条用例预计耗时约 60–90 秒（含开通道确认与等待 25–35 秒封禁期满）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `BGPS-01` | - [x] `observer` 配置主动/出站被动同步目标数均为 `1` 与短封禁窗口（`25s`），先出站连 `banned_peer` 并开 500 CKB 公开通道完成同步以占满被动槽位，再出站连隔离的 `healthy_peer`（确认封禁前 `healthy_peer` 侧探针不会同步到 `observer`）；随后由 `banned_peer` 突发发送 6 次 `update_channel` 触发封禁，在封禁期内挂载 `healthy_peer` 新探针与 `banned_peer` 探针并从 `observer` 向 `banned_peer` 发起 10 CKB 付款，最后等待封禁期满并再次从 `banned_peer` 侧引入新探针。 | 封禁期内：① `observer` 与 `banned_peer` 双方保持连接且通道持续 `ChannelReady`，10 CKB 付款成功且双方余额精确守恒（`-10 CKB / +10 CKB`、无残留挂起 TLC）；② `observer` 立即将被动同步槽位切换给 `healthy_peer`，封禁前后的两个 `healthy_peer` 侧探针均在封禁期内同步到 `observer` 的 `graph_nodes`；③ `banned_peer` 侧封禁期内新探针不会进入 `observer` 图视图。封禁期满后：`observer` 自动恢复与 `banned_peer` 同步，先后收录封禁期间积压的探针及解封后新增探针。 | 已封禁通道对端继续霸占被动同步槽位导致健康对端无法接管、封禁时误断通道连接或破坏付款、或解封后无法恢复图同步。 | P0 |
| `BGPS-02` | - [x] `observer` 配置主动同步目标数为 `1`、出站被动同步目标数为 `0` 与 `35s` 封禁窗口，由 `banned_peer` 连入 `observer` 并开 500 CKB 公开通道后突发 6 次 `update_channel` 触发封禁；封禁生效后 `observer` 与 `banned_peer` 断连并重连，等待 3 个维护周期后再出站连入已收录隔离探针的 `healthy_peer`；最后断开 `healthy_peer` 并等待封禁期满。 | ① 封禁生效后 `banned_peer` 未被断开且末次超限费率未进入 `observer` 图视图；② 断连重连后 `banned_peer` 不被选为主动同步对端，`observer` 接入 `healthy_peer` 后在封禁期内立即收录 `healthy_peer` 及其探针节点，同时不收录 `banned_peer` 侧探针且双方通道保持 `ChannelReady`；③ 断开 `healthy_peer` 且封禁期满后，`observer` 重新选择 `banned_peer` 主动同步并收录其侧探针节点。 | 已封禁通道对端在重连后仍被选为主动同步对端，因回包全量丢弃而卡死唯一主动同步槽位约 400 秒并阻塞健康对端同步。 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 被封禁通道对端的图同步行为
  - 被动同步槽位释放与健康对端接管
    - 满槽被动同步中触发封禁，释放槽位由健康出站对端接管，同时保持通道连接与付款可用，解封后恢复同步：BGPS-01 [primary] -> SPEC-01, SPEC-02, SPEC-03
    - 延迟 `UpdatePeerFilter` 重试期间对端被封禁不启动被动同步：[not_applicable] — 纯内部 actor 退出竞争与 500ms 延迟重试窗口，公开接口无法稳定构造；按 `nervosnetwork/fiber-py-integration-test#172` 核查已由上游单元测试 `test_filter_update_does_not_start_passive_syncing_with_banned_peer` 覆盖，无需暴露新用户接口或追加上游单测
  - 主动同步对端排除与恢复
    - 已封禁通道对端断连重连后不被选为主动同步对端，健康对端立即完成同步，解封后恢复主动同步资格：BGPS-02 [primary] -> SPEC-01, SPEC-02, SPEC-03
    - `ActiveGet` 进行中触发封禁立即中止同步 actor，以及未达封禁阈值时不中止同步：[not_applicable] — 本地 devnet 主动同步在数十毫秒内完成，无公开屏障可在 `ActiveGet` 在途窗口稳定注入封禁；按 `nervosnetwork/fiber-py-integration-test#172` 核查已由上游单元测试 `test_ban_stops_active_syncing_and_frees_the_slot` 覆盖，无需暴露新用户接口或追加上游单测
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：已封禁通道对端在封禁期内不参与主动/被动图同步并立即释放已有同步槽位
- Condition: 节点与对端存在活跃通道，对端累计 gossip 违规达到 `gossip_policy.ban.threshold` 进入封禁期（`now < banned_until_ms`），且存在其他健康对端等待同步槽位。
- Expected: 节点立即停止与该被封禁通道对端的主动或被动同步并释放其占用的同步槽位，触发新一轮对端选择，在封禁期内将其排除在主动同步、出站被动同步及双向被动同步候选之外，由健康对端接管槽位并继续接收新图消息，同时继续丢弃该被封禁对端的 gossip 消息。
- Observable: `observer` 的 `graph_nodes` 在封禁期内及时收录隔离健康对端侧探针节点且不收录被封禁对端侧新探针；封禁前通过同机制先证实健康对端侧探针未同步，证明槽位确实由封禁触发释放。
- Basis: [nervosnetwork/fiber#1867](https://github.com/nervosnetwork/fiber/issues/1867) · [nervosnetwork/fiber#1926](https://github.com/nervosnetwork/fiber/pull/1926)（`gossip.rs` `stop_syncing_with_banned_peer`、`peers_to_start_active_syncing`、`new_outbound_peers_to_start_passive_syncing`、`peers_to_start_mutual_passive_syncing`）
- Source: explicit
- Testing: required

### SPEC-02：封禁及停止图同步不中断既有活跃通道的连接与付款能力
- Condition: 已封禁对端与本节点持有至少一条 `ChannelReady` 活跃通道。
- Expected: 触发 gossip 封禁及释放同步槽位时，节点不主动断开与该对端的 P2P 连接，既有通道在双端均维持 `ChannelReady` 且可正常完成付款并保持余额精确守恒。
- Observable: 双方 `list_peers` 均包含对方公钥；双方 `list_channels` 显示通道处于 `ChannelReady` 且 `enabled=true`；封禁期内发起 10 CKB 付款返回 `Success` 且双方 `local_balance` / `remote_balance` 精确变化 `±10 CKB`、`pending_tlcs` 为空。
- Basis: [nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828) · [nervosnetwork/fiber#1926](https://github.com/nervosnetwork/fiber/pull/1926)（`should_disconnect_for_ban` 与 `stop_syncing_with_banned_peer`）
- Source: explicit
- Testing: required

### SPEC-03：封禁期满后通道对端自动恢复图同步资格
- Condition: 被封禁的通道对端持续保持连接，时间超过 `gossip_policy.ban.duration_ms` 且经过维护周期。
- Expected: `is_banned` 返回 `false` 且过期封禁记录被清理，该通道对端重新进入主动/被动同步候选并恢复向本节点同步封禁期间积压及解封后新增的图消息。
- Observable: 封禁期满后，`observer` 的 `graph_nodes` 收录仅挂载于 `banned_peer` 侧的封禁期探针及解封后新增探针。
- Basis: [nervosnetwork/fiber#1867](https://github.com/nervosnetwork/fiber/issues/1867) · [nervosnetwork/fiber#1926](https://github.com/nervosnetwork/fiber/pull/1926)（`GossipBanTracker::is_banned` 与 `TickNetworkMaintenance`）
- Source: explicit
- Testing: required

## 验证设计

- 独立预期：以独立启动的探针节点实际公钥（直接来自探针自身 `node_info()`）、付款金额 `10 CKB` 与开通道余额守恒关系作为独立真值，不依赖受测节点私有状态或单测 mock。
- 实际入口与观察：全部通过 `FiberTest` 启动真实 `release` 构型 `fnn` 与本地 CKB devnet（`v0.210.0`），使用 `dev_config_3.yml.j2` 原生透传 `fiber_gossip_policy` 及主/被动目标数，所有建连、开通道、更新费率、断连重连、付款与图观测均通过公开 JSON-RPC 完成，并对 `observer` 与 `banned_peer` / `healthy_peer` 执行双端独立断言。为规避 `tentacle 0.7.8` 下 Linux `TIME_WAIT` 端口复用冲突，测试类按方法单调递增 P2P/RPC 端口段。
- 证明边界：测试直接运行于真实 `fnn` 进程与真实 CKB devnet，并通过反事实对照（合入 `nervosnetwork/fiber#1926` 前的父提交 `6867d81` 必败、`nervosnetwork/fiber#1926` HEAD `bd7dc6a7` 必过）证明断言能真实捕获原缺陷。用例位于 `test_cases/fiber/devnet/graph_channels/test_banned_channel_peer_gossip_sync.py`（所属 `graph_channels` 目录已纳入 `Makefile` 与 `.github/workflows/fiber.yml`）。
