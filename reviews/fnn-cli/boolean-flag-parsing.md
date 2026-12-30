# `fnn-cli` 布尔参数解析与非法值拦截用例

## 导读

- **这个改动要做什么**：修复命令行工具 `fnn-cli` 在解析布尔型选项时的两处严重误导行为——此前省略选项值（裸开关）会按该接口的省略默认值发送，非法布尔字符串也会被静默回退为默认值，导致运维或脚本执行“试算付款”或“强制关闭通道”时触发与意图完全相反的真实资金操作。
- **行为变化**：
  - 改动前（含 `v0.10.1`、`v0.11.0-rc3` 及合并前版本）：传入裸开关 `--dry-run`、`--force`、`--keysend`、`--one-way`、`--include-closed`、`--only-pending`、`--save` 等默认值为 `false` 的选项时，实际向节点发送 `false`（例如 `send_payment --invoice <inv> --dry-run` 直接发起真实付款并扣款）；传入 `yes`、`no`、`1`、`off`、`TRUE` 等非 `true`/`false` 字符串时静默回退为默认值（例如 `--dry-run yes` 仍发送真实付款、`--public no` 仍创建公开通道）。
  - 改动后（合并 `nervosnetwork/fiber#1940` 后的 `develop` 及后续 `v0.11.0` 发布版）：任意布尔型子命令选项在裸传时一律解析为 `true`；仅接受小写 `true` 与 `false`，其他任意值在 CLI 参数解析阶段直接报错退出并列出合法值，不向节点发出 RPC 请求；省略选项时仍保持未设置语义（与原行为一致）。
  - 适用范围：作用于所有使用新版 `fnn-cli` 命令行（单次执行与交互式 REPL）连接任意版本 FNN 节点的场景；服务端节点 RPC 与存储格式无变更，新旧节点混连无协议不兼容。依赖旧错误行为（如把裸开关当 `false` 或传入 `yes`/`no`）的外部脚本会按预期改为触发开关或报错。
- **最怕出什么问题**：
  - 裸 `--dry-run`（无论位于命令末尾还是其他参数之前）或交互式模式下的裸 `--dry-run` 仍发出真实付款，导致通道余额被扣减、对端发票变为已支付；
  - 非法布尔值（如 `--dry-run yes`、`--public no`、`--enabled off`）未在 CLI 侧拦截，继续向节点发送请求造成资金转移或错误通道状态；
  - 裸 `--force` 强关通道或裸 `--one-way`、`--keysend`、`--include-closed` 未生效，或省略 `--enabled` 更新通道费率时误改变通道启用状态。
- **能测到什么**：在真实 CKB devnet 与真实构建的 `fnn` / `fnn-cli` 二进制上，通过单次命令行与交互式 REPL 端到端验证裸开关、显式 `true`/`false`、省略开关与非法布尔值的真实 RPC 交互与双端节点状态（发送端付款会话与余额、收款端发票状态与余额、双端通道公私/单向/启用/强关关闭状态）。
- **测不到的**：
  - 其余不依赖特殊状态的布尔选项子命令（如外部出资开通道、跨节点持久化 `--save` 重连、发票 `--allow-mpp` / `--allow-trampoline-routing`、`send_payment_with_router` 布尔选项）共享同一套编译期生成的参数解析代码，其解析规则与所有布尔字段均已由产品自带单元测试覆盖，本套件不在黑盒层逐一重复所有子命令排列组合。

依据：[nervosnetwork/fiber#1937](https://github.com/nervosnetwork/fiber/issues/1937)、[nervosnetwork/fiber#1940](https://github.com/nervosnetwork/fiber/pull/1940)（HEAD `de0a7e36d7ccb7eb3ee78d90d3379c7a791090c6`，合入 `develop` 提交 `661cfe74b3d408842f9ba6c34eae4731adb1b3be`，父提交 `6a12b99`），修改文件为 `crates/fiber-cli/build.rs` 与 `crates/fiber-cli/src/tests.rs`。

## 需要你决定

- 无（`nervosnetwork/fiber#1940` 已合入上游 `develop`；当前 `v0.11.0` 基线 `prepare.sh` 默认仍拉取 `v0.11.0-rc3`，待 `nervosnetwork/fiber-py-integration-test#191` 切换至 `develop` 后 CI 即可全绿）。

## 用例

公共约定：使用 `SharedFiberTest` 复用单套真实 CKB devnet 与双节点拓扑（`fiber1`、`fiber2`，真实构建的 `CURRENT_DEV` `fnn` 与同提交 `fnn-cli`）。类级初始化在 `fiber1` 与 `fiber2` 间建立一条公共基础通道（`fiber1` 出资 200 CKB、`fiber2` 出资 100 CKB）；各用例创建独立发票或专用通道，互不依赖执行顺序且均可单独运行。金额单位为 Shannon（`1 CKB = 100_000_000 Shannon`）。所有状态变更与无副作用断言均在 `fiber1` 与 `fiber2` 双端通过公开 JSON-RPC 独立核对通道状态、余额及发票状态；通用轮询上限 60–120 秒，全套 3 条用例总耗时约 3.5 分钟（含 devnet 初始化、通道确认与强关上链确认，不含编译）。

<!-- TEST-CASES-BEGIN -->
| 用例 | 场景 | 预期结果 | 防止的问题 | 优先级 |
| --- | --- | --- | --- | --- |
| `CLI-BOOL-01` | - [x] 在就绪公开通道（`fiber1` 200 CKB / `fiber2` 100 CKB）上，`fiber2` 创建 1 CKB 普通发票；通过 `fnn-cli` 对 `fiber1` 依次执行尾置裸 `--dry-run`、前置裸 `--dry-run --invoice`、显式 `--dry-run=true`，随后省略 `--dry-run` 付款；再新建 1 CKB 发票以显式 `--dry-run false` 付款；最后以裸 `--keysend` 发起 1 CKB keysend 付款（约 15 秒） | 前 3 次 `dry-run` 均返回 `payment_hash` 与路由结果，且 `fiber1` 侧无付款会话、`fiber2` 侧发票保持 `Open`、双端通道余额变动均为 `0`；省略 `--dry-run` 与显式 `--dry-run false` 付款均在 `fiber1` 侧终态 `Success`、`fiber2` 侧对应发票进入 `Paid`，双端余额各精确转移 1 CKB；裸 `--keysend` 付款在 `fiber1` 侧终态 `Success`，双端余额精确转移 1 CKB | 裸 `--dry-run` 回退为 `false` 造成真实扣款、前置裸开关吞掉后续参数、或裸 `--keysend` 未生效导致无发票付款失败 | P0 |
| `CLI-BOOL-02` | - [x] 在就绪公开通道上，`fiber2` 创建 1 CKB 普通发票；通过 `fnn-cli` 向 `fiber1` 分别提交非法布尔值（`send_payment --dry-run` 传 `yes`/`=1`/`TRUE`/`off`/空串，`open_channel --public no`，`update_channel --enabled off`）；再以隔离 `HOME` 启动交互式 REPL 依次执行裸 `--dry-run` 与 `--dry-run yes`（约 10 秒） | 所有非法布尔值单次命令均以非零退出码在 CLI 侧失败并提示合法值 `true` 与 `false`；交互式 REPL 中裸 `--dry-run` 正常返回试算结果而 `--dry-run yes` 报错提示 `true`/`false`；全过程结束后 `fiber1` 侧无该发票付款会话、`fiber2` 侧发票仍 `Open`、双端余额不变、双端通道数量未增加、基础通道在 `fiber1` 侧保持 `enabled == True` | 非法布尔值被静默回退为默认值，导致 `--dry-run yes` 误发真实付款、`--public no` 误建公开通道或 `--enabled off` 误改通道状态 | P0 |
| `CLI-BOOL-03` | - [x] 在 `fiber1` 与 `fiber2` 间通过 `fnn-cli` 传入显式 `--public false` 与裸 `--one-way` 另开一条 200 CKB 专用私密单向通道；在公开基础通道上依次执行 `update_channel --enabled false`、省略 `--enabled` 仅修改费率为 `2000`、裸 `--enabled` 重新启用（测试结束恢复原费率与启用态）；再对专用通道执行裸 `shutdown_channel --force`（不传关闭脚本与费率），待 `fiber1` 强关上链确认后对比省略开关与裸 `--include-closed` 的 `list_channels`（约 30 秒） | 专用通道在 `fiber1` 与 `fiber2` 双端均为 `is_public == False` 且 `is_one_way == True`；公开基础通道经 `--enabled false` 后 `fiber1` 侧 `enabled == False`，省略 `--enabled` 更新费率后费率为 `0x7d0` 且保持 `enabled == False`，裸 `--enabled` 后恢复 `enabled == True`；裸 `--force` 无需关闭脚本与费率即可将专用通道强关至 `fiber1` 侧 `Closed`（含 `UNCOOPERATIVE_LOCAL` 标志）且 `shutdown_transaction_hash` 在 CKB 链上已确认（`committed`），`fiber2` 侧不存在合作关闭标志；省略 `--include-closed` 时 `list_channels` 不再返回该已关闭通道且双端共享基础通道保持 `ChannelReady`，裸 `--include-closed` 返回该已关闭通道 | 裸 `--one-way`/`--force`/`--include-closed` 回退为 `false` 导致建错通道、强关失败或漏列已关闭通道，或省略 `--enabled` 误改通道禁用状态 | P1 |
<!-- TEST-CASES-END -->

## 测试树

<!-- TEST-TREE-BEGIN -->
- `fnn-cli` 布尔参数解析与节点端到端行为
  - 付款命令裸开关（尾置/前置 `--dry-run`、裸 `--keysend`）与显式/省略对照：`CLI-BOOL-01` [primary] -> `SPEC-01`, `SPEC-03`
  - 非法布尔值（单次命令行与交互式 REPL）在 CLI 侧拒绝且零节点副作用：`CLI-BOOL-02` [primary] -> `SPEC-02`, `SPEC-01`
  - 通道管理裸开关（`--one-way`、`--enabled`、`--force`、`--include-closed`）与显式/省略对照：`CLI-BOOL-03` [primary] -> `SPEC-01`, `SPEC-03`
  - [not_applicable] — 不符合用例偏好（产品单元测试已覆盖同源编译期代码生成）：其余布尔参数子命令（`connect_peer --save`、`new_invoice --allow-mpp/--allow-trampoline-routing`、`send_payment_with_router --dry-run/--keysend`、`open_channel_with_external_funding --public`）复用完全相同的 `build.rs` `bool_flag` 生成模板，由上游 `crates/fiber-cli/src/tests.rs` 单元测试覆盖。
<!-- TEST-TREE-END -->

## Spec

### SPEC-01：裸布尔开关一律按 `true` 发送，不受 RPC 省略默认值影响
- Condition: 在 `fnn-cli` 单次命令或交互式 REPL 中，任意布尔型子命令选项不带值单独传入（位于末尾或位于其他 `--flag` 之前）。
- Expected: CLI 解析该选项为 `Some(true)` 并向 FNN 节点发送 `true`，无论该字段省略时的服务端默认值是 `true` 还是 `false`；后续其他选项不被错误吞噬。
- Observable: `fnn-cli` 返回与执行结果，以及双端 FNN 节点公开 RPC 观察到的付款会话、发票状态、通道属性（`is_one_way`、`enabled`）、强关关闭结果与通道列表。
- Basis: [nervosnetwork/fiber#1937](https://github.com/nervosnetwork/fiber/issues/1937)、[nervosnetwork/fiber#1940](https://github.com/nervosnetwork/fiber/pull/1940) 与 `crates/fiber-cli/build.rs`
- Source: explicit
- Testing: required

### SPEC-02：非 `true`/`false` 的布尔参数值在 CLI 侧直接拒绝且不发 RPC
- Condition: 在 `fnn-cli` 单次命令或交互式 REPL 中，为任意布尔型子命令选项提供非小写 `true`/`false` 的值（如 `yes`、`no`、`1`、`off`、`TRUE`、空串）。
- Expected: CLI 参数解析阶段即报错（单次命令以非零退出码退出），错误信息列出合法值 `true` 与 `false`，且不向节点发起任何状态变更请求。
- Observable: `fnn-cli` 非零退出码与 stderr 合法值提示，以及双端 FNN 节点公开 RPC 核对确认付款未发起、发票保持 `Open`、余额不变、未建新通道、原通道启用状态不变。
- Basis: [nervosnetwork/fiber#1937](https://github.com/nervosnetwork/fiber/issues/1937)、[nervosnetwork/fiber#1940](https://github.com/nervosnetwork/fiber/pull/1940) 与 `crates/fiber-cli/build.rs`
- Source: explicit
- Testing: required

### SPEC-03：显式 `true`/`false` 与省略布尔选项保持原有语义
- Condition: 在 `fnn-cli` 中为布尔选项显式传入 `true`/`=true`/`false`/`=false`，或完全省略该布尔选项。
- Expected: 显式 `true`/`false` 原样传递；省略选项解析为 `None`（按服务端省略/空值语义处理，例如省略 `--dry-run` 发起真实付款、省略 `--enabled` 更新费率时不改动原禁用状态、省略 `--include-closed` 不列已关闭通道）。
- Observable: 双端 FNN 节点公开 RPC 观察到的付款完成与余额转移、私密通道 `is_public == False`、禁用通道更新费率后保持 `enabled == False`，以及默认 `list_channels` 排除已关闭通道。
- Basis: [nervosnetwork/fiber#1940](https://github.com/nervosnetwork/fiber/pull/1940) 与 `crates/fiber-cli/build.rs`
- Source: explicit
- Testing: required

## 验证设计

- **独立预期**：
  - 付款与试算守恒（`CLI-BOOL-01`、`CLI-BOOL-02`）：每次操作前后独立读取 `fiber1` 与 `fiber2` 双端 `list_channels` 的 `local_balance`/`remote_balance` 及 `fiber2` 侧 `get_invoice`、`fiber1` 侧 `get_payment`。试算与非法值拦截必须满足双端余额零变化、发票保持 `Open`、`get_payment` 报未找到；每次真实 1 CKB 付款必须满足 `fiber1` 侧 `local_balance` 精确减少 `100_000_000` Shannon、`remote_balance` 精确增加 `100_000_000` Shannon，`fiber2` 侧方向对称且发票进入 `Paid`。
  - 通道管理属性与强关（`CLI-BOOL-03`）：直接读取 `fiber1` 与 `fiber2` 双端 `list_channels` 核对 `is_public`、`is_one_way`、`enabled`、`tlc_fee_proportional_millionths` 与 `state.state_name`；强关路径在带矿工的 devnet 上按有上限轮询等待 `fiber1` 进入 `Closed`（含 `UNCOOPERATIVE_LOCAL` 标志）并核验 `shutdown_transaction_hash` 在 CKB 链上为 `committed`，同时核对 `fiber2` 无 `COOPERATIVE` 标志且共享基础通道双端保持 `ChannelReady`，随后对比省略与裸 `--include-closed` 的输出集合。
- **实际入口与观察**：
  - 直接执行真实编译的 `fnn-cli` 子进程（通过 `FnnCli._run_json` 与 `subprocess.run`）连接真实 `fnn` 节点 RPC，不修改或绕过 `clap` 解析层；交互式 REPL 测试使用隔离临时 `HOME` 目录，避免污染宿主机历史文件。
- **证明边界**：
  - 黑盒层证明真实 `fnn-cli` 二进制与真实 `fnn` 节点间的端到端参数解析、序列化与双端资金/状态效果；不重复穷举全部子命令上所有布尔字段的编译期代码生成（该部分由上游 `fnn-cli` 单元测试覆盖）。
