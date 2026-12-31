# Hosted LSP 主流程与 SDK / FNN 进程重启恢复

## 导读

验证真实外部签名 SDK 在完整授权校验下的正常开通、收款与协作关闭主流程，以及在开通、支付撤销和协作关闭的明确签名检查点上强制终止 SDK 或正常重启整个 Hosted FNN 后，保留原存储与原数据恢复同一业务且不重复结算，并覆盖连续十笔付款中第 9 笔重启 SDK 的累积历史恢复。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的 Hosted 外部签名持久化、SDK 文件存储与 FNN 重启恢复契约。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

跨业务截止强关、Watchtower 链上结算、断电写盘原子性与跨版本数据迁移不在本批范围内。

## 需要你决定

八条用例和预期已确认并映射到 [test_channel_signing_recovery.py](../../test_cases/fiber/devnet/lsp/test_channel_signing_recovery.py)。

## 用例

拓扑为 P—T—A：T 为启用认证的公共 LSP，A 为托管租户，P 为独立普通付款节点；A–T 为双方各 500 CKB 的私有外部签名通道，P–T 为 P 注资 1,000 CKB 的公共通道。开通重启类用例（`LSP-RECOVERY-02..04`）在提交外部注资前冻结初始签名检查点，恢复后再提交原注资一次；支付与关闭类用例（`LSP-RECOVERY-01, 05..08`）先完成外部注资开通，再执行单笔或连续十笔收款（每笔 1,000,000 Shannon）及协作关闭。

SDK 重启强制终止旧进程、仅删除可重建状态文件并保留原文件存储启动新 PID；FNN 重启正常停止节点并保留原数据目录重启新 PID（同时核对 `lsp_get_payment_delivery` 持久记录）。每条用例使用独立节点环境，单条耗时约 1–4 分钟（`LSP-RECOVERY-08` 约 3–5 分钟）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-RECOVERY-01` | - [x] 在同一新版 FNN/SDK 下，A 按本地批准的参数开通 A–T；A 创建并授权一笔普通发票，由 P 支付一次，在 SDK 记录该 TLC 的有效承诺后批准兑现；支付完成后保存关闭授权，由 T 协作关闭 A–T，全程不注入重启 | 原通道双方就绪；原支付为 `Success`、发票为 `Paid`，TLC 清空，四端余额只发生一次金额及实际路由费对应的变化；随后原通道关闭，关闭交易确认，双方收到约定余额扣除各自关闭费用后的输出 | 新版授权准备不足导致所有故障测试失去正常流程对照，或主流程看似完成但资金结果错误 | P0 |
| `LSP-RECOVERY-02` | - [x] A–T 开通中，SDK 已保存 S1 但未送达 FNN；强制结束 SDK，以原存储启动新 PID，不重新绑定或批准开通，通过新进程的 WS 订阅恢复 R1 | 租户身份、token、绑定和完整 R1 不变；新 SDK 成功订阅并实际收到 R1，生成与 S1 相同的提交体，首次送达为 `Applied`；原通道双方就绪、对应原注资且无额外通道 | 重启丢失已签记录或授权，或仅查询正常却误判 SDK 已恢复 | P0 |
| `LSP-RECOVERY-03` | - [x] A–T 开通中，在转发 S1 前阻断向 SDK 交付后续 WS 事件及新订阅；FNN `Applied` S1 后扣住 HTTP 响应，确认 R2 未交付旧 SDK、S2 未应用即强制结束 SDK；原存储启动新 PID，通过新订阅恢复 R2 并重交 S1 | 旧 SDK 没有获知 S1 结果或 R2；新 SDK 订阅实际收到完整 R2 且无需重新授权；真实 FNN 对 S1 返回 `AlreadyApplied`，R2 不变；放行后原通道双方就绪，通道及注资身份不变 | WS 提前泄露下一请求使未知结果检查点失真，或重启重复应用并吞掉下一请求 | P0 |
| `LSP-RECOVERY-04` | - [x] A–T 开通中冻结完整 R1 及未送达的有效 S1；暂缓交付和提交，正常停止整个 FNN，以原数据重启并复核 R1；SDK 保持原 PID，自行重新订阅后恢复原签名 | 原 token 查询完整 R1 不变；同一 SDK 的新订阅实际收到 R1，原签名首次应用为 `Applied`；原通道双方就绪且对应原注资，无重新注册或重开通道 | 节点仅能冷读存储却无法恢复订阅和执行，或恢复时丢失原待签 | P0 |
| `LSP-RECOVERY-05` | - [x] P 向 A 支付一次，关联承诺签名 S1 已 `Applied`、R2 尚未应用；暂缓 SDK 事件交付及后续提交，正常停止整个 FNN 并用原数据重启；同一 SDK 重新订阅恢复 R2，重交 S1 再放行 | FNN 保留最近已应用记录、持久 delivery 记录和完整 R2；原 SDK 同 PID 的新订阅实际收到 R2；S1 返回 `AlreadyApplied` 且 R2 不变；P–T 重连后原支付 `Success`、发票 `Paid`、TLC 清空，四端余额只结算一次且路由费一致 | FNN 重启丢失去重或订阅恢复能力，造成重复扣款或原支付卡住 | P0 |
| `LSP-RECOVERY-06` | - [x] P 向 A 支付一次，SDK 已保存发票、兑现授权及该支付 `SendRevokeAndAck` 的签名，但未送达 FNN；强制结束 SDK，以原存储启动新 PID，经新订阅恢复原请求，不重新登记授权 | 新 SDK 成功订阅并实际收到原完整请求，从原历史及授权生成相同提交体，首次送达为 `Applied`；原支付 `Success`、发票 `Paid`、通道就绪、TLC 清空，四端余额只结算一次，无须重新发起支付 | 恢复丢失撤销历史或授权，或未真正消费订阅却误判支付恢复 | P0 |
| `LSP-RECOVERY-07` | - [x] A–T 收款完成且无 TLC，A 已保存精确关闭费用授权；T 协作关闭，SDK 已保存 `SendClosingSigned` 签名但未提交时强制退出；以原存储启动新 PID，经新订阅恢复原请求，不重新批准关闭 | 新 SDK 实际收到原完整关闭请求并生成相同提交体，首次送达为 `Applied`；原注资被对应关闭交易花费一次且确认，两个输出的脚本与金额符合支付后余额和各自批准费用，原通道关闭 | 恢复丢失关闭授权或余额历史，或关闭资金少返、多返和付错地址 | P0 |
| `LSP-RECOVERY-08` | - [x] 同一 P–T 与 T–A 两条通道、同一 SDK 存储串行收款：前 8 笔各成功，第 9 笔 `SendRevokeAndAck` 签名已保存未提交时强制退出 SDK，以原存储及身份新进程恢复第 9 笔，随后完成第 10 笔；每笔 1,000,000 Shannon、唯一 hash、只发送一次 | 第 9 笔新 SDK 收到原完整请求并生成相同提交体，首次实际提交 `Applied`，无重新授权；十笔均 `Success`/`Paid` 且各只结算一次，原通道/注资不变，每笔及累计四端金额与实际路由费一致，无残留 TLC/锁定；重启不改变前 8 笔结果，第 10 笔证明后续可用 | 单笔测试遗漏历史积累后的恢复错误、重复扣款/收款，或重启只能完成旧付款而无法继续新业务 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 正常主流程
  - 开通、收款与协作关闭：LSP-RECOVERY-01 [primary] -> SPEC-01
- SDK 原存储重启
  - 开通签名已保存未送达：LSP-RECOVERY-02 [primary] -> SPEC-02
  - 开通已应用但结果未知：LSP-RECOVERY-03 [primary] -> SPEC-02
  - 支付撤销签名已保存未送达：LSP-RECOVERY-06 [primary] -> SPEC-02
  - 协作关闭签名已保存未送达：LSP-RECOVERY-07 [primary] -> SPEC-02
- FNN 原数据重启
  - 开通待签请求保留：LSP-RECOVERY-04 [primary] -> SPEC-03
  - 支付去重与持久 delivery 保留：LSP-RECOVERY-05 [primary] -> SPEC-03
- 同一通道累积付款历史
  - 前 8 笔完成、第 9 笔原存储重启恢复、第 10 笔继续及累计账本核对：LSP-RECOVERY-08 [primary] -> SPEC-04
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：正常外部签名授权与资金闭环

- Condition: 真实 SDK 按本地批准意图完成开通、普通发票收款和协作关闭。
- Expected: 签名验证全程启用，原支付仅结算一次，协作关闭交易在链上确认且输出脚本、金额及费用与批准约定一致。
- Observable: 双方通道状态、支付/发票终态、四端余额、TLC 清零及链上确认的协作关闭交易。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [hosted-lsp-remote-signer.md](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/docs/notes/hosted-lsp-remote-signer.md)
- Source: explicit
- Testing: required

### SPEC-02：SDK 原文件存储恢复当前签名工作

- Condition: SDK 在开通、支付撤销或协作关闭签名检查点退出，保留原文件存储启动新 PID。
- Expected: 新进程通过新 WS 订阅获得当前请求，保留原身份、绑定、授权和已签历史，无需重新授权即可生成相同提交体并完成原业务。
- Observable: 旧/新 PID、新订阅事件交付记录、控制调用记录未新增旧授权、首次上游 `Applied` 及原业务终态。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [SDK store](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/tests/fiber-lsp-sdk-agent/src/store.rs)
- Source: explicit
- Testing: required

### SPEC-03：FNN 原数据重启保留待签、去重与持久 delivery

- Condition: 整个 Hosted FNN 正常停止后以原数据目录重启，SDK 保持原 PID。
- Expected: 持久化的待签请求、最近已应用去重记录与 `lsp_get_payment_delivery` 均保留；原 SDK 自动重订阅恢复，重交原签名返回 `AlreadyApplied`，业务不重复结算。
- Observable: FNN 旧/新监听 PID、同 SDK PID、重订阅交付、RPC 去重回执、持久 delivery 字段及四端余额。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [lsp/service.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/lsp/service.rs)
- Source: explicit
- Testing: required

### SPEC-04：同一通道累积多笔付款历史后仍可恢复并继续支付

- Condition: 同一 P–T 与 A–T 通道及同一 SDK 存储连续完成 8 笔付款，第 9 笔 `SendRevokeAndAck` 已保存未提交时终止 SDK 并以原存储重启。
- Expected: 第 9 笔由新 PID 恢复同一请求并首次 `Applied`，随后第 10 笔在同一通道继续完成；十笔均 `Success`/`Paid`，逐笔与累计四端资金及路由费守恒。
- Observable: 十个唯一 payment hash 的历史终态与费用、逐笔及累计四端余额、新 PID 订阅与首次转发审计、原通道 outpoint。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [signer.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lsp-sdk/src/signer.rs)
- Source: explicit
- Testing: required

## 验证设计

- **纯黑盒参数来源**：协作关闭预期输出直接从公开 RPC `open_channel_with_external_funding` 返回的 `opening_context`（双方准备金、对端关闭脚本）和交易结构费率计算，不读取节点私有 RocksDB。
- **独立隔离节点**：八条用例继承 `ChannelSigningTestBase`（每方法独立 FNN），保证节点重启、关闭交易与多笔状态互不污染。
- **真实恢复判据**：`LSP-RECOVERY-03` 在转发 S1 前同步冻结所有 WS 连接交付，确保旧 SDK 未获知 R2；所有恢复均核对首次上游 `Applied`、未重新登记旧授权、四端余额与 5 秒稳定观察。
