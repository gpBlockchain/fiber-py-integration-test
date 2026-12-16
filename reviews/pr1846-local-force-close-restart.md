# Local force-close confirmation after restart (fiber#1846)

## 背景

[fiber#1845](https://github.com/nervosnetwork/fiber/issues/1845) 观察到：本节点发起 force-close 后，在 commitment 仍处于 mempool 时干净停机；离线期间 commitment 上链并达到确认数；重启后 `list_channels(include_closed=true)` 长时间停留在 `ShuttingDown / WAITING_COMMITMENT_CONFIRMATION`，`shutdown_transaction_hash` 为 null。

[fiber#1846](https://github.com/nervosnetwork/fiber/pull/1846) 的预期行为：

- 恢复离线通道时，对 `ShuttingDown(WAITING_COMMITMENT_CONFIRMATION)` 重新注册 closing tracer（不急于重播）。
- 周期性 shutdown 检查也能识别**本端** commitment lock，并走确认计数。
- 确认后通道进入 `Closed`，带 `UNCOOPERATIVE_LOCAL`，且 `shutdown_transaction_hash` 为本端 commitment。

## 用例

| Case | 场景 | 断言要点 |
| --- | --- | --- |
| LFCR-01 | 本端 force-close → 停机（commitment 未确认）→ 离线挖到确认 → 重启 | fiber2: `Closed` + `UNCOOPERATIVE_LOCAL`，`shutdown_transaction_hash` == 本端 commitment；fiber1: `Closed` + `UNCOOPERATIVE_REMOTE` |

## 测试树

<!-- TEST-TREE-BEGIN -->
- 本端 force-close 后重启仍能确认自己的 commitment
  - commitment 在停机前进入 mempool，确认发生在离线期间 → 重启后 Closed / UNCOOPERATIVE_LOCAL 且 hash 匹配：LFCR-01 [primary]
<!-- TEST-TREE-END -->

## 备注

- 不在用例里写死 Fiber rc 版本；CI / 本地用包含 #1846 的 Fiber（develop 或之后的 release）构建 `download/fiber/current/fnn`。
- `v0.11.0-rc2` 不含此修复，预期复现 #1845 的卡住行为。
