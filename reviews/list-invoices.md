# `list_invoices` RPC 用例

## 导读

- **这个改动要做什么**：为 Fiber 节点新增 `list_invoices` RPC 及对应的 `fnn-cli` 子命令，支持业务服务在节点重启后按状态、创建时间和分页游标一次性找回本地发行的所有发票（尤其是滞留的 `Open` / `Received` 持单发票，以便继续结算或取消），不再需要逐个从通道在途 TLC 拼凑查询。
- **行为变化**：旧版本（`v0.10.1` 及 PR 合并前节点）没有 `list_invoices` 接口，调用返回标准 JSON-RPC `-32601 Method not found`；新版本（`v0.11.0-rc3` 起）提供按付款哈希升序扫描的只读列表查询，支持多状态过滤、Unix 毫秒创建时间闭区间筛选、排他游标分页（默认 15、上限 500、单次最多扫描 1,000 条记录）、Biscuit `read("invoices")` 鉴权与 Hosted LSP 租户作用域；不修改数据库结构，支持旧数据目录原地升级后直接读取历史发票。
- **最怕出什么问题**：过滤条件未按有效状态计算导致超时 `Open` 仍混入 `Open` 列表，或误把已收 TLC 但超过 `expiry` 的 `Received` 持单判为 `Expired` 致无法恢复结算；历史发票堆积超 1,000 条后稀疏过滤返回空页时把游标置空造成静默漏单；节点重启或旧版本升级后遗漏历史持单；Biscuit 越权读取或非法参数引发服务端异常。
- **能测到什么**：通过真实 CKB + Fiber 节点公开 JSON-RPC、`fnn-cli`、Biscuit 鉴权与停启/版本升级操作，端到端验证全 5 态有效状态过滤与 `get_invoice` 一致性、惰性过期与持单过 `expiry` 保持 `Received`、时间区间闭边界、默认与上限 `limit`、超过 1,000 条稀疏过滤空页续翻、翻页期间状态变更与新单插入、节点重启恢复并完成结算/取消、非法参数拒绝、CLI 调用、Biscuit 鉴权以及从 `v0.10.1` 原地升级至当前版本与新旧节点混跑互通。
- **测不到的**：
  - Hosted LSP 多租户命名空间隔离及跨租户游标、SQLite 与浏览器 WASM 后端适配：本仓库常规 devnet 套件不运行多租户签发/SQLite/WASM 环境，归属上游 Rust 单元与集成测试层。
  - 只读查询不向底层存储回写 `Expired` 原始状态：公开 RPC 不暴露底层原始存储字段，由上游 Rust store/RPC 单测覆盖。

依据：[nervosnetwork/fiber#1882](https://github.com/nervosnetwork/fiber/issues/1882)、[nervosnetwork/fiber#1892](https://github.com/nervosnetwork/fiber/pull/1892)（合并提交 `1705ddcb84e015b353c2271bcbe4bd5b988c4061`，merge base `cc8660ae3bf31bdecb00ce56856bf021a8037544`）、`crates/fiber-lib/src/rpc/README.md`、`crates/fiber-cli/README.md`、`docs/biscuit-auth.md`、`docs/lsp.md`。说明：本批用例按项目协调者指示直接进入自动化实现与回归验证，未执行独立 B 评审。

## 需要你决定

- 无

## 用例

共同前提：真实 devnet `CURRENT_DEV` 节点（兼容用例含 `V0101_DEV`）；测试自选原像并独立计算 SHA-256（`hash_algorithm=sha256`）以预先确定 `payment_hash` 字节序与期望分组；共享节点类内的用例按各自独立毫秒时间窗口与显式哈希集合隔离，依赖干净空库、精确总数、大批量或启停/升级的用例使用独立 `FiberTest` 节点，确保单跑、正序与反序均稳定通过。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `INV-LIST-01` | - [x] 双节点通道 Ready；收款方使用自算哈希按乱序创建覆盖 `Open`（普通与持单）、`Received`（持单已收 TLC）、`Paid`、`Cancelled` 及 `Expired` 的发票，依次调用无过滤、单状态、多状态 `["Open","Received"]` 及含重复值 `["Open","Open"]` 的 `list_invoices`（耗时 ~15s） | 时间窗口内无过滤返回全部 6 张发票且严格按 `payment_hash` 升序；每条返回项与 `get_invoice` 逐字段完全一致；单/多状态筛选集合精确匹配且重复状态不产生重复项；完整取尽时 `last_cursor` 为 `null` | 状态映射遗漏、排序不稳定、返回结构与 `get_invoice` 漂移或重复状态导致重复返回 | P0 |
| `INV-LIST-02` | - [x] 双节点通道 Ready；收款方创建三张发票：① 无 `expiry` 参数普通发票；② `expiry=1s` 普通发票；③ `expiry=2s` 持单发票且付款方在过期前付款使其进入 `Received`；等待越过两者 `expiry` 后分别查询 `statuses=["Open"]`、`["Expired"]`、`["Received"]` 与无过滤列表（耗时 ~12s） | ① 无 `expiry` 保持 `Open` 仅命中 `Open`；② 超时 `Open` 仅命中 `Expired` 且无过滤中显示 `Expired`；③ 已收 TLC 的 `Received` 持单越过 `expiry` 仍仅命中 `Received`、不进入 `Expired`，且与 `get_invoice` 一致 | 惰性过期未在列表筛选生效导致过期单混入 `Open`，或误把已收 TLC 的 `Received` 持单判定为 `Expired` 致无法恢复结算 | P0 |
| `INV-LIST-03` | - [x] 节点间隔时间顺序创建 3 张发票（记录各自时间戳 `t1 < t2 < t3`），分别以 `[t2, t2]`、`[t1+1, t3-1]`、仅 `created_at_start=t2`、仅 `created_at_end=t2`、`[0, u128::MAX]`、未来区间及组合 `statuses` 调用 `list_invoices`（耗时 ~5s） | `[t2, t2]` 与 `[t1+1, t3-1]` 仅返回第 2 张；单边边界分别闭包含 `t2`；极值包含全部 3 张；未来区间返回 `[]` 且 `last_cursor=null`；与 `statuses` 组合取交集 | 时间单位误用秒而非毫秒、开闭区间 off-by-one 或极大时间戳溢出 | P0 |
| `INV-LIST-04` | - [x] 独立节点空库先调 `list_invoices({})`，再使用确定性递增哈希创建 20 张发票（交错含 `Open` 与 `Cancelled`），分别以不传 `limit`、`limit=0x2` 逐页翻完 `Open`、`after` 设为不匹配状态的 `Cancelled` 哈希、`after=0x00..00` 与 `after=0xff..ff` 查询（耗时 ~8s） | 空库返回 `[]` 与 `last_cursor=null`；不传 `limit` 默认返回 15 条并给末项游标；`limit=2` 逐页并集无重无漏、末页游标为 `null`；非匹配游标可跳过并继续返回后续匹配项；`0x00..00` 返回全部、`0xff..ff` 返回空页且 `last_cursor=null` | 游标未排他导致首项重复、非匹配游标卡死、`0xff..ff` 溢出或默认 `limit` 异常 | P0 |
| `INV-LIST-05` | - [x] 独立节点使用确定性递增 `payment_hash` 批量创建 1,005 张发票（前 1,002 张 `expiry=1s`，后 3 张 `expiry=3600s`），等过期使前 1,002 张惰性过期为 `Expired`；先以 `limit=u64::MAX` 查全量，再以 `statuses=["Open"], limit="0x2"` 连续按 `last_cursor` 翻页直至 `last_cursor=null`（耗时 ~25s） | 全量 `u64::MAX` 精准截断返回 500 条；稀疏过滤第 1 页扫描前 1,000 条后返回 `invoices=[]` 且 `last_cursor=第1000条哈希`（非空）；第 2 页命中第 1,003/1,004 条；第 3 页命中第 1,005 条且 `last_cursor=null` | 历史堆积超 1,000 条后扫描预算耗尽直接置空游标导致漏查待处理发票，或未按 500 截断大 `limit` | P0 |
| `INV-LIST-06` | - [x] 独立节点存在按自算哈希排序的 `h1 < h2 < h3 < h4` 共 4 张 `Open` 发票；先以 `statuses=["Open"], limit="0x2"` 拉取第 1 页得 `[h1, h2]` 和游标 `h2`；在拉第 2 页前并发创建游标前新发票 `h0 < h1`、游标后新发票 `h5 > h4`，并取消 `h3`；随后持 `after=h2` 拉第 2 页并再从头无 `after` 扫描一次（耗时 ~6s） | 第 2 页无报错、无死循环，返回 `[h4, h5]` 且跳过已取消的 `h3`、不含 `h0`；从头重新扫描可见 `[h0, h1, h2, h4, h5]` | 翻页期间状态变更或新单写入引发重复返回、错位漏项或死循环 | P1 |
| `INV-LIST-07` | - [x] 双节点通道 Ready；收款方创建 1 张 `Open` 持单与 2 张 `Received` 持单（其中 1 张 `expiry=3s` 在进入 `Received` 后等过 `expiry`），优雅重启收款方节点并重连后调用 `list_invoices(statuses=["Open","Received"])` 找回全部 3 张，再分别对两张 `Received` 持单执行 `settle_invoice` 与 `cancel_invoice`（耗时 ~35s） | 重启后 `list_invoices` 完整找回全部 3 张待处理持单；`settle_invoice` 使付款方 `get_payment=Success`、通道余额按金额转移、发票移入 `Paid` 列表；`cancel_invoice` 使付款方 `Failed`、发票移入 `Cancelled` 列表，且两者从 `Received` 列表消失 | 节点重启后无法恢复滞留 hold invoice 或恢复后的结算/取消状态未同步反映到列表 | P0 |
| `INV-LIST-08` | - [x] 向运行中的非 LSP 节点依次调用 `list_invoices` 并传入非法参数：`limit="0x0"`、`statuses=[]`、`created_at_start="0x2", created_at_end="0x1"`、`statuses=["Unknown"]`、`after="0x1234"`、十进制 `limit=10`/`created_at_start=1000`、`"params":[]`、`"params":[null]` 及 `tenant_id="tenant-x"`，最后再发一次合法查询（耗时 ~5s） | 每项非法请求均返回明确 JSON-RPC 错误（业务约束 `-32000`，反序列化/参数缺失 `-32602`）；节点无崩溃、已有发票数据无变更，随后合法请求正常返回 | 非法过滤导致空扫描/静默忽略、非 LSP 节点误回落公共命名空间或服务端异常 | P1 |
| `INV-LIST-09` | - [x] 使用 `fnn-cli --output-format json invoice list_invoices` 依次执行无过滤查询、组合 `--statuses '["Open"]' --created-at-start <ms> --created-at-end <ms> --limit 1`、`--after <cursor>` 翻页，以及负向 `--limit 0`、`--statuses '[]'`、`--limit 0x2`（耗时 ~10s） | 合法 CLI 调用返回与 JSON-RPC 相同的发票列表与游标；3 项负向调用均以非零退出码失败并输出明确错误 | CLI 参数生成/序列化错误导致开发者无法通过 `fnn-cli` 过滤或翻页查询发票 | P1 |
| `INV-LIST-10` | - [x] 独立节点创建一张发票后启用 `--rpc-biscuit-public-key` 重启，依次用无 token、仅 `read("invoices")`、仅 `write("invoices")`、仅 `read("payments")` 和全权 `rpc` token 调用 `list_invoices`（耗时 ~15s） | 仅 `read("invoices")` 与全权 token 返回正常结果；无 token、仅 `write("invoices")` 与 `read("payments")` 均被拒并返回 `Unauthorized` | Biscuit 策略漏配或误允许未授权/仅写权限 token 读取节点全部发票 | P1 |
| `INV-LIST-11` | - [x] 使用 `V0101_DEV` 双节点建立通道，在收款方创建覆盖全部 5 态的 6 张发票（含已收 TLC 的 `Received` 持单与惰性过期 `Open`），确认旧节点调用 `list_invoices` 返回 `Method not found` 且通道正常；优雅停机收款方后原地迁移并启动为 `CURRENT_DEV`，核对 `list_invoices` 全部 5 态遗留发票并 `settle_invoice` 结清旧版持单，再与保留的 `V0101_DEV` 节点双向完成普通付款（耗时 ~45s） | 旧节点 `-32601` 不破坏通道与支付；原地升级后 `list_invoices` 无遗漏列出全部旧版 5 态发票并匹配 `get_invoice`；升级前 `Received` 持单成功结清至 `Paid`/`Success` 且余额正确转移；升级后新旧节点双向付款正常 | 老版本数据目录升级后无法读取历史发票索引，或新旧节点混跑出现协议/状态不兼容 | P0 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `list_invoices` RPC 行为回归
  - 状态筛选与有效状态一致性
    - 全 5 态筛选、多状态组合/去重、哈希升序与 `get_invoice` 逐字段一致：INV-LIST-01 [primary] -> SPEC-01
    - `Open` 惰性过期转 `Expired`、`Received` 持单过 `expiry` 保持 `Received`、无 `expiry` 永不过期：INV-LIST-02 [primary] -> SPEC-01
  - 时间范围筛选与边界
    - 毫秒闭区间端点、单边边界、`[0, u128::MAX]` 极值与组合状态筛选：INV-LIST-03 [primary] -> SPEC-02
  - 分页、排他游标与扫描上限
    - 空库、默认 `limit=15`、`after` 排他性（含非匹配游标、`0x00..00`、`0xff..ff`）：INV-LIST-04 [primary] -> SPEC-03
    - 超 1,000 条不匹配记录触发扫描上限空页 + 非空 `last_cursor` 续翻不漏项与 500 上限截断：INV-LIST-05 [primary] -> SPEC-03
    - 翻页期间插入游标前/后新发票与取消待翻发票的交错一致性：INV-LIST-06 [primary] -> SPEC-04
  - 核心业务闭环（`nervosnetwork/fiber#1882`）
    - 节点重启后通过 `statuses=["Open","Received"]` 恢复滞留持单（含已过 `expiry`）并完成结算/取消：INV-LIST-07 [primary] -> SPEC-05
  - 负向参数校验
    - `limit=0`、`statuses=[]`、`start>end`、未知状态、非法 `after`、十进制整数、缺失 params 对象及非 LSP 传 `tenant_id` 全部拒绝且无副作用：INV-LIST-08 [primary] -> SPEC-06
  - CLI 与鉴权入口
    - `fnn-cli invoice list_invoices` 全参数筛选、分页及非法参数报错：INV-LIST-09 [primary] -> SPEC-07
    - Biscuit 鉴权矩阵（无 token / `read("invoices")` / `write("invoices")` / `read("payments")` / 全权 token）：INV-LIST-10 [primary] -> SPEC-08
  - 新旧版本兼容
    - `V0101_DEV` 旧数据目录原地升级至 `CURRENT_DEV` 查出并结清遗留多态发票，以及双向混跑支付与旧节点 `-32601` 非破坏性验证：INV-LIST-11 [primary] -> SPEC-09
  - 内部与平台边界
    - [not_applicable] Hosted LSP 多租户命名空间隔离、SQLite 与浏览器 WASM 后端 — 不符合用例偏好：常规 devnet 黑盒套件不运行多租户签发/SQLite/WASM 运行时，由 SPEC-10 对应的上游 Rust 测试覆盖
    - [not_applicable] 校验查询不向底层数据库回写 `Expired` 原始状态 — 不符合用例偏好：公开 RPC 不暴露底层原始存储状态，由上游 Rust `rpc::invoice::tests` 直接断言
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：全 5 态有效状态过滤、惰性过期与 `get_invoice` 一致性
- Condition: 节点上存在 `Open`（普通、持单、无 `expiry`）、超时未写回的 `Open`（有效状态 `Expired`）、已收 TLC 的持单 `Received`（含超过 `expiry` 后仍保持 `Received`）、`Paid` 与 `Cancelled` 发票。
- Expected: 无过滤查询返回全部发票且按 `payment_hash` 升序排列，每条记录与 `get_invoice` 逐字段一致；`statuses` 支持单选、多选与去重；`Open` 超时仅命中 `Expired` 不命中 `Open`，`Received` 超 `expiry` 仍仅命中 `Received` 不命中 `Expired`。
- Observable: `list_invoices` 返回的 `payment_hash` 集合、顺序、各字段与 `status`，对照测试自算 SHA-256 哈希与 `get_invoice` 结果。
- Basis: `nervosnetwork/fiber#1882`、`nervosnetwork/fiber#1892`、`crates/fiber-lib/src/rpc/README.md`。
- Source: explicit
- Testing: required

### SPEC-02：创建时间闭区间筛选与边界值
- Condition: 多张发票分布在不同毫秒时间戳 `t1 < t2 < t3`。
- Expected: `created_at_start` 与 `created_at_end` 按 Unix 毫秒执行闭区间 `[start, end]` 过滤；单边省略分别默认 `0` 与 `u128::MAX`；`start == end` 精确命中该时间戳；支持 `0` 与 `u128::MAX` 极值。
- Observable: 各区间查询返回的 `payment_hash` 集合与 `invoice.data.timestamp` 对照。
- Basis: `nervosnetwork/fiber#1892`、`crates/fiber-json-types/src/invoice.rs`。
- Source: explicit
- Testing: required

### SPEC-03：排他游标分页、`limit` 默认/上限与 1,000 条扫描预算
- Condition: 节点分别处于空库、20 张交错状态发票及 >1,000 张前置不匹配发票的状态。
- Expected: `limit` 默认 15、超过 500 截断为 500；`after` 严格排除不大于该哈希的记录（`0x00..00` 返回全部、`0xff..ff` 返回空）；过滤扫描耗尽 1,000 条预算无匹配时返回空 `invoices` 但带非空 `last_cursor`（最后检查到的哈希），调用方持该游标续翻可无遗漏取到后续全部匹配项直至 `last_cursor: null`。
- Observable: 每页 `invoices` 长度、哈希序列及 `last_cursor` 精确值。
- Basis: `nervosnetwork/fiber#1892`、`crates/fiber-lib/src/rpc/README.md`。
- Source: explicit
- Testing: required

### SPEC-04：翻页期间并发状态变更与新发票插入
- Condition: 按 `after` 逐页遍历 `Open` 发票期间，插入游标前新发票、游标后新发票，并取消尚未翻到的后续 `Open` 发票。
- Expected: 续翻不报错、不重复、不死循环；被取消的后续发票不再出现；游标后新发票在后续页出现；游标前新发票不出现在当前扫描中，重头扫描可发现。
- Observable: 翻页序列集合与重头扫描结果对比。
- Basis: `nervosnetwork/fiber#1892`、`crates/fiber-lib/src/rpc/README.md`。
- Source: explicit
- Testing: required

### SPEC-05：Hold Invoice 节点重启恢复与结算/取消闭环
- Condition: 节点存在未结算的 `Open` 持单与已收 TLC 的 `Received` 持单（含超过 `expiry` 的 `Received` 持单），随后节点优雅重启并重连。
- Expected: 重启后通过 `list_invoices(statuses=["Open","Received"])` 完整找回全部滞留待处理发票；对找回的 `Received` 持单执行 `settle_invoice` 与 `cancel_invoice` 后，列表、付款方状态与通道余额正确迁移。
- Observable: 重启前后 `list_invoices` 结果、付款方 `get_payment` 状态与双方通道余额变化。
- Basis: `nervosnetwork/fiber#1882`、`nervosnetwork/fiber#1892`。
- Source: explicit
- Testing: required

### SPEC-06：非法输入参数与非 LSP 节点 `tenant_id` 拒绝
- Condition: 向 `list_invoices` 提交非法参数（`limit="0x0"`、`statuses=[]`、`created_at_start > created_at_end`、未知状态、非法 `after`、十进制数值、缺失 params 对象或非 LSP 节点传 `tenant_id`）。
- Expected: 全部返回明确 JSON-RPC 错误（业务校验 `-32000` 或参数解析 `-32602`），且不产生数据副作用，后续正常查询不受影响。
- Observable: JSON-RPC 错误码、错误消息及随后正常调用结果。
- Basis: `nervosnetwork/fiber#1892`。
- Source: explicit
- Testing: required

### SPEC-07：`fnn-cli invoice list_invoices` 端到端行为
- Condition: 通过 `fnn-cli` 调用 `invoice list_invoices` 执行无过滤、多参数组合、`--after` 分页及非法参数测试。
- Expected: 十进制时间/`limit` 与 JSON 数组 `--statuses` 正确序列化并返回与 RPC 一致的结果；非法参数返回非零退出码。
- Observable: `fnn-cli` 退出码、JSON 输出与 RPC 结果比对。
- Basis: `nervosnetwork/fiber#1892`、`crates/fiber-cli/README.md`。
- Source: explicit
- Testing: required

### SPEC-08：Biscuit 鉴权策略隔离
- Condition: 节点开启 `--rpc-biscuit-public-key`，分别使用无 token、仅 `read("invoices")`、仅 `write("invoices")`、仅 `read("payments")` 与全权 token 调用 `list_invoices`。
- Expected: 仅持有 `read("invoices")` 的 token 被放行；无 token、仅 `write("invoices")` 与其他模块读权限均返回 `Unauthorized`。
- Observable: 各 token 的 RPC 返回成功或 `Unauthorized` 错误。
- Basis: `nervosnetwork/fiber#1892`、`docs/biscuit-auth.md`。
- Source: explicit
- Testing: required

### SPEC-09：旧版数据目录原地升级与新旧节点混跑兼容
- Condition: `V0101_DEV` 双节点建立通道并在收款方创建覆盖全部 5 态的发票后停机，将收款方原地迁移升级至 `CURRENT_DEV` 启动，另保留旧节点双向混跑支付。
- Expected: 升级后 `list_invoices` 完整准确列出全部旧版遗留发票且可继续结算持单；旧节点调用 `list_invoices` 返回 `Method not found` 且不中断通道与支付；双向混跑支付后新节点列表状态一致。
- Observable: 升级前后状态对照、旧节点错误响应、混跑支付状态与通道余额。
- Basis: `nervosnetwork/fiber#1892`、新旧版本兼容要求。
- Source: explicit
- Testing: required

### SPEC-10：多租户 LSP 命名空间隔离与存储后端底层约束
- Condition: Hosted LSP 多租户环境下的 `tenant_id` 权限矩阵与跨租户 `after` 游标边界，以及 SQLite/WASM 底层存储适配。
- Expected: 租户 token 仅可见自身命名空间，operator 需同时持有 `read("invoices")` 与 `read("lsp")` 方可指定 `tenant_id`；各存储后端满足一致性读取。
- Observable: 上游 Rust 单元/集成测试断言。
- Basis: `nervosnetwork/fiber#1892`、`docs/lsp.md`。
- Source: explicit
- Testing: not_tested — 常规 devnet 黑盒套件不启用 Hosted LSP 多租户签发/SQLite/WASM 运行时，由上游 Rust 测试覆盖。

## 验证设计

- 独立预期：付款哈希与排序顺序由测试自选原像加独立 SHA-256 计算得出；状态分组由测试显式执行的 `send_payment`、`settle_invoice`、`cancel_invoice` 与过期等待决定；`get_invoice` 仅用于返回结构一致性对照。
- 实际入口与观察：全部通过真实 CKB + Fiber 节点 HTTP JSON-RPC、`fnn-cli` 子进程、Biscuit Bearer token、节点优雅重启及 `V0101_DEV -> CURRENT_DEV` 原地迁移驱动，观察 RPC/CLI 响应、通道状态、付款状态与链下余额变化。
- 证明边界：黑盒回归验证原生 RocksDB 节点的公开接口与运维恢复/升级契约；反例在未含 `nervosnetwork/fiber#1892` 的基线 `fnn`（`cc8660ae`）上因 `-32601 Method not found` 拒绝，证明断言非空跑。
