# Hosted LSP 投递受理一致性（进程内边界说明）

## 导读

记录 Hosted LSP 内部 `NetworkActor -> LspService` 投递受理消息（`AcceptTrampolineDelivery(request, reply)`）的 6 条一致性边界。依据仓库黑盒测试约束，不在集成测试中改写被测 `fnn` 二进制或注入 Ractor / `StoreChangePort` 进程内钩子，因此以下 6 条不在黑盒 pytest 套件中自动化（保持 `- [ ]`），而是分流核查 `nervosnetwork/fiber` 上游 Rust 单元测试覆盖情况；可通过未修改 `fnn` 黑盒覆盖的完整重启恢复用例见 [delivery-fnn-restart.md](./delivery-fnn-restart.md)（`LSP-DELIVERY-07`）。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的 `crates/fiber-lib/src/lsp/service.rs` 与 `crates/fiber-lib/src/lsp/delivery.rs`。

## 需要你决定

- `LSP-DELIVERY-01`、`03`、`05`、`06` 已有上游 Rust 测试覆盖，确认不保留定制进程内钩子二进制。
- `LSP-DELIVERY-02`（受理后持久化 `Buffered` 但调用方 reply port 在 5 秒超时前关闭）与 `LSP-DELIVERY-04`（同 key 处于 `Succeeded` 后重复 `AcceptTrampolineDelivery`）在上游 `nervosnetwork/fiber` 中存在单元测试缺口，且 `LSP-DELIVERY-02` 在 `service.rs:1126-1143` 仍先发送 `ResumeDelivery` 再忽略 `reply.send` 失败，建议向上游反馈补充测试与修复。

## 用例

以下用例均作用于未暴露在公开 RPC / P2P 上的内部 actor 消息 `LspServiceMessage::AcceptTrampolineDelivery`，故在黑盒集成层保持未映射状态：

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-DELIVERY-01` | - [ ] 调用方在 `AcceptTrampolineDelivery` 进入受理持久化前超时关闭 reply port（需进程内 actor 钩子；上游已覆盖） | 不持久化投递记录、不下发下游付款（上游覆盖：`crates/fiber-lib/src/lsp/tests/mod.rs::accept_trampoline_delivery_skips_when_reply_port_is_closed`） | 调用方已超时放弃后后台仍静默受理并下发下游 TLC | P0 |
| `LSP-DELIVERY-02` | - [ ] 受理阶段完成持久化后、返回 `Buffered` 前调用方超时关闭 reply port（需进程内 actor 钩子；上游缺口） | 不应在上游已失败退回时继续下发或结算下游资金（上游缺口：`service.rs:1126-1143` 未检查 `reply.send` 结果且无对应 Rust 单测，待反馈上游） | 上游付款失败的同时下游仍继续结算造成 LSP 资金损失 | P0 |
| `LSP-DELIVERY-03` | - [ ] 对已处于 `InFlight` 的同一 `(incoming_channel_id, incoming_tlc_id)` 重放完全相同的 `AcceptTrampolineDelivery`（需进程内 actor 钩子；上游已覆盖） | 返回已有执行且不新建下游 TLC 或重复递增尝试次数（上游覆盖：`mod.rs::buffered_delivery_replay_preserves_existing_execution_without_eligible_channels`、`same_hash.rs::duplicate_dispatch_and_lost_reply_reuse_the_same_downstream_tlc`） | 重放请求触发重复下发或覆盖在途执行状态 | P0 |
| `LSP-DELIVERY-04` | - [ ] 对已处于 `Succeeded` 的同一 `(incoming_channel_id, incoming_tlc_id)` 重放相同的 `AcceptTrampolineDelivery`（需进程内 actor 钩子；上游部分覆盖） | 仅返回已成功记录，不再触发新的下游投递（注：上游 `mod.rs::payment_delivery_uses_incoming_tlc_as_primary_key` 覆盖了新 `tlc_id` 重放拒绝，同 key `Succeeded` 经 `AcceptTrampolineDelivery` 路径建议在上游补单测） | 已结算投递因重放被再次下发付款 | P1 |
| `LSP-DELIVERY-05` | - [ ] 对已存在的同一 `(incoming_channel_id, incoming_tlc_id)` 重放金额或载荷冲突的 `AcceptTrampolineDelivery`（需进程内 actor 钩子；上游已覆盖） | 返回错误并保持原投递记录不变（上游覆盖：`mod.rs::payment_delivery_uses_incoming_tlc_as_primary_key` 中 `existing_request` 冲突断言） | 同主键不同金额/载荷覆盖原托管投递记录 | P0 |
| `LSP-DELIVERY-06` | - [ ] 对已存在的同一投递使用另一租户或非托管节点作为 `next_node_id` 重放 `AcceptTrampolineDelivery`（需进程内 actor 钩子；上游已覆盖） | 返回 `NotHosted` 或冲突错误，不劫持或篡改原租户投递（上游覆盖：`mod.rs::cold_tenant_delivery_dispatches_only_after_channel_online` 与 `delivery.rs::existing_request` 租户校验） | 跨租户或外部节点错误接管既有托管投递 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 进程内 AcceptTrampolineDelivery 一致性（上游 Rust 单元测试域）
  - 受理前调用方超时取消：LSP-DELIVERY-01 [primary] -> SPEC-01
  - 受理后回复丢失竞态：LSP-DELIVERY-02 [primary] -> SPEC-01
  - InFlight 同 key 幂等重放：LSP-DELIVERY-03 [primary] -> SPEC-02
  - Succeeded 同 key 幂等重放：LSP-DELIVERY-04 [primary] -> SPEC-02
  - 同 key 载荷冲突拒绝：LSP-DELIVERY-05 [primary] -> SPEC-02
  - 跨租户/外部节点隔离：LSP-DELIVERY-06 [primary] -> SPEC-02
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：投递受理与调用方超时原子性

- Condition: `NetworkActor` 通过内部 `AcceptTrampolineDelivery` 请求 `LspService` 受理托管投递期间发生调用方超时。
- Expected: 受理前取消不得落盘或下发；受理后若无法回复调用方也不得在未持有上游资金的前提下独立结算下游。
- Observable: 上游 Rust 单元测试断言（`LspPaymentDeliveryManager` 存储状态与 dispatch 计数）。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: unit-upstream

### SPEC-02：同主键投递幂等与冲突隔离

- Condition: 对既有 `(incoming_channel_id, incoming_tlc_id)` 收到相同请求、冲突载荷或跨租户重放。
- Expected: 相同请求幂等返回且不重复下发；冲突载荷与跨租户请求均被拒绝且不破坏原投递。
- Observable: 上游 Rust 单元测试断言（`existing_request` / `accept_on_channel` 返回与持久化记录）。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623)
- Source: explicit
- Testing: unit-upstream

## 验证设计

- **黑盒边界分流**：上述 6 条场景作用于进程内 Ractor 消息与回复通道，不对应公开 RPC 或 P2P 协议，按仓库规范不维护改写后的 `fnn` 二进制，而是跟踪上游 `nervosnetwork/fiber` Rust 单元测试覆盖并反馈已识别缺口（`LSP-DELIVERY-02`、`LSP-DELIVERY-04`）。
