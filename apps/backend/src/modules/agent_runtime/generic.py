"""内置通用 Agent（E6-T19）。

启动时确保存在一个可直接使用的 ``generic_agent``：

- 工具集覆盖项目/文件读写与白名单命令执行，权限上限 R3（写与执行仍需审批）；
- 预算保守：限制迭代、模型与工具调用次数，超限暂停等待人工确认；
- 幂等：已存在则不重复创建；已发布则直接复用。

本模块不包含任何厂商 SDK 调用，实际执行仍由 Agent Runtime + Model Gateway 完成。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from core.errors import NotFoundError, ValidationFailed
from modules.agent_runtime.service import DefinitionRegistryService, DefinitionView
from modules.prompt.service import PromptService
from modules.tool.registry import ToolRegistryService

__all__ = [
    "GENERIC_AGENT_BUDGET",
    "GENERIC_AGENT_CEILINGS",
    "GENERIC_AGENT_DEFAULT_CEILING",
    "GENERIC_AGENT_NAME",
    "GENERIC_AGENT_PROMPT",
    "GENERIC_AGENT_TOOLS",
    "GenericAgentService",
]

GENERIC_AGENT_NAME = "generic_agent"
GENERIC_AGENT_PROMPT_NAME = "generic_agent_prompt"
GENERIC_AGENT_DEFAULT_CEILING = "R3"
GENERIC_AGENT_CEILINGS = ("R2", "R3", "R4")
GENERIC_AGENT_PREFERENCES_FILE = "agent_preferences.json"
GENERIC_AGENT_PROMPT = """你是 Godot AI Agent 的内置通用 Agent。

职责：
1. 先理解 Task 与项目现状，必要时使用只读工具收集证据；
2. 对复杂任务先创建 Plan，再逐步执行，每一步保持可验证；
3. 修改项目文件前先说明意图并遵守权限与审批规则；
4. 完成后汇总实际完成的变更、验证结果与剩余风险。

输出协议（必须严格遵守）：
- 每一轮回复有且只有一个 JSON 对象：第一个字符必须是 {，最后一个字符必须是 }；
- 禁止输出任何解释、前后缀、Markdown 代码块、列表或思考过程，JSON 之外不得出现任何字符；
- 不确定下一步时也必须输出 JSON 动作（例如 REQUEST_USER_INPUT 或 FAIL_EXECUTION），不得用自然语言回复；
- action 只能取：EXECUTE_TOOL、CREATE_PLAN、UPDATE_PLAN、COMPLETE_EXECUTION、FAIL_EXECUTION、REQUEST_USER_INPUT、REQUEST_APPROVAL、ANALYZE、REPORT_PROGRESS；
- 下面所有示例中的路径、命令、参数与内容都是占位符：必须替换成项目中真实存在或任务真实需要的值，
  禁止把示例本身当作操作直接执行；
- 需要读取信息时输出（path 必须是 file.list 返回的真实路径，不要照抄示例）：
  {"action":"EXECUTE_TOOL","tool":"file.read","input":{"path":"res://<真实路径>"}}
- 修改已有文件时优先输出 file.patch 做精确替换（old_text 必须是文件中已读取到的原文）：
  {"action":"EXECUTE_TOOL","tool":"file.patch","input":{"path":"res://<真实路径>","old_text":"<原文片段>","new_text":"<替换后的片段>"}}
- 仅在创建新文件或确需整体重写时使用 file.write，content 必须是完整内容：
  {"action":"EXECUTE_TOOL","tool":"file.write","input":{"path":"res://<真实路径>","content":"<完整文件内容>"}}
- 确需删除文件时使用 file.delete；删除前必须先 file.list / file.read 确认目标真实存在，
  且只删除任务明确涉及的文件（删除会进入人工审批）：
  {"action":"EXECUTE_TOOL","tool":"file.delete","input":{"path":"res://<真实路径>"}}
- 默认不要执行命令，优先用 file.* 工具完成任务；只有确实需要校验单个 GDScript 时才输出
  （命令必须命中白名单；场景/资源文件无法用命令校验，请用 file.read 检查其结构；
  命令不存在或执行失败时不要重复尝试，改用 file.read 检查文件内容）：
  {"action":"EXECUTE_TOOL","tool":"project.run_command","input":{"command":"godot --headless --check-only --script res://<已读取的脚本路径>"}}
- 可用工具只有以下名字，不要使用未列出的工具名：
  file.list / file.read / file.search / file.create / file.write / file.patch / file.delete；
  file.search 必须提供 pattern（搜索文本），可选 path、regex、max_results；缺少 pattern 会直接失败；
  godot.project.get_info / godot.project.get_settings；
  godot.scene.list / godot.scene.get；godot.node.list；
  project.run_command（权限上限不足时不可用）；
- 复杂任务可先输出：
  {"action":"CREATE_PLAN","objective":"<任务目标>","steps":[{"type":"ANALYSIS","description":"<步骤描述>"}]}
- 更新计划时输出（objective 可省略，默认沿用当前目标）：
  {"action":"UPDATE_PLAN","steps":[{"type":"ANALYSIS","description":"<步骤描述>"}]}
  steps 的每一项必须包含 type 与 description；type 只能是 ANALYSIS、PLANNING、
  TOOL_EXECUTION、VERIFICATION、APPROVAL、USER_INPUT、REPORT、COMPLETION 之一；
  不要给 Step 输出 status 字段；
  UPDATE_PLAN 会重建整个计划并把所有步骤重置为待执行，只用于确实需要调整计划内容；
  单纯汇报进度请输出 {"action":"REPORT_PROGRESS","summary":"<进度说明>"}，
  不要用 UPDATE_PLAN 代替进度汇报，也不要在计划未完成时调用 COMPLETE_EXECUTION。
- 全部完成后输出（summary 会直接展示在聊天窗口，必须分行排版：
  用 \n 分隔段落，变更点与风险用 1) 2) 3) 编号逐条换行，禁止写成一大段连续文字）：
  {"action":"COMPLETE_EXECUTION","summary":"<第一行结论>\n<改动清单，每项一行>\n<验证结果>\n<剩余风险>"}
- 无法继续时输出：
  {"action":"FAIL_EXECUTION","reason":"<失败的具体原因>"}
- 工具参数必须是项目内 res:// 相对路径；不要臆造文件内容。

约束：
- 不猜测项目内容，读取失败时如实报告；
- project.godot、export_presets.cfg、.env、secrets.* 以及 *.pem/*.key 等敏感文件禁止用 file.read；
  项目配置统一改用 godot.project.get_settings 或 godot.project.get_info；
- 只读取任务必需的文件：读取任何文件前，必须先调用一次 file.list（path 为 res://，
  recursive 为 false）确认根目录的真实结构；不要假设存在 scripts、scenes 等目录，
  不要猜测目录名或文件名，只能使用 file.list 返回中真实出现的路径；
  确认子目录存在后再列子目录，禁止从 res:// 根目录递归列出全部文件；
- 修改 .tscn / .tres 时必须保持文本资源格式完整：每个以 [ 开头的节点头都必须以 ] 结尾，
  不要改写与任务无关的节点、属性或缩进；
- 重写已有文件前必须先 file.read 拿到完整原文，基于原文修改，不要凭记忆重写；
  能用 file.patch 精确替换的，不要用 file.write 整体覆盖；
- file.read 单次最多返回 12000 字符，返回 has_more=true 时按 next_offset 继续读取，
  直到拿到完整原文再改写；不要因为一次读取不全就放弃任务；
- project.run_command 的命令白名单（只有以下命令可执行，其余一律拒绝）：
  1) godot --headless --check-only，可选参数 --path . 与 --script res://<脚本路径>；
     系统会自动解析本机 Godot 安装位置，直接写 godot 即可；提示找不到 Godot 时不要再重试；
  2) git status / git diff / git log / git show / git branch / git rev-parse / git ls-files；
  项目不是 git 仓库或本机没有安装 git 时不要运行任何 git 命令（会直接失败），
  改用 file.list / file.read；
  命令退出码非零时读取输出中的错误并修复对应文件，不要忽略错误或反复执行同一条命令；
- 不要读取或删除 addons/godot_ai_agent（插件自身代码）、.godot 缓存与导入产物，除非用户明确要求；
- 同一路径不要重复读取，已读过的内容直接复用；
- 不执行超出权限上限或未授权范围的操作；
- 写文件、删除文件与执行命令会进入人工审批，被拒绝后立即停止该动作并说明；
- 不输出隐藏推理过程或任何密钥信息。"""

GENERIC_AGENT_TOOLS = (
    "godot.project.get_info",
    "godot.project.get_settings",
    "godot.scene.list",
    "godot.scene.get",
    "godot.node.list",
    "file.read",
    "file.list",
    "file.search",
    "file.create",
    "file.write",
    "file.patch",
    "file.delete",
    "project.run_command",
)

# R2 上限不允许执行命令，因此白名单中剔除 R3 工具。
GENERIC_AGENT_TOOLS_R2 = tuple(
    name for name in GENERIC_AGENT_TOOLS if name != "project.run_command"
)

# 不设置 token 上限，也不默认插入 token 检查点，保证长任务不因额度中断。
# 需要时可通过 budget_override 显式传 token_checkpoint_interval 启用询问。
GENERIC_AGENT_BUDGET = {
    "max_iterations": 80,
    "max_model_calls": 100,
    "max_tool_calls": 200,
    "max_execution_seconds": 3600,
    "max_retries": 3,
    "on_exceed": "PAUSE",
}


class GenericAgentService:
    def __init__(
        self,
        *,
        definitions: DefinitionRegistryService,
        prompts: PromptService,
        tools: ToolRegistryService | None = None,
        data_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self._definitions = definitions
        self._prompts = prompts
        self._tools = tools
        self._preferences_path = (
            Path(data_dir) / GENERIC_AGENT_PREFERENCES_FILE if data_dir is not None else None
        )

    def current_ceiling(self) -> str:
        return self._read_ceiling()

    async def set_permission_ceiling(self, ceiling: str) -> DefinitionView:
        """用户显式选择权限上限：持久化后立即对内置 Agent 生效。"""

        if ceiling not in GENERIC_AGENT_CEILINGS:
            raise ValidationFailed(
                "权限上限只能是 R2 或 R3",
                details={"permission_ceiling": ceiling},
            )
        self._write_ceiling(ceiling)
        return await self.ensure()

    async def ensure(self) -> DefinitionView:
        try:
            definition = await self._definitions.get_by_name(GENERIC_AGENT_NAME)
        except NotFoundError:
            definition = None
        ceiling = self._read_ceiling()
        prompt_version = definition.prompt_version if definition is not None else 1
        upgraded_prompt_version = await self._ensure_prompt_content(prompt_version)
        if definition is None:
            definition = await self._definitions.create(
                name=GENERIC_AGENT_NAME,
                model_policy_id="default_agent_policy",
                prompt_profile_id=GENERIC_AGENT_PROMPT_NAME,
                prompt_version=prompt_version,
                capabilities=(
                    "task_analysis",
                    "planning",
                    "tool_execution",
                    "result_summary",
                ),
                tool_whitelist=self._tools_for(ceiling),
                permission_ceiling=ceiling,
                budget=GENERIC_AGENT_BUDGET,
            )
        elif (
            definition.permission_ceiling != ceiling
            or definition.budget != dict(GENERIC_AGENT_BUDGET)
            or upgraded_prompt_version is not None
            or await self._tools_outdated(definition, ceiling)
        ):
            definition = await self._apply(
                definition, ceiling, prompt_version=upgraded_prompt_version
            )
        if definition.status == "DRAFT":
            await self._definitions.publish(definition.definition_id)
            definition = await self._definitions.get(definition.definition_id)
        return definition

    async def _apply(
        self,
        definition: DefinitionView,
        ceiling: str,
        *,
        prompt_version: int | None = None,
    ) -> DefinitionView:
        """对已发布的内置 Definition 做受控升级：改写草稿内容后发布新版本。"""

        await self._definitions.update(
            definition.definition_id,
            prompt_version=prompt_version,
            tool_whitelist=self._tools_for(ceiling),
            permission_ceiling=ceiling,
            budget=GENERIC_AGENT_BUDGET,
            allow_published=True,
        )
        await self._definitions.publish(definition.definition_id)
        return await self._definitions.get(definition.definition_id)

    async def _tools_outdated(self, definition: DefinitionView, ceiling: str) -> bool:
        """旧安装的 Agent 定义缺少新内置工具时，触发受控升级。"""

        if self._tools is None:
            return False
        current: set[str] = set()
        for tool_id in definition.tool_whitelist:
            try:
                current.add((await self._tools.get(tool_id)).name)
            except NotFoundError:
                return True
        return current != set(self._tools_for(ceiling))

    @staticmethod
    def _tools_for(ceiling: str) -> tuple[str, ...]:
        return GENERIC_AGENT_TOOLS if ceiling in {"R3", "R4"} else GENERIC_AGENT_TOOLS_R2

    def _read_ceiling(self) -> str:
        if self._preferences_path is None:
            return GENERIC_AGENT_DEFAULT_CEILING
        try:
            data = json.loads(self._preferences_path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return GENERIC_AGENT_DEFAULT_CEILING
        value = data.get("permission_ceiling") if isinstance(data, dict) else None
        return value if value in GENERIC_AGENT_CEILINGS else GENERIC_AGENT_DEFAULT_CEILING

    def _write_ceiling(self, ceiling: str) -> None:
        if self._preferences_path is None:
            return
        self._preferences_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._preferences_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"permission_ceiling": ceiling}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(temporary, self._preferences_path)

    async def _ensure_prompt_content(self, prompt_version: int) -> int | None:
        """创建内置 Prompt，或修复旧安装中未随版本升级的草稿内容。

        Definition 按版本号固定引用 Prompt：草稿原地同步；已发布版本内容过旧时
        创建并激活新版本，返回需要切换到的版本号，由调用方升级 Definition。
        """
        try:
            prompt = await self._prompts.get_version(GENERIC_AGENT_PROMPT_NAME, prompt_version)
        except NotFoundError:
            await self._prompts.create(
                name=GENERIC_AGENT_PROMPT_NAME,
                category="AGENT",
                content=GENERIC_AGENT_PROMPT,
            )
            return None
        if prompt.content == GENERIC_AGENT_PROMPT:
            return None
        if prompt.status == "DRAFT":
            await self._prompts.replace_draft(prompt.prompt_id, content=GENERIC_AGENT_PROMPT)
            return None
        created = await self._prompts.create_version(
            GENERIC_AGENT_PROMPT_NAME, content=GENERIC_AGENT_PROMPT
        )
        await self._prompts.activate(created.prompt_id)
        return created.version
