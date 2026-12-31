# Hosted LSP 租户边界：查询与运维 RPC

## 导读

验证 Hosted LSP 租户凭证与 operator 凭证在 RPC 边界上的隔离能力：
1. 发票查询与运维权限边界（`LSP-TENANT-QUERY-01..02`、`LSP-ADMIN-AUTH-01..03`）：默认命名空间隔离、显式 `tenant_id` 越权拒绝、tenant token 不能调用 `lsp_list_tenants`、`lsp_evict_tenant` 及 operator-only 方法 `parse_invoice`。
2. 真实出站付款后的原生 `get_payment` 隔离（`LSP-TENANT-QUERY-04..06`）：A、B 各自完成真实出站付款后，默认查询隔离、显式自身允许/跨租户目标授权拒绝、operator 按显式 `tenant_id` 精准切换命名空间。

依据为 [Fiber PR #1623](https://github.com/nervosnetwork/fiber/pull/1623) 的租户查询解析、Biscuit 权限规则与 payment backend 绑定实现。测试基线为 `v0.11.0`，被测 FNN 为默认 devnet 构建。

有 pending 工作时的 eviction 门禁、`list_payments` 分页及未注册/已驱逐租户查询不在本批范围内。

## 需要你决定

八条用例（历史撤回的 `LSP-TENANT-QUERY-03` 不复用）已确认并映射到：
- [test_tenant_boundaries.py](../../test_cases/fiber/devnet/lsp/test_tenant_boundaries.py)（`LSP-TENANT-QUERY-01..02`、`LSP-ADMIN-AUTH-01..03`）
- [test_tenant_payment_queries.py](../../test_cases/fiber/devnet/lsp/test_tenant_payment_queries.py)（`LSP-TENANT-QUERY-04..06`）

## 用例

同一公共 LSP T 上注册两个真实托管租户 A、B，各自持有有效 tenant Biscuit 和已就绪的外部签名私有通道 A–T、B–T；P 为普通收款节点（已就绪公共通道 P–T）。发票与权限用例（`test_tenant_boundaries.py`）和付款查询用例（`test_tenant_payment_queries.py`）均在类内共享真实双租户环境，各方法独立创建唯一发票或两笔真实出站付款（每笔 1,000,000 Shannon，不同 `payment_hash`）并核对查询前后状态与资金不变。单条用例耗时约 5–60 秒（含首次建图约 1–2 分钟）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LSP-TENANT-QUERY-01` | - [x] A/B 各有真实 Open 发票；B 不带 `tenant_id` 查 A 的 payment hash，再查自己的发票，A 查自己的发票 | B 查 A 返回发票不存在；B、A 查自己均成功；A 发票内容和状态不变 | 默认查询回退到 public/A 命名空间，读取其他租户发票 | P0 |
| `LSP-TENANT-QUERY-02` | - [x] B 带 `tenant_id=A` 查 A 的发票；operator 带 `tenant_id=A` 查同一发票；A 再查自己 | B 被拒绝且不返回 A 内容；operator 正向读到 A；A 发票状态不变 | `tenant_id` 被静默忽略/回退自身，导致显式越权或无法区分正确拒绝 | P0 |
| `LSP-ADMIN-AUTH-01` | - [x] A 用 tenant token 调 `lsp_list_tenants`，随后调一个允许的租户方法；operator 调 `lsp_list_tenants` | A 的列表调用被拒绝，正向租户方法成功；operator 列表成功且包含 A/B | tenant token 获得 operator 列表权限，或 token 失效导致假拒绝 | P0 |
| `LSP-ADMIN-AUTH-02` | - [x] A 用 tenant token 分别调用 `lsp_evict_tenant` 驱逐 B 和 A 自己；两次调用后只由 operator 读取状态，不再调用任何 A/B tenant client | 两次 evict 均被拒绝；A/B 仍为 Active，channels 的 `channel_id` 集合不变，`active_tenants`/`registered_tenants` 不变；operator 列表仍成功 | 越权 evict 成功，或后置 tenant 读取把 runtime 重新拉起而漏掉越权 | P0 |
| `LSP-ADMIN-AUTH-03` | - [x] A 用 tenant token 调 `parse_invoice` 解析自己的 invoice address，再调 `get_invoice` | `parse_invoice` 被拒绝；`get_invoice` 成功；不会因 tenant 有 `read("invoices")` 而放行 operator-only 方法 | operator-only 分类回归，tenant token 误用 `parse_invoice` | P1 |
| `LSP-TENANT-QUERY-04` | - [x] A/B 各完成一笔不同 hash 的真实出站付款；各用自身 tenant token、不带 `tenant_id` 查询自己的及另一方的 hash | 自己的付款为原 `Success` 记录，交叉查询返回 payment session 不存在且不泄露记录；查询后原历史、资金及零锁定状态不变 | 默认查询错误落到 public/其他租户，或 token/数据无效造成假隔离 | P0 |
| `LSP-TENANT-QUERY-05` | - [x] A/B 各有真实成功付款；各自显式指定自身 ID 查自己，再指定另一方 ID 查对方，最后重读自身 | 显式自身查询成功；跨租户明确因目标授权被拒，不以 not found 代替；合法读取继续成功，原历史、资金及零锁定状态不变 | 忽略 `tenant_id`、跨租户读取，或所有请求都失败掩盖授权错误 | P0 |
| `LSP-TENANT-QUERY-06` | - [x] A/B 各有真实成功付款；具备 payments/lsp 读取权限的 operator 分别指定所有者查询，再将同一 hash 的目标改为另一租户 | 所有者目标返回与 A/B 各自快照一致的记录，另一目标返回 payment session 不存在；原历史、资金及零锁定状态不变 | operator 目标被忽略或回退 public，只有成功响应却读错 namespace | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- Hosted 租户查询与运维边界
  - 默认发票查询命名空间：LSP-TENANT-QUERY-01 [primary] -> SPEC-01
  - 显式 `tenant_id` 发票查询：LSP-TENANT-QUERY-02 [primary] -> SPEC-02
  - 运维读 RPC 拒绝（`lsp_list_tenants`）：LSP-ADMIN-AUTH-01 [primary] -> SPEC-03
  - 运维写 RPC 拒绝（`lsp_evict_tenant`）：LSP-ADMIN-AUTH-02 [primary] -> SPEC-04
  - operator-only 分类拒绝（`parse_invoice`）：LSP-ADMIN-AUTH-03 [primary] -> SPEC-05
  - 真实出站付款默认查询隔离：LSP-TENANT-QUERY-04 [primary] -> SPEC-06
  - 真实出站付款显式目标授权：LSP-TENANT-QUERY-05 [primary] -> SPEC-07
  - operator 显式 `tenant_id` 付款查询切换：LSP-TENANT-QUERY-06 [primary] -> SPEC-08
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：默认发票查询仅落入调用者命名空间

- Condition: A/B 均已注册并各自持有 Open 发票。
- Expected: B 不带 `tenant_id` 查 A 的 hash 返回不存在；A、B 查各自发票均成功且状态不变。
- Observable: 交叉查询 JSON-RPC 错误与各自 `get_invoice` 完整返回。
- Basis: [rpc/tenant.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/tenant.rs)
- Source: explicit
- Testing: required

### SPEC-02：显式 `tenant_id` 发票查询区分越权与 operator 合法目标

- Condition: A 持有 Open 发票；B 与 operator 分别带 `tenant_id=A` 查询。
- Expected: B 被拒绝且不泄露内容；operator 成功读取 A 发票；A 发票状态不变。
- Observable: B 拒绝错误、operator 正向查询结果与 A 复查结果。
- Basis: [rpc/tenant.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/tenant.rs)
- Source: explicit
- Testing: required

### SPEC-03：tenant token 不能调用 operator 读 RPC

- Condition: A 持有有效 tenant token，调用 `lsp_list_tenants`。
- Expected: `lsp_list_tenants` 被拒绝；A 调用允许的租户方法成功；operator 调用 `lsp_list_tenants` 返回含 A/B 的列表。
- Observable: A 拒绝错误、A 正向调用结果与 operator 列表。
- Basis: [rpc/biscuit.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/biscuit.rs)
- Source: explicit
- Testing: required

### SPEC-04：tenant token 不能调用 `lsp_evict_tenant`

- Condition: A/B 均为 Active runtime；A 用 tenant token 依次驱逐 B 与自己。
- Expected: 两次均被拒绝；仅通过 operator 查询确认 A/B 仍 Active、`channels` 与 `active_tenants`/`registered_tenants` 不变。
- Observable: 两次 evict 错误及 operator `lsp_get_status`/`lsp_list_tenants` 核对（不调用 tenant RPC 以免重新拉起 runtime）。
- Basis: [lsp/service.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/lsp/service.rs)
- Source: explicit
- Testing: required

### SPEC-05：operator-only 方法不能因相似 capability 被 tenant token 调用

- Condition: A 具备 `read("invoices")`，调用 `parse_invoice`。
- Expected: `parse_invoice` 被 middleware 拒绝；A 调 `get_invoice` 仍成功。
- Observable: `parse_invoice` 错误与 `get_invoice` 正向返回。
- Basis: [rpc/tenant.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/tenant.rs)
- Source: explicit
- Testing: required

### SPEC-06：真实付款的默认 `get_payment` 仅读自身命名空间

- Condition: A/B 分别完成不同 hash 的真实出站付款。
- Expected: 双方不带 `tenant_id` 查自己返回原 `Success` 记录，查对方返回 `Payment session not found` 且无任何私有字段或 preimage 泄露。
- Observable: 原始 JSON-RPC 请求/响应、六端资金与零锁定稳定样本。
- Basis: [rpc/payment.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/payment.rs)
- Source: explicit
- Testing: required

### SPEC-07：tenant 显式 `tenant_id` 付款查询在目标授权层拒绝跨租户

- Condition: A/B 分别完成真实出站付款。
- Expected: 显式指定自身 ID 返回原记录；指定对方 ID 必须在租户目标授权层拒绝（不能落为 not found），拒绝后自身读取仍成功。
- Observable: 授权拒绝原因、合法重读结果与资金不变快照。
- Basis: [rpc/tenant.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/tenant.rs)
- Source: explicit
- Testing: required

### SPEC-08：operator 显式 `tenant_id` 精确路由至目标租户 payment namespace

- Condition: A/B 分别完成真实出站付款；operator 具备 `read("payments")` 与 `read("lsp")`。
- Expected: 同一 hash 指定所有者返回与所有者快照一致的记录，改指另一租户返回 `Payment session not found`。
- Observable: 四组显式目标响应与查询后历史/资金稳定快照。
- Basis: [rpc/tenant.rs](https://github.com/nervosnetwork/fiber/blob/12fd72f2062fc2e5b6418f7e85e7bff355bf50cb/crates/fiber-lib/src/rpc/tenant.rs)
- Source: explicit
- Testing: required

## 验证设计

- **避免假隔离**：每条负向用例都在相同凭证下执行正向对照；`LSP-ADMIN-AUTH-02` 在拒绝后仅以 operator 读取状态，防止 tenant 请求隐式重启被驱逐的 runtime。
- **反部分泄露与归因分层**：`test_tenant_payment_queries.py` 检查所有错误响应不泄露任何付款私有字段或 preimage，并严格区分传输/协议外壳异常与合法 JSON-RPC 业务错误；查询后连续 5 秒完整采样核对六端余额、历史与零锁定不变。
- **类级共享与独立性**：`TestTenantQueryIsolation`（`SharedCancellationTestBase`）和 `TestTenantPaymentQueries`（`SharedHostedOutboundFixture`）在类内复用已就绪的双租户通道，各方法创建独立发票或独立付款，支持单跑与换序运行。
