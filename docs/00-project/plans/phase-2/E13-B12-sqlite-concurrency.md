# E13-B12：SQLite 并发基线压测报告

> 日期：2026-12-11  
> 关联风险：R-09  
> 压测脚本：[stress_sqlite_concurrency.py](../../../../scripts/testing/stress_sqlite_concurrency.py)  
> 原始数据：`artifacts/sqlite-concurrency-baseline.json`

## 1. 目标与验收

按 [E13-backlog](E13-backlog.md) 第 1 节 B-12 条目：

- 场景：多 Editor / 多实例写入；
- 采集：`SQLITE_BUSY`（`database is locked`）次数、锁等待时长、事务耗时；
- 验收：输出压测报告；若出现 BUSY，给出重试/队列方案（不得一律加全局锁）。

## 2. 现状配置（压测前只读核查）

| 项 | 取值 | 说明 |
| --- | --- | --- |
| 连接驱动 | `sqlite+aiosqlite` | 本地文件库 |
| `journal_mode` | `WAL` | 读写并发的基础 |
| `synchronous` | `NORMAL` | |
| `foreign_keys` | `ON` | |
| `busy_timeout` | `5000` ms | 单次写等待锁的上限 |
| 连接池 | SQLAlchemy 默认 `5 + 10`（overflow） | 单进程最多 15 条连接，超出排队 |
| 写入路径 | `database.session()` + `transaction()` | 业务行与 `event_outbox` 同事务提交 |
| BUSY 重试 | **无** | `translate_db_error` 仅把 `OperationalError` 标记为 `retryable=True` |

## 3. 测试方法

- 每个场景使用独立的新库（先 `DatabaseService.initialize()` + 迁移，再建压测表），场景结束做全量校验：业务行数、`event_outbox` 行数、`event_id` 去重数、`journal_mode=wal`、`PRAGMA integrity_check=ok`。
- 一次逻辑写入 = 业务行 + Outbox 事件在同一事务内提交，与真实热路径一致。
- 并发方式：
  - 单进程多写者：`asyncio` 并发写者共享同一引擎/连接池，模拟多个 Editor 同时经后端写入；
  - 多进程多实例：2 个独立 Python 进程，各自 `DatabaseService`，写同一 DB 文件，用启动栅栏同时开始；
  - BUSY 边界：独立连接显式 `BEGIN IMMEDIATE` 持有写锁 6 s（超过 `busy_timeout`），另一个写者分别以「无重试」与「指数退避重试」执行。
- 指标口径：
  - 事务耗时：从进入会话到提交完成的墙钟时间，含连接池等待、锁等待与提交；
  - BUSY 等待：进入写事务到抛 `database is locked` 的墙钟时间，即 `busy_timeout` 的实际表现；
  - 重试等待：退避 `sleep` 的累计时长（不含再次持锁等待）。
- 默认参数：写者 `1/8/16/32/64`，每个写者 40 次写入；多进程 2 × 8 写者 × 40 次；边界持锁 6 s。

## 4. 环境

| 项 | 值 |
| --- | --- |
| OS | Windows 10 (10.0.19045) |
| CPU | 12 逻辑核（AMD64） |
| Python | 3.14.2 |
| SQLite | 3.50.4 |
| SQLAlchemy / aiosqlite | 2.1.9 / 0.22.1 |

## 5. 结果

### 5.1 单进程多写者（模拟多 Editor 并发）

| 写者 | 写入数 | BUSY | 重试 | 耗时(s) | 吞吐(w/s) | P50(ms) | P95(ms) | Max(ms) | 数据校验 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 40 | 0 | 0 | 0.05 | 831.8 | 0.93 | 2.35 | 3.54 | OK |
| 8 | 320 | 0 | 0 | 0.75 | 424.2 | 1.24 | 39.28 | 693.19 | OK |
| 16 | 640 | 0 | 0 | 1.70 | 376.8 | 1.75 | 66.85 | 1628.97 | OK |
| 32 | 1280 | 0 | 0 | 2.75 | 465.9 | 26.11 | 80.12 | 2597.11 | OK |
| 64 | 2560 | 0 | 0 | 5.94 | 431.3 | 99.22 | 167.25 | 4753.88 | OK |

### 5.2 多进程多实例（2 实例共享同一 DB 文件）

| 写者 | 写入数 | BUSY | 重试 | 写入阶段(s) | 吞吐(w/s) | P50(ms) | P95(ms) | Max(ms) | 数据校验 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2×8 | 640 | 0 | 0 | 1.79 | 357.7 | 1.46 | 65.83 | 1403.74 | OK |

### 5.3 BUSY 边界（外部持锁 6 s，超过 `busy_timeout`）

| 模式 | 完成 | BUSY | 重试 | 总耗时(s) | BUSY 等待(ms) | 重试等待(ms) | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 无重试 | 0 | 1 | 0 | 5.58 | 5530.6 | — | `database is locked`，写入失败，事务回滚 |
| 指数退避重试 | 1 | 1 | 1 | 6.04 | 5514.0 | 120.9 | 锁释放后第二次尝试成功，最终事务 342.7 ms |

所有场景行数、去重数与期望完全一致，数据完整性校验全部通过。

## 6. 分析

1. **基线无 BUSY**：在 1～64 并发写者、单/多进程共享同一 DB 文件的场景下，`SQLITE_BUSY` 均为 0；WAL + `busy_timeout=5000` 足以吸收当前写入粒度（毫秒级短事务）的争用。
2. **吞吐受单写者串行限制**：写吞吐在 8 写者后稳定在约 350～470 w/s，符合 SQLite「WAL 下仍只有一个写者」的模型；增加并发只增加排队，不提高写吞吐。
3. **长尾随并发上升**：64 写者时 P50 99.2 ms、P95 167.3 ms、Max 4753.9 ms。最大值已接近 `busy_timeout=5000 ms`，说明非常规高并发下已进入 BUSY 边缘；连接池默认 `5+10` 的上限也会引入排队。
4. **BUSY 的真实形态**：只要单次写锁被占超过 5 s（长事务、批量导入、外部工具持锁），写者会在约 5.5 s 后收到 `database is locked`，事务回滚、不产生半写入；该异常经 `translate_db_error` 标记为 `retryable=True`。
5. **重试有效**：一次约 121 ms 的退避后重试即可在锁释放后成功，且没有重复写入（Outbox `event_id` 唯一约束 + 事务回滚保证幂等）。

## 7. 结论与建议

**基线结论：通过。** 当前默认配置在目标并发（多 Editor、双实例）下无 BUSY，事务耗时在可接受范围；64 写者属于压力上限而非真实负载预期。

由于边界场景确实出现 BUSY，按验收要求给出方案（**均不使用全局锁**）：

### 方案 A（推荐）：事务边界有界重试

- 位置：`infrastructure/database/transaction()` 外层（唯一事务边界，Repository 不参与）。
- 判据：仅对 `retryable=True` 且原因为 `database is locked` 的 `DatabaseError` 重试；`IntegrityError`、只读、超时一律不重试。
- 策略：指数退避 + 抖动，`base=100 ms`、上限 `800 ms`、最多 4 次尝试（与本次压测参数一致）；总预算受调用方 `timeout` 约束。
- 前提：事务体必须可重入（重新执行整段事务）。事件 ID 由调用方生成、Outbox 有唯一约束，重试不会产生重复事件；需要业务写入幂等的地方沿用现有幂等键。
- 建议在重试时上报指标（次数、累计等待），便于在诊断中观测。

### 方案 B（补充）：写密集批处理走单写者队列

- 仅用于批量导入、构建产物登记等**长事务**路径：进程内 `asyncio.Queue` + 单 worker 串行提交。
- 作用是把长事务移出热路径，避免占住写锁拖垮短期写入；它不是全局锁，读路径与普通短写不受影响。
- 跨进程场景仍需方案 A 作为兜底（队列只在进程内有效）。

### 方案 C：缩短持锁

- 长事务拆分（先做外部 IO，再开事务）；必要时把 `busy_timeout` 与重试预算一起评估上调，但不作为替代重试的手段。

### 明确不采用

- 用全局锁包裹所有写路径：会同时吞掉读并发与吞吐，且无法覆盖多进程；与 SQLite WAL 的设计目标相悖。

### 当前实施建议

本次不改生产代码：基线无 BUSY，方案 A 属于「有触发条件再落地」的预案。触发条件：引入批量/长事务写入，或真实诊断中出现 BUSY 计数。落地时先补「BUSY 重试生效且不重复写入」的专项测试，再在 `transaction()` 启用。

## 8. 限制

- 单机单盘结果，受磁盘与机器负载影响；不同环境数值会有差异，同一环境重复运行也有约 ±20% 的 P95 波动，比较时应以同一环境复测为准。
- 压测写入覆盖业务表（压测表）与 `event_outbox`，未覆盖所有业务表组合与 WAL checkpoint 极端场景。
- 64 写者是压力上限测试，真实并发取决于实际连接的 Editor 数量。

## 9. 复现

```powershell
cd apps/backend
.\.venv\Scripts\python.exe ..\..\scripts\testing\stress_sqlite_concurrency.py
# 自定义规模：
# --levels 4 8 16 --writes 100 --processes 2 --process-writers 8 --boundary-hold 6
# 自定义输出：
# --output ..\..\artifacts\sqlite-concurrency-run2.json
```

脚本退出码：0 = 全部完整性校验通过；1 = 存在校验失败。原始数据写入 `artifacts/sqlite-concurrency-baseline.json`。
