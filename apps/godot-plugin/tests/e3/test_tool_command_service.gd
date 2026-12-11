extends "res://tests/test_case.gd"
## 工具命令执行门禁测试（T11/T15）。

const ToolCommandService := preload("res://addons/godot_ai_agent/services/tool_command_service.gd")
const PluginContext := preload("res://addons/godot_ai_agent/core/plugin_context.gd")


class FakeSession extends RefCounted:
	signal command_requested(frame: Dictionary)

	var responses: Array = []

	func send_response(request_id: String, success: bool, data: Dictionary, error: Variant) -> void:
		responses.append({"request_id": request_id, "success": success, "data": data, "error": error})

	func emit_command(tool_name: String, arguments: Dictionary, phase: String = "EXECUTE") -> void:
		command_requested.emit({
			"request_id": "req-%d" % responses.size(),
			"action": "editor.command.execute",
			"payload": {"tool_name": tool_name, "arguments": arguments, "phase": phase},
		})


class FakeReconnection extends RefCounted:
	var paused := true

	func is_protected_paused() -> bool:
		return paused


class FakeRegistry extends RefCounted:
	var session: Object = null
	var reconnection: Object = null

	func get_service(name: String) -> Object:
		if name == "editor_session_service":
			return session
		if name == "reconnection_service":
			return reconnection
		return null


func _init() -> void:
	suite_name = "t12_tool_command"


func _make_service(session: FakeSession, reconnection: FakeReconnection):
	var registry := FakeRegistry.new()
	registry.session = session
	registry.reconnection = reconnection
	var ctx := PluginContext.new(null, "0.1.0", "4.5.1")
	ctx.set_config("service_registry", registry)
	var service = ToolCommandService.new()
	assert_true(service.initialize(ctx))
	assert_true(service.start())
	return service


## T11-UT-001：恢复未 READY 时写工具不执行，返回 UNKNOWN；只读工具可执行。
func test_write_tool_paused_until_ready() -> void:
	var session := FakeSession.new()
	var reconnection := FakeReconnection.new()
	reconnection.paused = true
	var service = _make_service(session, reconnection)

	session.emit_command("godot.scene.create", {})
	assert_eq(session.responses.size(), 1)
	assert_true(bool(session.responses[0]["success"]))
	assert_eq(str(session.responses[0]["data"]["status"]), "UNKNOWN")

	session.emit_command("godot.project.get_info", {})
	assert_eq(session.responses.size(), 2)
	assert_eq(str(session.responses[1]["data"]["status"]), "SUCCEEDED")

	# 恢复 READY 后写工具进入真实执行（参数非法 → 明确失败，而非暂停）。
	reconnection.paused = false
	session.emit_command("godot.scene.create", {})
	assert_eq(session.responses.size(), 3)
	assert_false(bool(session.responses[2]["success"]))
	assert_eq(str(session.responses[2]["error"]["code"]), "TOOL_ARGUMENT_INVALID")
	service.stop("test")


## T15-UT-001：对普通 Node 写 TileMap 单元必须报错，绝不返回 SUCCEEDED/passed=true。
func test_tilemap_set_cells_requires_set_cell_support() -> void:
	var session := FakeSession.new()
	var reconnection := FakeReconnection.new()
	reconnection.paused = false
	var service = _make_service(session, reconnection)

	var plain_node := Node.new()
	var result: Dictionary = service._apply_tilemap_cells(
		plain_node, {"cells": [{"coords": [0, 0], "source_id": 1}]}
	)
	plain_node.free()

	assert_true(result.has("error"))
	assert_eq(str(result["error"]["code"]), "TOOL_UNSUPPORTED")
	assert_false(result.has("status"))
	service.stop("test")
