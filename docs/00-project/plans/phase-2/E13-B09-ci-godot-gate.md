# E13-B09 CI 注入 Godot 并消除 SKIP

> 日期：2026-12-11  
> 关联风险：R-05 CI 后端 job 中 `check_all.py` 的 Godot 阶段返回 SKIP  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 5 · B-09  
> 验收：CI 报告中 Godot 阶段为 PASS，无 SKIP。

## 1. 结论

R-05 已在本窗口修复，方案采用 Backlog 的首选路径：**后端 job 注入 Godot 二进制**。

- `backend` job 新增 `Download Godot 4.5.1` 步骤，下载官方 Linux 版；
- `Run E0 checks` 步骤注入 `GODOT_BIN`（指向下载的二进制）与 `CHECK_ALL_REQUIRE_GODOT=1`；
- `check_all.py` 增加严格模式：CI 中找不到 Godot 时阶段 `FAIL` 而不是 `SKIP`，防止 SKIP 静默回归；
- 本地未设置该变量时保持原有 SKIP 行为，不影响无 Godot 的开发机。

本机注入 `GODOT_BIN` 后实跑两个 Godot 阶段：`插件加载与契约探针通过`、`godot tests: 102/102 passed`，
证明注入路径能让阶段真实执行。**远端 GitHub Actions 运行无法在本机触发，结论标注 UNKNOWN**，
需推送后在 Actions 查看 `ci-report` 中 Godot 阶段是否为 PASS。

## 2. 审计事实（修复前）

| 位置 | 现状 |
| --- | --- |
| `.github/workflows/ci.yml` `backend` job | 仅安装 Python 依赖后执行 `.venv/bin/python scripts/testing/check_all.py`，未设置 `GODOT_BIN`，环境中也没有 Godot |
| `scripts/testing/check_all.py:194-196`（修复前） | `_godot_binary()` 先看 `GODOT_BIN`，再查 PATH 的 `godot`/`godot4`，都没有返回 `None` |
| `scripts/testing/check_all.py:217-221`（修复前） | `stage_godot()` 在 `binary is None` 时返回字符串 `SKIP: 未找到 Godot…` |
| `scripts/testing/check_all.py:282-286`（修复前） | `stage_godot_bridge()` 同样返回 SKIP |
| `scripts/testing/check_all.py:362` | `main()` 把以 `SKIP` 开头的 detail 记为状态 `SKIP`，退出码只统计 `FAIL`，因此 SKIP 不阻断 CI |
| `.github/workflows/ci.yml` `godot` job | 已下载 Godot 并跑编辑器加载、契约探针、E3 探针，但覆盖的是另一批步骤，`check_all` 报告里的 Godot 行仍是 SKIP |

根因：报告中的 Godot 阶段依赖运行时探测，而 CI 没有把已有下载的 Godot 交给 `check_all.py`；
且 SKIP 与 PASS 在门禁上等价（都不失败），无法证明 Godot 检查真的执行过。

## 3. 改动

| 文件 | 变更 |
| --- | --- |
| `.github/workflows/ci.yml` | `backend` job 新增 `Download Godot 4.5.1`（curl + unzip + chmod，与 `godot` job 同源）；`Run E0 checks` 注入 `GODOT_BIN: ${{ github.workspace }}/godot` 与 `CHECK_ALL_REQUIRE_GODOT: "1"` |
| `scripts/testing/check_all.py` | 新增 `REQUIRE_GODOT_ENV` 严格模式：`_godot_binary()` 找不到二进制时抛 `AssertionError`（消息含 `GODOT_BIN` 当前值与 PATH 探测结果）；模块 docstring 说明 CI 严格模式 |
| `apps/backend/tests/unit/test_check_all_godot_gate.py` | 新增 4 个门禁用例（配置路径生效、本地保持 SKIP、CI 缺二进制 FAIL、CI 配置路径无效时报出路径） |
| `docs/03-development/ci.md` | 阶段表补 `Godot Bridge Tests`；说明 CI 严格模式；`backend` job 描述补下载与注入；验收段改为 8 阶段且 CI 不允许 SKIP |

未改 `godot` job 的探针步骤（R-07 的用例计数断言属 B-10），未改证据上传策略（R-06 属 B-10）。

## 4. 测试矩阵

| B-09 要求 | 用例 | 关键断言 |
| --- | --- | --- |
| 注入后使用指定二进制 | `test_configured_godot_binary_is_used` | `GODOT_BIN` 指向存在的文件时原样返回 |
| 本地行为不退化为 FAIL | `test_local_without_godot_keeps_skip` | 无 `GODOT_BIN`、PATH 无 godot 时 `stage_godot` / `stage_godot_bridge` 仍返回 `SKIP` |
| CI 中不允许 SKIP | `test_ci_without_godot_fails_instead_of_skip` | `CHECK_ALL_REQUIRE_GODOT=1` 时两个阶段均抛 `AssertionError`，消息含 `GODOT_BIN` |
| CI 中配置错误可定位 | `test_ci_with_invalid_configured_path_reports_path` | 消息包含失效路径，便于读 CI 日志 |

## 5. 修复前后证据

修复前（新增用例针对旧实现，2 项失败）：

```
pytest tests/unit/test_check_all_godot_gate.py -q
→ 2 failed, 2 passed
  FAILED test_ci_without_godot_fails_instead_of_skip - DID NOT RAISE AssertionError
  FAILED test_ci_with_invalid_configured_path_reports_path - DID NOT RAISE AssertionError
```

修复后：

```
pytest tests/unit/test_check_all_godot_gate.py -q
→ 4 passed

pytest tests/unit -q
→ 680 passed（B-08 基线 676 + 新增 4，1 warning 为既有 fastapi/httpx 弃用提示）

ruff check tests/unit/test_check_all_godot_gate.py
→ All checks passed
ruff format --check tests/unit/test_check_all_godot_gate.py
→ 1 file already formatted
```

本机注入真实二进制实跑 Godot 阶段（Windows，Godot 4.5.1 console 版）：

```
GODOT_BIN = D:\应用程序\godot\Godot_v4.5.1-stable_win64.exe\Godot_v4.5.1-stable_win64_console.exe
stage_godot        -> 插件加载与契约探针通过
stage_godot_bridge -> godot tests: 102/102 passed
```

CI workflow 结构校验（PyYAML 解析）：

```
jobs: ['backend', 'godot']
backend steps: [..., 'Download Godot 4.5.1', ..., 'Run E0 checks', 'Upload check report']
```

严格模式的反向验证：不设置 `GODOT_BIN` 且 `CHECK_ALL_REQUIRE_GODOT=1` 时，两个阶段抛
`AssertionError`，`main()` 会将其记为 `FAIL` 并返回退出码 1（单元用例覆盖）。

## 6. 未验证项

| 项 | 状态 | 说明 |
| --- | --- | --- |
| 远端 GitHub Actions 实际运行 | UNKNOWN | 本机无法触发推送；需在 Actions 运行后确认 `artifacts/ci-report.md` 中 `Godot Plugin` / `Godot Bridge Tests` 两行为 `PASS` |
| CI 中 Linux Godot 的两次启动竞态 | UNKNOWN | 本地 Windows 实跑通过；Linux 环境沿用既有 `godot` job 已跑通的启动方式，并使用 `artifacts/godot-config/*` 隔离 XDG/APPDATA |
| `scripts/testing/check_all.py` 的既有 ruff 告警 | 已知，未处理 | `UP035`（`typing.Callable`）与 `BLE001`（捕获 `Exception`）为修复前既有问题；ruff 门禁只覆盖 `src tests migrations`，本次未扩大范围 |

## 7. 范围边界

| 事项 | 归属 |
| --- | --- |
| 证据产物缺失时 CI 失败（`if-no-files-found: warn`） | R-06 / B-10 |
| `godot` job 探针固定 `--quit-after`、未断言用例数 | R-07 / B-10（`check_all` 的 Bridge 阶段已按 `godot tests: N/N` 摘要断言） |
| `godot` job 与 `backend` job 重复下载 Godot（约 120MB/次） | 有意保留：拆分共享 job/cache 会改动两个 job 的依赖安装方式，超出 B-09 的最小改动；可作为 B-10 或后续优化项 |
| 安装器冒烟与文档链接检查 | B-11 |

## 8. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| CI 报告中 Godot 阶段为 PASS | 待远端确认（UNKNOWN） | workflow 已注入 `GODOT_BIN` 并下载二进制；本地同配置实跑两阶段均返回 PASS 文案 |
| 无 SKIP | ✅（逻辑上不可能再静默 SKIP） | `CHECK_ALL_REQUIRE_GODOT=1` 时缺二进制即 `FAIL`；单元用例 `test_ci_without_godot_fails_instead_of_skip` |
| 不删/不跳过测试换取 PASS | ✅ | 未改动任何测试判定；Godot Bridge 阶段仍按 `godot tests: N/N passed` 全量断言 |
