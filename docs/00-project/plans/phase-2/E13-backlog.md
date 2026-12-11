# E13 实施 Backlog（Phase 1 输出）

> 生成日期：2026-12-09  
> 依据：[E13 阶段规划](E13.md)、[E13 Phase 1 审计报告](E13-audit-report.md)  
> 使用规则：每次只处理一个风险范围；先写复现测试，再修复；修复后执行对应测试与相关回归；记录修改文件、命令与结果。禁止删除/跳过测试换取 PASS。

优先级：**P0** = Critical/High，进入 Phase 2 必须完成；**P1** = Medium，Phase 3–5 完成；**P2** = Low/质量强化，Phase 5–6 完成。

---

## 1. Phase 2：系统稳定性与并发强化（P0）

| ID | 关联风险 | 任务 | 实施要点 | 验收标准 | 状态 |
| --- | --- | --- | --- | --- | --- |
| B-01 | R-02、R-03 | 建立后台任务托管机制 | 新增轻量任务注册表（登记、取消、await、异常回调）；接管启动恢复扫描、Agent runner 的实例循环；关闭顺序中先取消再 dispose | 关闭后无 pending task 警告；新增单测验证 task 全部结束；关闭过程中无 DB 写入 | ✅ 已完成（2026-12-09） |
| B-02 | R-04 | Agent 实例级互斥与幂等启动 | START/RESUME 增加实例级运行注册与条件更新；已有 loop 时返回当前状态而非新建；进程内与 DB 状态双保险 | 并发调用 START ×N 只产生 1 个 loop；预算只结算一次；新增并发集成测试 | ✅ 已完成（2026-12-09） |
| B-03 | R-01 | 关闭失败可观测 | 汇总 shutdown step 失败（名称、错误码）；健康/日志输出 `shutdown_degraded`，页面/诊断可查 | 注入失败 step 的测试断言出现失败汇总；正常关闭无该标记 | ✅ 已完成（2026-12-11，全量单元 676、集成 511 通过） |
| B-04 | R-01～R-04 | 关闭与并发热路径测试 | 覆盖：执行中关闭、重复启动、runner 取消、恢复扫描与关闭并发 | 测试全部通过且无 flaky（连续 20 次稳定） | ✅ 已完成（2026-12-11，20 轮热路径稳定循环全绿） |
| B-12 | R-09 | SQLite 并发基线压测 | 多 Editor / 多实例写入场景，采集 `SQLITE_BUSY`、等待时长、事务耗时 | 输出压测报告；若出现 BUSY，给出重试/队列方案（不得一律加全局锁） | ✅ 已完成（2026-12-11，基线 0 BUSY；报告见 [E13-B12-sqlite-concurrency.md](E13-B12-sqlite-concurrency.md)） |

---

## 2. Phase 3：故障恢复与容错强化（P1）

| ID | 关联风险 | 任务 | 实施要点 | 验收标准 | 状态 |
| --- | --- | --- | --- | --- | --- |
| B-05 | R-10 | Tool UNKNOWN / 超时复核专项 | 明确“核验 FAILED 才允许重跑”的判据；对写类工具增加副作用探测或人工确认；补幂等键复用测试 | 故障注入下不产生重复副作用；UNKNOWN 不被当 FAILED 盲目重试 | ✅ 已完成（2026-12-11，修复前 2 failed/22 passed → 修复后 24 passed，全量单元 676 通过；报告见 [E13-B05-tool-unknown-review.md](E13-B05-tool-unknown-review.md)） |
| B-06 | R-11 | 断线重连与恢复回归 | 覆盖 Agent 执行中断、Workflow 中断、WS 断线、Task 暂停/恢复/取消；验证 Checkpoint 与事件日志一致性 | 恢复测试通过；插件与后端状态一致；无重复事件 | ✅ 已完成（2026-12-11，修复前新增 5 用例全失败 → 修复后 14 passed，集成回归 40 passed、全量单元 676 通过；报告见 [E13-B06-reconnect-recovery.md](E13-B06-reconnect-recovery.md)） |
| B-14 | — | 迁移失败与备份恢复演练 | 升级失败自动备份、降级阻断、恢复后可启动 | 演练脚本与报告归档 | ✅ 已完成（2026-12-11，演练 11 项检查全 PASS；迁移/备份回归 14 passed、全量单元 676 通过；报告见 [E13-B14-migration-backup-drill.md](E13-B14-migration-backup-drill.md)，证据见 `artifacts/e13-b14/migration-backup-drill.json`） |

---

## 3. Phase 4：安全与产品生命周期（P1）

| ID | 关联风险 | 任务 | 实施要点 | 验收标准 | 状态 |
| --- | --- | --- | --- | --- | --- |
| B-07 | — | 安全回归测试包 | 认证/授权默认拒绝、审批与参数 hash 绑定、路径逃逸、Secrets 不入日志与 Context、本地监听范围 | 形成可重复执行的安全测试集并纳入 CI | ✅ 已完成（2026-12-11，安全套件 58 passed、全量单元 676 通过；修复 4 处缺口；报告见 [E13-B07-security-regression.md](E13-B07-security-regression.md)） |
| B-08 | R-08 | 更新签名方案评估 | 评估 Ed25519 等非对称签名与密钥轮换；短期至少明确 HMAC 的适用边界与豁免记录 | 决策写入 ADR；更新校验测试覆盖签名缺失/错误/降级 | ✅ 已完成（2026-12-11，修复 1 处签名校验缺口，新增 7 项签名用例；安全套件 65 passed、全量单元 676 通过；报告见 [E13-B08-update-signing.md](E13-B08-update-signing.md)，决策见 [ADR-008](../../../06-decisions/ADR-008-update-signing.md)） |

---

## 4. Phase 5：CI/CD 与质量门禁（P1/P2）

| ID | 关联风险 | 任务 | 实施要点 | 验收标准 | 状态 |
| --- | --- | --- | --- | --- | --- |
| B-09 | R-05 | CI 注入 Godot 并消除 SKIP | 后端 job 设置 `GODOT_BIN` 指向下载的二进制，或拆分独立 job 执行 `check_all` 的 Godot 阶段 | CI 报告中 Godot 阶段为 PASS，无 SKIP | ✅ 已完成（2026-12-11，backend job 下载 Godot 并注入 `GODOT_BIN` + `CHECK_ALL_REQUIRE_GODOT=1` 严格模式；本地两 Godot 阶段实跑通过、Bridge 102/102 passed；远端 `Backend checks` 与 `Godot plugin checks` 均 PASS（run 48738325006）；报告见 [E13-B09-ci-godot-gate.md](E13-B09-ci-godot-gate.md)） |
| B-10 | R-06、R-07 | 证据与探针门禁 | 证据产物缺失即失败；探针输出执行用例数并断言；结果与提交 SHA 绑定归档 | 缺少证据时 CI 失败；用例数不足时失败 | ✅ 已完成（2026-12-11，新增 `godot_probe.py` 断言用例数下限（契约 50/E3 102）并写 SHA 绑定证据；证据上传改 `if-no-files-found: error`；`check_all` 复用同一判定并记录提交 SHA；远端 4 个证据 artifact 均上传成功（run 48738325006）；报告见 [E13-B10-evidence-probe-gate.md](E13-B10-evidence-probe-gate.md)） |
| B-11 | — | 安装器冒烟与文档链接检查 | Windows 安装器构建 + 静默安装 + 健康检查 + 卸载保留数据；Markdown 相对链接校验 | 新增 CI job 全绿；链接断链数为 0 | ✅ 已完成（2026-12-11，新增 `installer-smoke`（Windows）与 `docs-links`（Linux）两个 CI job；远端四个 job 全部 success（run 48738325006），`installer-smoke-evidence`、`doc-links-report` 已上传；本地安装器冒烟 PASS（迁移 `000035`、`/health` HEALTHY、卸载保留数据），文档 121 文件/356 条站内链接断链 0；报告见 [E13-B11-installer-docs-gate.md](E13-B11-installer-docs-gate.md)） |

---

## 5. Phase 6：E13 总体验收（P2）

| ID | 关联风险 | 任务 | 实施要点 | 验收标准 | 状态 |
| --- | --- | --- | --- | --- | --- |
| B-13 | — | 长稳与可靠性矩阵 | 24h 运行、内存/句柄/事件积压观测；汇总各模块可靠性结论 | 输出 Reliability Matrix 与长稳报告 | 🔶 部分完成（2026-12-11，5/30 分钟短窗口 PASS，内存趋势 WARN，24h 待排期；报告见 [E13-B13-long-run-stability.md](E13-B13-long-run-stability.md)，矩阵见 [E13-B13-reliability-matrix.md](E13-B13-reliability-matrix.md)） |
| B-15 | — | E13 证据归档 | Final Report、Test Evidence、Reliability Matrix、Known Limitations、Remaining Risks、Release Readiness | 证据可从 Backlog 条目追溯到测试输出 | 待开始 |

---

## 6. 执行顺序与依赖

```
B-01 ──► B-02 ──► B-04 ──► B-03
  └──────────────► B-12（可与 B-02 并行）
B-04 ──► B-05 ──► B-06 ──► B-14
B-07、B-08 可并行（安全范围独立）
B-09 ──► B-10 ──► B-11
全部 P0/P1 完成 ──► B-13 ──► B-15
```

约束：

- B-01 必须先于 B-02/B-04，避免在未托管任务上叠加互斥逻辑。
- B-09/B-10 在 Phase 5 前完成即可，不阻塞 Phase 2 修复。
- 任何数据库结构变更必须附带 Migration 与验证；不得为通过测试弱化断言。

---

## 7. 范围外事项（记录，不在 E13 实施）

- macOS / Linux 真机安装验证。
- 独立安装向导 UI、产品管理页重构。
- 多进程 / 微服务化改造。
- Demo 美术与音频资源替换。

以上事项如确认纳入，应在后续阶段单独立项，不擅自扩大 E13 范围。
