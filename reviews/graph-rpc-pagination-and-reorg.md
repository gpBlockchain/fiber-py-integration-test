# 路由图 RPC 分页边界、上限费率同步与链重组已花费缓存恢复

## 导读

- **这个改动要做什么**：收紧并规范路由图查询接口（`graph_nodes`、`graph_channels`）的分页参数边界，确保 `limit=0` 返回空结果且不跳过游标校验、超大 `limit` 安全钳制而非异常失败；确保通道转发费率上限（`u64::MAX`）在路由图广播中完整保留；并在 CKB 链发生重组、原先已关闭的资金 cell 恢复为存活状态时，自动使已花费通道缓存失效并重新收录通道与最新费率更新。
- **行为变化**：
  - 改动前，`graph_nodes` / `graph_channels` 对 `limit=0` 与超大 `limit` 缺少统一上界钳制（最大 500）及空列表短路行为，且未在早返回前校验 `after` 游标；当通道已上链关闭被观测节点缓存为已花费后，若 CKB 链重组使原资金 cell 恢复存活，缺乏基于 `get_live_cell` 复验的缓存失效路径。
  - 改动后，`graph_nodes` 与 `graph_channels` 均先校验 `after` 游标（非法游标稳定返回 JSON-RPC `-32602`），再将 `limit` 钳制至 `[0, 500]`（`limit="0x0"` 返回空列表与 `"0x"` 空游标）；合法上限费率 `0xffffffffffffffff` 在三节点路由图中精确一致传播；CKB 链重组将资金 cell 由 `unknown` 恢复为 `live` 后，观测节点在收到新通道更新时通过 `get_live_cell` 复验清除已花费缓存，重新收录该通道及最新费率。
  - 适用于包含 [nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828) 的 FNN（`v0.11.0-rc3` 及之后版本）。
- **最怕出什么问题**：`limit="0x0"` 未返回空列表或绕过非法 `after` 校验；分页遍历漏项、重复或超大 `limit` 导致 RPC 报错；`u64::MAX` 合法费率在广播或图视图中被误截断或拒绝；链重组后已花费缓存无法失效，导致恢复存活的公开通道永久不可见。
- **能测到什么**：在真实 CKB `v0.210.0` Devnet 与真实未修改 `CURRENT_DEV` release `fnn` 下，通过公开 JSON-RPC、`CkbRpcProxy` 与 CKB `truncate` 链重组，黑盒端到端验证 `graph_nodes` / `graph_channels` 分页上下界与非法游标校验、`u64::MAX` 费率三节点广播一致性，以及已花费通道经 CKB 链重组恢复存活后的缓存失效与重收录。
- **测不到的**：
  - 单次查询超过 500 条记录的精确分页截断（如 505 → 500 + 5）、已花费缓存 4,096 容量 FIFO 淘汰、`Cursor::max()` 退订不删对端状态与同参数并行通道入边 `out_point` 稳定排序：在 Devnet 启动 500+ 节点/通道或构造精确内存缓存容量成本过高，已由上游 Rust 单元测试覆盖（`crates/fiber-lib/src/fiber/tests/gossip.rs`、`crates/fiber-lib/src/fiber/tests/graph.rs`）。
  - 伪造签名公告、非 `FundingLock` 输出、入站限流键/队列容量隔离等防御性校验：属协议内部防滥用边界，已由上游 Rust 单元测试覆盖。

依据：[nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828)，验收基线 `fnn Fiber v0.11.0-rc3 (6867d81)` + `ckb 0.210.0`。

## 需要你决定

无。

## 用例

公共约定：真实 `ckb 0.210.0` Devnet + `CURRENT_DEV` release `fnn`；`GGH-01` 与 `GGH-05` 复用 3 节点 2 公开通道 `SharedFiberTest` 拓扑（总耗时约 45–70s），`GGH-06` 需调用 CKB `truncate` 构造链重组，使用独立 `FiberTest` 隔离链状态（耗时约 70–100s）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `GGH-01` | - [x] 3 节点 2 公开通道完成图同步后，对 `graph_nodes` 与 `graph_channels` 分别测试 `limit="0x0"`、`limit="0x1"` 逐页遍历、`limit="0x3e8"`、`limit="0xffffffffffffffff"`，以及非法 `after`（含默认 `limit` 与 `limit="0x0"` 组合）（约 15–25s） | `limit="0x0"` 返回空列表且 `last_cursor == "0x"`；`limit="0x1"` 逐页拼装与全量 3 节点 / 2 通道精确一致且无重复；`limit="0x3e8"` 与 `limit="0xffffffffffffffff"` 均正常返回全量结果不报错；非法 `after` 无论 `limit` 为默认还是 `"0x0"` 均返回 JSON-RPC `-32602` 错误 | 分页上下界钳制失效、`limit=0` 绕过 `after` 游标校验或超大 `limit` 触发整数转换异常 | P0 |
| `GGH-05` | - [x] 3 节点 2 公开通道拓扑中，节点 A 调用 `update_channel` 将公开通道 A-B 的 `tlc_fee_proportional_millionths` 更新为上限值 `0xffffffffffffffff`（`u64::MAX`），随后恢复为默认值 `0x3e8`（约 15–25s） | A 本地 `list_channels` 保留 `0xffffffffffffffff`，A、B、C 三端 `graph_channels` 中对应方向的 `fee_rate` 均收敛并精确等于 `0xffffffffffffffff`；改回 `0x3e8` 后三端图视图均恢复为 `0x3e8` | 合法 `u64::MAX` 转发费率在 gossip 广播或路由图存储中被误截断或拒绝 | P1 |
| `GGH-06` | - [x] A-B 开通公开通道 Ch1 确认于高度 `H_open` 并同步至中继 R，备份 A/B 数据目录后协作关闭 Ch1 出块确认其链上变为 `unknown`；观测节点 D（经 `CkbRpcProxy`）仅连 R 主动同步将 Ch1 记入已花费缓存；随后停 A/B、CKB `truncate` 回滚至 `H_open` + `clear_tx_pool` + 挖空块使 Ch1 恢复 `live`，恢复 A/B 备份并由 A 调用 `update_channel` 将费率更新为 `7777`（约 70–100s） | 重组前 D 完成同步且 `graph_channels` 不含 Ch1；链重组使 Ch1 恢复 `live` 并恢复 A/B 发新更新后，代理观测到 D 新增对 Ch1 的 `get_live_cell` 复验调用，D 清除已花费缓存并重新收录 Ch1 且 A 方向 `fee_rate == 0x1e61`（7777），同时保持与 R 正常连接 | 链重组恢复原资金 cell 后已花费缓存永久误杀通道公告与更新 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 路由图 RPC 分页上下界与游标校验
  - `graph_nodes` 与 `graph_channels` 的 `limit=0`、`limit=1` 逐页、超大 `limit` 及非法 `after` 先验校验：`GGH-01` [primary] -> `SPEC-01`
  - [not_applicable] — 不符合黑盒用例偏好：>500 条记录的精确分页截断（505 → 500 + 5）由上游 Rust 单元测试覆盖
- 路由图通道转发费率上限传播
  - `update_channel` 设置 `u64::MAX` 费率在三节点图视图精确一致与恢复：`GGH-05` [primary] -> `SPEC-02`
  - [not_applicable] — 不符合黑盒用例偏好：同参数并行通道入边 `out_point` 稳定排序由上游 Rust 单元测试覆盖
- CKB 链重组后已花费通道缓存复验与重收录
  - 已花费缓存中的通道经 CKB `truncate` 恢复 `live` 后触发 `get_live_cell` 复验并重新入图与更新费率：`GGH-06` [primary] -> `SPEC-03`
  - [not_applicable] — 不符合黑盒用例偏好：已花费缓存 4,096 条 FIFO 淘汰与 `Cursor::max()` 退订行为由上游 Rust 单元测试覆盖
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：`graph_nodes` 与 `graph_channels` 先验 `after` 游标并钳制 `limit` 到 `[0, 500]`
- Condition: 路由图包含已同步的节点与公开通道，调用方以不同 `limit`（`0x0`、`0x1`、`0x3e8`、`0xffffffffffffffff`）及合法/非法 `after` 调用 `graph_nodes` 与 `graph_channels`。
- Expected: 非法 `after` 始终先被拒绝并返回 JSON-RPC `-32602`（含 `limit="0x0"` 场景）；`limit="0x0"` 返回空列表与 `"0x"` 空游标；合法小页逐页遍历无遗漏无重复；超大 `limit` 安全钳制并返回完整结果。
- Observable: `graph_nodes` 与 `graph_channels` 的 JSON-RPC 原始响应体（含 `error.code`、`nodes`/`channels` 列表与 `last_cursor`）。
- Basis: [nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828) `crates/fiber-lib/src/rpc/graph.rs`。
- Source: explicit
- Testing: required

### SPEC-02：`u64::MAX` 转发费率在通道状态与全网路由图视图中无损传播
- Condition: 公开通道已就绪并同步至多节点路由图，一端通过 `update_channel` 将 `tlc_fee_proportional_millionths` 设为 `0xffffffffffffffff`（`u64::MAX`）。
- Expected: `update_channel` 成功，本地 `list_channels` 与全网三节点 `graph_channels` 对应方向 `fee_rate` 均精确等于 `0xffffffffffffffff`，后续恢复常规费率亦同步收敛。
- Observable: 发起端 `list_channels` 及三节点各自 `graph_channels` 对应方向的 `fee_rate`。
- Basis: [nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828) `ChannelUpdate` 费率跨层校验与传播一致性。
- Source: explicit
- Testing: required

### SPEC-03：CKB 链重组恢复资金 cell 存活后清除已花费缓存并重新收录通道
- Condition: 观测节点曾同步已关闭公开通道 Ch1 并将其记入已花费缓存；随后 CKB 链发生重组回滚至开通道高度且清理关闭交易使 Ch1 资金 cell 恢复 `live`，通道双方恢复至关闭前状态并广播新 `ChannelUpdate`。
- Expected: 观测节点收到 Ch1 新 `ChannelUpdate` 后通过 `get_live_cell` 复验确认链上恢复 `live`，清除已花费缓存并重新收录 Ch1 及更新后的费率，且不误封中继对端。
- Observable: CKB `get_live_cell` 状态由 `unknown` 变回 `live`、`CkbRpcProxy.recorded_requests` 重组后新增对 Ch1 的 `get_live_cell` 调用、观测节点 `graph_channels` 重新出现 Ch1 且费率更新为新值、`list_peers` 保持连接。
- Basis: [nervosnetwork/fiber#1828](https://github.com/nervosnetwork/fiber/pull/1828) `check_channel_update_for_spent_outpoint` 链重组复验逻辑。
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：
  - `GGH-01` 以实际启动的 3 个节点公钥和 2 条公开通道 `channel_outpoint` 作为真值集合，并通过原始 HTTP JSON-RPC 核对精确错误码 `-32602` 与 `"0x"` 空游标；
  - `GGH-05` 以 `u64::MAX = 0xffffffffffffffff` 作为协议上限值，分别独立断言三端 `graph_channels`；
  - `GGH-06` 直接向 CKB RPC 核实资金 cell `live -> unknown -> live` 状态变迁，并通过独立 `CkbRpcProxy` 游标证明重组后确实触发了新的 `get_live_cell` 复验调用，再于观测节点核实重新入图与新费率 `0x1e61`。
- **实际入口与观察**：全部通过真实未修改 `CURRENT_DEV` release `fnn`、真实 `ckb 0.210.0` Devnet、公开 JSON-RPC、数据目录备份恢复与 `truncate` 链重组驱动。
- **证明边界**：真实节点黑盒验证分页边界、上限费率传播与链重组缓存失效恢复；超 500 条分页截断、4,096 缓存淘汰及入边排序由上游 Rust 单元测试覆盖。
