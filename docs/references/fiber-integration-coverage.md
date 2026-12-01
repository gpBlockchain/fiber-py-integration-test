# Fiber 集成测试的 RocksDB 行覆盖率

测量的是**本地原生 release `fnn` 实际跑到的 Rust 源码**，不是 Python harness 覆盖率、TEST-MAP 映射率，也不等于断言覆盖率。只构建 RocksDB 一次，不跑第二个数据库后端。参考[产品采集 PR 3](https://github.com/gpBlockchain/ckb-lite-client-p2p-tests/pull/3) 和[增量行统计 PR 4](https://github.com/gpBlockchain/ckb-lite-client-p2p-tests/pull/4)。

## 在已有 CI 上使用

在 Actions 手动运行 **fiber test**，选择产品 ref，保持 `rocksdb_coverage` 勾选。不是另起一套用例：原工作流照常按目录、pytest 和已有矩阵执行。分组内新增的用例会随原来的 pytest 收集自动参与，不需要给每条测试添加标记。关闭开关时沿用普通构建和运行方式；push、PR、定时触发不额外采集。

- 准备阶段分发同一份插桩 `fnn`。每一次原有 pytest 调用都有独立批次，多节点或重启各自记录。各测试机上传批次摘要、JUnit 和压缩后的 LLVM 索引 profile，不上传节点数据库。
- 合并任务等待所有接入的 Linux 分组，逐个核对矩阵分片。它用 LLVM 合并 profile **再导出一次**总 HTML 和 LCOV；命中行只算一次，既不累加命中行数，也不平均百分比。同一份批次重复提交、产品提交不同、二进制哈希不同或 profile 校验失败，都不出误导性的总百分比。
- 最终产物是 `product-coverage-rocksdb-union-<attempt>`，其中 `rocksdb/html/index.html` 可逐行浏览，`rocksdb/lcov.info` 和 `rocksdb/summary.json` 用于机器读取。每组原始索引保存在 `fnn-part-*`，同一构建的可执行文件、工具链标识和源码在 `fnn-coverage-build`。CI 保留 7 天；需要以后重算时保存这两类产物。重新合并用**原始批次**，不要把已经合并过的总报告再加入。只有普通测试日志、没有采过 profile 的历史运行没有行数据可合并。
- pytest 失败不会被覆盖率成功掩盖。合并仍保留有效批次；缺组、丢失进程或未跑完会标为 `partial`（已知下限），完全没有有效数据为 `unavailable`。仅用到已识别的非测量二进制，或全部跳过，为 `not_measured`，不当作 0%。缺失或失败可在总摘要的 `errors`、`batches`、`failed_test_batches` 中找到。

**“所有用例”与“所有进程”不同。** 采集包含现有原生回归分组中的通道、付款、发票、路由、Watchtower、CCH 等；混合版本/迁移用例仅计入由框架启动的当前 release 一侧（含标准的确认迁移启动方式）。旧版、debug、自选二进制、绕过框架直接拉起的进程、CKB、BTC/LND、CLI 本体、WASM 和远端节点不计入此原生报告。全量模式会跳过 WASM、专项协议/安全夹具、仅供手动调试或长稳压测的套件，以及公网节点；普通手动运行不开覆盖率时维持原有分组。用例显式强杀仍是强杀，可能丢失该进程的 profile；日常收尾才等待正常落盘。因此报告写的是参与测量的范围，不是仓库每条测试均已运行。

全量选择以该 CI 分支**已提交**的用例为准。RocksDB 全量 CI 不运行原子多路径支付（AMP，`send_payment/atomic_mpp`）；普通多路径支付（`send_payment/mpp`）照常运行并计入覆盖率。除了原有分组，还运行撤销通道、路由构建、费率统计、节点/对端查询、密码、常规 CKB 操作、再平衡和重启等目录。准备阶段会检查每个适用的原生 devnet、CCH、认证和配置测试模块恰好归属一个分组；新增目录漏配或重复分配会直接报错。用例自身的 skip 仍生效，汇总报告不是所有用例通过的证明。

## 本地：平时分开跑，以后再合

先准备平时的 Python/CKB devnet 环境和空闲端口。在干净的 Fiber **产品仓库**安装匹配的 LLVM 工具（`rustup component add llvm-tools-preview`）。从**测试仓库根目录**执行：

```bash
PRODUCT=/absolute/path/to/fiber
WORK=$(mktemp -d)
python scripts/fiber_coverage.py build --source "$PRODUCT" --run "$WORK/build"

# 可隔天、分多次执行；必须复用这份 build 和二进制，不要同时争用同一组本地端口。
export FIBER_COVERAGE_BUILD="$WORK/build"
export FIBER_COVERAGE_PARTS="$WORK/parts"
python -m pytest test_cases/fiber/devnet/open_channel/test_funding_amount.py::FundingAmount::test_funding_amount_ckb_is_zero
python -m pytest test_cases/fiber/devnet/new_invoice/test_description.py::TestDescription::test_description_rd_str
unset FIBER_COVERAGE_BUILD FIBER_COVERAGE_PARTS

python scripts/fiber_coverage.py merge --build "$WORK/build" --out "$WORK/union" --input "$WORK/parts"
```

每次 pytest 保留自己的退出码；最后的 `merge` 在结果不完整或有非零 pytest 退出时也返回非零。将本地和 CI 的多份结果放在不同目录，重复传 `--input <目录或单个 summary.json>`；只合并同一产品提交、同一二进制的原始结果。本地模式只知道你指定的批次，若要检查预期有但尚未产生的批次，把它的目录也作为输入。新的合并用新的 `--out`，不会覆盖旧报告。

在另一台机器重做总报告时，解开该 CI 构建的 `build.tgz`，令 `--build` 指向其中 `fnn` 和 `build.json` 的目录，`--source` 指向解出的干净 `fiber` 仓库。若本机 LLVM 工具路径不同，将 `FIBER_COVERAGE_LLVM` 设为匹配编译器的 `llvm-cov` / `llvm-profdata` 所在目录。工具会核对 SHA 和二进制哈希，并把编译机的源码路径映射到本地。

旧的单次 `FIBER_COVERAGE_RUN` + `--junitxml="$RUN/pytest.xml"` / `report --pytest-exit "$rc"` 仍可用；也可用 `batch --build "$WORK/build" --run "$NEW_RUN"` 新建单次目录。已有的单次 RocksDB 产物可直接参加合并，不必重跑。不要同时设置两种运行模式。

## 算产品 PR 的增量覆盖率

在有对应 Git 对象的 Fiber 产品仓库上运行 PR 4 的工具；BASE/HEAD 都是**产品提交**。完整总产物可以直接读取。无可计数行是 N/A；不要把全量覆盖率数字当作 PR 的增量。

```bash
python "${DIFF_COVERAGE_HOME:-$HOME/.codex/skills/diff-coverage}/scripts/diff_coverage.py" \
  --repo "$PRODUCT" --base "$BASE" --head "$HEAD" --coverage "$WORK/union/product-coverage" \
  --include 'crates/fiber-bin/src/**' --include 'crates/fiber-lib/src/**' \
  --include 'crates/fiber-store/src/**' --include 'crates/fiber-types/src/**' \
  --include 'crates/fiber-json-types/src/**' --include 'crates/fiber-lsp-sdk/src/**'
```
