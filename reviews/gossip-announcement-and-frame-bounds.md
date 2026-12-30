# Gossip 公告大小上限与出站同步分帧用例

## 导读

- **这个改动要做什么**：为 Fiber 网络的 gossip 广播公告与出站同步帧建立两条上限——单条节点公告与公开通道公告（含外层 `BroadcastMessage` 4 字节 union 标签的完整 Molecule 编码）不超过 `4 KiB`（公开通道的 UDT 类型脚本在开通道与接受通道时限制在 `3 KiB` 以内，私有通道不受此限），同时把被动推送、主动拉取与依赖查询三类出站回复按编码字节数控制在 `64 KiB`（并受对端/全局出站突发配置与 `130 KiB` 协议单帧上限钳制）以内，防止大公告或大批量回复撑爆单帧上限与突发预算而导致图同步失败或卡死。
- **行为变化**：
  - 改动前（`v0.10.1`）：公开通道未限制 `udt_type_script` 字节长度；本节点配置过多广播地址或 UDT 白名单时仍会签发并传播超过 `4 KiB` 的节点公告；主动拉取与被动推送仅按条数（最多 `100` / `1000` 条）打包，多条接近 `4 KiB` 的合法公告合包超过 `130 KiB` 协议单帧上限或 `100 KiB` 默认对端突发时，会导致发送失败、断连或同步卡死。
  - 改动后（`v0.11.0-rc3`，合入 [nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853) `eaa8468a`）：
    1. **公开通道 UDT 脚本上限**：公开通道在普通发起、外部出资发起与接收校验（含手动 `accept_channel`）统一拒绝 Molecule 编码 `> 3072 B` 的 UDT 类型脚本（`<= 3072 B` 放行），私有通道在 `3072 B` 两侧均放行；旧版 `v0.10.1` 发起超限公开 UDT 通道时，新版接收端拒绝并回发 `TxAbort`。
    2. **本节点公告上限**：当本节点配置导致外层 `BroadcastMessage::NodeAnnouncement` 编码 `> 4096 B`（如 `4097 B`）时，节点仍可启动且 `node_info` 正常响应，但记录含 `encoded_len` 的错误日志并放弃发布自身公告（`<= 4096 B` 正常发布并传播）。
    3. **滚动升级与旧库兼容**：
       - **主动同步收到超限旧节点公告**：无惩罚跳过合法签名超限历史 `NodeAnnouncement`、推进游标（含末条记录）直至完成同步，不封禁不断开旧版中继；
       - **主动同步收到超限旧公开通道公告**：与节点公告不同，超 `4 KiB` 的 `ChannelAnnouncement` 不享受豁免，直接按非法广播消息拒收并封禁断开旧版对端；
       - **被动推送收到超限节点公告**：直接按非法广播消息拒收并触发封禁（无通道对端断连；有活跃通道对端不断连且付款守恒，同时在封禁期内丢弃其新 gossip）；
       - **存量旧库原地升级**：旧库保留历史超限节点公告，升级后发端在主动同步回复时自动过滤超限记录，仅向新旧对端发送合法记录。
    4. **出站同步分帧**：主动拉取与被动订阅推送均按编码字节上限（默认 `64 KiB`，并受 `gossip_policy.outbound_peer.burst_bytes` 与 `outbound_global.burst_bytes` 双向钳制）拆帧发送，且当自定义突发小于单条合法公告时仍保底发出单条合法公告帧。
- **最怕出什么问题**：
  - 公开通道 `3072 B` 合法上限或手动接受路径被误拒、私有 `3072/3073 B` UDT 通道被误拦，或 `v0.10.1` 发起超限公开通道时新版未回发 `TxAbort` 导致旧节点挂到资金超时；
  - 外层 `BroadcastMessage` `4096 B` 精确边界被误拦或 `4097 B` 仍对外发布；
  - 滚动升级中主动同步误封合法旧版中继、末条超限记录卡死游标、超 `4 KiB` 旧公开通道公告未被拦截，或旧库升级后历史超限记录仍被发给对端；
  - 超 `130 KiB` 合法公告集合在主动拉取或被动预装库存推送下未拆帧导致发送失败/断连、低自定义 `outbound_peer` / `outbound_global` 突发未生效而退化为超突发直发，或对 `v0.10.1` 漏同步。
- **能测到什么**：在真实 `ckb 0.210.0` Devnet 上使用未修改的 `release` 构型 `CURRENT_DEV`（`v0.11.0-rc3`）与 `V0101_DEV`（`v0.10.1`），通过两处向后兼容的最小模板扩展（`dev_config_3.yml.j2` 支持可选关闭 `announce_listening_addr` 与可选追加自定义 `udt_whitelist` 条目）、部署 `always_success` 自定义 UDT 并以显式足额容量铸造边界 UDT cell、公开 JSON-RPC、节点 `trace` 出站/拒收日志与 `migrate_stopped_store` 原地升级，端到端覆盖 `3072/3073 B` 公开/私有 UDT 通道（含外部出资与 `v0.10.1` 混跑手动接受）、`4096/4097 B` 本地节点公告边界、滚动升级主/被动分流与通道保活、旧库升级发端过滤、主动超 `130 KiB` 与低突发/单条保底分帧、真实 `v0.10.1` 超 `4 KiB` 通道公告拦截，以及被动超 `130 KiB` 与双突发批量拆帧。
- **测不到的（可测性边界、上游单测缺口跟进与上游已知限制分开登记）**：
  - **受工具边界或本批范围限制**：
    - 伪造无效签名超限节点公告、同主动同步页重复重放同一超限节点公告：需伪造原始 `GossipMessage` 帧，当前 `p2p-tap` 仅支持通道消息而不支持 gossip 帧构造；已由上游单元测试 `test_insert_rejects_oversized_announcements_before_queueing` 覆盖。
    - 未来时间戳超限节点公告保留 `MessageTooNew`（25 分而非 100 分封禁）：仓库 `ClusterClock`（`framework/cluster_clock.py`）支持自动发现本机/CI 构建的 `libfaketime`，但当前本机未安装该库且相关测试集中在 `fake_time/`；鉴于上游单元测试 `test_insert_rejects_oversized_announcements_before_queueing` 已覆盖该规则，本批暂列为范围决定项（见「需要你决定」）。
    - 依赖查询 `QueryBroadcastMessages` 15 条全局去重分片、超时立即 `break`、单对端并发槽位限制及 `1000` 次重复查询返回 `missing_queries`：需伪造孤儿 `ChannelUpdate`、超量重复查询帧或丢弃指定查询回包；已由上游单元测试 `test_query_result_bounds_repeated_queries_and_fits_honest_dependency_batch` 与 `test_spawn_query_tasks_deduplicates_globally_breaks_on_timeout_and_limits_peer` 覆盖。
    - 出站发送前 `> 130 KiB` 兜底拒发：`reserve_or_delay_outbound_message` 已由上游单元测试 `test_reserve_or_delay_rejects_oversized_gossip_frame` 覆盖。
  - **内部防御性守卫的上游补测待办（黑盒不可达，按 `AGENTS.md` 集成无法覆盖项跟进要求登记）**：
    - `TryBroadcastMessages` 尺寸过滤（`gossip.rs:4950`）、`verify_node_announcement`/`verify_channel_announcement` 持久化复核（`gossip.rs:4461,4619`）与 `send_message_to_session` 发送前 `> 130 KiB` 复核（`gossip.rs:4063`）均位于已受测前置入口之后的纯内部防御路径，黑盒层无法绕过前置入口单独到达；核查 PR #1853 测试文件后确认这三处尚无独立单元测试（已于 G1 经用户确认仅内部留痕，不另向上游 PR 催补）。
  - **PR #1853 上游已知限制（非本次漏测，用户可见影响如下）**：
    - 旧库连续积压达到 `400` 条（`>= 400`，满 `MAX_LEGACY_SKIP_PAGES = 4` 页 × 默认每页 `100` 条）历史超限记录时，发端会提前返回空页，导致主动同步提前结束并漏同步后续合法记录（PR 作者明确不引入迁移）；
    - 旧库若存在预升级的超 `4 KiB` 公开 UDT 通道公告及其依赖 `ChannelUpdate`，发端会跳过通道公告却返回该更新，导致新节点主动同步在缺少依赖处停留在 `Pending` 无法推进游标（作者说明真实链上 UDT 通道公告约 `525 B`，暂不做迁移）；
    - 当自定义出站突发 `< 64 KiB` 且单批 15 条依赖查询回包超突发时，响应端将装不下的公告记入 `missing_queries`，而当前无状态 `spawn_query_tasks` 不会重查缺失索引（仅保障默认 `100 KiB` 突发下 `15 × 4 KiB = 60 KiB < 64 KiB`）；
    - 被动同步单次订阅更新拆出多帧且**首帧直发后其余待排队帧累计字节**超过对端 `100 KiB` 延迟队列字节上限时，超出帧会被尽力背压丢弃并推进订阅游标（作者明确以主动同步为可靠游标路径）。
- **应用开发者 / 运维视角暗坑提示（非阻断观察）**：
  - 本节点配置 `announced_addrs` 或 `udt_whitelist` 导致 `NodeAnnouncement > 4096 B` 时，启动阶段不报错且 `node_info` 仍返回全量配置，仅记 `ERROR` 日志并静默不入全网 `graph_nodes`，运维排查成本高。
  - 滚动升级期间，旧版 `v0.10.1` 若通过被动推送转发合法签名的超 `4 KiB` 节点公告（而非主动拉取），会被新版立即按 `InvalidBroadcastMessage`（100 分）封禁并断开非通道连接。

依据：[nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853)（合并提交 `eaa8468a963134c68d129d31c35771f6da906d10`，已含于 `v0.11.0-rc3` `6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4`）· [nervosnetwork/acceptance-internal#1835](https://github.com/nervosnetwork/acceptance-internal/issues/1835) · [protocol.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-types/src/protocol.rs#L25-L35) · [fee.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/fee.rs#L235-L253) · [channel.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/channel.rs#L5097) · [network.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/network.rs#L7814-L7825) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L428-L681) · 8/8 用例均已实现映射并在本地实跑验证。

## 需要你决定

无（已于 G1 经用户确认：1. 按本批 8 条用例与 `dev_config_3.yml.j2` 两处向后兼容最小扩展推进，不扩展 `p2p-tap`、不引入 `libfaketime`；2. `GOSSIP-BND-03` 按当前行为断言，不另提上游建议；3. 4 项作者已明确的有意简化限制与 3 处纯内部深层兜底守卫仅内部留痕，不向上游 PR 催补单测）。

## 用例

公共约定：在本地 CKB `v0.210.0` Devnet 上运行正式 `release` 构型 `CURRENT_DEV`（`v0.11.0-rc3`）与 `V0101_DEV`（`v0.10.1`），全部经公开配置、公开 JSON-RPC、节点 `trace` 日志与 `migrate_stopped_store` 驱动，双端独立查询 `list_channels`、`list_peers`、`graph_nodes`、`graph_channels`、`node_info` 与发票状态。

- **最小向后兼容配置模板扩展（`source/fiber/dev_config_3.yml.j2`）**：
  1. 第 4 行 `announce_listening_addr` 支持可选模板变量 `fiber_announce_listening_addr`（默认保持 `true`，供 `GOSSIP-BND-06`/`08` 从首次启动即关闭 `dummy`、`seed`、`observer` 自公告，避免引入多余自身公告污染库存计数与 `after_cursor`）。
  2. 第 174 行 `ckb.udt_whitelist` 支持可选追加 `ckb_extra_udt_whitelist` 条目（默认不渲染，供 `GOSSIP-BND-01`/`02`/`07` 干净注入自定义 `ALWAYS_SUCCESS_UDT` 而不破坏现有 XUDT 测试）。
- **自定义 UDT 部署、白名单与显式容量铸造（`GOSSIP-BND-01`、`02`、`07`）**：
  - 部署仓库自带 `source/contract/always_success` 合约（记录部署交易 `out_point` 与 `code_hash`），经 `ckb_extra_udt_whitelist` 追加 `ALWAYS_SUCCESS_UDT`（`code_hash`、`hash_type`、`args: 0x.*`、`cell_deps: [{cell_dep: {out_point, dep_type: code}}]`、`auto_accept_amount` 按场景显式设定）。
  - 按 Molecule `Script = 53 + len(args)` 精确构造：`args = 3019 B → 3072 B`（上限）、`args = 3020 B → 3073 B`（上限 + 1）、`args = 4000 B → 4053 B`（对应外层 `BroadcastMessage::ChannelAnnouncement = 4487 B > 4096 B`）。
  - **显式容量铸造**：现有 `invoke_ckb_contract` 在大额输入分支把类型输出写死为 `500 CKB`，测试辅助函数直接构造并签名 CKB 交易输出目标 UDT cell，显式分配容量高于 `occupied_capacity` 下界（标准 secp256k1 锁下 `3019 / 3020 / 4000 B` 下界分别为 `3129 / 3130 / 4110 CKB`，实配取 `3500 / 3500 / 4500 CKB` 并找零），同时为通道双方额外准备充足纯 CKB（如各 `10_000 CKB`）覆盖默认 `commitment_fee_rate=1000` 下的通道预留容量与手续费。
- **精确 `BroadcastMessage::NodeAnnouncement` 编码与 `4096 / 4097 B` 构造（`GOSSIP-BND-03`～`06`、`08`）**：
  - 上限作用于含 4 字节 union 标签的外层 `BroadcastMessage::NodeAnnouncement`（`gossip.rs:458`）；`network.rs:11394` 会为每条 `announced_addrs` 补齐本节点 `/p2p/<peer_id>`，且默认模板广播监听地址。
  - 独立编写 Python Molecule 长度计算函数，严格计入对应版本的实际监听地址、已规范化 `/p2p` 广播地址、版本串、feature bytes 与 `udt_cfg_infos`，通过调整 `announced_addrs` 精确命中 `4096 B` 与 `4097 B`（或批量合法大公告每条外层约 `3891 B`），并用 `node_info.addresses` 与日志 `encoded_len` 双向核验。
- **主/被动隔离、槽位与配置重启**：
  - 纯主动同步场景在发端与收端双边设 `outbound_passive=0`（避免互订阅 `peers_to_start_mutual_passive_syncing`）并设 `FIBER_MIN_OUTBOUND_PEERS=0`（关闭自动拨号）；批量播种时显式按批大小设置发端主动槽位（`active=6`、每批 `<= 6` 个，确认入图后断开并停掉源节点再启下一批），播种完成后重启发端进入目标受测配置。
  - `GOSSIP-BND-08` 被动整库推库场景中，`dummy`、`seed`、`observer` 从首次启动即设 `fiber_announce_listening_addr=False` 且不配 `announced_addrs`，`dummy` 显式设 `active=0, outbound_passive=0`（确保不反向订阅 `observer`，使入站 `dummy` 始终保持 `FinishedActiveSyncing` 占住唯一主动槽位而不释放），`seed` 供数期重启为 `active=0, outbound_passive=0`（注：`update_peer_filter` 仍可为 `NotSyncing` 会话启动反向被动订阅，因此通过关闭 `observer`/`dummy` 自公告保持收端空库、并核验 `seed` 重启后精确库存及首批装载日志，避免反向公告干扰预算与库存）。
  - `V0101_DEV` 的 `node_info` 无 `synced_to_graph` 字段：仅在 `CURRENT_DEV` 断言 `synced_to_graph is True`，`V0101_DEV` 以完整预期公钥集合、末尾记录、目标通道 `channel_outpoint` 与双端在线状态判定收敛。
  - 修改 `gossip_policy` 或白名单重启时统一经模板重新 `prepare` 渲染 `config.yml`（不复用 `test_gossip_policy.py` 中会吞掉后续配置块的正则替换助手），并遵循 `tentacle 0.7.8` 端口递增与安全停启规范。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `GOSSIP-BND-01` | - [x] `CURRENT_DEV` 三节点（`opener`、`acceptor`、独立空图 `observer`）部署 `always_success` 自定义 UDT、经模板扩展写入自定义白名单（启用自动接受：`auto_accept_amount <= 通道出资额`）并显式铸造 `3072 B`（`args=3019 B`）与 `3073 B`（`args=3020 B`）足额 UDT cell（默认 `commitment_fee_rate=1000`）：① 对 `3073 B` 调用公开 `open_channel(public=True)` 与补齐 `shutdown_script`、`funding_lock_script` 的公开 `open_channel_with_external_funding(public=True)`；② 同参数调用 `3072 B` 公开 `open_channel_with_external_funding(public=True)` 获返回 `channel_id` 与未签名交易后用该 `channel_id` 调用 `abandon_channel` 清理；③ 先分别建立 `3072 B` 与 `3073 B` 私有通道（`public=False`）并各付 100 UDT；④ 再建立 `3072 B` 公开通道（`public=True`）并付 100 UDT，随后连接空图 `observer` 完成同步并在 5 秒窗口内复核三端图可见性与双端通道残留集合（约 65–95s）。 | ① 公开 `open_channel` 与公开 `open_channel_with_external_funding` 均拒绝 `3073 B`（报错含 `UDT type script size` 与 `3072`），双端 `list_channels(include_closed=True)` 与 `only_pending=True` 无残留通道；② `3072 B` 外部出资成功返回 `channel_id` 与未签名交易（花费本次铸造 UDT cell、`FundingLock` 唯一出资输出匹配目标脚本与金额、签名为占位符），双端均可见该通道，`abandon_channel` 后该 `channel_id` 从双端 `list_channels(include_closed=True)` 清除并在双端 `only_pending=True` 落盘 `Closed/FUNDING_ABORTED`，证明 ① 确由尺寸校验拒绝；③ `3072 B` 公开通道双端 `ChannelReady` 并同步入空图 `observer` 的 `graph_channels`，`3072 B` 与 `3073 B` 私有通道双端 `ChannelReady` 且三端 `graph_channels` 在 5 秒窗口内均不收录；三条通道的 100 UDT 付款均 `Success`、收款发票 `Paid`、双端 UDT 余额精确变化 `±100` 且 `pending_tlcs` 为空，流程末双端精确通道集合无 `3073 B` 公开残留。 | 公开通道 `3 KiB` UDT 脚本上限在普通或外部出资入口漏检、`3072 B` 精确上限被误拒，或私有 UDT 通道在 `3072/3073 B` 任一侧被公开公告限制误伤。 | P0 |
| `GOSSIP-BND-02` | - [x] 启动 `V0101_DEV` 发起方与 `CURRENT_DEV` 接收方（另配独立空图 `observer`，双方经模板扩展配置自定义 `always_success` UDT 白名单且接收方 `auto_accept_amount` 设高于通道出资额以启用手动接受，由 `V0101_DEV` 发起方铸造足额 UDT cell、双方备足纯 CKB）：① `V0101_DEV` 发起公开 `3073 B` `open_channel` 并记录 `temporary_channel_id`；② `V0101_DEV` 发起私有 `3073 B` `open_channel`，由 `CURRENT_DEV` 以 `0` UDT 手动调用 `accept_channel` 建通道并付 100 UDT；③ `V0101_DEV` 发起公开 `3072 B` `open_channel`，由 `CURRENT_DEV` 以 `0` UDT 手动调用 `accept_channel` 建通道并付 100 UDT，随后连接空图 `observer` 完成同步并复核三端图可见性与双端通道集合（约 55–80s）。 | ① 公开 `3073 B` 在 `funding_timeout_seconds` 到期前即被拒绝：`V0101_DEV` 端该临时 ID 从 `list_channels(include_closed=True)` 移除并落盘至 `list_channels(only_pending=True)` 为 `Closed / FUNDING_ABORTED`、`channel_outpoint` 为 `None` 且 `failure_detail` 含 `UDT type script size`（证明收到新版 `TxAbort`）；`CURRENT_DEV` 端无该通道的活跃、挂起或未接受 offer 记录，双端 `list_peers` 保持连接；② `3073 B` 私有通道经手动 `accept_channel` 双端 `ChannelReady`、三端 `graph_channels` 在 5 秒窗口内均不收录该通道，100 UDT 付款 `Success`、发票 `Paid`、双端 UDT 余额精确守恒且 `pending_tlcs` 为空；③ `3072 B` 公开通道经手动 `accept_channel` 双端 `ChannelReady`、进入空图 `observer` 的 `graph_channels`，100 UDT 付款 `Success`、发票 `Paid`、双端 UDT 余额精确守恒且 `pending_tlcs` 为空，流程末双端通道集合无残留。 | `v0.10.1` 向新版发送超限公开 UDT 通道时未被 `TxAbort` 拒绝而挂到超时，或新版手动 `accept_channel` 路径误拒 `3072 B` 公开通道或 `3073 B` 私有通道。 | P0 |
| `GOSSIP-BND-03` | - [x] 在 `CURRENT_DEV` 网络中，按含 4 字节 union 标签的外层 `BroadcastMessage::NodeAnnouncement` 精确编码公式构造两台节点的 `fiber.announced_addrs`：`exact_4096`（编码恰好 `4096 B`）与 `exact_4097`（编码恰好 `4097 B`），分别连接到干净的 `CURRENT_DEV` `observer`（`FIBER_MIN_OUTBOUND_PEERS=0`）并持续采样 10 秒（约 30–45s）。 | ① `exact_4096` 正常启动，其 `node_info.addresses` 包含全部预期地址，且其公钥与地址完整进入自身及 `observer` 的 `graph_nodes`；② `exact_4097` 可启动且 `node_info` 正常返回配置地址，节点日志记录 `Cannot publish node announcement` 且含 `encoded_len=4097`，在 10 秒有界观察窗口内自身与 `observer` 的 `graph_nodes` 均不出现 `exact_4097` 公钥，双端 `list_peers` 保持连接无封禁。 | 外层 `BroadcastMessage` `4096 B` 精确边界 off-by-one（误拒 `4096 B` 或放行 `4097 B`），或本地超限公告未经拦截对外传播。 | P0 |
| `GOSSIP-BND-04` | - [x] 滚动升级 `V0101_DEV` → `CURRENT_DEV`（均设 `FIBER_MIN_OUTBOUND_PEERS=0`）：① **纯主动同步**：`V0101_DEV` `relay_a` 与 `CURRENT_DEV` `observer_active` 双边设 `outbound_passive=0`；`relay_a` 依次收录 `V0101_DEV` 超限节点 `over_first`（`>4096 B`）、正常节点 `valid_mid` 与位于库尾的第二个超限节点 `over_tail`（`>4096 B`，均收录后停掉源节点），再由 `observer_active` 仅连 `relay_a`；② **被动推送（无通道）**：全新 `CURRENT_DEV` `observer_passive`（`active=1, outbound_passive=1`）出站仅连 `V0101_DEV` `relay_b`，先等 `synced_to_graph == true`，再向 `relay_b` 接入正常探针 `probe_ok` 并确认双端均收录（证明被动订阅生效），随后接入 `V0101_DEV` 超限节点触发被动推送；③ **被动推送（有活跃通道）**：全新 `CURRENT_DEV` 观察端与 `V0101_DEV` `relay_c` 建立 500 CKB 公开通道并等 `synced_to_graph == true`、经 `probe_ok2` 双端收录确认被动订阅生效后触发超限推送，封禁期内向 `relay_c` 挂载新正常探针 `probe_banned`（先确认进入 `relay_c` 图库）并发起 10 CKB 付款（约 65–100s）。 | ① 主动组：双端 `list_peers` 仅见唯一对方会话，`observer_active` 不封禁不断开 `relay_a`，跳过首尾两条超限公告（均不入 `graph_nodes`），推进游标越过 `over_tail` 收到结束页使 `synced_to_graph == true`，且收录 `relay_a` 与 `valid_mid`；② 被动无通道组：`probe_ok` 在初始同步完成后经被动订阅入图，随后超限推送被拒收且 `observer_passive` 封禁断开 `relay_b`（双端 `list_peers` 互相移除、超限公钥不入图）；③ 被动有通道组：超限推送不入图且已进入 `relay_c` 图库的 `probe_banned` 在封禁期内不被观察端收录（证明通道对端确已触发 gossip 封禁），同时双端保持连接与通道 `ChannelReady`，10 CKB 付款 `Success`、发票 `Paid`、双端余额精确变化 `±10 CKB` 且 `pending_tlcs` 为空。 | 主动同步误封旧版中继或卡在库尾超限记录无法收敛；被动探针误经初始主动页入图；或被动路径未封禁超限推送、封禁通道对端时误断连或破坏付款。 | P0 |
| `GOSSIP-BND-05` | - [x] 启动 `V0101_DEV` 节点 `seed`（`FIBER_MIN_OUTBOUND_PEERS=0`），先后收录 3 条真实 `V0101_DEV` 超限（`>4096 B`）节点公告、正常节点 `valid_tail` 及一条公开 CKB 通道公告；停机后通过 `migrate_stopped_store` 将 `seed` 原地升级至 `CURRENT_DEV` 重启；升级后先查 `seed` 自身 `graph_nodes`，再分别启动关闭自动拨号与出站被动同步的 `CURRENT_DEV` `fresh_new` 与 `V0101_DEV` `fresh_old`，各自仅连 `seed` 执行主动同步（约 55–80s）。 | ① 升级前与升级后 `seed` 自身 `graph_nodes` 均仍保留原 3 条超限公钥、`valid_tail` 与公开通道（证明超限记录确存于库中而非迁移丢失）；② `fresh_new` 达到 `synced_to_graph == true`，`fresh_new` 与 `fresh_old` 均完整收录 `valid_tail` 与目标通道 `channel_outpoint`、均未收录任何超限公钥，且各自与 `seed` 保持双端在线连接无封禁。 | `v0.10.1` 存量库原地升级后，发端主动同步仍吐出超 `4 KiB` 历史记录引发新节点拒收或阻断新旧对端同步后续合法数据。 | P0 |
| `GOSSIP-BND-06` | - [x] ① **主动超 `130 KiB` 默认分帧**（播种约 50–75s，单端同步超时 45s）：`CURRENT_DEV` `seed` 播种期显式配置 `active=6, outbound_passive=0, FIBER_MIN_OUTBOUND_PEERS=0, fiber_announce_listening_addr=False`，按每批至多 6 个启动临时节点（每节点外层约 `3891 B` 合法公告，共 38 个，累计约 `144.4 KiB > 130 KiB`），每批确认公钥全部进入 `seed` 图库后断开并停掉源节点再启下一批；播种完成后重启 `seed` 为纯供数配置（`active=0, outbound_passive=0, fnn_log_level=trace`），由隔离的 `CURRENT_DEV` `sync_new` 与 `V0101_DEV` `sync_old`（`active=1, outbound_passive=0`）分别仅连 `seed` 主动同步；② **可排队低突发主动分帧**（独立 6 条库存，单组同步超时 45s）：向隔离 `CURRENT_DEV` `seed_low`（`fiber_announce_listening_addr=False`）预装精确 6 条约 `3891 B` 合法公告（总计约 `22.8 KiB`、按 2 条/帧拆为 3 页），停机后经模板分别渲染 `outbound_peer={burst_bytes: 8192, rate_bytes_per_sec: 1024}` 与 `outbound_global={burst_bytes: 8192, rate_bytes_per_sec: 1024}`（`active=0, outbound_passive=0, fnn_log_level=trace`）重启，由全新隔离 `CURRENT_DEV` 节点仅连 `seed_low` 主动同步；③ **极低突发单条保底**：在仅含 1 条约 `3891 B` 合法公告（`fiber_announce_listening_addr=False`）的隔离 `CURRENT_DEV` 种子节点上配置 `outbound_peer.burst_bytes=2048`（小于单条公告、零欠账、`fnn_log_level=trace`），由单台全新 `CURRENT_DEV` 节点主动同步（约 100–145s）。 | ① 约 `144.4 KiB` 负载下，`sync_new`（`synced_to_graph == true`、响应拆分为 `>= 3` 个非空页且每页估算 `<= 65,536 B`、发端无 `Bypassing`）与 `sync_old`（38 个预期公钥全集与末尾记录齐备）均跨多页完整同步且与 `seed` 保持连接不断开；② `outbound_peer=8192` 与 `outbound_global=8192`（`1024 B/s`）两组在 45s 内均完整收敛全部 6 个节点且 `synced_to_graph == true`，`seed_low` 日志针对目标会话无 `"Bypassing outbound gossip rate limiter for single oversized payload"`，且出现 `"Delaying outbound gossip payload due to rate limiter"` 时延迟帧 `bytes <= 8192`（证明每页均真实拆在 `<= 8192 B` 内，非靠超突发直发加重试过关）；③ 隔离单条会话在 `burst_bytes=2048` 下发端触发单条保底直发（日志见针对该会话的 `"Bypassing outbound gossip rate limiter"`）并送达该约 `3891 B` 公告，接收端收录该公钥并达到 `synced_to_graph == true`，无空回复卡死。 | 多条合法大公告合包超过 `130 KiB` 单帧上限导致同步断连、`v0.10.1` 误把缩页当结束、双预算钳制漏生效退化为超突发直发，或突发小于单条公告时返回空帧卡死同步。 | P0 |
| `GOSSIP-BND-07` | - [x] 启动两台 `V0101_DEV` 节点（`v10_a`、`v10_b`，均设 `outbound_passive=0` 且 `FIBER_MIN_OUTBOUND_PEERS=0`），经模板扩展配置自定义 `always_success` UDT 与显式铸造的 `args=4000 B`（`script_len=4053 B`，外层 `BroadcastMessage::ChannelAnnouncement = 4487 B > 4096 B`）开通一条真实公开 UDT 通道，确认资金交易上链且 `get_live_cell` 返回 `live`、双端 `ChannelReady` 且该通道已进入 `v10_a` 的 `graph_channels`；随后启动开启 `fnn_log_level=trace` 的 `CURRENT_DEV` `observer`（`active=1, outbound_passive=0, FIBER_MIN_OUTBOUND_PEERS=0`）仅连接 `v10_a` 触发纯主动同步（约 55–80s）。 | ① `v10_a`/`v10_b` 成功建通道并广播该 `4487 B` 公开通道公告（资金 cell 确为 live）；② `observer` 仅存在与 `v10_a` 的唯一会话，主动同步拒收该超限 `ChannelAnnouncement` 并按 `InvalidBroadcastMessage` 封禁断开 `v10_a`（双端 `list_peers` 互相移除），`observer` 日志在本次连接窗口内同时记录针对 `v10_a` 公钥的 `WARN` 级 `InvalidBroadcastMessage` 拒绝与 `TRACE` 级 `MessageTooLarge(4487, 4096)` 尺寸拒绝，`observer` 的 `graph_channels` 不收录该通道，同时 `v10_a`/`v10_b` 原通道仍保持 `ChannelReady`。 | 旧版已上链的超 `4 KiB` 公开通道公告在主动同步中被误按旧节点公告豁免进入新版图库，或断连无法准确归因于该超限通道公告。 | P1 |
| `GOSSIP-BND-08` | - [x] **被动批量分帧（`CURRENT_DEV` 收端，`FIBER_MIN_OUTBOUND_PEERS=0`，三组中的 `dummy`、`seed`、`observer` 均从首次启动即设 `fiber_announce_listening_addr=False` 且无 `announced_addrs`，且每个 `dummy` 均显式配 `active=0, outbound_passive=0` 并保持入站连接不释放）**：① **默认 `64 KiB` 超协议上限预装库存被动拆帧**（播种约 45–65s，被动同步超时 45s）：向 `CURRENT_DEV` `seed_default` 预装精确 36 条外层约 `3891 B` 合法公告（单批 `LoadMessagesFromStore` 整包 `≈ 140,236 B > 130 KiB` 协议单帧上限；拆为 `62,336 + 62,336 + 15,596 B` 三帧，首帧直发后待排队 `77,932 B <= 100 KiB` 延迟预算），重启 `seed_default` 为纯供数配置（`active=0, outbound_passive=0, fnn_log_level=trace`）并核验库中恰有 36 条公告；启动 `CURRENT_DEV` `observer_default`（`active=1, outbound_passive=1, fnn_log_level=trace`），先由 `dummy_default` **入站**连 `observer_default` 使 `synced_to_graph == true`（且 `dummy_default` 维持 `FinishedActiveSyncing` 占满唯一主动槽位），再由 `observer_default` **出站**连 `seed_default` 触发 `BroadcastMessagesFilter` 被动推库；② **双预算 `8192 B` 低突发被动拆帧**：分别在 `seed_peer`（模板渲染 `outbound_peer={burst_bytes: 8192, rate_bytes_per_sec: 1024}`）与 `seed_global`（模板渲染 `outbound_global={burst_bytes: 8192, rate_bytes_per_sec: 1024}`，均 `active=0, outbound_passive=0, fnn_log_level=trace`）预装精确 4 条外层约 `3891 B` 合法公告（单批 `≈ 15,596 B > 8192 B`，拆为 2 帧约 `7806 B`；`1024 B/s` 速率使两帧同批触发稳定落入延迟队列），核验库存恰为 4 条后由各自被入站 `dummy` 占满主动槽位的全新 `observer`（`fnn_log_level=trace`）出站仅连对应 `seed`（约 85–130s）。 | ① 默认组：`seed_default` 日志确认单批 `Loaded messages for subscription ... (number of messages 36)`、目标会话无 `Bypassing`、触发 `>= 2` 帧延迟且每帧 `bytes <= 65,536` 且累计延迟 `>= 77,900 B`，`observer_default` 日志无来自 `seed_default` 的 `GetBroadcastMessages` 主动同步回包（证明未走主动同步且 `dummy_default` 未释放主动槽位），仅凭被动订阅完整收录全部 36 个预期公钥且双端 `list_peers` 保持连接不断开；② `outbound_peer=8192` 与 `outbound_global=8192` 两组：`seed` 日志确认首批 `Loaded messages for subscription ... (number of messages 4)`、针对目标 `observer` **无** `"Bypassing outbound gossip rate limiter for single oversized payload"`（核心反回归判据：若未拆帧则 `15,596 B > 8192 B` 必触发 `Bypassing`），且在记录 `"Delaying outbound gossip payload due to rate limiter"` 时延迟帧 `bytes <= 8192`；`observer` 日志无来自 `seed` 的主动同步回包，仅凭被动订阅完整收录全部 4 个预期公钥且与 `seed` 保持连接不断开。 | 被动同步 `PeerFilterActor` 未按 `64 KiB` 或 `outbound_peer` / `outbound_global` 突发上限拆帧导致单批 `> 130 KiB` 失败或退化为整包超突发直发，或测试因 `dummy` 反向订阅释放主动槽位而假绿。 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 广播公告大小上限（`<= 4 KiB`）
  - 公开/私有 UDT 通道 `3 KiB` 脚本边界
    - `CURRENT_DEV` 公开 `open_channel` 与 `open_channel_with_external_funding` 拒绝 `3073 B`（附 `3072 B` 外部出资自动接受+未签名交易+`abandon_channel` 对照）、公开 `3072 B` 与私有 `3072/3073 B` 建通道及付款闭环：`GOSSIP-BND-01` [primary] -> `SPEC-01`
    - `V0101_DEV` → `CURRENT_DEV` 接收端对 `3073 B` 公开通道回发 `TxAbort`（旧端超时前落盘 `Closed/FUNDING_ABORTED` 含原因），手动 `accept_channel` 放行 `3072 B` 公开与 `3073 B` 私有通道并完成 UDT 付款：`GOSSIP-BND-02` [primary] -> `SPEC-01`
  - 本节点 `NodeAnnouncement` 外层 `BroadcastMessage` `4096 B` 生成上限
    - 精确 `4096 B` 正常发布入图、精确 `4097 B` 可启动并记录 `encoded_len=4097` 错误日志且 10 秒有界窗口内不入自身及对端图视图：`GOSSIP-BND-03` [primary] -> `SPEC-02`
    - `TryBroadcastMessages` 过滤与 `verify_node_announcement` / `verify_channel_announcement` 持久化复核：[not_applicable] — 属前置入口之后的纯内部防御守卫，黑盒无法绕过前置入口单独到达；核查 PR #1853 上游测试尚无独立单测，已按 `AGENTS.md` 登记为上游 PR #1853 补测待办
  - 滚动升级与旧库超限公告处理
    - `V0101_DEV` → `CURRENT_DEV` 隔离纯主动同步无惩罚跳过首尾合法签名超限节点公告并推进游标至结束页；被动推送经探针证实订阅就绪后拒收并封禁无通道对端，有活跃通道对端不断连、付款守恒且封禁期抑制已入中继图库的新探针：`GOSSIP-BND-04` [primary] -> `SPEC-03`
    - `V0101_DEV` 存量库原地升级至 `CURRENT_DEV` 后确认库内保留原 3 条超限记录，发端主动同步过滤历史超限记录并完整服务新旧节点收敛：`GOSSIP-BND-05` [primary] -> `SPEC-04`
    - 两台 `V0101_DEV` 节点开通 `args=4000 B`（外层 `4487 B`）真实存活公开 UDT 通道，`CURRENT_DEV`（`trace` 日志）纯主动同步拒收并封禁断开旧版对端且日志归因于 `InvalidBroadcastMessage` + `MessageTooLarge(4487, 4096)`：`GOSSIP-BND-07` [primary] -> `SPEC-03`
    - 伪造无效签名超限节点公告与同主动同步页重复重放同一超限公告：[not_applicable] — 需伪造原始 `GossipMessage` 帧，当前 `p2p-tap` 未开放 gossip 帧构造；已由上游 Rust 单元测试 `test_insert_rejects_oversized_announcements_before_queueing` 覆盖
    - 未来时间戳超限节点公告保留 `MessageTooNew`（25 分）而非 100 分封禁：[not_applicable] — 本批范围决定暂不引入 `ClusterClock` / `libfaketime` 依赖（已由上游 Rust 单元测试 `test_insert_rejects_oversized_announcements_before_queueing` 覆盖）
    - 上游已知限制（深旧库连续 `>= 400` 条超限记录扫满 4 页提前返回空页；预升级库超 `4 KiB` UDT 通道公告配对依赖 `ChannelUpdate` 卡 `Pending`）：[not_applicable] — PR #1853 作者明确不引入数据迁移并接受此边界，已在导读与需决定项登记用户可见影响
- 出站 Gossip 同步分帧与依赖查询限流
  - 主动同步出站分帧（`<= 64 KiB`、双突发预算钳制与单条保底）
    - 约 `144.4 KiB`（`> 130 KiB`）合法公告集合下 `CURRENT_DEV` 与 `V0101_DEV` 跨多页完整主动同步、独立 6 条库存 `outbound_peer`/`outbound_global=8192`（`1024 B/s`）可排队低突发分帧（确认无 `Bypassing` 且延迟帧 `<= 8192 B`），以及隔离单条会话下 `burst_bytes=2048` 单条保底发送：`GOSSIP-BND-06` [primary] -> `SPEC-05`
  - 被动订阅批量分帧（`PeerFilterActor` 默认 `64 KiB` 超 `130 KiB` 预装推库与双突发无 `Bypassing` 验帧）
    - 严格隔离的入站 `dummy` 占满主动槽位后，`CURRENT_DEV` 收端仅经 `BroadcastMessagesFilter` 接收预装 36 条（`≈ 140,236 B > 130 KiB`）批量拆帧以及 `outbound_peer=8192` / `outbound_global=8192`（4 条 `≈ 15,596 B`）拆帧并核对无主动回包、无 `Bypassing` 与延迟帧字节数：`GOSSIP-BND-08` [primary] -> `SPEC-05`
    - 上游已知限制（单次被动订阅更新拆出多帧且首帧直发后待排队字节累计超过 `100 KiB` 延迟队列预算时触发背压丢帧）：[not_applicable] — PR #1853 作者明确维持既有被动尽力背压语义，可靠同步以主动拉取为准
  - 依赖查询限流与底层发送兜底
    - 依赖查询 15 条全局去重分片、超时立即 `break`、单对端并发槽位限制与 `1000` 次重复查询返回 `missing_queries`：[not_applicable] — 需伪造孤儿更新/超量重复查询帧或丢弃指定查询回包，当前 `p2p-tap` 未开放 gossip 帧控制；已由上游 Rust 单元测试 `test_query_result_bounds_repeated_queries_and_fits_honest_dependency_batch` 与 `test_spawn_query_tasks_deduplicates_globally_breaks_on_timeout_and_limits_peer` 覆盖
    - 上游已知限制（自定义低突发 `< 64 KiB` 下依赖查询被记入 `missing_queries` 后 `spawn_query_tasks` 不重查）：[not_applicable] — PR #1853 作者明确保持无状态查询并仅保障默认 `100 KiB` 突发
    - 出站发送前 `> 130 KiB` 兜底拒发：[not_applicable] — 正常分帧生效后外部不会构造出 `> 130 KiB` 出站帧；其中 `reserve_or_delay_outbound_message` 已由上游单元测试 `test_reserve_or_delay_rejects_oversized_gossip_frame` 覆盖，`send_message_to_session` 尚无独立单测，已按 `AGENTS.md` 登记为上游 PR #1853 补测待办
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：公开通道限制 UDT 类型脚本不超过 `3072 B`，私有通道不受限制
- Condition: 节点启用支持目标自定义 UDT 的白名单，通过 `open_channel`、`open_channel_with_external_funding`（验证至返回 `channel_id` 与未签名交易并经 `abandon_channel` 清理）或接收远端 `OpenChannel`（含 `v0.10.1` 旧版发起方与手动 `accept_channel`）开通公开或私有 UDT 通道。
- Expected:
  - 公开通道 `udt_type_script <= 3072 B` 时：普通 `open_channel` 与手动/自动 `accept_channel` 建通道达 `ChannelReady`、公告正常入图并可完成链下 UDT 付款；外部出资 `open_channel_with_external_funding` 对照验证至成功返回 `channel_id` 与未签名交易并在 `abandon_channel` 后清除双端活跃态（仅保留 `only_pending` 放弃历史）；
  - 公开通道 `udt_type_script > 3072 B` 时：普通发起、外部出资发起与接收端统一拒绝，接收端回发 `TxAbort` 使旧发起方在资金超时前落盘 `Closed/FUNDING_ABORTED`（带原因、无出资点）且接收端无残留邀约；
  - 私有通道无论 `3072 B` 还是 `3073 B` 均放行、不入公开图视图并可正常完成链下 UDT 付款。
- Observable: RPC 报错文本、外部出资返回 `channel_id`/未签名交易与放弃后双端清理状态、双端 `list_channels`（含 `include_closed=True` 与 `only_pending=True` 的 `failure_detail` / `channel_outpoint`）、`list_peers`、`graph_channels`、收款发票状态及双端 UDT 余额与 `pending_tlcs`。
- Basis: [nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853) · [protocol.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-types/src/protocol.rs#L32-L35) · [fee.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/fee.rs#L235-L253) · [channel.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/channel.rs#L5097) · [network.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/network.rs#L9190) · [network.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/network.rs#L10487-L10570)
- Source: explicit
- Testing: required

### SPEC-02：本节点外层 `BroadcastMessage::NodeAnnouncement` 超过 `4096 B` 时拒绝本地发布
- Condition: `CURRENT_DEV` 节点通过公开配置 `announced_addrs` 精确构造含 4 字节 union 标签的外层 `BroadcastMessage::NodeAnnouncement` 为 `4096 B` 或 `4097 B` 并与对端连接。
- Expected: `4096 B` 正常发布并同步至自身及对端 `graph_nodes`；`4097 B` 不写入本地图库也不对外广播，记录含 `encoded_len=4097` 的错误日志，进程、`node_info` 与对端连接保持正常。
- Observable: `node_info.addresses`、自身与对端 `graph_nodes`、`list_peers` 及节点日志 `Cannot publish node announcement`（含 `encoded_len=4097`）。
- Basis: [nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853) · [protocol.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-types/src/protocol.rs#L25-L27) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L458-L461) · [network.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/network.rs#L7814-L7825)
- Source: explicit
- Testing: required

### SPEC-03：滚动升级中按消息类型与同步路径分流处理超 `4 KiB` 旧公告
- Condition: `V0101_DEV` 对端持有合法签名的 `> 4096 B` 节点公告（经隔离纯主动同步或已就绪被动推送发送）或真实上链存活的 `> 4096 B` 公开 UDT 通道公告（经纯主动同步发送）。
- Expected:
  - 主动同步收到合法签名超限 `NodeAnnouncement`：无惩罚跳过、推进游标（含库尾记录）直至结束页并继续收录其他合法公告，不封禁不断开旧版对端；
  - 主动同步收到超限 `ChannelAnnouncement`：不享受旧节点豁免，直接按 `InvalidBroadcastMessage` 拒收并封禁断开无通道旧版对端（`trace` 日志同时记录 `InvalidBroadcastMessage` 与 `MessageTooLarge(4487, 4096)`），不写入 `graph_channels` 且不影响旧版原通道保持 `ChannelReady`；
  - 被动推送收到超限 `NodeAnnouncement`：直接按 `InvalidBroadcastMessage` 拒收并触发封禁，无通道对端断连，有活跃通道对端不断连且付款与余额守恒，同时封禁期内已进入对端图库的新正常探针不被观察端收录。
- Observable: 双端 `list_peers`、`graph_nodes`、`graph_channels`、CKB `get_live_cell`、`CURRENT_DEV` 的 `node_info.synced_to_graph`、新版 `WARN`+`TRACE` 拒绝日志、活跃通道 `list_channels` 状态、发票与余额变化及封禁期探针不可见。
- Basis: [nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853)（含 `e9737a8f`）· [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L1348-L1362) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L2697-L2717) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L2821-L2918) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L3391-L3423)
- Source: explicit
- Testing: required

### SPEC-04：旧库原地升级后发端主动同步过滤存量超限节点公告
- Condition: `V0101_DEV` 节点持久化多条 `> 4096 B` 节点公告及后续合法节点与公开通道公告后，经 `migrate_stopped_store` 原地升级为 `CURRENT_DEV` 并确认存量超限记录仍在库中，随后对外提供纯主动图同步。
- Expected: 升级节点正常启动；隔离连接的 `CURRENT_DEV` 与 `V0101_DEV` 对端执行主动同步时，发端过滤存量超限记录并仅发送后续合法节点与通道公告，使新旧对端完整收敛且无超限记录泄漏、无封禁断连。
- Observable: 升级前后 `seed` 自身 `graph_nodes`，以及 `fresh_new`（含 `synced_to_graph == true`）与 `fresh_old`（完整预期集合与通道 outpoint）的 `graph_nodes`、`graph_channels`、`list_peers`。
- Basis: [nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L539-L621)
- Source: explicit
- Testing: required

### SPEC-05：主动与被动出站 Gossip 批量回复按 `64 KiB` 与双突发上限分帧并保底单条合法公告
- Condition: `CURRENT_DEV` 发端在主动同步场景持有总编码约 `144.4 KiB`（38 条）或 `22.8 KiB`（6 条低突发专组）合法大公告集合（服务 `CURRENT_DEV` 与 `V0101_DEV` 收端）、或在被动订阅场景持有预装精确 36 条（`140,236 B ≈ 137.0 KiB > 130 KiB`）或精确 4 条（`≈ 15,596 B`）合法大公告（服务由无反向订阅入站 `dummy` 占满主动槽位的 `CURRENT_DEV` 被动收端），同时覆盖 `outbound_peer` 与 `outbound_global` 两个可排队突发上限（`8192 B`、`1024 B/s`）以及隔离单条会话的极低突发（`2048 B`）。
- Expected: 主动与被动路径均按有效字节上限拆帧发送并在 `DelayedGossipMessageQueue` 内有序排队送达（`8192 B` 主动与被动组均在发端 `trace` 日志确认目标会话无 `"Bypassing outbound gossip rate limiter"` 且延迟帧 `bytes <= 8192`，被动组另确认单批装载条数及收端无主动回包），收端完整收敛全部预期公告且不断连；极低突发 `2048 B` 小于单条合法公告时在零欠账隔离会话中保底直发该单条合法公告帧（触发单次 `Bypassing`）并完成同步。
- Observable: 发端与接收端 `graph_nodes` 预期公钥全集对比、`CURRENT_DEV` 的 `synced_to_graph`、双端 `list_peers` 持续在线状态，以及发/收端 `trace` 日志中的 `Loaded messages for subscription`、无主动回包、无/有 `Bypassing`、延迟帧字节数（默认组按固定常量 `65,536 B` 校验主动每页响应估算字节与被动延迟帧数/累计字节，低突发组按 `8,192 B` 校验；被动组范围限定为 `CURRENT_DEV` 收端，旧版 `V0101_DEV` 多页收端兼容已在主动组覆盖）。
- Basis: [nervosnetwork/fiber#1853](https://github.com/nervosnetwork/fiber/pull/1853) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L428-L621) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L1573-L1586) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L3319-L3340) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L3939-L4035) · [gossip.rs](https://github.com/nervosnetwork/fiber/blob/6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4/crates/fiber-lib/src/fiber/gossip.rs#L5210-L5220)
- Source: explicit
- Testing: required

## 验证设计

- 独立预期：
  - `GOSSIP-BND-01`、`02`、`07`：Molecule `Script` 编码字节数按规范 `53 + len(args)` 独立计算（`3019 / 3020 / 4000 B → 3072 / 3073 / 4053 B`），UDT cell 容量独立按 CKB `occupied_capacity` 下界（`3129 / 3130 / 4110 CKB`）足额构造；付款后独立核对收款方发票 `Paid`、双端 `list_channels` 余额差额 `±100` 与空 `pending_tlcs`，并以独立 `observer` 的 `graph_channels` 核验公开/私有可见性；`TxAbort` 独立核对 `V0101_DEV` 在资金超时前落盘的 `Closed/FUNDING_ABORTED` 与 `failure_detail`；`GOSSIP-BND-07` 独立核对资金 cell `get_live_cell == live`、新版 `WARN`+`TRACE` 拒绝日志与旧版原通道 `ChannelReady`。
  - `GOSSIP-BND-03`～`06`、`08`：外层 `BroadcastMessage::NodeAnnouncement` 长度按独立 Python Molecule 编码公式（含 4 字节 union 标签、版本串、features、已规范化 `/p2p` 地址和 UDT 白名单）计算至精确 `4096 / 4097 B`，并与 `node_info.addresses` 及超限日志 `encoded_len` 交叉核验；同步收敛以各源节点自身 `node_info()["pubkey"]` 全集、末尾记录与通道 `channel_outpoint` 为真值（`synced_to_graph` 仅在 `CURRENT_DEV` 断言）；`GOSSIP-BND-06`/`08` 另以约 `144.4 KiB` 主动拉取 / 约 `137.0 KiB`（`140,236 B`）预装整库被动推库、收端无主动回包及发端 `trace` 日志无 `Bypassing` / 延迟帧 `bytes <= 8192` 作为主/被动拆帧的独立反回归判据。
- 实际入口与观察：全部基于 `FiberTest` 启动真实 `ckb 0.210.0` Devnet 与未修改 `release` 构型 `CURRENT_DEV` / `V0101_DEV`，通过最小扩展的 `dev_config_3.yml.j2` 重新渲染公开配置（不复用有吞块缺陷的正则替换助手）、显式容量 CKB 铸造交易、公开 JSON-RPC、节点 `trace` 日志与 `migrate_stopped_store` 原地升级驱动，双端独立断言。
- 证明边界：真实多节点黑盒回归覆盖 `3072/3073 B` 公开/私有 UDT 脚本、精确 `4096/4097 B` 节点公告、`v0.10.1` 主/被动滚动升级与旧库升级、真实旧版 `4487 B` 公开通道公告拦截，以及主动/被动默认 `65,536 B` (`64 KiB`) 分帧上限、双低突发 `8,192 B` 分帧与 `2,048 B` 单条保底；伪造原始 `GossipMessage` 帧、未来时间戳与重复依赖查询由上游 `crates/fiber-lib/src/fiber/gossip/tests.rs` 单元测试提供补充证明。
- 复用与落点：不新建测试文件或测试类，全部并入目标目录已有兼容 `FiberTest` 测试类并复用于现有 CI 任务（仅对 `source/fiber/dev_config_3.yml.j2` 增加 2 个向后兼容可选变量以支持关闭自公告和追加自定义 UDT 白名单）：
  - **UDT 脚本上限与旧版超大 UDT 通道公告（`GOSSIP-BND-01`、`02`、`07`）**：已排查 `test_cases/fiber/devnet/open_channel/` 现有测试类，直接并入 `test_cases/fiber/devnet/open_channel/test_funding_udt_type_script.py::TestFundingUdtTypeScript`（基类 `FiberTest`、无冲突类级配置、已纳入 `Makefile` 与 CI 任务 `fiber_test_open_channel`，`prepare-backup.tar.gz` 已含 `download/fiber/0.10.1/fnn`，三条用例共享同一 `always_success` 自定义 UDT 部署与显式容量铸造辅助方法）。
  - **节点公告 `4 KiB` 上限、滚动升级、旧库升级与主/被动出站分帧（`GOSSIP-BND-03`～`06`、`08`）**：已排查 `test_cases/fiber/devnet/graph_channels/`（`test_gossip_policy.py::TestGossipPolicy`、`test_banned_channel_peer_gossip_sync.py`、`test_live_cell_channel_announcement.py`、`test_graph_rpc_pagination_and_reorg.py`、`test_graph_channels.py`）与 `test_cases/fiber/devnet/graph_nodes/`（`test_graph_nodes.py::TestGraphNodes`、`test_pr1441_active_sync_budget.py` 类级写死主/被动配置互斥）；直接并入 `test_cases/fiber/devnet/graph_channels/test_gossip_policy.py::TestGossipPolicy`（基类 `FiberTest`、无类级配置冲突，通过模板重渲染重启而非复用有缺陷的正则替换助手，已纳入 `Makefile` 与 CI 任务 `fiber_test_get_invoice_graph_channels_graph_nodes_list_channels_new_invoice` 且含 `0.10.1` 二进制）。
