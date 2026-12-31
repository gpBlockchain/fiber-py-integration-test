# Hosted Watchtower 无 TLC 结算授权、租户隔离与收款校验

## 导读

验证 Hosted LSP 私有外部签名通道在 Public T 强关并达到承诺延迟后，无 TLC 场景下的五项核心黑盒行为：独立收款地址自出资结算与容量守恒、无本地批准时真实 Agent 拒签及显式批准后结算、跨租户 Watchtower 读取隔离、跨租户 Watchtower 提交隔离，以及固定授权下单变量篡改收款锁脚本时的 SDK 拒签边界。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 与 [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)（`ExternalFundingRequired` 租户钱包出资结算）。原 PR #135 中基于旧代付模型的历史 `LSP-WATCHTOWER-05`（运营方代付拒签）已由 PR #1783 与 [watchtower-wallet-funded-settlement.md](./watchtower-wallet-funded-settlement.md)（`LSP-WATCHTOWER-05..07`）替代；原目的地替换用例在此使用不冲突的新 ID `LSP-WATCHTOWER-08`。

小额 CKB/UDT 补资与后充值领取由 [watchtower-wallet-funded-settlement.md](./watchtower-wallet-funded-settlement.md) 覆盖；含 TLC 超时退款由 [tlc-timeout-refund.md](./tlc-timeout-refund.md) 覆盖。

## 需要你决定

五条用例（`LSP-WATCHTOWER-01..04`、`LSP-WATCHTOWER-08`）已按 PR #1783 契约对齐并映射到 [test_hosted_watchtower_authorization.py](../../test_cases/fiber/devnet/watch_tower/test_hosted_watchtower_authorization.py)，与既有 `LSP-WATCHTOWER-05..07` 零 ID 冲突。

## 用例

公共 LSP 记为 T，Hosted 租户记为 A、B（各自独立 `HostedWallet` 与租户 Biscuit），私有通道 A–T、B–T 均为 500/500 CKB 无 TLC 通道、`commitment_delay_epoch=1`。Watchtower 扫描周期按公开配置设为 `3` 秒，单条耗时约 60–150 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-WATCHTOWER-01` | - [x] A–T 私有 500/500 CKB 无 TLC 通道中，A 绑定独立收款地址 `D_A`（`D_A != T 运营方地址`）；T 保留独立 100 CKB 备用 Cell 后强关并推进至完整承诺延迟，A 通过 `ExternalFundingRequired` 从自身收款额扣费签名结算并观察稳定窗口 | A 签名获 `Applied` 且链上结算仅消费承诺输入（不动用运营方备用 Cell），A 份额全部进入 `D_A`，双方结清至无剩余承诺且总容量与费用精确守恒，后续扫描无重复支出 | 结算动用运营方资金、A 份额错付至运营方地址或链上容量不守恒 | P0 |
| `LSP-WATCHTOWER-02` | - [x] A–T 私有 500/500 CKB 无 TLC 通道强关成熟后，不在 A 本地写入 Watchtower 批准，先交由真实 `Agent.handle_event` 处理并持续观察多轮 3 秒扫描；随后显式批准并完成结算（兼容 T 已先结算产生后继承诺的情况） | 无批准时 `Agent` 明确返回 `watchtower request requires local authorization`，观察窗口内 A 零提交且 A 份额未结算；显式批准提交后获 `Applied`，双方结清并满足完整容量守恒 | 缺少本地批准仍静默签名结算，或 T 先结算后租户无法沿后继承诺完成恢复 | P0 |
| `LSP-WATCHTOWER-03` | - [x] 同一 T 下 A、B 各自开通私有 500/500 CKB 通道，先验证 B 读取自身 Watchtower 状态正常；T 强关 A 并成熟后，用 B 的 token 调用 `get_watchtower_signing_status` 查询 A 的 `channel_id`，随后由 A 正常结算 | B 越权读取返回 RPC 错误且不泄露 A 的 `request_id` 或交易内容；A 的待签请求保持不变并可正常结算守恒；B 自身通道保持 `ChannelReady` | 跨租户泄露 Watchtower 待签交易上下文，或误以无效 B token 冒充隔离 | P0 |
| `LSP-WATCHTOWER-04` | - [x] 同一 T 下 A、B 各自开通私有 500/500 CKB 通道，先让 B 在自身通道完成强关与真实 `submit_watchtower_signature` 结算作为写权限对照；再强关 A 并生成 A 的有效完整签名参数，用 B 的 token 原样提交，随后由 A 提交同一参数 | B 越权提交返回 RPC 错误且不消耗 A 的请求或承诺 Cell；A 提交同一参数获 `Applied` 并完成双方链上结算与守恒 | Watchtower 提交未校验租户归属，或缺乏真实写权限与有效签名对照导致假阳性 | P0 |
| `LSP-WATCHTOWER-08` | - [x] 取得 A 在 T 强关成熟后的真实 `ExternalFundingRequired` 候选；固定 `D_A` 授权与输入/容量/费用不变，先验证原候选 `check-only` 通过，再仅将收款输出锁分别替换为 `operator_lock` 与第三方锁 `D_X` 执行 `check-only`，最后复核原候选并正常结算 | 两个收款锁变异均被真实 SDK 在 `unapproved on-chain destination` 拒绝且不产生签名或提交；原候选在变异前后均通过 `check-only` 并成功结算至 `D_A` | 容量与费用守恒掩盖收款地址被恶意替换 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- Hosted Watchtower 无 TLC 授权与隔离（PR #1783 `ExternalFundingRequired`）
  - 独立收款自出资结算与容量守恒：LSP-WATCHTOWER-01 [primary] -> SPEC-01
  - 缺本地批准拒签与显式批准后结算：LSP-WATCHTOWER-02 [primary] -> SPEC-02
  - 跨租户 Watchtower 状态读取隔离：LSP-WATCHTOWER-03 [primary] -> SPEC-03
  - 跨租户 Watchtower 签名提交隔离：LSP-WATCHTOWER-04 [primary] -> SPEC-03
  - 单变量收款锁替换 SDK check-only 拒绝：LSP-WATCHTOWER-08 [primary] -> SPEC-04
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：独立收款自出资结算与容量守恒

- Condition: A–T 私有 500/500 CKB 无 TLC 通道强关并达到完整承诺延迟，A 拥有独立 `D_A != operator_lock`。
- Expected: Watchtower 发出 `ExternalFundingRequired`，A 从自身收款额扣费（`<= 10_000` Shannon）并签名提交，双方结算至无剩余承诺，容量与费用守恒且 A 的结算交易不动用运营方备用 Cell。
- Observable: `get_watchtower_signing_status`、`submit_watchtower_signature` (`Applied`)、完整承诺链 CKB 交易与 `get_live_cell`。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)
- Source: explicit
- Testing: required

### SPEC-02：无本地批准拒签与显式批准后恢复

- Condition: 成熟 `ExternalFundingRequired` 到达但租户本地无 Watchtower 批准。
- Expected: `Agent.handle_event` 拒绝签名且多轮扫描内 A 零提交、份额未结算；显式批准后可沿原承诺或后继承诺完成结算。
- Observable: 真实 `Agent` 拒签错误、多轮 `get_watchtower_signing_status` 与 live cell 状态，以及批准后的已确认链上结算。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)
- Source: explicit
- Testing: required

### SPEC-03：Watchtower 读写按租户严格隔离

- Condition: 同一 Public T 下存在 A、B 两个有效租户，B 具备自身 Watchtower 读/写正向能力对照。
- Expected: B 无法读取 A 的待签请求，也无法提交 A 的真实有效签名；越权调用不破坏 A 的待签状态，A 使用原参数可正常 `Applied` 并完成结算。
- Observable: B 正向读写对照、B→A 原始 RPC 错误、A 前后状态一致与链上最终结算。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)
- Source: explicit
- Testing: required

### SPEC-04：SDK 拒绝单变量收款锁替换

- Condition: 已验证通过 `check-only` 的合法自出资结算候选，保持输入、容量、费用和 `D_A` 授权不变，仅篡改收款输出 lock。
- Expected: 替换为运营方锁或第三方锁均被 SDK 拒绝（`unapproved on-chain destination`），不签名不提交，原候选仍可正常通过并完成结算。
- Observable: 变异前后 SDK `handle_external_funding_watchtower_status` 返回与最终链上确认交易。
- Basis: [Fiber PR #1783](https://github.com/nervosnetwork/fiber/pull/1783)
- Source: explicit
- Testing: required

## 验证设计

- **复用既有 `HostedWallet` 与未修改 release FNN**：直接复用 `test_cases/fiber/devnet/watch_tower/` 中的 `HostedWallet`、`HostedWatchtowerTestBase` 与 `scripts/build_hosted_wallet.sh`，扩展了后继承诺血缘追踪、1 输入自出资结算与 `prepare_claim` / `check_claim_only` / `handle_unapproved_watchtower` 三个公开 SDK 入口，无需维护第二套 Watchtower Rust 驱动，且不改变 `LSP-WATCHTOWER-05..07` 行为。
- **零环境依赖**：无需任何 `LSP_*` 环境变量，通过标准 `pytest` 与 `make fiber_test_demo` 运行。
