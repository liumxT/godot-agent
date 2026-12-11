# CI 与自动化检查（E0-T09）

## 1. 方案

| 项 | 决策 |
| --- | --- |
| CI 平台 | GitHub Actions（[.github/workflows/ci.yml](../../.github/workflows/ci.yml)） |
| 本地同源检查 | [scripts/testing/check_all.py](../../scripts/testing/check_all.py) |
| 检查报告 | `artifacts/ci-report.md` + `artifacts/ci-report.json`（均记录提交 SHA，不入库） |
| 探针证据 | `artifacts/godot-probe-contract.json`、`artifacts/godot-probe-e3.json`（含 SHA、命令、用例计数） |

远程仓库为 `github.com/liumxT/godot-agent`，本地脚本与 workflow 执行同一套规则，
避免"本地过、CI 挂"。Linux job（`backend` / `godot` / `docs-links`）固定 `ubuntu-24.04`：
`ubuntu-latest` 已迁移到 26.04，而 setup-python 尚无 Python 3.14.2 的 26.04 构建；
安装器冒烟使用 `windows-latest`。首次远程运行记录：
[run 44065613603](https://github.com/liumxT/godot-agent/actions/runs/44065613603)（通过）。

## 2. 检查阶段

| 顺序 | 阶段 | 内容 | 失败即阻断 |
| --- | --- | --- | --- |
| 1 | 仓库结构 | 必需目录与文件齐全 | 是 |
| 2 | 敏感文件 | `.env`、密钥文件、私钥/云凭证特征 | 是 |
| 3 | 代码格式 | `ruff format --check` | 是 |
| 4 | 静态检查 | `ruff check` | 是 |
| 5 | Contracts Schema | `pytest tests/contract` | 是 |
| 6 | Backend 测试 | `pytest --ignore=tests/contract` | 是 |
| 7 | Godot Plugin | `--headless --editor` 加载 + 契约探针 | 是 |
| 8 | Godot Bridge Tests | `--e3-test` 全量用例，断言 `godot tests: N/N passed` | 是 |

两个 Godot 阶段都要求：汇总行存在、通过数等于总数、用例数不低于下限
（契约样例 50、E3 用例 102）。用例被删或未被发现时门禁失败，而不是安静地全绿。
判定逻辑在 [godot_probe.py](../../scripts/testing/godot_probe.py)，`check_all.py` 与 CI 共用。

Godot 阶段找不到可执行文件时，本地运行记为 `SKIP`（未安装 Godot 不阻塞开发）。
CI 不允许 SKIP：`backend` job 下载 Godot 4.5.1，设置 `GODOT_BIN` 与
`CHECK_ALL_REQUIRE_GODOT=1`，缺少二进制时阶段直接 `FAIL`；`godot` job 另行强制执行。

## 3. 本地运行

在 Backend 虚拟环境中执行（脚本依赖 pytest / ruff 所在解释器）：

```powershell
cd apps/backend
$env:GODOT_BIN = 'D:\应用程序\godot\Godot_v4.5.1-stable_win64.exe\Godot_v4.5.1-stable_win64_console.exe'
.\.venv\Scripts\python.exe ..\..\scripts\testing\check_all.py
```

退出码：`0` 全部通过或跳过；`1` 存在失败阶段。报告写入仓库根 `artifacts/`。

`GODOT_BIN` 未设置时依次查找 PATH 中的 `godot` / `godot4`。

需要复现 CI 的严格行为时，额外设置 `CHECK_ALL_REQUIRE_GODOT=1`：
找不到 Godot 将直接 `FAIL` 而不是 `SKIP`。

文档链接检查与安装器冒烟可单独复跑：

```powershell
# 文档站内相对链接（0 断链时退出码 0，证据写入 artifacts/doc-links.json）
.\apps\backend\.venv\Scripts\python.exe scripts\testing\check_doc_links.py

# Windows 安装器冒烟：需先产出 artifacts/dist-e12/godot-ai-backend.exe 并编译安装器
.\apps\backend\.venv\Scripts\python.exe scripts\release\installer_smoke.py `
  --installer release\installers\windows\GodotAIAgent-Setup-1.0.0.exe
```

安装器冒烟会把 `LOCALAPPDATA` 重定向到临时目录，不污染本机真实用户数据；
卸载后断言安装目录被删除、`%LOCALAPPDATA%\GodotAIAgent` 下的标记文件仍在。

## 4. GitHub Actions

`ci.yml` 包含四个 job：

| Job | 内容 |
| --- | --- |
| `backend` | 安装 `apps/backend[dev]`，下载 Godot 4.5.1 linux 版并注入 `GODOT_BIN`，运行 `check_all.py`（严格模式，Godot 阶段不允许 SKIP），上传 `artifacts/` |
| `godot` | 下载 Godot 4.5.1 linux 版，加载插件；经 `godot_probe.py` 运行契约与 E3 探针（断言用例计数），上传证据 JSON |
| `docs-links` | 运行 `check_doc_links.py` 校验 Markdown 站内相对链接（含大小写），断链即失败，上传 `artifacts/doc-links.json` |
| `installer-smoke` | Windows job：PyInstaller 打包后端 → Inno Setup 编译安装器 → 静默安装 → `--migrate` 与 `/health` 健康检查 → 静默卸载并断言用户数据保留，上传 `artifacts/installer-smoke.json` |

所有 job 的证据上传均设置 `if-no-files-found: error`：产物缺失即 CI 失败，避免证据链断裂。
证据（`ci-report.json`、`godot-probe-*.json`、`doc-links.json`、`installer-smoke.json`）都带
`commit` 字段，与触发提交的 SHA 绑定。

触发：`push`（main / develop / feature / bugfix / hotfix）与 `pull_request`。

## 5. 合并保护（推送后配置）

在 GitHub 仓库设置中：

1. 保护 `main` 与 `develop`，禁止直接 push。
2. 要求 `Backend checks`、`Godot plugin checks`、`Documentation links` 与
   `Windows installer smoke` 通过后才可合并。
3. 要求至少 1 人 review。

## 6. 失败处理

1. 报告与 job 日志保留失败阶段的原始输出（截取末 2000 字符）。
2. 证据产物缺失时上传步骤直接失败（`if-no-files-found: error`），不得以“没有产物”视为通过。
3. 本地复现：单独运行失败阶段对应命令（见上表），Godot 探针可直接运行
   `python scripts/testing/godot_probe.py --probe contract|e3`。
4. 不允许通过跳过检查（`-k`、注释 workflow）来合并。
5. 环境类失败（下载 Godot、网络）需重跑或在 Issue 记录后再合并。

## 7. 后续扩展

E1–E12 在 `check_all.py` 中追加阶段（数据库迁移、API 契约、
Editor Bridge、Agent Runtime、资源导入、导出与发布），
不改变现有阶段顺序。

## 8. 验收

```powershell
cd apps/backend
.\.venv\Scripts\python.exe ..\..\scripts\testing\check_all.py; echo "exit=$LASTEXITCODE"
```

期望：8 个阶段全部 `PASS`，退出码 `0`，`artifacts/ci-report.md` 生成。
本机未装 Godot 时 `Godot Plugin` 与 `Godot Bridge Tests` 为 `SKIP`（退出码仍为 `0`）；
CI 中两个阶段必须是 `PASS`，出现 `SKIP` 视为门禁失效。
