# v0.10.1 至 CURRENT_DEV 原地迁移与两步升级回归评审

## 导读

本评审承接仓库中原先暂缓执行的 `migration/` 迁移回归与重复的 `compatibility/test_data.py::test_old_fiber` 入口。`CURRENT_DEV`（`v0.11.0-rc1` 及后续 V2-only 版本）要求通道升级起点不早于数据库版本 `20260925120000`（正式 `v0.10.1`），且仅保留 V2 通道并要求未结清 Legacy 通道先在旧版本结清。

据此，原八个旧迁移入口收拢为稳定编号 `V2UP-18～22` 五条用例（移除重复的 `compatibility/test_data.py::test_old_fiber`，不再依赖已停用的 `v0.7.0 / v0.8.1` 二进制）：

- `V2UP-18`（CKB、UDT 两个独立样本）：`v0.10.1` 建公开 V2 通道并双向付款，停机备份后经 `CURRENT_DEV` `--check-validate` 预检并原地自动迁移，验证原通道身份、资产、余额和历史保留、双向继续付款以及二次重启传 `n` 的幂等性。
- `V2UP-19`（默认约束与 `max_tlc_value_in_flight=2^128−1` 两个独立样本）：`v0.10.1` 建 V2 通道并留存在途 hold invoice（显式设足量 `final_expiry_delta` 避开 PR #1737 提前到期保护），停机升级至 `CURRENT_DEV` 后凭原像结清并继续双向付款。
- `V2UP-20`：`v0.10.1` 建 `A–B–C` 两条公开 V2 通道并成功跨跳付款，三节点全部原地升级至 `CURRENT_DEV` 并重连，验证中继双通道完整恢复且继续跨跳转发。
- `V2UP-21`：`v0.9.1` 建公开 Legacy 通道并多轮双向付款，验证原始 `v0.9.1` 目录直升 `CURRENT_DEV` 在预检与启动阶段均因年代过旧被拒；随后经 `v0.10.1` 恢复原目录、双向付款并合作关闭（核对链上净到账与双端无待结算标志 `Closed`），最终双端原目录升至 `CURRENT_DEV` 验证旧 Legacy 归档退出运行时、历史付款/发票保留并新开 V2 通道双向付款。
- `V2UP-22`：`v0.10.1` 建公开 V2 通道并付款，`CURRENT_DEV` 预检通过后首次启动在迁移确认提示答 `n` 校验中止且不损坏原库，同一目录再次启动答 `y` 无需恢复备份即迁移成功并继续付款。

## 用例

公共前提与操作：

- 目标版本一律为仓库标准配置 `FiberConfigPath.CURRENT_DEV`（最低支持库年代 `20260925120000`）；历史起点仅使用 `download_fiber.py` 提供的正式 `v0.10.1`（`V0101_DEV`）与 `v0.9.1`（`V091_DEV`）。
- 每次升级前均先停机备份原目录并通过 `CURRENT_DEV --check-validate` 预检，在同一原目录原地启动迁移；所有持单发票均显式传递足量 `final_expiry_delta`（如 `43_200_000 ms`，对应放大 `tlc_expiry_limit`），避免触发 PR #1737 提前到期取消。
- 映射与自动化：`V2UP-18` 映射到 `test_auto_migrate_from_v081.py`、`test_udt_channel_migration.py`；`V2UP-19` 映射到 `test_pending_hold_invoice_migration.py`、`test_large_u128_channel_constraints.py`；`V2UP-20` 映射到 `test_multi_channel_migration.py`；`V2UP-21` 映射到 `test_two_step_upgrade_from_v070.py`；`V2UP-22` 映射到 `test_user_cancel_migration.py`。复选框仅表示映射存在，不代表测试通过。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `V2UP-18` | - [x] v0.10.1 建公开 V2 通道并双向付款（CKB、UDT 独立样本），停机备份后由 CURRENT_DEV 预检并原地自动迁移，付款后再传 n 重启一次（每资产预计 4–8 分钟） | 首次启动完成从 20260925120000 到当前版本的迁移；原 ID、funding outpoint、资产类型、余额与历史付款保留，通道保持 ChannelReady 并可双向付款；二次重启传 n 仍正常就绪、日志无重复迁移且资金不变 | V2 原库升级丢失 CKB/UDT 通道状态，或二次重启重复触发迁移 | P0 |
| `V2UP-19` | - [x] v0.10.1 建 V2 通道（默认约束留 1 CKB 持单；及开通/接受均显式传 max_tlc_value_in_flight=2^128−1 留 1 Shannon 持单，持单显式设足量 final_expiry_delta 避开提前到期保护），在持单 Committed/Received 期间双端停机升级到 CURRENT_DEV 后兑现并继续双向付款（每变体预计 4–8 分钟） | 升级后原通道 ID、funding outpoint 与在途 TLC 金额/方向/hash 不变，收方发票仍 Received、发方仍 Inflight；提交原像后原付款唯一一次 Success/Paid、在途余额归零且账本精确，随后双向付款成功 | 大 u128 约束截断导致迁移失败，或升级后丢失在途 hold invoice 的结算能力 | P0 |
| `V2UP-20` | - [x] v0.10.1 建 A–B–C 两条公开 V2 通道并成功跨跳付款；三节点停机备份后全部原地升级到 CURRENT_DEV 并重连，经同一路径再次跨跳付款（预计 4–8 分钟） | 中继 B 的两条原通道 ID、funding outpoint 和余额完整保留且均恢复 ChannelReady；A→B→C 新付款确经两跳成功，三方净额含中继费可独立核对 | 多通道旧库迁移仅恢复单条通道、出现部分迁移，或中继升级后不再转发 | P1 |
| `V2UP-21` | - [x] 两个 v0.9.1 节点建公开 Legacy 通道并完成多轮双向付款；先验证原始 v0.9.1 库直升 CURRENT_DEV 被拒，再经 v0.10.1 打开刚被拒的目录、双向付款并合作关闭；链上合作结清后两端原目录升级到 CURRENT_DEV，新开 V2 通道双向付款（预计 8–15 分钟） | 原始 v0.9.1 库因年代过旧被 CURRENT_DEV 预检和启动拒绝；v0.10.1 保留原通道，合作关闭交易确认消费原 funding、双方按账本净到账并进入无待结算标志的 Closed；CURRENT_DEV 从原目录启动成功，旧 Legacy ID 不再出现在含关闭历史的列表，原历史付款/发票仍可查回，新开不同 ID/outpoint 的 V2 通道双向付款成功 | 过旧目录被误接管、经 0.10.1 结清后的原目录无法进入 CURRENT_DEV，或用删空重建/新通道冒充旧库升级 | P1 |
| `V2UP-22` | - [x] v0.10.1 建有真实付款的公开 V2 通道；CURRENT_DEV 对原目录预检通过后，首次启动在迁移确认提示答 n，再对同一目录重新启动答 y，同步升级重连对端并继续付款（预计 3–6 分钟） | 答 n 明确因用户取消而退出、RPC 未就绪且不损坏原库；同一目录答 y 无需恢复备份即成功启动，原 V2 通道 ID、funding outpoint、余额和旧付款不变，重连对端后双向付款成功 | 用年代检查提前退出冒充用户取消，或取消留下半迁移状态损坏原库 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- v0.10.1 迁移起点、两步升级与确认提示
  - v0.10.1 CKB/UDT 原地迁移与二次启动幂等：V2UP-18 [primary] -> SPEC-01
  - v0.10.1 默认与最大 u128 约束下在途持单原地迁移与兑现：V2UP-19 [primary] -> SPEC-01
  - v0.10.1 三节点双通道中继原地迁移后继续跨跳转发：V2UP-20 [primary] -> SPEC-01
  - v0.9.1 原库拒升、经 v0.10.1 合作结清后升 CURRENT_DEV 并新开 V2：V2UP-21 [primary] -> SPEC-02
  - v0.10.1 合格 V2 原库在迁移确认提示选择取消与重试：V2UP-22 [primary] -> SPEC-01
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：v0.10.1 合格 V2 原库原地升级至 CURRENT_DEV、幂等重启与确认提示取消重入
- Condition: 正式 `v0.10.1` 节点建立有效 V2 通道并产生真实付款、多跳通道或在途持单（含 `max_tlc_value_in_flight=2^128−1` 边界）；停机备份后经 `CURRENT_DEV` 预检并原地启动（含首次确认答 `n` 后重入答 `y`、及迁移后再重启传 `n`）。
- Expected: 确认答 `n` 干净中止且不损坏原库；确认迁移后原通道 ID、funding outpoint、资产类型、余额、在途持单与历史付款完整保留，重连后持单可兑现且继续双向/跨跳付款；再次重启传 `n` 幂等就绪、不重复迁移。
- Observable: `--check-validate` 退出码、迁移日志年代与完成记录、RPC 端口就绪、`list_channels` / `get_payment` / `get_invoice` 余额与终态。
- Source: explicit
- Testing: required

### SPEC-02：早于支持年代的 v0.9.1 原库拒升与经 v0.10.1 合作结清后的两步升级
- Condition: 两个 `v0.9.1` 节点建立公开 Legacy 通道并完成多轮双向付款；先以 `CURRENT_DEV` 直接预检并启动原始目录，再经 `v0.10.1` 打开原目录、合作结清后将两端原目录升级至 `CURRENT_DEV`。
- Expected: `CURRENT_DEV` 在预检与启动阶段均报旧年代（`20260618120000`）早于下限（`20260925120000`）并拒绝启动；`v0.10.1` 恢复原通道并完成合作关闭（链上净到账与账本一致，双端清标 `Closed`）；升至 `CURRENT_DEV` 后旧 Legacy ID 退出含关闭历史列表、原历史付款/发票仍可查回、钱包不变，新开 V2 通道双向付款成功。
- Observable: 预检与启动诊断输出、合作关闭链上消费及双方钱包净增、`list_channels(include_closed=true)`、`get_payment` / `get_invoice` 与新 V2 通道付款终态。
- Source: explicit
- Testing: required
