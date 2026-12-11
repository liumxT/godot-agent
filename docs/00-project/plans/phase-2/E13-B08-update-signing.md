# E13-B08 更新签名方案评估

> 日期：2026-12-11  
> 关联风险：R-08 更新签名使用内置对称 HMAC  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 4 · B-08  
> 验收：决策写入 ADR；更新校验测试覆盖签名缺失/错误/降级。

## 1. 结论

更新签名链路审计完成：当前为 **HMAC-SHA256 + 单一密钥**（凭证库 `product.update_signing_key`），
签名覆盖 canonical JSON 清单的全部字段，登记时验签，`create_operation` 要求 `SIGNED`，
安装链路另有 SHA-256 三重校验、用户确认与版本防降级。

决策已写入 [ADR-008 更新包签名与密钥轮换](../../../06-decisions/ADR-008-update-signing.md)：
短期保留 HMAC-SHA256，明确适用边界、补偿控制与 R-08 豁免记录；公共/远程分发前切换 Ed25519，
并记录密钥轮换流程与已知限制。

审计中发现 1 处真实缺口并最小修复：签名包含非 ASCII 字符时 `hmac.compare_digest` 抛
`TypeError`，非法输入会变成 500 而不是安全拒绝。新增 `tests/security/test_update_signature.py`
（7 个用例）覆盖签名缺失、错误、内容篡改、无受信密钥、畸形签名、密钥轮换与签名有效时的降级拦截。

未做数据库结构变更，无 Migration。

## 2. 签名链路审计

| 环节 | 实现位置 | 现状 |
| --- | --- | --- |
| 清单规范化 | `updates.py:_canonical` | `json.dumps(sort_keys=True, separators=(",", ":"))`，字段顺序无关、内容敏感 |
| 签名算法 | `updates.py:sign_manifest` | HMAC-SHA256，十六进制摘要；算法常量 `SIGNATURE_ALGORITHM = "HMAC-SHA256"` |
| 密钥来源 | `updates.py:_signing_key` | 凭证库 `product.update_signing_key`；凭证库不可用按未配置处理；数据库不存密钥本体 |
| 验签判定 | `updates.py:verify_signature` | 缺失 → `UNSIGNED`；无密钥/不匹配 → `INVALID`；匹配 → `SIGNED` |
| 清单登记 | `UpdateService.register_manifest` | 校验必需字段、通道、版本格式、`package_hash` 为 SHA-256 后落库 |
| 操作创建 | `UpdateService.create_operation` | 要求 `SIGNED`；同版本/降级/低于 `minimum_supported_version` 一律拒绝 |
| 包校验 | `stage_package` / `install` | 下载、落盘、替换后各校验一次 SHA-256；安装必须用户确认 |
| 权限 | `app/api/product.py` | `/updates/*` 需 `product.update`，策略层仅 admin 放行 |
| 发布流水线 | `release_pipeline.py` | 审批/发布要求 `signature_status == SIGNED`，但该状态由创建候选时自报 |
| 插件端 | `apps/godot-plugin` | 无更新包验签逻辑，更新由后端承担；插件侧 HMAC 仅用于运行桥接证明 |
| 密钥轮换 | — | 无 key id、无双密钥宽限期；轮换即更换单密钥，需重新签名并重新登记清单 |

## 3. 缺口与修复

| # | 缺口 | 影响 | 修复 |
| --- | --- | --- | --- |
| G1 | `verify_signature` 直接对 `str` 调用 `hmac.compare_digest` | 签名含非 ASCII 字符时抛 `TypeError: comparing strings with non-ASCII characters is not supported`，API 返回 500 而非拒绝，非法输入可被用于制造错误响应 | 比较前先按 ASCII 编码；编码失败直接判定 `SIGNATURE_INVALID`，再以 bytes 调用 `compare_digest` |

## 4. 修改文件

| 文件 | 变更 |
| --- | --- |
| `apps/backend/src/modules/product/updates.py` | `verify_signature` 对非 ASCII 签名安全判 `INVALID` |
| `apps/backend/tests/security/test_update_signature.py` | 新增 7 个签名校验安全用例 |
| `docs/06-decisions/ADR-008-update-signing.md` | 新增签名方案与密钥轮换决策、HMAC 边界与 R-08 豁免记录 |
| `docs/06-decisions/README.md` | ADR 索引新增 ADR-008，更新日期 |

## 5. 测试矩阵

| B-08 要求 | 用例 | 关键断言 |
| --- | --- | --- |
| 签名缺失 | `test_signature_missing_is_unsigned_and_blocks_operation` | 无签名清单记为 `UNSIGNED`；`create_operation` 抛 `ValidationFailed`；不产生更新操作 |
| 签名错误 | `test_signature_from_untrusted_key_is_invalid` | 攻击者密钥签名记 `INVALID`；无法创建操作 |
| 内容篡改 | `test_tampered_manifest_content_invalidates_signature` | 对原始清单签名后篡改 `package_hash` → `INVALID` |
| 无受信密钥 | `test_unsigned_manifest_without_trusted_key_is_invalid` | 未配置密钥时即使携带签名也记 `INVALID`，不降级为已签名 |
| 畸形签名 | `test_malformed_signature_is_rejected_without_exception` | 非 ASCII 签名返回 `INVALID` 且不抛异常；服务层登记为 `INVALID` 并拒绝创建操作 |
| 密钥轮换 | `test_rotated_key_fails_closed_for_old_signatures` | 旧密钥签名在轮换后立即 `INVALID`；新密钥签名可 `SIGNED` 并创建操作 |
| 降级 | `test_valid_signature_does_not_bypass_downgrade_protection` | 签名有效的 `0.9.0` 清单仍被拒绝创建操作（签名不能绕过版本防降级） |

## 6. 修复前后证据

修复前（仅畸形签名用例失败，其余 6 项通过）：

```
pytest tests/security/test_update_signature.py -q
→ 1 failed, 6 passed
  TypeError: comparing strings with non-ASCII characters is not supported
  at src/modules/product/updates.py:85
```

修复后：

```
pytest tests/security/test_update_signature.py -q
→ 7 passed

pytest tests/security -q
→ 65 passed（B-07 基线 58 + 新增 7）

pytest tests/integration/test_e12_product.py -q
→ 18 passed

pytest tests/unit -q
→ 676 passed（与既有基线一致）

ruff check src tests
→ All checks passed
ruff format --check src tests
→ 534 files already formatted
```

## 7. ADR 决策摘要

| 项 | 决策 |
| --- | --- |
| 短期算法 | 保留 HMAC-SHA256，仅用于单机本地/离线分发 |
| HMAC 边界 | 密钥仅存凭证库/环境变量；登记仅 admin；签名覆盖清单全部字段；缺失/错误/无密钥一律拒绝；安装保留 SHA-256 + 用户确认 + 防降级 |
| 豁免记录 | R-08 按"本地单机 + 管理员入口 + 回环监听 + 多重校验"记录豁免理由、补偿控制、残余风险与到期条件 |
| 轮换策略 | 换密钥 → 重新签名并重新登记清单 → 旧签名立即失效；不设隐式双密钥宽限期 |
| 将来切换 | 公共/远程分发、第三方发布或密钥泄露时切换 Ed25519，清单增加 `signature_algorithm` 与 `key_id`，未知算法/密钥一律 fail-closed |

## 8. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| 评估 Ed25519 等非对称签名与密钥轮换 | ✅ | ADR-008 备选方案对比、切换条件与轮换流程 |
| 明确 HMAC 适用边界与豁免记录 | ✅ | ADR-008 §4.1 / §4.2，含验证证据指向本报告测试 |
| 决策写入 ADR | ✅ | [ADR-008](../../../06-decisions/ADR-008-update-signing.md) + [ADR 索引](../../../06-decisions/README.md) |
| 更新校验覆盖签名缺失/错误/降级 | ✅ | `tests/security/test_update_signature.py` 7 项用例；安全套件 65 passed |

## 9. 剩余风险

| ID | 风险 | 处理建议 |
| --- | --- | --- |
| U1 | `create_operation` 只信任登记时写入的 `signature_status`，轮换/删除密钥后，轮换前已登记的 `SIGNED` 清单仍可创建操作 | 单机威胁模型下记录为残余风险；启用公共/远程更新源前，改为创建操作与安装前按当前密钥重新验签 |
| U2 | 无 key id、无双密钥宽限期，轮换必须重新签名并重新登记清单 | 迁移 Ed25519 时一并引入 `key_id` 与算法字段，支持重叠窗口 |
| U3 | 发布流水线 `create_candidate` / `record_release` 的 `signature_status` 由调用方自报，未做密码学校验 | 属 E10/E12 发布流水线范围，建议后续为发布包登记与更新清单共用一个验签入口 |
| U4 | 插件端不含更新包验签逻辑，主机被攻破时插件无法独立校验后端下发的更新 | 与 U1 同批处理：引入非对称签名后，在插件侧保留公钥做二次校验 |
| U5 | 未引入 Ed25519 依赖，公共分发前仍需一次算法迁移 | 按 ADR-008 §7 复审条件触发，单独立项，不扩大 E13 范围 |
