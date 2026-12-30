# `list_invoices` 与 `list_payments` 创建时间索引及统一分页契约用例

## 导读

- **这个改动要做什么**：为本地发行的发票和对外发起的公开支付补齐按创建时间排序的二级索引，将 `list_invoices` 和 `list_payments` 统一为同一套查询与分页接口（默认按创建时间从新到旧倒序返回，支持正序切换、多状态过滤、统一 `u128` 毫秒创建时间闭区间检索、不透明分页游标、满页 EOF 即时收口、未知参数拒绝以及托管租户隔离），并在节点升级时通过数据库迁移为历史数据自动回填索引。
- **行为变化**：
  - 变更前（`v0.11.0-rc3`，如提交 `61002160`）：`list_invoices` 与 `list_payments` 按付款哈希升序返回，分页游标为 32 字节付款哈希；`list_payments` 仅支持单状态参数 `status`，不支持时间区间、`order` 和 `tenant_id`，且 `limit: "0x0"` 返回空数组而非报错。
  - 变更后（`nervosnetwork/fiber#1945`，提交 `423a5a40`）：两个接口均改为默认按创建时间倒序（`order: "desc"`，可选 `"asc"`），同毫秒按付款哈希决胜；`after` 与 `last_cursor` 均改为带版本与排序方向的不透明字节游标；`list_payments` 用多选 `statuses` 取代 `status`，双接口均启用未知字段拒绝（传旧 `status` 或拼错字段报 `-32602 Invalid params`），均接受 `Option<u128>` 毫秒时间边界（`list_payments` 在完成全部鉴权与参数校验后对 `created_at_start > u64::MAX` 直接返回空页，对 `created_at_end > u64::MAX` 截断至 `u64::MAX`），`limit: "0x0"` 报错，单次最多扫描 1,000 条记录，且满页命中末尾记录时直接返回 `last_cursor: null`（无须多余空翻页）；旧数据目录首次用新版本启动时触发数据库迁移（版本升至 `20261230000001`）回填时间索引，过旧版本（低于 `INIT_DB_VERSION`）直接报版本过旧指引而非解码崩溃。
- **最怕出什么问题**：
  - 升级后旧应用若仍按老接口传 `list_payments({"status": "Failed"})`，必须立即报错拒绝，防止静默忽略返回全量支付导致业务误把成功/在途订单当成失败订单重试或对账出错。
  - 满页 EOF 探测在过滤翻页跨越单批 100 条或 1,000 条扫描预算时，若误将批次末尾判成 EOF 返回 `last_cursor: null`，会导致后续历史记录永久漏查；或在含尾随不匹配/惰性过期发票时跳过下一条匹配项或产生重复。
  - `list_payments` 在 `created_at_start > u64::MAX` 提前返回空页路径上，若遗漏前置 Biscuit 鉴权、`tenant_id` 校验或 `limit`/`statuses`/`start > end`/`after` 校验，会造成鉴权或参数校验绕过。
  - 支付失败后使用同一 `payment_hash` 重新发起支付时 `created_at` 变新，若旧时间戳索引未原子删除或并发翻页未跳过陈旧索引项，会导致同一笔支付重复出现或残留在旧时间窗口里。
  - 节点原地升级回填索引遗漏历史记录、破坏既有持单发票结算、过旧库报解码崩溃，或升级后误用旧版本二进制回滚导致数据损坏。
  - 跨接口或切换正倒序误用游标未被拒绝，或 Biscuit 越权查询公共/租户历史记录。
- **能测到什么**：通过真实 CKB（>= `v0.210.0`）与未修改 `release` 构建的新旧 Fiber 节点公开 JSON-RPC、`fnn-cli`、Biscuit 鉴权以及启停、原地升级和回滚操作，端到端验证双接口默认倒序/正序与同毫秒决胜、有效状态过滤、统一 `u128` 时间闭区间与校验顺序、`limit` 边界与满页 EOF / 跨批（>100 与 >1,000）续翻、未知字段拒绝与空/`null` 兼容、不透明游标防错校验、同哈希重试替换旧索引与并发翻页风暴、旧库升级与回滚保护（含 `v0.9.1` 过旧库提示）、新旧节点混跑互通、CLI 与 Biscuit 鉴权。
- **测不到的**：
  - Hosted LSP 多租户命名空间冷/热迁移、多租户跨命名空间游标隔离及 Hosted trampoline relay 73 字节内部支付会话过滤：常规 devnet 套件不部署完整 LSP 托管多租户外部签名集群，归属上游 Rust `lsp::tests::query_rpc` 与 `store::tests` 层验证。
  - SQLite 与浏览器 IndexedDB（WASM）存储后端的正反向范围迭代与迁移：常规 devnet 仅运行 RocksDB 原生节点，归属上游 Rust `fiber-store` / `fnn --features sqlite` / WASM 测试层验证。
  - 迁移中途崩溃中断后的幂等重跑与底层字节级损坏记录预检：公开接口无法制造精确半截迁移或字节级损坏，归属上游 Rust `mig_20261230_created_at_indexes::tests` 层验证。

依据：[nervosnetwork/fiber#1945](https://github.com/nervosnetwork/fiber/pull/1945)（Base `610021602a7f6a377b906c635931364b062aee23`、Head `423a5a40372195d6ed9ba58c63a19435489e7e63`）、`crates/fiber-lib/src/rpc/README.md`、`crates/fiber-cli/README.md`、`docs/biscuit-auth.md`、`docs/lsp.md`，以及本仓既有 `reviews/pr1721-list-payments-effective-status.md` 与 `nervosnetwork/fiber-py-integration-test#189` 评审模式。说明：本文件对应 `LIST-TIME-01`–`LIST-TIME-11` 已落地自动化回归（处于 `[HOLD / nervosnetwork/fiber#1945]` Draft PR 阶段，尚未执行独立 B 评审，待上游合入 `develop` 后转正）。

## 需要你决定

- 先前向 `nervosnetwork/fiber#1945` 反馈的 3 项契约分歧（未知字段拒绝、满页 EOF 即时返回 `last_cursor: null`、双接口统一 `u128` 时间边界）均已在提交 `423a5a40` 敲定并完成真节点实测，当前用例表无遗留待确认项；`limit > 500` 继续沿用既有 `nervosnetwork/fiber#1398` 静默截断为 500 的契约，如后续产品需要改为显式报错请告知。

## 用例

共同前提：真实 CKB devnet（>= `v0.210.0`）与未修改 `release` 构型 `fnn` / `fnn-cli`；所有发票和支付均由测试自选原像独立计算 SHA-256 `payment_hash` 以建立独立预期；共享节点上的用例通过独立时间窗口和显式哈希集合隔离，涉及空库、跨批/千条批量、同哈希重试、启停/升级/回滚、Biscuit 鉴权的用例使用独立 `FiberTest` 节点，确保单跑与乱序稳定重复。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `LIST-TIME-01` | - [x] 双节点通道 Ready；间隔至少 20ms 依次创建多张发票并发起普通、keysend 及持单付款，分别在默认省略 `order`、`order="desc"` 和 `order="asc"` 下调用 `list_invoices` 与 `list_payments`（耗时 ~15s） | 默认与 `desc` 均严格按创建时间倒序排列，`asc` 严格按创建时间正序排列；每条返回项与 `get_invoice` / `get_payment` 逐字段完全一致；收款方 `list_payments` 不包含他人付给自己的记录，`dry_run: true` 支付不出现在 `list_payments` 中 | 默认排序未生效、正倒序颠倒、列表字段与详情接口漂移、收款记录或试算记录污染支付列表 | P0 |
| `LIST-TIME-02` | - [x] 单节点在短时间窗口内多线程并发批量创建发票，筛出至少 3 张处于同一 Unix 毫秒的发票，在该单点时间窗口内用 `limit="0x1"` 分别以 `desc` 与 `asc` 逐页翻尽（耗时 ~10s） | `desc` 按 `(created_at DESC, payment_hash DESC)` 严密排序，`asc` 按 `(created_at ASC, payment_hash ASC)` 严密排序；逐页拼接无重复、无遗漏，且恰好在最后一条记录所在页返回 `last_cursor: null` | 同毫秒并发写入时决胜键反向或游标排他逻辑错误导致翻页丢单、重复或多余空翻页 | P0 |
| `LIST-TIME-03` | - [x] 双节点通道 Ready；构造覆盖全 5 态发票（含无 `expiry` 的 `Open`、过 `expiry` 惰性过期 `Open -> Expired`、过 `expiry` 仍保持 `Received` 的持单、`Paid`、`Cancelled`）及多状态支付（`Inflight` 有效状态、`Success`、`Failed`），分别调用无过滤、单状态、多状态组合及含重复状态的 `statuses` 查询（耗时 ~25s） | 两接口多状态筛选结果与独立预期集合精确一致，重复状态不产生重复项；超时未写回的 `Open` 仅命中 `Expired` 不命中 `Open`，已收 TLC 的 `Received` 持单越过 `expiry` 仍仅命中 `Received`；在途持单支付仅命中 `Inflight` 不命中 `Created` | 索引扫描绕过有效状态判定、多状态过滤漏项或重复、持单超时误判导致业务无法结清 | P0 |
| `LIST-TIME-04` | - [x] 在不同毫秒时间戳 `t1 < t2 < t3` 创建多条发票与支付，分别测试闭区间 `[t1, t2]`、单点 `[t2, t2]`、单边省略、极值 `0` / `u64::MAX` / `2^64` / `u128::MAX`、`created_at_start = 2^64`（含配合合法游标）与倒挂区间 `start > end`（含两端均大于 `u64::MAX`）；并在 `created_at_start = 2^64` 时叠加 `limit="0x0"`、`statuses=[]`、倒挂区间、非法/错序 `after`、未知字段及非 LSP `tenant_id` 验证校验顺序（耗时 ~15s） | 闭区间两端均包含，单点精准命中，单边省略按默认上下界返回；两接口对 `created_at_end = 2^64` 与 `u128::MAX` 均正常返回全部范围内记录，对 `created_at_start = 2^64`（含配合法游标）均返回空数组与 `last_cursor: null`；`start > end` 以及 `created_at_start > u64::MAX` 叠加任一非法参数或鉴权/租户错误均严格报错，绝不因提前返回空页而绕过校验 | 时间区间开闭边界错位、两接口 `u128` 宽度不对称、提前返回空页绕过参数校验或鉴权 | P0 |
| `LIST-TIME-05` | - [x] 覆盖双接口在 `desc` 与 `asc` 下的满页 EOF 与跨批续翻：无过滤总条数等于 `limit`（`1`、`4`、`15`、`500`）对比 `limit + 1`（`2`、`5`、`16`、`501`）；过滤序列 `[Match1, NonMatch2, NonMatch3, Match4, Match5]` 及末尾含惰性过期 `Open` 发票的 `limit="0x1"` 翻页；跨单批（`[Match1, >100 NonMatch, Match2]`）与跨千条预算（`[Match1, >1000 NonMatch, Match2]`）的 `limit="0x1"` 翻页；以及默认 `limit`、`limit="0x3e8"`、`limit="0x0"`（耗时 ~40s） | 默认返回 15 条，`limit > 500` 截断为 500，`limit="0x0"` 报错；无过滤恰好 `limit` 条时直接返回 `last_cursor: null`，`limit + 1` 条时首面非空、次页返回 1 条且 `last_cursor: null`；滤后 1-of-1（含尾随惰性过期）与 `[M1, N2, N3, M4, M5]` 逐页无漏无重且末页直接返回 `last_cursor: null`；跨 100 条批次首面 `last_cursor` 非空绝不误判 EOF，跨 1,000 条预算返回空页与非空 `last_cursor` 且续翻无遗漏取到 `Match2` 并最终收口为 `null` | 满页末尾多一次空请求、跨 100 条批次误判 EOF 漏单、尾随惰性过期或非匹配项导致跳项/重复、超 1,000 条扫描预算丢失游标 | P0 |
| `LIST-TIME-06` | - [x] 获取 `list_invoices` 与 `list_payments` 各自的 `desc` 与 `asc` 合法游标，分别提交：跨接口重放（发票游标传给支付、支付游标传给发票）、错序重放（`desc` 游标配 `order="asc"`、`asc` 游标配默认/显式 `desc`）、旧版 32 字节哈希游标、篡改版本号与排序字节、截断/超长字节、空 `"0x"` 与非法 hex（耗时 ~10s） | 全部非法与不匹配游标均返回明确 JSON-RPC 错误，不发生 panic、不改变数据状态，后续正常分页查询完全不受影响 | 跨接口或换序误用游标引发静默错位、漏单或服务端异常 | P0 |
| `LIST-TIME-07` | - [x] 双节点通道 Ready；先制造带指定 `payment_hash` 的付款失败进入 `Failed`（记录 `t1`），等待至少 50ms 用同一 `payment_hash` 重试付款直至 `Success`（记录 `t2 > t1`）；随后在多笔连续失败重试风暴期间并发运行高频 `desc` / `asc` 分页与有界时间窗 `list_payments`，并在分页遍历 `Open` 发票中途取消后续记录并插入新发票（耗时 ~30s） | 重试成功后 `list_payments` 中该 `payment_hash` 仅出现 1 次且位于 `t2` 对应新位置，查询 `[t1, t1]` 不再命中（旧时间戳索引已原子清除）；并发重试风暴期间所有分页与时间窗查询零报错、无重复、无越界记录泄露；翻页期间取消与新增发票不报错、不重复不死循环 | 支付重试未清理旧时间戳索引或并发读到陈旧索引项导致重复条目/时间窗越界泄露，并发写入导致翻页死循环 | P0 |
| `LIST-TIME-08` | - [x] 使用升级前旧版节点（`61002160`）建立通道并写入全 5 态发票（含 `Received` 持单）及 `Success` / `Inflight` 支付；停机备份数据目录后，用新版节点（`423a5a40`）依次执行 `--check-validate`、拒绝确认（`n`）中止、确认（`y`）原地升级迁移，验证历史查询与既定持单结算，随后停机尝试用旧版节点回滚启动；另对低于 `INIT_DB_VERSION` 的旧版（`v0.9.1`）含历史支付数据目录执行新版 `--check-validate` 与启动（耗时 ~55s） | 升级前 `--check-validate` 通过；拒绝确认时非零退出且保留原库不变；确认升级后 `list_invoices` 与 `list_payments` 按创建时间完整找回全部历史记录，原有 `Received` 持单可正常 `settle_invoice` 结清为 `Paid`/`Success`，升级后 `--check-validate` 通过；旧版二进制启动已迁移目录报数据库版本过新并拒绝启动；`v0.9.1` 过旧库在 `--check-validate` 与启动时均明确报版本过旧（需先升级至 `20260925120000`）而非解码崩溃 | 升级迁移漏回填历史数据、破坏在途持单恢复、过旧库误入预检解码崩溃，或误回滚旧版本静默损坏数据库 | P0 |
| `LIST-TIME-09` | - [x] 节点已存在混合状态（`Success` 与 `Failed`）支付及多态发票记录；对比旧版（`61002160`）与新版（`423a5a40`）节点提交旧版过滤请求 `list_payments({"status": "Failed"})`，并在新版节点提交 `list_invoices({"status": "Open"})`、未知字段 `{"bogus": 1}`、空对象 `{}`、全可选字段显式 `null`、空 `statuses: []`、未知状态名与非法 `order`（耗时 ~15s） | 新版节点对旧字段 `status` 及任何未知字段均明确返回 `-32602 Invalid params`（`unknown field`）；空对象 `{}` 与全可选字段显式 `null` 均正常返回；空 `statuses: []`、未知状态名与非法 `order` 均明确报错 | 升级后未同步改造的老应用按旧字段过滤失败订单时静默拿到全部成功订单引发重付风险，或 `deny_unknown_fields` 误伤空对象与 `null` 可选字段 | P0 |
| `LIST-TIME-10` | - [x] 启动旧版（`61002160`）与新版（`423a5a40`）混合双节点并建立通道，执行双向普通发票支付、持单支付与结算、失败后重试支付（耗时 ~30s） | 新旧节点间通道建立、双向支付、持单结算与重试全部成功，新版节点 `list_invoices` 与 `list_payments` 准确记录全部往来单据与最终状态 | 滚动升级期间新旧版本节点互通异常或状态落库错乱 | P1 |
| `LIST-TIME-11` | - [x] 在开启 Biscuit 鉴权与关闭鉴权的新版节点上，通过 `fnn-cli` 调用 `invoice list_invoices` 与 `payment list_payments`（覆盖 `--statuses`、`--created-at-start/end` 含 `2^64`、`--order`、`--limit`、`--after` 及已废弃的 `--status`），并用不同权限 Biscuit Token（无 token、仅 `read("invoices")`、仅 `read("payments")`、仅 `read("lsp")`、三权齐备及 `tenant("u1")`）验证常规查询与 `created_at_start = 2^64` 查询下的 RPC 授权与 `tenant_id` 边界（耗时 ~25s） | `fnn-cli` 正确序列化全部新参数（含大于 `u64::MAX` 的时间戳）并与 RPC 返回一致，旧 `--status` 参数被 CLI 明确拒绝返回非零退出码；无 token、跨权限 token、缺少 `read("lsp")` 传 `tenant_id`、非 LSP 节点传 `tenant_id` 及租户 token 访问公共节点在常规查询和 `created_at_start > u64::MAX` 下均返回明确鉴权或未启用错误 | CLI 参数生成滞后于 RPC 契约、权限越界泄露财务历史，或超范围时间参数绕过 Biscuit/租户鉴权 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- 排序与列表基础契约
  - 默认倒序、`desc`/`asc` 切换、详情字段一致性及收款/试算隔离：LIST-TIME-01 [primary] -> SPEC-01
  - 同毫秒并发写入 `(created_at, payment_hash)` 决胜分页无漏无重与末页 `null` 游标：LIST-TIME-02 [primary] -> SPEC-01
- 过滤条件与有效状态
  - 全 5 态发票（含惰性过期与持单过 `expiry` 保持 `Received`）与支付有效状态多选/去重：LIST-TIME-03 [primary] -> SPEC-02
  - 统一 `u128` 创建时间闭区间、极值、倒挂区间拒绝及 `created_at_start > u64::MAX` 校验顺序：LIST-TIME-04 [primary] -> SPEC-03
- 分页限额、满页 EOF、扫描预算与不透明游标
  - 默认 `limit=15`、超过 500 截断、`limit=0` 拒绝、无过滤/过滤满页 `last_cursor: null`（含惰性过期尾随）、跨 100 批不误判 EOF 与跨 1,000 条预算空页续翻：LIST-TIME-05 [primary] -> SPEC-04
  - 跨接口重放、错序重放、旧 32B 哈希游标、版本/排序字节/长度篡改与非法 hex 拒绝：LIST-TIME-06 [primary] -> SPEC-05
- 索引一致性与并发交错
  - 失败支付同 `payment_hash` 重试原子替换旧时间戳索引、并发重试风暴高频翻页零越界，及翻页期间并发取消与新单插入：LIST-TIME-07 [primary] -> SPEC-06
- 升级兼容、迁移与回滚
  - 未知字段与旧版 `status` 参数显式拒绝（`-32602`）、空对象与 `null` 可选字段兼容及非法参数校验：LIST-TIME-09 [primary] -> SPEC-07
  - `v0.11.0-rc3` 原地升级迁移（预检、拒绝中止、确认回填、持单续结算、旧版回滚拒绝）与 `v0.9.1` 过旧库版本提示：LIST-TIME-08 [primary] -> SPEC-08
  - 新旧版本节点混跑双向支付与持单互通：LIST-TIME-10 [primary] -> SPEC-09
- CLI 与 Biscuit 鉴权
  - `fnn-cli` 双接口新参数（含 `u128` 时间边界）与废弃 `--status` 拒绝，及 Biscuit `read("invoices")`/`read("payments")`/`read("lsp")`/`tenant_id` 边界（含 `created_at_start > u64::MAX`）：LIST-TIME-11 [primary] -> SPEC-10
- 内部与跨平台存储实现
  - Hosted LSP 多租户冷/热迁移、跨租户游标与 73 字节中继支付会话隔离：[not_applicable] — 不符合黑盒 devnet 集群范围，由上游 Rust `lsp::tests::query_rpc` 与 `store::tests` 覆盖 -> SPEC-11
  - SQLite 与浏览器 IndexedDB（WASM）后端正反向范围 seek 与迁移中断幂等重跑：[not_applicable] — 不符合原生 RocksDB 黑盒回归环境，由上游 Rust `fiber-store` 与 `fnn --features sqlite` 单测覆盖 -> SPEC-11
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：创建时间排序（默认倒序、`asc` 可选）与同毫秒哈希决胜
- Condition: 节点存在多条分布在不同及相同 Unix 毫秒的发票与支付记录，以及接收方与试算（`dry_run`）场景。
- Expected: `list_invoices` 与 `list_payments` 默认及 `order="desc"` 按 `(created_at DESC, payment_hash DESC)` 返回，`order="asc"` 按 `(created_at ASC, payment_hash ASC)` 返回；每项字段与 `get_invoice`/`get_payment` 一致；收款方 `list_payments` 不含入站付款，`dry_run` 不落库。
- Observable: 返回列表顺序、逐字段值与 `get_invoice`/`get_payment` 对照，以及同毫秒 `limit=1` 全量翻页序列。
- Basis: `nervosnetwork/fiber#1945`、`crates/fiber-lib/src/rpc/README.md`。
- Source: explicit
- Testing: required

### SPEC-02：多状态有效筛选与去重
- Condition: 节点存在覆盖全部有效状态的发票（`Open`、`Received`、`Paid`、`Cancelled`、`Expired`，含惰性过期及过 `expiry` 的 `Received` 持单）与支付（`Inflight`、`Success`、`Failed`）。
- Expected: `statuses` 省略返回全部状态；传入单状态、多状态及重复状态按有效状态精确筛选且结果去重；空数组 `statuses: []` 或未知状态名报错拒绝。
- Observable: 过滤结果哈希集合、每项 `status` 字段及错误响应。
- Basis: `nervosnetwork/fiber#1945`、`nervosnetwork/fiber#1721`、`nervosnetwork/fiber#1892`。
- Source: explicit
- Testing: required

### SPEC-03：统一 `u128` 创建时间闭区间筛选与前置校验顺序
- Condition: 发票与支付创建于不同 Unix 毫秒时间戳 `t1 < t2 < t3`，查询传入双边/单边/单点/极值（含 `2^64` 与 `u128::MAX`）/倒挂时间边界，以及 `created_at_start > u64::MAX` 叠加各类非法参数或未授权调用。
- Expected: `[created_at_start, created_at_end]` 在两接口上统一接受 `Option<u128>`（`U128Hex`）Unix 毫秒闭区间；`created_at_end > u64::MAX` 正常返回范围内全部记录；`created_at_start > u64::MAX` 返回空数组与 `last_cursor: null`；所有鉴权、租户、未知字段、`limit`、`statuses`、`start > end` 和 `after` 游标校验必须在提前返回空页前严格执行并报错。
- Observable: 返回记录集合、时间戳对照与错误响应。
- Basis: `nervosnetwork/fiber#1945`（提交 `423a5a40`）、`crates/fiber-json-types/src/invoice.rs`、`crates/fiber-json-types/src/payment.rs`、`crates/fiber-lib/src/rpc/payment.rs`。
- Source: explicit
- Testing: required

### SPEC-04：`limit` 边界、满页 EOF 收口与 1,000 条扫描预算空页续翻
- Condition: 节点包含总条数恰好等于 `limit` 或 `limit + 1`（`1/2`、`4/5`、`15/16`、`500/501`）、过滤序列含非匹配或尾随惰性过期项、跨单批（>100 条）以及跨 1,000 条扫描预算的记录集合。
- Expected: `limit` 默认 15、超过 500 截断为 500、`0` 报错；无过滤恰好命中末尾记录以及过滤后在当前批次耗尽时直接返回 `last_cursor: null`；跨 100 条批次未耗尽时绝不误返 `null`；稀疏过滤耗尽 1,000 条扫描预算未命中时返回空数组与非空 `last_cursor`，持该游标继续翻页可无遗漏取尽匹配项直至 `last_cursor: null`。
- Observable: 每页元素数量、`last_cursor` 非空/为空状态及完整翻页集合。
- Basis: `nervosnetwork/fiber#1945`（提交 `423a5a40`）、`nervosnetwork/fiber#1398`、`crates/fiber-lib/src/rpc/README.md`。
- Source: explicit
- Testing: required

### SPEC-05：不透明 `JsonBytes` 分页游标强校验
- Condition: 调用方将合法游标跨接口重放、切换排序方向重放，或传入旧版 32B 哈希、篡改版本/排序字节、截断/超长/空 `"0x"`/非法 hex。
- Expected: 所有非法或上下文不匹配游标均被明确拒绝并产生 JSON-RPC 错误，不产生状态副作用。
- Observable: JSON-RPC 错误码、错误消息及随后正常调用结果。
- Basis: `nervosnetwork/fiber#1945`、`crates/fiber-lib/src/rpc/utils.rs`。
- Source: explicit
- Testing: required

### SPEC-06：支付同哈希重试索引替换与翻页并发交错
- Condition: 某 `payment_hash` 首次支付失败于 `t1` 后在 `t2 > t1` 重试成功；多笔失败重试风暴期间并发执行高频 `desc`/`asc` 分页与时间窗查询；另在分页遍历发票中途发生后续记录取消与新记录插入。
- Expected: 重试后旧 `(t1, hash)` 索引原子删除，仅保留 `(t2, hash)` 唯一记录；并发读遇到主记录已更新的陈旧索引项时自动跳过且不中断游标推进，零报错、无重复、无时间窗越界泄露；翻页交错不报错、不重复、不死循环。
- Observable: 全量与 `[t1, t1]` 时间窗 `list_payments` 结果、并发重试期间分页与时间窗错误计数、并发翻页拼接序列。
- Basis: `nervosnetwork/fiber#1945`（提交 `7d519917`）、`crates/fiber-lib/src/store/store_impl/mod.rs`。
- Source: explicit
- Testing: required

### SPEC-07：旧字段与未知参数显式拒绝（`deny_unknown_fields`）
- Condition: 升级至新版节点后，调用方传入旧版 `list_payments({"status": "Failed"})`、`list_invoices({"status": "Open"})`、拼错/未知字段，或传入空对象 `{}` 与显式 `null` 可选字段。
- Expected: 两个列表接口均以 JSON-RPC `-32602 Invalid params`（`unknown field`）快速拒绝未知字段；空对象 `{}` 与显式 `null` 可选字段正常受理。
- Observable: 同一旧请求在旧版与新版节点上的响应差异，以及非法/合法请求错误码与结果。
- Basis: `nervosnetwork/fiber#1945`（提交 `423a5a40`）、`crates/fiber-json-types/src/payment.rs`、`crates/fiber-json-types/src/invoice.rs`。
- Source: explicit
- Testing: required

### SPEC-08：旧库原地升级迁移、过旧版本保护与回滚拒绝
- Condition: 由旧版节点（`61002160`）生成含多态发票、在途持单和支付历史的数据目录，使用新版节点（`423a5a40`）执行预检、拒绝确认、确认升级，随后尝试用旧版节点回滚启动；另对低于 `INIT_DB_VERSION` 的 `v0.9.1` 旧库目录执行新版预检与启动。
- Expected: `61002160` 旧库预检通过，拒绝确认中止且不改动数据，确认升级后自动回填时间索引且既有 `Received` 持单可正常结清，升级后预检通过；旧版二进制启动已迁移目录报数据库版本过新并拒绝启动；`v0.9.1` 过旧库在预检与启动时均明确报版本过旧（需先升级至 `20260925120000`）而非解码崩溃。
- Observable: 进程退出码、日志诊断、升级前后列表对比、持单结算状态与余额变化。
- Basis: `nervosnetwork/fiber#1945`（提交 `7d519917`、`423a5a40`）、`crates/fiber-store/src/migrations/mig_20261230_created_at_indexes.rs`。
- Source: explicit
- Testing: required

### SPEC-09：新旧版本节点滚动升级互通
- Condition: 旧版（`61002160`）与新版（`423a5a40`）节点互联并建立通道。
- Expected: 双向普通支付、持单支付结算与失败重试均正常完成，新版节点列表准确反映全部交易。
- Observable: 付款终态、发票状态、余额变化与新版节点列表查询结果。
- Basis: `nervosnetwork/fiber#1945` 发布兼容要求。
- Source: explicit
- Testing: required

### SPEC-10：`fnn-cli` 双接口命令与 BiscuitAuth / `tenant_id` 边界
- Condition: 通过新版 `fnn-cli` 调用 `invoice list_invoices` 与 `payment list_payments`（含 `2^64` 时间参数），并在开启 Biscuit 鉴权的新版节点上使用多组不同权限与租户标识的 Token 发起常规及 `created_at_start = 2^64` 请求。
- Expected: CLI 正确解析 `--statuses`、`--created-at-start/end`（含 `u128`）、`--order`、`--limit`、`--after` 并拒绝旧 `--status`；Biscuit 严格执行 `read("invoices")`、`read("payments")`、`read("lsp")` 与 `tenant_id` 校验，未启用 LSP 时拒绝任何 `tenant_id` 或租户 token 请求，且在 `created_at_start > u64::MAX` 下同样严格鉴权不绕过。
- Observable: CLI 退出码与 JSON 输出、HTTP/JSON-RPC 授权错误码与响应体。
- Basis: `nervosnetwork/fiber#1945`（提交 `423a5a40`）、`crates/fiber-cli/README.md`、`crates/fiber-lib/src/rpc/biscuit.rs`、`crates/fiber-lib/src/rpc/tenant.rs`。
- Source: explicit
- Testing: required

### SPEC-11：多租户命名空间、73 字节中继支付隔离与非 RocksDB 后端
- Condition: 托管 LSP 多租户冷/热启动升级、Hosted trampoline relay 73 字节内部会话写入，以及 SQLite / 浏览器 IndexedDB 存储引擎上的时间范围迭代与迁移中断重跑。
- Expected: 托管租户在 `ensure_current_schema` 时独立回填本租户索引且隔离互不可见；73 字节中继会话绝不写入时间索引或出现在 `list_payments` 中；SQLite 与 IndexedDB 返回与 RocksDB 一致的正反向时间区间结果。
- Observable: 仅上游 Rust 单元/集成测试可直接构造并验证底层命名空间、73 字节键与多后端引擎。
- Basis: `nervosnetwork/fiber#1945`、`crates/fiber-store/`、`crates/fiber-lib/src/lsp/tests/query_rpc.rs`。
- Source: explicit
- Testing: not_tested — 常规 devnet 黑盒套件仅运行 RocksDB 单节点且不部署 LSP 外部签名多租户/SQLite/WASM 环境，归属上游 Rust 测试层核验。

## 验证设计

- 独立预期：每条发票与支付均使用测试预先生成的原像独立计算 SHA-256 `payment_hash`，通过测试自行记录的创建先后与真实毫秒时间戳集合推导期望排序、状态集合与时间区间命中集，不反向抄写被测列表输出；升级前快照由旧版节点独立采集并与新版迁移后结果逐条核对。
- 实际入口与观察：全部通过真实 CKB（>= `v0.210.0`）与未修改 `release` 构型 `fnn` / `fnn-cli` 的公开 HTTP JSON-RPC、命令行子命令、`--check-validate`、标准输入迁移确认及 Biscuit Bearer Token 驱动，观察 RPC 响应、错误码、通道/余额变化、退出码与节点日志。
- 证明边界：原生 RocksDB 真实节点黑盒回归；Hosted LSP 多租户、SQLite、浏览器 IndexedDB（WASM）与迁移中途故障注入不在黑盒证明边界内，通过上游 Rust 单测实跑与缺口审计补充说明。
