# Hosted LSP 通道签名提交重试与短暂断线恢复

## 导读

验证同一租户在同一通道上重复提交最近已应用签名、同请求 ID 内容冲突、重放更旧签名，以及发生 HTTP 提交未送达或已应用但响应自然超时时，节点幂等去重与真实 SDK 通过 WebSocket 重新订阅恢复当前工作，且支付只结算一次。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的通道签名去重、事件订阅与外部注资开通契约。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

进程重启、跨业务截止强关、协作关闭与 Watchtower 结算由其他评审文档分别覆盖。

## 需要你决定

六条用例和预期已确认并映射到 [test_channel_signing_retry.py](../../test_cases/fiber/devnet/lsp/test_channel_signing_retry.py)。

## 用例

公共 LSP 记为 T，托管租户记为 A，支付场景的独立普通付款节点记为 P（路径 P—T—A，A–T 为私有外部签名通道）。记先后产生的不同请求为 R1、R2，对应真实 SDK 提交为 S1、S2。开通场景在钱包提交原注资提案前冻结 R1 或 R2，完成重试/断线检查后再由原 SDK 完成初始承诺并提交原注资一次。

HTTP 故障通过本地代理注入（断开未转发连接，或转发获得真实 `Applied` 后保持无响应直至 SDK 自然超时），恢复必须由同一 SDK 在新 WebSocket 连接上重新订阅 `channel_signing` 并收到当前工作驱动。单条用例耗时约 30–120 秒（不含首次 SDK 驱动编译）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-RETRY-01` | - [x] A–T 开通过程中，上一份有效签名已首次应用，下一份签名请求正在等待且尚未提交；所属租户连续三次原样重交上一份结果，再完成后续签名 | 首次为 `Applied`，三次重交均为 `AlreadyApplied`；下一份完整待签请求保持不变，重交不导致额外状态推进；继续签名后原通道双方达到 `ChannelReady`，对应同一笔注资 | 正常重试被当成当前请求不匹配，或旧结果消耗下一份请求、重复推进通道 | P0 |
| `LSP-RETRY-02` | - [x] A–T 开通时，上一份结果已应用、下一份仍待签；使用上一份请求 ID，分别仅更换部分签名、仅更换后续公开材料中的一个有效编码值，再重交原始结果并继续签名 | 两种内容冲突均被 FNN 拒绝；下一份完整请求保持不变；原始结果仍返回 `AlreadyApplied`，后续有效签名能让原通道双方就绪 | 仅按请求 ID 去重而吞掉冲突，或拒绝冲突时污染已应用记录及下一轮材料 | P1 |
| `LSP-RETRY-03` | - [x] A–T 完成开通且没有待签请求；取开通过程中最后两份依次应用、ID 不同的结果，先重交较早一份，再重交最后一份 | 较早结果被 FNN 拒绝，不能返回 `Applied` 或 `AlreadyApplied`；最后一份返回 `AlreadyApplied`；原通道仍为双方就绪、无待签，注资对应关系、余额和最新承诺交易哈希不变 | 误把所有历史签名当成可重放，或拒绝旧请求时破坏最近已应用记录 | P1 |
| `LSP-RETRY-04` | - [x] A–T 开通时，SDK 已保存有效 S1 但 FNN 未收到；不转发并断开该 HTTP 连接，继续拦住后续提交及重新订阅；观察同一 SDK 自行发起新的 WS 订阅请求，复核 R1 后放行 | S1 从未到达 FNN，冻结期间完整 R1 不变；同一 SDK 成功重新订阅并收到 R1，生成与原 S1 相同的提交体，首次上游结果为 `Applied`；原通道双方就绪，无重新注册或重开通道 | 未送达被误记已应用，或用测试查询冒充 SDK 自动恢复 | P1 |
| `LSP-RETRY-05` | - [x] A–T 开通时 FNN 已 `Applied` S1；不向 SDK 发送该 HTTP 响应头、正文或主动断线，让其自然经历 10 秒超时；观察原 SDK 自行重新建立 WS 订阅并收到 R2，保持 S2 未提交，重交 S1 后恢复签名 | 原 SDK 未收到 S1 响应且自然超时后重新订阅；真实 FNN 对原样 S1 返回 `AlreadyApplied`，完整 R2 不变；原 SDK 完成原通道开通，双方就绪、同一注资且无重复应用 | 把超时误认为未处理，或换传输后恢复检查失效并掩盖重复应用 | P0 |
| `LSP-RETRY-06` | - [x] P 经 T 支付 A 的一张普通发票；A 为该支付生成的首份承诺签名已应用，下一份仍待签；原样重交已应用结果三次，然后恢复全部后续签名 | 三次均为 `AlreadyApplied`，下一份完整请求不变；原支付 `Success`、原发票 `Paid`，相关通道无遗留 TLC 和待签请求；A 仅增加发票金额，P 仅减少金额加实际手续费，T 的净变化等于该手续费，通道均保持就绪 | RPC 看似幂等但重复扣款、重复入账，或支付已显示成功却遗留锁定资金和签名请求 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 提交幂等
  - 最近结果重复：LSP-RETRY-01 [primary] -> SPEC-01
  - 相同 ID 内容冲突：LSP-RETRY-02 [primary] -> SPEC-01
  - 更旧结果拒绝与最近结果保留：LSP-RETRY-03 [primary] -> SPEC-01
  - 支付重交仅结算一次：LSP-RETRY-06 [primary] -> SPEC-01
- 传输故障恢复
  - 请求未送达后重订阅恢复：LSP-RETRY-04 [primary] -> SPEC-02
  - 已应用但响应自然超时后重订阅恢复：LSP-RETRY-05 [primary] -> SPEC-02
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：最近已应用结果幂等

- Condition: 所属租户重交最近已应用结果、同 ID 内容冲突或更早的历史结果。
- Expected: 最近完整相同结果返回 `AlreadyApplied`；同 ID 冲突及更旧结果返回 JSON-RPC 错误；当前待签请求与业务资金不被重复推进。
- Observable: 真实 FNN JSON-RPC 返回、完整待签快照、双方通道状态、注资 outpoint、最新承诺交易哈希、支付与发票终态及四端余额。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [channel_signer.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-types/src/channel_signer.rs)
- Source: explicit
- Testing: required

### SPEC-02：传输失败后由真实 SDK 重新订阅恢复

- Condition: 真实 SDK 的 HTTP 提交未送达 FNN，或 FNN 已应用但 HTTP 响应自然超时。
- Expected: 同一 SDK 进程重新建立 WS 订阅，未送达工作首次应用为 `Applied`，已应用工作可幂等返回 `AlreadyApplied`，原通道完成并确认原注资。
- Observable: 同 PID 下的新 WS 连接、成功订阅及事件交付记录、HTTP 转发审计、真实 RPC 结果与链上确认注资。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [SDK EventStream](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/tests/fiber-lsp-sdk-agent/src/events.rs)
- Source: explicit
- Testing: required

## 验证设计

- **幂等直连核对**：`LSP-RETRY-01..03` 与 `LSP-RETRY-06` 的重交直接发往真实 FNN，代理不缓存或伪造 `AlreadyApplied`。冲突测试使用合法编码的替换字段，避免 JSON 解析失败掩盖内容冲突拒绝。
- **真实传输故障与恢复**：`LSP-RETRY-04` 在零上游转发下断开 HTTP 并拦截重订阅，先核对 R1 未变再放行；`LSP-RETRY-05` 取得真实 `Applied` 后不关闭连接、不回写响应，等待 SDK 自行超时并建立新 WS 订阅。
- **资金与稳定性**：`LSP-RETRY-06` 核对 P—T 与 A—T 四端支付前后增量、镜像一致、零 pending TLC 和 5 秒稳定窗口；开通类用例在 `SharedChannelSigningTestBase` 复用节点的同时为每条用例独立创建租户与通道。
