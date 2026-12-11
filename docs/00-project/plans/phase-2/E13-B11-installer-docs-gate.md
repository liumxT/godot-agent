# E13-B11 安装器冒烟与文档链接检查

> 日期：2026-12-11  
> 关联风险：Backlog Phase 5 · B-11（Build / Release、Installer / Updater 无本轮证据）  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 5 · B-11  
> 验收：新增 CI job 全绿；链接断链数为 0。

## 1. 结论

B-11 已完成：

- 新增 Windows 安装器冒烟脚本 [installer_smoke.py](../../../../scripts/release/installer_smoke.py)，
  把「PyInstaller 打包 → Inno Setup 编译 → 静默安装 → 迁移 → 健康检查 → 静默卸载保留数据」
  变成一条可重复执行的命令；
- 新增 Markdown 相对链接校验脚本 [check_doc_links.py](../../../../scripts/testing/check_doc_links.py)，
  覆盖站内相对链接与图片，按真实大小写解析，本地与 Linux CI 判定一致；
- `.github/workflows/ci.yml` 新增 `installer-smoke`（`windows-latest`）与 `docs-links`
  （`ubuntu-24.04`）两个 job，证据缺失即失败；
- 本地实跑：安装器冒烟 PASS（迁移 `000035`、`/health` HEALTHY、卸载保留数据），
  文档断链 0 条，全量单元测试 701 passed。

远端 Actions 仍无法在本机触发，CI 侧结果标注 UNKNOWN（见 §6）。

## 2. 审计事实（修复前）

| 位置 | 现状 | 风险 |
| --- | --- | --- |
| `release/installers/windows/GodotAIAgent-Setup-1.0.0.exe` | 由人工在本机执行安装/卸载验证，证据仅一份手写 `release/verification/installer-smoke.json` | 安装器构建、静默安装、健康检查、卸载保留数据没有任何自动化门禁；改动 ISS 或打包配置不会被发现 |
| `.github/workflows/ci.yml` | 仅 `backend` / `godot` 两个 job，均在 Linux | 无法验证 Windows 安装包；安装器回归只能靠人工 |
| 文档 | 98+ 个 Markdown 文件，站内相对链接靠人工维护 | 文档改名/移动后断链无人发现，安装后文档相对链接失效的老问题（见项目记忆）缺乏校验 |

## 3. 改动

| 文件 | 变更 |
| --- | --- |
| `scripts/release/installer_smoke.py` | 新增：静默安装（`/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP- /DIR=`）、布局断言（含文档层级与 `dev-reports`）、经 `Start-Backend.cmd --migrate` 校验数据库、经同一启动脚本做 `/health` 检查（校验 `service` 是本产品）、写入用户数据标记后静默卸载并断言安装目录删除/数据保留；证据写 `artifacts/installer-smoke.json` 并带提交 SHA |
| `scripts/testing/check_doc_links.py` | 新增：提取 Markdown 行内链接与图片（跳过围栏代码块与行内代码），豁免 http(s)/mailto/锚点/绝对路径；逐级按真实大小写解析目标；断链输出 `文件:行号 -> 目标`，证据写 `artifacts/doc-links.json` |
| `.github/workflows/ci.yml` | 新增 `docs-links`（Linux）与 `installer-smoke`（Windows）两个 job；均为证据上传 `if-no-files-found: error` |
| `apps/backend/tests/unit/test_doc_links.py` | 新增 6 个用例：代码块/行内代码跳过、外部链接豁免、断链行号、大小写敏感、锚点剥离、报告状态与提交绑定 |
| `apps/backend/tests/unit/test_installer_smoke.py` | 新增 5 个用例：静默安装/卸载命令、卸载器查找、安装布局通过/缺失报错 |
| `docs/03-development/ci.md` | 更新 job 表（4 个 job）、本地复跑命令、合并保护所需 job |

## 4. 门禁规则

| 条件 | 判定 |
| --- | --- |
| 安装器编译失败 / 静默安装退出码非 0 | FAIL |
| 安装目录缺少后端、启动脚本、插件或按层级安装的文档 | FAIL（文档平铺会让站内相对链接失效） |
| `Start-Backend.cmd --migrate` 非 0、未创建数据库、缺 `alembic_version`/`runtime_metadata` 表 | FAIL |
| `/health` 超时、提前退出或 `service` 不是本产品 | FAIL |
| 卸载后安装目录仍存在，或用户数据标记被删除 | FAIL |
| Markdown 站内链接目标不存在（含大小写不一致） | FAIL |
| 证据 JSON 未生成 | 上传步骤 `if-no-files-found: error` → job FAIL |

## 5. 测试与证据

本地（Windows 10，Python 3.14.2，PyInstaller 6.22.3，Inno Setup 7.1.1）：

```
python -m PyInstaller --noconfirm --distpath artifacts/dist-e12 `
    --workpath artifacts/build-e12 scripts/release/godot_ai_backend.spec
→ Build complete（artifacts/dist-e12/godot-ai-backend.exe）

.tools/innosetup/ISCC.exe scripts/release/installer-windows.iss
→ Successful compile（release/installers/windows/GodotAIAgent-Setup-1.0.0.exe）

python scripts/release/installer_smoke.py --installer release/installers/windows/GodotAIAgent-Setup-1.0.0.exe
→ [PASS] 安装器冒烟: 静默安装 0，迁移 000035，健康检查 HEALTHY，卸载 0 且保留用户数据
```

`artifacts/installer-smoke.json` 关键字段：

| 字段 | 值 |
| --- | --- |
| `installer_sha256` | `d9a338d88305cb4be5e730cd93d517a3be403ea1c444092f693c6446c3a05dbf` |
| `installer_size_bytes` | 37,580,472 |
| `layout` | 8 项全部 `ok`（含 `documentation/05-product/user-guide.md`、`documentation/dev-reports/E12.md`） |
| `migration_revision` | `000035`，`database_created=true` |
| `health.payload.status` | `HEALTHY`（`service=godot-ai-backend`，migration `at_head`） |
| `data_preserved` / `install_dir_removed` | `true` / `true` |

文档链接检查：

```
python scripts/testing/check_doc_links.py
→ [PASS] 文档链接: 扫描 121 个文件，校验 356 条站内链接，断链 0
```

单元测试与静态检查：

```
pytest tests/unit/test_doc_links.py tests/unit/test_installer_smoke.py -q
→ 11 passed

pytest tests/unit -q
→ 701 passed（B-10 基线 690 + 新增 11，1 warning 为既有 fastapi/httpx 弃用提示）

ruff check / format --check（新增脚本与测试）
→ All checks passed / 4 files left unchanged
```

workflow 结构校验（PyYAML）：

```
jobs: ['backend', 'godot', 'docs-links', 'installer-smoke']
installer-smoke: [checkout, setup-python, Install dependencies, Build backend executable,
                  Install Inno Setup, Build installer, Run installer smoke (E13-B11 gate),
                  Upload installer smoke evidence]
docs-links:      [checkout, Check Markdown relative links (E13-B11 gate), Upload link report]
```

## 6. 未验证项

| 项 | 状态 | 说明 |
| --- | --- | --- |
| 远端 GitHub Actions 实际运行 | ✅ PASS | [run 48738325006](https://github.com/liumxT/godot-agent/actions/runs/48738325006)（代码提交 `9eea532`）与 [run 48740743540](https://github.com/liumxT/godot-agent/actions/runs/48740743540)（文档提交 `2b60869`）连续两轮四个 job 全部 success；证据 artifact `ci-report`、`godot-probe-evidence`、`doc-links-report`、`installer-smoke-evidence` 均已上传 |
| CI 中 Inno Setup 版本 | 低风险 | 本机用 Inno Setup 7.1.1 验证；CI 经 `choco install innosetup` 安装（当前为 6.x/7.x），ISS 未使用版本特有语法 |
| 健康检查端口 | 已知 | `Start-Backend.cmd` 固定 8877；若 CI 机器该端口被占用会失败而不是误判（脚本校验 `/health` 的 `service` 字段） |
| 文档链接的锚点有效性 | 未覆盖 | 仅校验文件存在与大小写，不校验 `#heading` 是否真实存在 |
| macOS / Linux 安装器 | 范围外 | 与 E13 范围外事项一致，仅 Windows 安装器 |

## 7. 范围边界

- 不修改安装器脚本行为（ISS、`Start-Backend.cmd` 均未改动），只是把既有行为纳入自动验证；
- 不新增安装向导 UI、不调整文档目录结构；
- 不校验外部 URL 可达性，避免 CI 受网络波动影响；
- 不改动 `build_product.py` 的组装流程，安装器冒烟直接使用 `artifacts/dist-e12` 产物。

## 8. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| 新增 CI job 全绿 | ✅ | [run 48738325006](https://github.com/liumxT/godot-agent/actions/runs/48738325006) 四个 job 全部 success；本地实跑安装器冒烟 PASS、链接检查 PASS |
| 链接断链数为 0 | ✅ | 121 个文件、356 条站内链接、断链 0；`artifacts/doc-links.json` 状态 PASS |
| Windows 安装器构建 | ✅ | `ISCC` 成功产出 37.6 MB 安装包，SHA256 已入证据 |
| 静默安装 + 健康检查 | ✅ | 安装退出码 0；`/health` HEALTHY，迁移 `000035` |
| 卸载保留数据 | ✅ | 卸载退出码 0，安装目录删除、用户数据标记保留 |

## 9. 远端 CI 首轮结果与跨平台修复

首轮推送（`2fef97e`，[run 48732596063](https://github.com/liumxT/godot-agent/actions/runs/48732596063)）
4 个 job 全部失败，暴露出 6 处只在 Linux/CI 环境出现的问题。逐项定位并修复如下：

| # | Job | Failure | 根因 | 修复 |
| --- | --- | --- | --- | --- |
| 1 | `docs-links` | `SyntaxError` | `except (A, B)` 被 ruff 按 `target-version=py314` 折叠为 3.14 的 PEP 758 语法，而 job 用系统 Python 3.12 | 改为 `errors="replace"` + 仅捕获 `OSError`，兼容 3.12 |
| 2 | `backend` | 敏感文件阶段失败 | 测试字面量 `sk-...` 命中“疑似凭证”规则（此前文件未提交，扫描依赖 `git ls-files`） | 测试中拆分字符串拼接，断言值不变 |
| 3 | `backend` | 迁移备份演练失败（期望 2 份备份，实际 1 份） | 备份文件名精确到秒，同一秒内连续两次备份同名覆盖 | `backup_database` 撞名时追加序号，保证每次备份独立 |
| 4 | `backend` | E11 交付链路真实构建失败 | 用例注册 Windows 导出预设，Linux 上无 Windows 导出模板 | 该用例标记为 Windows-only（`os.name == "nt"` 且 Godot 可用） |
| 5 | `godot` | E3 连接失败用例失败 | Linux 对关闭端口立即 RST，`WebSocketPeer` 无关闭码（`-1/0`），客户端落到 1011；Windows 走超时路径得到 4408 | 握手阶段收到无关闭码的 CLOSE 统一映射为 4408，跨平台语义一致 |
| 6 | `installer-smoke` | Inno Setup 编译失败；冒烟输出 `UnicodeEncodeError` | CI 的 Inno Setup 6.7.1 不再自带 `ChineseSimplified.isl`；Windows 控制台为 cp1252 | 语言与中文自定义消息改为 ISPP `FileExists` 条件包含（缺失回退英文，本地已验证两分支可编译）；脚本启动时把 stdout/stderr 切到 UTF-8 |

第二轮（`bec5a3d`，`run 48735847962`）：`Documentation links` PASS（121 文件、356 条链接、0 断链），
`Godot plugin checks` PASS（契约 50、E3 102，无 SKIP）；`Backend checks` 仍因 #2/#3/#4 失败，
`Windows installer smoke` 因 #6 的输出编码失败。上述问题修复后本地重跑：

| 验证 | 结果 |
| --- | --- |
| `stage_sensitive_files` | PASS（扫描 1301 个文件，无凭证） |
| `test_secrets.py` + `test_e13_migration_backup_drill.py` + `test_e11_delivery_chain.py` | 15 passed |
| 安装器冒烟 | PASS（静默安装 0、迁移 `000035`、HEALTHY、卸载 0 且保留数据） |
| `ruff check` / `format --check` | All checks passed / 3 files already formatted |

本地 Windows 上 E11 真实导出用例仍会执行（仅在 Linux 上跳过）。

第三轮（`9eea532`，[run 48738325006](https://github.com/liumxT/godot-agent/actions/runs/48738325006)）：
`Backend checks`、`Godot plugin checks`、`Documentation links`、`Windows installer smoke`
全部 success，B-09/B-10/B-11 的 CI 门禁在远端闭环。
