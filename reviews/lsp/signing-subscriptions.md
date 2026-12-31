# Hosted LSP WebSocket 签名订阅、浏览器凭证与过滤器

## 导读

验证 Hosted LSP 专用 WebSocket 签名订阅（`channel_signing`）的三组核心行为：
1. 基础订阅与生命周期：初始待签补发、实时推送、重连只补当前工作、真实 SDK 断线自恢复、租户隔离、operator 的 host 范围、同租户并存连接与按连接取消。
2. 浏览器 WebSocket 凭证接入：`fiber-rpc` 与 `base64url.bearer.authorization.fiber.<token>` 子协议握手协商、带/不带填充编码兼容、握手期畸形输入返回 HTTP 400、无效 Biscuit 返回 HTTP 401、有效但缺权限凭证升级后 RPC 拒绝，以及双租户隔离。
3. 订阅过滤参数：`options` 默认形式、显式/重复 `channel_ids`、空数组、非法格式 `-32602`、不可见或跨租户通道整体拒绝 `-32001`、256/257 长度边界，以及单字段数组兼容形式。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 及合并后的 [握手鉴权与订阅实现](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription.rs)。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

同一授权范围内多条待签通道的严格子集过滤、命名参数入口、订阅容量上限与 Watchtower 事件订阅不在本批范围内。

## 需要你决定

26 条用例（`LSP-SUBSCRIPTION-01..07, 10..28`；历史 `08/09` 已随旧单会话接管设计移除）均已确认并映射到：
- [test_signing_subscriptions.py](../../test_cases/fiber/devnet/lsp/test_signing_subscriptions.py)（`01..07, 10..13`）
- [test_browser_signing_subscriptions.py](../../test_cases/fiber/devnet/lsp/test_browser_signing_subscriptions.py)（`14..19`）
- [test_signing_subscription_filters.py](../../test_cases/fiber/devnet/lsp/test_signing_subscription_filters.py)（`20..28`）

## 用例

T 为启用认证和专用 `rpc.ws_listening_addr` 的公共 LSP，A、B 为托管租户，P 为普通节点。开通阶段在钱包提交外部注资前冻结首份待签 R1 与已保存提交 S1，并将测试节点 `external_funding_timeout_seconds` 设为 86,400 秒以覆盖完整检查。C 表示 WebSocket 连接，U 表示该连接返回的订阅 ID（保留字符串/数字 JSON 类型）；所有负向断言在 5 秒观察窗口后，都在原合法订阅上主动推进真实 R2 证明连接仍有效，最后恢复原 SDK 并提交原注资一次，核对双方 `ChannelReady` 与 CKB 链上确认输出。单条用例在类级共享节点下耗时约 20–50 秒。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-SUBSCRIPTION-01` | - [x] A–T 开通中冻结 R1，SDK 已保存 S1 但从未提交并退出；A 新建通道签名订阅，收到当前工作后复核 R1，再用原存储继续签名 | 返回订阅 ID U；U 收到与预存 R1 完全一致的待签内容；只读期间 R1 不变；恢复签名后原通道双方就绪，注资身份一致 | 初始工作遗漏、内容被截断，或订阅本身推进签名状态 | P0 |
| `LSP-SUBSCRIPTION-02` | - [x] A 订阅 U 已收到冻结 R1；应用真实 S1，冻结后续 S2；期间不重连、不查询，收到后再直连核对 R2，最后恢复签名 | S1 首次返回 `Applied`；原 U 主动收到不同请求 ID 的完整 R2，与随后查询一致；原通道最终双方就绪 | 实时通知漏发或发送旧内容，客户端只能靠查询继续 | P0 |
| `LSP-SUBSCRIPTION-03` | - [x] A/B 各有冻结 R1 并分别订阅；核对初始工作，依次应用各自 S1 并冻结各自 R2，在完整观察窗口及后续正向事件中检查归属，再完成两条原通道 | 各订阅只收到所属租户的完整 R1/R2，不含另一租户私有请求；两条原订阅均实际收到各自新 R2，最终两条原通道就绪 | 初始补发或实时通知跨租户泄露，或用失效连接的静默掩盖隔离错误 | P0 |
| `LSP-SUBSCRIPTION-04` | - [x] A 已有合法订阅及冻结 R1；分别以缺失 token、无效 token、有效但缺 `subscriptions` 写权限、有效但缺 `channel_signing` 读取权限的凭证发起连接，在升级成功时尝试订阅，每种失败后推进 A 到新的 R2 | 缺失或无效 token 的握手返回 HTTP 401；两个有效但缺权限的凭证握手为 101、`subscribe` 返回 JSON-RPC 错误；四种均无有效订阅及签名事件，原 A 订阅各自收到完整 R2，原通道可完成 | 未授权读取签名数据，或无效请求破坏已有合法订阅 | P1 |
| `LSP-SUBSCRIPTION-05` | - [x] A 的 C1/U1 已收到 R1，S1 从未应用；关闭 C1，用相同 token 新建 C2 并重新订阅，复核当前工作后完成签名 | C2 获得自己的有效订阅 U2，补发完整 R1；观察期间请求不推进；随后 U2 收到应用 S1 后的新 R2，原通道双方就绪 | 普通重连丢失未完成工作，或仍依赖已移除的会话参数恢复 | P0 |
| `LSP-SUBSCRIPTION-06` | - [x] 真实 SDK 已保存 S1，FNN 仍待 R1；确认 SDK 已处理完暂停事件后切断其真实 WS 连接，保持 PID、token 和存储，允许它自动恢复 | 原 SDK 自行建立新连接并成功订阅，收到完整 R1；它生成的提交体与原 S1 相同，首次到 FNN 返回 `Applied`；原通道就绪且注资不变 | 仅观察器能重连而真实 SDK 卡住、丢失已签记录或重新注册才能继续 | P0 |
| `LSP-SUBSCRIPTION-07` | - [x] S1 已 `Applied`、R2 冻结且未提交，关闭旧连接并重新订阅；收到 R2 后有界观察，再放行 S2 及后续签名并在同一订阅观察新状态 | 新订阅补发的完整当前请求是 R2，直到后续正向状态到达均不重放 R1；R2 未被订阅消耗；原通道最终就绪 | 重连误回放已完成请求，或用空连接静默掩盖恢复失败 | P0 |
| `LSP-SUBSCRIPTION-10` | - [x] A 的租户订阅已收到 R1；operator 建立 host 通道签名订阅，应用 A 的 S1 产生租户 R2 并有界观察，随后新建普通 T–P 通道产生 host 状态 | operator 订阅成功，收到新 T–P 通道的完整 host 状态；它不收到 A 的私有 R1/R2；A 原订阅收到自己的 R2 并可完成原通道。同一 A–T channel ID 的合法 host 状态不误判为泄露 | 沿用旧 operator 一律拒绝，或 operator 意外读取租户私有签名内容 | P0 |
| `LSP-SUBSCRIPTION-11` | - [x] A 有冻结 R1；用同一 token 在 C1、C2 各建立一个订阅，待两者收到 R1 后应用 S1 并冻结 R2，再完成原通道 | 两个连接各自的订阅都收到完整 R1 及新 R2；新订阅不替换旧订阅、不导致旧连接退出；原通道完成且只有一次签名推进 | 错把并存客户端当成旧式接管，导致原客户端失去工作 | P1 |
| `LSP-SUBSCRIPTION-12` | - [x] A 在同一连接建立 U1/U2，另一个连接建立 U3，三者已收到冻结 R1；取消 U1 并取得成功响应后才应用 S1 产生 R2，继续收集事件并完成原通道 | 取消 U1 返回 `true`；该连接仍可使用，U2/U3 均收到完整新 R2；U1 在观察期内不收到取消后产生的 R2；原通道正常完成 | 取消一个订阅误断整个连接或其他客户端，或已取消订阅继续接收新工作 | P1 |
| `LSP-SUBSCRIPTION-13` | - [x] A 在 C1/U1 与 C2/U2（两个 ID 不同）均收到冻结 R1；从 C2 尝试取消 C1 的 U1 及一个确定未知的 ID，然后应用 S1 产生 R2 并完成原通道 | 两次取消均返回 `false`；C1/U1 和 C2/U2 仍各自收到完整新 R2，原通道正常完成 | 仅凭订阅 ID 跨连接取消工作，或无效取消误伤合法订阅 | P1 |
| `LSP-SUBSCRIPTION-14` | - [x] A–T 冻结 R1，使用当前注册返回的原始 token，经浏览器凭证子协议建立订阅，应用真实 S1 后在原订阅等待 R2，再恢复原 SDK | token 为未填充 base64url；握手返回 101 且只协商 `fiber-rpc`、不回显凭证；订阅收到完整 R1/R2，R2 到达前不靠查询推进，原通道最终双方就绪且注资不变 | 新浏览器入口无法接入、泄露凭证或只有握手成功而不能收到工作 | P0 |
| `LSP-SUBSCRIPTION-15` | - [x] A–T 冻结 R1，取确有尾部填充的有效 A token，以去填充的浏览器子协议、带填充 Bearer、去填充 Bearer 在三连接订阅，再应用一次 S1 并完成原通道 | 三种输入解码为同一 token 字节；三连接各收到完整 R1/R2；浏览器仅协商 `fiber-rpc` 且不回显凭证，两个 Bearer 均无需提供该协议；原通道双方就绪、注资不变 | 旧编码输入不兼容、重复编码 token，或仅测没有实际填充的伪边界 | P1 |
| `LSP-SUBSCRIPTION-16` | - [x] A 的合法订阅已收到冻结 R1；分别以带凭证但缺 `fiber-rpc`、重复凭证、同时带 Bearer 和凭证子协议、空后缀、非法 base64url 后缀请求新握手，每种独立场景随后推进 A 到 R2 并恢复签名 | 五种请求实际送达服务端并返回 HTTP 400，不建立订阅；原合法订阅仍收到完整 R2，原通道双方就绪且注资不变；客户端本地拒绝不算通过 | 歧义凭证被接受、错误输入绕过握手检查，或误伤合法订阅 | P1 |
| `LSP-SUBSCRIPTION-17` | - [x] A 的合法订阅已有冻结 R1；另一连接以 `fiber-rpc` 和编码合法但内容不是有效 Biscuit 的凭证子协议请求握手，再推进 A 的 R2 并完成原通道 | 错误凭证的真实握手返回 HTTP 401，未升级、无订阅 ID 或签名事件；A 原订阅收到完整 R2，原通道就绪且注资不变 | 把编码校验误当 token 认证，或错误凭证仍能建立连接 | P1 |
| `LSP-SUBSCRIPTION-18` | - [x] A 的合法订阅已有冻结 R1；分别用签名有效且身份正确、仅缺订阅写权限或仅缺通道读取权限的浏览器凭证握手，证明互补权限可用后订阅，再各自推进 A 的 R2 并完成通道 | 两种输入均握手 101 且仅协商 `fiber-rpc`；缺写者签名查询成功、缺读者未知 ID 取消返回 `false` 而签名查询拒绝；`subscribe` 均 RPC 拒绝且无事件；原订阅收到 R2、原通道就绪且注资不变 | 浏览器入口绕过任一权限，或用全无权限 token 掩盖未执行另一项检查 | P1 |
| `LSP-SUBSCRIPTION-19` | - [x] A/B 各有冻结 R1，分别用各自有效浏览器凭证订阅；核对初始工作后依次应用各自 S1，在同一订阅收取各自 R2，再恢复两方原 SDK | 两连接握手 101 且仅协商 `fiber-rpc`；初始及实时事件只含所属租户完整 R1/R2，不出现对方私有状态；两个原订阅均收到正向 R2，两条原通道就绪且各自注资不变 | 凭证归一化丢失身份导致跨租户泄露，或用空连接静默掩盖隔离失败 | P0 |
| `LSP-SUBSCRIPTION-20` | - [x] A 唯一私有通道冻结 R1；同一连接分别省略 `options`、传 `null`、`{}`、`channel_ids: null` 建立订阅，再应用真实 S1 并完成原通道 | 四个订阅各收到完整 R1 和新 R2，订阅期间 R1 不被消耗；原通道双方就绪、原注资不变 | 默认参数被误当空集或不同默认形式行为不一致 | P1 |
| `LSP-SUBSCRIPTION-21` | - [x] A 冻结 R1；同连接用 `channel_ids: [A]` 和 `[A, A]` 订阅，应用 S1 后冻结 R2，再完成原通道 | 两订阅各收到完整 R1/R2，冻结观察期每份工作各一条；原通道就绪、原注资不变；仅证明单通道显式全集 | 显式选择漏事件或重复 ID 放大同一工作 | P1 |
| `LSP-SUBSCRIPTION-22` | - [x] A 冻结 R1；同连接建立默认对照与 `channel_ids: []` 订阅，推进 R2 后取消空订阅并完成原通道 | 空订阅获得有效 ID，初始及 R2 后完整窗口均无该 ID 通知，取消返回 `true`；对照收到完整 R1/R2，原通道就绪 | 空数组被当默认全集，或失效订阅静默造成假通过 | P1 |
| `LSP-SUBSCRIPTION-23` | - [x] A 合法订阅已有 R1；按四个独立组逐项提交共 16 个 topic/options/channel_ids 格式错误，每组随后产生 R2 并完成原通道 | 每项均由服务端返回 `-32602`、无订阅 ID 或遗留事件；每组原合法订阅收到完整 R2，原通道就绪且注资不变 | 参数校验缺失、把客户端拒绝当成功，或错误请求损坏原订阅 | P1 |
| `LSP-SUBSCRIPTION-24` | - [x] A 合法订阅已有 R1，确认 X 为不存在的合法 Hash；同连接依次订阅 `[X]`、`[A, X]`、`[X, A]`，再推进 R2 并完成原通道 | 三次均 `-32001` 且整次拒绝，无部分订阅或孤立通知；原合法订阅收到完整 R2，原通道就绪且注资不变 | 静默跳过未知 ID 或仅因列表顺序不同建立部分订阅 | P1 |
| `LSP-SUBSCRIPTION-25` | - [x] A/B 各冻结 R1 且各自合法订阅可读；A 连接依次订阅 `[B]`、`[A, B]`、`[B, A]`，再依次推进两方 R2 并完成两条原通道 | 三次均 `-32001` 且整次拒绝，A 全连接无 B 私有工作或孤立通知；原 A/B 订阅均收到自己的完整 R2，两通道就绪且各自注资不变 | 过滤绕过租户隔离，或混合列表部分接受导致泄露 | P0 |
| `LSP-SUBSCRIPTION-26` | - [x] A 冻结 R1；以 256 个重复 A 组成 `channel_ids` 建立订阅，推进并冻结 R2，再完成原通道 | 订阅成功，冻结观察期 R1/R2 各一条完整工作，原通道就绪且注资不变；不代表 256 条不同通道覆盖 | 上限边界错误或去重不当放大通知 | P1 |
| `LSP-SUBSCRIPTION-27` | - [x] A 合法订阅已有 R1；以 257 个重复 A 请求订阅，随后推进 R2 并完成原通道 | 请求返回 `-32001`、无订阅 ID 或遗留通知；原合法订阅仍收到完整 R2，原通道就绪且注资不变 | 先去重后校验使超长原数组被接受 | P1 |
| `LSP-SUBSCRIPTION-28` | - [x] A 冻结 R1；同连接建立默认对照及 `options` 为 `[null]`、`[[]]`、`[[A]]` 的三个订阅，推进 R2、取消空订阅并完成原通道 | 三者分别等价于全集、空集、单 A，非空者收到完整 R1/R2、空者无事件且取消 `true`；原通道就绪且注资不变 | 把可接受的顺序字段形式误测为非法，或不同形式选择错集合 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 当前工作与实时推送
  - 初始完整待签：LSP-SUBSCRIPTION-01 [primary] -> SPEC-01
  - 同订阅下一请求：LSP-SUBSCRIPTION-02 [primary] -> SPEC-01
  - 未提交请求重连补发：LSP-SUBSCRIPTION-05 [primary] -> SPEC-01
  - 已应用历史不重放：LSP-SUBSCRIPTION-07 [primary] -> SPEC-01
- 认证、权限与隔离
  - 双租户初始与后续事件隔离：LSP-SUBSCRIPTION-03 [primary] -> SPEC-02
  - 缺失/无效凭证及缺权限拒绝：LSP-SUBSCRIPTION-04 [primary] -> SPEC-02
  - operator 的 host 范围：LSP-SUBSCRIPTION-10 [primary] -> SPEC-02
- SDK 自动恢复
  - 同进程真实断线重订阅：LSP-SUBSCRIPTION-06 [primary] -> SPEC-03
- 并存订阅与连接级取消
  - 同租户多连接并存：LSP-SUBSCRIPTION-11 [primary] -> SPEC-04
  - 本连接取消一个订阅：LSP-SUBSCRIPTION-12 [primary] -> SPEC-04
  - 跨连接与未知 ID 取消返回 false：LSP-SUBSCRIPTION-13 [primary] -> SPEC-04
- 浏览器子协议凭证接入
  - 原始注册 token 握手与工作交付：LSP-SUBSCRIPTION-14 [primary] -> SPEC-05
  - 同一 token 的三种编码/入口兼容：LSP-SUBSCRIPTION-15 [primary] -> SPEC-05
  - 五种畸形/歧义握手拒绝（HTTP 400）：LSP-SUBSCRIPTION-16 [primary] -> SPEC-06
  - 编码合法但无效 Biscuit 握手拒绝（HTTP 401）：LSP-SUBSCRIPTION-17 [primary] -> SPEC-07
  - 缺写/缺读分别 RPC 拒绝且互补权限可用：LSP-SUBSCRIPTION-18 [primary] -> SPEC-07
  - 浏览器双租户隔离：LSP-SUBSCRIPTION-19 [primary] -> SPEC-07
- 通道过滤参数
  - 四种默认形式：LSP-SUBSCRIPTION-20 [primary] -> SPEC-08
  - 显式与重复 ID：LSP-SUBSCRIPTION-21 [primary] -> SPEC-08
  - 空数组过滤：LSP-SUBSCRIPTION-22 [primary] -> SPEC-08
  - 16 种格式错误（-32602）：LSP-SUBSCRIPTION-23 [primary] -> SPEC-09
  - 未知 ID 与混合顺序整拒（-32001）：LSP-SUBSCRIPTION-24 [primary] -> SPEC-10
  - 跨租户 ID 与混合顺序整拒（-32001）：LSP-SUBSCRIPTION-25 [primary] -> SPEC-10
  - 256 项上限与去重：LSP-SUBSCRIPTION-26 [primary] -> SPEC-09
  - 257 项在去重前拒绝：LSP-SUBSCRIPTION-27 [primary] -> SPEC-09
  - 单字段数组顺序兼容形式：LSP-SUBSCRIPTION-28 [primary] -> SPEC-11
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：建立订阅补发当前待签，状态变化持续推送

- Condition: 已认证的所属租户订阅 `channel_signing`，存在冻结待签请求，随后真实应用该请求。
- Expected: 新订阅收到当前完整待签，同一订阅持续接收后续状态；重连只补发当前未完成工作，不回放已应用历史。
- Observable: 订阅 ID、完整 typed notification、直连查询、提交结果及原通道终态。
- Basis: [subscription.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription.rs)
- Source: explicit
- Testing: required

### SPEC-02：凭证决定认证、权限与作用域

- Condition: 客户端携带缺失、无效、缺权限、租户或 operator 凭证连接并订阅。
- Expected: 缺失或无效凭证在握手阶段返回 HTTP 401；缺权限凭证升级 101 后在 `subscribe` 返回 JSON-RPC 错误；租户只收自身私有工作，operator 仅收 host 状态。
- Observable: 实际 HTTP 状态码、RPC 错误、各订阅收到的完整事件与合法订阅后续正向事件。
- Basis: [rpc/mod.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/mod.rs) · [subscription.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription.rs)
- Source: explicit
- Testing: required

### SPEC-03：真实 SDK 断线后自动重订阅并继续原签名

- Condition: SDK 已确认处理完暂停事件后切断其真实 WS 连接，保留 PID、token 与文件存储。
- Expected: 原 SDK 自行重连、重新订阅、收到原 R1 并提交相同 S1 获得首次 `Applied`，完成原通道。
- Observable: 同 PID 下的新 WS 连接、成功订阅、交付帧、HTTP 转发记录及原注资通道终态。
- Basis: [SDK EventStream](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/tests/fiber-lsp-sdk-agent/src/events.rs)
- Source: explicit
- Testing: required

### SPEC-04：并存订阅独立且取消受连接所有权约束

- Condition: 同一租户在同连接或不同连接建立多个订阅并调用 `unsubscribe`。
- Expected: 各连接订阅独立接收工作；取消本连接 ID 返回 `true`，跨连接或未知 ID 返回 `false` 且不影响保留订阅。
- Observable: 各订阅 ID、取消布尔值、取消后新 R2 的投递去向。
- Basis: [subscription.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription.rs)
- Source: explicit
- Testing: required

### SPEC-05：浏览器子协议接入与 base64url 编码兼容

- Condition: 通过 `fiber-rpc` 与 `base64url.bearer.authorization.fiber.<token>` 子协议或 Bearer header 接入。
- Expected: 未填充注册 token 可直接接入；带/不带尾部填充的同一 token 兼容；成功响应仅协商 `fiber-rpc` 且不回显凭证。
- Observable: HTTP 101、`Sec-WebSocket-Protocol` 响应头、完整 R1/R2 及原通道终态。
- Basis: [subscription.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription.rs) · [lsp/token.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/lsp/token.rs)
- Source: explicit
- Testing: required

### SPEC-06：畸形与冲突浏览器凭证在握手期拒绝

- Condition: 缺 `fiber-rpc`、重复凭证、同时带 header 与子协议、空后缀或非法 base64url 后缀。
- Expected: 服务端返回 HTTP 400，不升级连接，不干扰已有合法订阅。
- Observable: 服务端实际 HTTP 400、原订阅后续 R2 与原通道终态。
- Basis: [rpc/middleware.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/middleware.rs)
- Source: explicit
- Testing: required

### SPEC-07：浏览器入口保留认证、细粒度权限与租户隔离

- Condition: 编码合法但无效 Biscuit、缺单一权限凭证或 A/B 有效浏览器凭证。
- Expected: 无效 Biscuit 返回 HTTP 401；缺单一权限者升级后互补权限可用、`subscribe` 被拒；A/B 严格隔离。
- Observable: HTTP 401/101、互补 RPC 正向结果、`subscribe` 错误、A/B 事件归属与原通道终态。
- Basis: [rpc/mod.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/mod.rs) · [subscription.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription.rs)
- Source: explicit
- Testing: required

### SPEC-08：过滤对象选择授权全集、显式通道或空集

- Condition: 在 `channel_signing` 上传入省略、`null`、`{}`、`channel_ids: null`、`[A]`、`[A, A]` 或 `[]`。
- Expected: 默认形式与显式/重复 A 均收到完整 R1/R2 且不放大事件；空数组成功订阅但不收事件且可取消。
- Observable: 订阅 ID、事件计数、空订阅取消结果与原通道终态。
- Basis: [subscription/service.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription/service.rs)
- Source: explicit
- Testing: required

### SPEC-09：参数解码失败与数组长度超限分层拒绝

- Condition: 提交非法 topic/options/Hash 或 256/257 项 `channel_ids`。
- Expected: 格式解码失败返回 `-32602`；256 项重复有效 A 接受并去重；257 项在去重前返回 `-32001`。
- Observable: 同请求 ID 的 JSON-RPC 错误码、无孤立通知与原订阅继续收到 R2。
- Basis: [subscription/service.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription/service.rs)
- Source: explicit
- Testing: required

### SPEC-10：不可见或跨租户通道导致整次订阅拒绝

- Condition: 过滤列表包含不存在 Hash X、另一租户通道 B 或与自身通道 A 混合。
- Expected: 单个及两种混合顺序均返回 `-32001` 且整体拒绝，无部分订阅或事件泄露。
- Observable: 错误码、A 全连接帧归属、原 A/B 订阅各自收到 R2 及双通道终态。
- Basis: [subscription/service.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/subscription/service.rs)
- Source: explicit
- Testing: required

### SPEC-11：单字段 options 顺序数组兼容形式

- Condition: 使用 `[null]`、`[[]]`、`[[A]]` 作为 `options` 位置参数。
- Expected: 分别等价于默认全集、空集和单通道 A，事件集合与对象形式一致。
- Observable: 与对象对照一致的 R1/R2、空订阅取消 `true` 及原通道终态。
- Basis: [fiber-json-types/src/subscription.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-json-types/src/subscription.rs)
- Source: explicit
- Testing: required

## 验证设计

- **共享节点 + 独立租户**：三个订阅测试文件均基于 `SharedSubscriptionTestBase`（继承 `SharedFiberTest`），类内共享 CKB 与公共 FNN，每条测试方法创建独立租户、独立钱包、独立私有通道和独立观察器，支持单跑与换序运行。
- **真实服务器判定**：所有 HTTP 400/401、JSON-RPC `-32602`/`-32001` 拒绝均来自真实 FNN 响应，且每组拒绝后在原合法订阅上推进真实 R2 排除连接损坏或静默假通过。
- **凭证构造边界**：缺单一权限凭证与 operator 订阅凭证由本地 SDK 驱动基于 devnet 测试 Biscuit 私钥签发，不修改产品代码。
