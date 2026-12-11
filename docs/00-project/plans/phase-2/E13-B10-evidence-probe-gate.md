# E13-B10 证据与探针门禁

> 日期：2026-12-11  
> 关联风险：R-06 证据上传 `if-no-files-found: warn`、R-07 探针固定 `--quit-after` 且未断言用例数  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 5 · B-10  
> 验收：缺少证据时 CI 失败；用例数不足时失败。

## 1. 结论

R-06 / R-07 已修复：

- 新增 [godot_probe.py](../../../../scripts/testing/godot_probe.py)：统一执行 Godot 契约/E3 探针，断言
  **汇总行存在、通过数等于总数、用例总数不低于下限**，并写入带 `commit` 的 JSON 证据；
- `godot` job 的探针步骤改为调用该脚本（不再裸跑 `--quit-after` 命令）；
- 两个 job 的证据上传都改为 `if-no-files-found: error`，产物缺失即失败；
- `check_all.py` 复用同一判定模块与同一套下限，报告中新增提交 SHA；`ci-report.json` 结构改为
  `{commit, generated_at, stages}`，与证据文件一样可追溯到提交。

远端 Actions 仍无法在本机触发，CI 侧结果标注 UNKNOWN；本地已完成正反向验证（见 §5）。

## 2. 审计事实（修复前）

| 位置 | 现状 | 风险 |
| --- | --- | --- |
| `.github/workflows/ci.yml` `Upload check report` | `if-no-files-found: warn` | `artifacts/` 为空时上传步骤仍成功，门禁结论无载体也过 |
| `.github/workflows/ci.yml` `Run contracts probe` | `./godot … --quit-after 600 -- --contract-test`，仅看退出码 | 契约探针 0 个样例时输出 `contract samples: 0/0 passed` 且退出码 0；样例被删/清单读空会“假通过” |
| `.github/workflows/ci.yml` `Run plugin E3 probes` | `./godot … --quit-after 6000 -- --e3-test`，仅看退出码 | 运行器在 total=0 时退出 1，但用例数减少（如 80/80）仍退出 0，无法发现用例丢失 |
| `scripts/testing/check_all.py`（修复前） | 契约探针仅按退出码判定；E3 判定只看 `total>0 且 passed==total` | 同上，缺少用例数下限 |
| `artifacts/` 报告 | 无提交标识 | 报告/证据无法与触发提交绑定 |

## 3. 改动

| 文件 | 变更 |
| --- | --- |
| `scripts/testing/godot_probe.py` | 新增：探针规格（`--contract-test` / `--e3-test`、下限 50 / 102）、`evaluate()` 纯判定、`run_probe()`、`godot_env()` 隔离目录、`commit_sha()`、证据 JSON 写入；CLI `--probe` / `--min-cases` / `--report` |
| `scripts/testing/check_all.py` | 复用 `godot_probe.run_probe/evaluate/godot_env`；契约阶段由“只看退出码”改为计数断言；E3 增加用例数下限；删除重复的 `_judge_godot_result`/`_godot_test_summary`/`_godot_env`；报告与 JSON 记录提交 SHA |
| `.github/workflows/ci.yml` | 后端 job 上传改 `if-no-files-found: error`；godot job 注入 `GODOT_BIN`，探针改走 `godot_probe.py`，新增证据上传（同样 `error`） |
| `apps/backend/tests/unit/test_godot_probe_gate.py` | 新增 9 个判定/证据用例 |
| `apps/backend/tests/unit/test_check_all_godot_gate.py` | 新增 1 个报告 SHA 绑定用例 |
| `docs/03-development/ci.md` | 补充探针证据文件、计数下限、证据缺失即失败、本地复跑探针命令 |

## 4. 门禁规则

| 条件 | 判定 |
| --- | --- |
| 输出中无汇总行 | FAIL（无法证明用例执行过） |
| `total < 下限`（契约 50 / E3 102） | FAIL（用例被删或未被发现） |
| `passed != total` | FAIL，附最后 10 条 `[FAIL]` 行 |
| 汇总完整且全通过，退出码非 0 | PASS（Windows 编辑器设置偶发写盘失败，按摘要判定，detail 标注退出码） |
| 二进制缺失 | 本地 `SKIP`；CI（`CHECK_ALL_REQUIRE_GODOT=1` / 探针脚本）FAIL |
| 证据文件未生成 | 上传步骤 `if-no-files-found: error` → job FAIL |

## 5. 测试与证据

```
pytest tests/unit/test_godot_probe_gate.py tests/unit/test_check_all_godot_gate.py -q
→ 14 passed

pytest tests/unit -q
→ 690 passed（B-09 基线 680 + 新增 10，1 warning 为既有 fastapi/httpx 弃用提示）

ruff check / format --check（新增测试）
→ All checks passed / 2 files already formatted
```

本机注入真实 Godot（Windows，4.5.1 console 版）正反向验证：

```
python scripts/testing/godot_probe.py --probe contract
→ [PASS] 契约样例: 50/50 passed
  证据: artifacts/godot-probe-contract.json（commit=unknown，本地无 git；CI 取 GITHUB_SHA）

python scripts/testing/godot_probe.py --probe e3
→ [PASS] E3 用例: 102/102 passed
  证据: artifacts/godot-probe-e3.json

python scripts/testing/godot_probe.py --probe contract --min-cases 51
→ [FAIL] 契约样例用例数不足：50 < 下限 51（退出码 1，证据仍写入）
```

`check_all.py` 重构后阶段复跑（同一二进制）：

```
stage_godot        -> 插件加载通过；契约样例: 50/50 passed
stage_godot_bridge -> E3 用例: 102/102 passed
```

workflow 结构校验（PyYAML）：

```
backend upload: error
godot steps: [Download Godot 4.5.1, Load plugin in headless editor,
              Run contracts probe (E13-B10 gate), Run plugin E3 probes (E13-B10 gate),
              Upload Godot probe evidence]
godot upload: error
```

## 6. 未验证项

| 项 | 状态 | 说明 |
| --- | --- | --- |
| 远端 GitHub Actions 实际运行 | UNKNOWN | 本机无法触发；推送后需确认两个 job 的证据 artifact 存在，且 `ci-report.md` 顶部含提交 SHA |
| `godot` job 的 `python3` 可用性 | 低风险 | 脚本仅用标准库；`ubuntu-24.04` 自带 python3，未额外安装 |
| `ci-report.json` 结构变更 | 已知 | 由数组改为 `{commit, generated_at, stages}`；仓库内无代码消费该 JSON，仅文档引用，已同步 `ci.md` |

## 7. 范围边界

- 不改 Godot 侧测试运行器实现（用例数仍由运行器输出，门禁负责断言）；
- 不引入 artifact 缓存/去重（两个 job 仍各自下载 Godot，约 120MB/次），属后续优化；
- B-11 的安装器冒烟与文档链接检查不在本项范围。

## 8. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| 证据产物缺失即失败 | ✅ | 两个上传步骤 `if-no-files-found: error`；探针脚本在二进制缺失/执行失败时也会写出 FAIL 证据 |
| 探针输出执行用例数并断言 | ✅ | `evaluate()` 解析 `contract samples` / `godot tests` 汇总行；无汇总行、不足下限、未全通过均 FAIL |
| 用例数不足时失败 | ✅ | 反向验证 `--min-cases 51` → 退出码 1；单测覆盖 50/50、11/11、80/80、0/0 等场景 |
| 结果与提交 SHA 绑定归档 | ✅ | `ci-report.md/.json` 与 `godot-probe-*.json` 均含 `commit`（CI 取 `GITHUB_SHA`） |
