# Godot Plugin（E0 骨架）

Godot Editor Plugin，采用 GDScript，基线 Godot 4.5.1。

## 结构

```
addons/godot_ai_agent/
├── plugin.cfg        插件声明（名称、版本、入口脚本）
├── plugin.gd         入口：版本校验、面板注册/释放
├── core/             日志等基础能力
├── ui/               Dock 面板
├── bridge/           Editor/Runtime Bridge（E3）
├── services/         插件侧服务（E3）
├── models/           数据模型
├── resources/        资源与主题
└── utilities/        工具函数
```

## 安装与启用

方式一（开发宿主工程）：直接打开 `apps/godot-plugin`，插件已在该工程的
`project.godot` 中启用。

方式二（安装到其他工程）：在仓库根目录运行 `导入插件到项目.cmd` 并选择目标工程，
脚本会复制插件并自动在 `project.godot` 中启用（相同版本重复执行会跳过）。
Windows 安装包用户可从开始菜单「导入插件到 Godot 项目」执行同样的操作。

## 约束

- 本阶段不实现 Editor Bridge、Session、Heartbeat。
- 插件不得在未经授权的情况下修改项目资源。
- 所有日志必须经 `core/logger.gd`，禁止直接 `print`。

## 契约校验

`tests/contract_probe` 是仅用于测试的独立插件，不随产品分发。
校验命令见 `packages/contracts/README.md`。
