# Hosted LSP 通道签名请求的租户隔离

## 导读

验证同一公共 Hosted LSP 的两个租户在开通各自私有外部签名通道时，签名请求的读取和提交严格隔离在所属租户命名空间内，且一个租户暂缓签名不会阻塞另一租户完成开通。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 及合并后的 [外部注资提交检查](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs#L4002-L4045) 与租户签名隔离实现。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

签名提交重试、进程重启、WebSocket 订阅、业务超时强关和 Watchtower 链上结算由其他评审文档分别覆盖。

## 需要你决定

三条用例和预期已确认并映射到 [test_channel_signing_isolation.py](../../test_cases/fiber/devnet/lsp/test_channel_signing_isolation.py)。

## 用例

公共 LSP 记为 T，A、B 为同一 T 上注册的两个租户，各自持有独立 RootSigner、持久化存储、真实租户 Biscuit 和私有通道 A–T、B–T。合并后的开通流程在钱包提交外部注资交易之前先进入初始承诺签名阶段；A、B 分别保存互不重叠的未签注资提案，在提交注资前冻结首份 `SignatureRequired`，完成隔离检查后再放行签名并提交各自原注资交易。

通过租户自身 `get_channel_signing_status`、`submit_channel_signature`、双侧 `list_channels` 及 CKB 链上注资交易确认观察结果。每条用例独立创建 A、B 租户和通道，单条耗时约 30–60 秒（不含首次 SDK 驱动编译）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-SIGN-01` | - [x] 同一 LSP 中 A、B 各自的私有通道均等待外部签名；A 使用自己的 token 查询并提交 SDK 生成的有效签名，继续完成开通，期间暂缓 B 的签名；随后恢复 B 签名 | A 的首次提交返回 `Applied`，A–T 两侧达到 `ChannelReady`；在恢复 B 签名前，B 的待签请求与通道状态保持不变；恢复后 B 的首次提交也返回 `Applied`，B–T 两侧达到 `ChannelReady` | 一个租户等待签名阻塞其他租户，或应用签名时误推进其他租户的通道 | P0 |
| `LSP-SIGN-02` | - [x] 同一 LSP 中 A、B 各自的私有通道均等待外部签名；A 用自己的有效 token 和 B 的真实 `channel_id` 查询签名状态，B 再对 A 做对称查询；随后各自正常签名 | 两次越权查询均返回找不到通道的 RPC 错误，不返回另一租户的待签内容；A、B 用自己的 token 复查时原请求和通道状态均未改变；各自正常签名后，两条通道在对应双方达到 `ChannelReady` | 通过已知通道 ID 读取其他租户的交易签名内容，或只读请求改变待签状态 | P0 |
| `LSP-SIGN-03` | - [x] 同一 LSP 中 A、B 各自的私有通道均等待外部签名；取得 B 的 SDK 对当前请求生成、尚未提交的完整有效签名体，由 A 的有效 token 原样提交；对 A 的签名体做对称操作；随后各所有者用自己的 token 提交原签名体 | 两次越权提交均返回找不到通道的 RPC 错误；两租户的原请求和通道状态均未改变；原签名体由所属租户首次提交时返回 `Applied`，继续签名后，两条通道在对应双方达到 `ChannelReady` | 仅凭有效签名绕过租户授权，或越权失败后请求被消耗、nonce 材料被改写而无法恢复开通 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 同一公共 LSP 内的签名隔离
  - A 的签名可在 B 等待时继续：LSP-SIGN-01 [primary] -> SPEC-01
  - 对称查询不跨租户：LSP-SIGN-02 [primary] -> SPEC-01
  - 对称提交不跨租户：LSP-SIGN-03 [primary] -> SPEC-01
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：签名请求按租户隔离

- Condition: 同一公共 LSP 的 A、B 均有真实的私有外部签名开通待签请求。
- Expected: 每个所有者可独立读写自己的签名请求并完成原通道开通；另一租户的凭证无法读取或提交它，且越权失败不损坏原请求。
- Observable: 有效租户凭证的 RPC 返回与错误、完整待签快照、双方 `ChannelReady` 及 CKB 上已确认的原注资输出。
- Basis: [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) · [外部注资提交检查](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/fiber/channel.rs#L4002-L4045)
- Source: explicit
- Testing: required

## 验证设计

- **真实黑盒入口**：通过标准 `pytest` 与默认 devnet FNN、`SharedFiberTest` 生命周期和自动构建的客户端 SDK 驱动运行；公共节点开启 `lsp` 服务、`rpc.biscuit_*` 与专用 WebSocket 订阅端口，通过公开注册、外部注资开通道和签名提交 RPC 驱动。
- **有效签名对照**：`LSP-SIGN-03` 跨租户提交的是真实 SDK 生成的完整有效签名体，确保拒绝来自租户隔离而非格式错误；随后由原所有者直接提交同一份签名体获得 `Applied`，证明原请求与 nonce 未受损。
- **独立判据**：越权后复核完整 `get_channel_signing_status` 与通道状态未变化；最终通过租户和公共节点双侧 `list_channels` 及 CKB `get_transaction` 核对同一 `channel_id`、原注资提案和已确认输出。
