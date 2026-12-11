# Godot AI Agent

面向 Godot 的本地优先 AI 游戏开发平台。

用户通过 Godot 编辑器插件提出开发需求，本地 Backend 理解项目结构与代码，
经 Agent 规划、工具系统受控修改、用户审批后完成编辑器同步、运行验证，
并最终产出可交付的桌面构建。

## 当前状态

E0–E12 已全部完成并通过验收，当前版本 1.0.0（GA），试点增强 P0–P7 已完成。
整体进展与各阶段完成度见 [项目总览与阶段完成度](docs/00-project/project-overview.md)。

- [x] 技术栈决策（ADR-001 … ADR-007）
- [x] E0-T01 仓库初始化
- [x] E0-T02 技术栈与运行环境（含打包 spike，ADR-004…007）
- [x] E0-T03 Backend 骨架
- [x] E0-T04 Godot Plugin 骨架
- [x] E0-T05 Shared Contracts
- [x] E0-T06 数据库规范
- [x] E0-T07 配置与 Secrets
- [x] E0-T08 日志与异常
- [x] E0-T09 CI
- [x] E0-T10 工程文档
- [x] E0 验收通过（[验收报告](docs/00-project/e0-acceptance-report.md)，2026-11-17，CI 双 job 绿色）

## 技术基线

| 项 | 版本 |
| --- | --- |
| Godot | 4.5.1（GDScript-only） |
| Backend | Python 3.14 + FastAPI |
| 数据库 | SQLite（WAL） |
| 通信 | 本地 WebSocket + HTTP（仅 127.0.0.1） |

详见 [技术决策记录](docs/06-decisions/README.md)。

## 仓库结构

```
apps/backend/            Local Backend（Python）
apps/godot-plugin/       Godot Editor Plugin（GDScript）
packages/contracts/      跨进程契约（JSON Schema）
docs/                    工程文档与 ADR
scripts/                 工程脚本
tests/                   集成测试与测试夹具
config/                  分环境配置
```

## 文档

- [文档索引](docs/README.md)
- [项目总览与 E0–E12 完成度](docs/00-project/project-overview.md)
- [项目设计说明书](docs/02-architecture/project-design-spec.md)
- [全局实施蓝图](docs/02-architecture/implementation-blueprint.md)
- [开发实施计划](docs/00-project/development-implementation-plan.md)
- [测试与质量保证计划](docs/04-testing/test-and-quality-plan.md)
- [E0–E12 阶段计划](docs/00-project/plans/)

## 开发约定

见 [CONTRIBUTING.md](CONTRIBUTING.md)。
