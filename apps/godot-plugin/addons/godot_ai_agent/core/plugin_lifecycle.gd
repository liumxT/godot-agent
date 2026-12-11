@tool
extends RefCounted
## 插件生命周期状态机（E3-T01）。
##
## 状态迁移：
##   DISABLED → ENABLING → INITIALIZING → READY → DISABLING → DISABLED
##   INITIALIZING / READY → ERROR → DISABLING → DISABLED
##
## 本类只负责编排：读取配置、校验版本、构建上下文、注册并启动服务、
## 注册/释放 Dock。`plugin.gd` 仅做转发，不包含通信细节。


const PluginLog := preload("res://addons/godot_ai_agent/core/logger.gd")
const PluginContextScript := preload("res://addons/godot_ai_agent/core/plugin_context.gd")
const ServiceRegistryScript := preload("res://addons/godot_ai_agent/core/service_registry.gd")
const ServiceBase := preload("res://addons/godot_ai_agent/core/service.gd")
const StatusPanel := preload("res://addons/godot_ai_agent/ui/status_panel.gd")
const ConnectionPanel := preload("res://addons/godot_ai_agent/ui/connection_panel.gd")
const ChatPanel := preload("res://addons/godot_ai_agent/ui/chat_panel.gd")
const EditorSessionService := preload("res://addons/godot_ai_agent/services/editor_session_service.gd")
const HeartbeatService := preload("res://addons/godot_ai_agent/services/heartbeat_service.gd")
const EventSyncService := preload("res://addons/godot_ai_agent/services/event_sync_service.gd")
const EditorStateProvider := preload("res://addons/godot_ai_agent/state/editor_state_provider.gd")
const SnapshotService := preload("res://addons/godot_ai_agent/services/snapshot_service.gd")
const ReconnectionService := preload("res://addons/godot_ai_agent/services/reconnection_service.gd")
const ToolCommandService := preload("res://addons/godot_ai_agent/services/tool_command_service.gd")
const ChatService := preload("res://addons/godot_ai_agent/services/chat_service.gd")

const SESSION_SERVICE_NAME := "editor_session_service"
const HEARTBEAT_SERVICE_NAME := "heartbeat_service"
const EVENT_SERVICE_NAME := "event_sync_service"
const STATE_PROVIDER_SERVICE_NAME := "editor_state_provider"
const SNAPSHOT_SERVICE_NAME := "snapshot_service"
const RECONNECTION_SERVICE_NAME := "reconnection_service"
const TOOL_COMMAND_SERVICE_NAME := "tool_command_service"
const CHAT_SERVICE_NAME := "chat_service"

const STATE_DISABLED := "DISABLED"
const STATE_ENABLING := "ENABLING"
const STATE_INITIALIZING := "INITIALIZING"
const STATE_READY := "READY"
const STATE_DISABLING := "DISABLING"
const STATE_ERROR := "ERROR"

const MIN_GODOT_MAJOR := 4
const MIN_GODOT_MINOR := 5

const ERROR_UNSUPPORTED_VERSION := "UNSUPPORTED_GODOT_VERSION"
const ERROR_SERVICE_REGISTRATION := "SERVICE_REGISTRATION_FAILED"
const ERROR_SERVICE_START := "SERVICE_START_FAILED"

const BACKEND_STATE_TEXT := {
	"DISCONNECTED": "未连接",
	"CONNECTING": "连接中",
	"AUTHENTICATING": "认证中",
	"CONNECTED": "已连接",
	"CLOSING": "关闭中",
	"CONNECTION_LOST": "连接中断",
	"AUTH_FAILED": "认证失败",
	"RECOVERING": "恢复中",
}


var _state := STATE_DISABLED
var _error_code := ""
var _detail := ""
var _plugin_version := ""
var _godot_version := ""
var _host: Object = null
var _dock_slot := 0
var _dock: Control = null
var _connection_panel: Control = null
var _chat_panel: Control = null
var _last_chat_connection := ""
var _pending_chat_resume := false
var _model_key_pending := false
var _permission_pending := false
var _agent_permission_ceiling := ""
var _with_default_services := false
var _context: Object = null
var _registry: Object = null
var _pending_services: Array = []


## 在 enable() 之前登记服务，服务名与依赖顺序由注册表处理。
func add_service(name: String, service: Object, dependencies: Array = []) -> bool:
	if _state != STATE_DISABLED:
		PluginLog.error("service_add_rejected", {
			"service": name,
			"status": _state,
		})
		return false
	if name.is_empty() or service == null:
		PluginLog.error("service_add_rejected", {
			"service": name,
			"reason": "invalid_service",
		})
		return false
	for entry in _pending_services:
		if entry["name"] == name:
			PluginLog.warn("service_add_duplicate", {"service": name})
			return false
	_pending_services.append({
		"name": name,
		"service": service,
		"dependencies": dependencies.duplicate(),
	})
	return true


func enable(
	host: Object = null,
	dock_slot: int = 0,
	plugin_version: String = "0.0.0",
	with_default_services: bool = false
) -> bool:
	if _state != STATE_DISABLED:
		PluginLog.warn("plugin_enable_rejected", {"status": _state})
		return false

	_state = STATE_ENABLING
	_host = host
	_dock_slot = dock_slot
	_plugin_version = plugin_version
	_with_default_services = with_default_services
	_error_code = ""
	_detail = ""
	PluginLog.info("plugin_enabling", {"version": plugin_version})

	var version := Engine.get_version_info()
	_godot_version = str(version.get("string", "unknown"))
	_context = PluginContextScript.new(_host, _plugin_version, _godot_version)

	_state = STATE_INITIALIZING
	if not _is_supported_godot(version):
		_enter_error(ERROR_UNSUPPORTED_VERSION, "需要 Godot %d.%d+" % [
			MIN_GODOT_MAJOR, MIN_GODOT_MINOR,
		])
		return false

	_registry = ServiceRegistryScript.new(_context)
	_context.call("set_config", "service_registry", _registry)
	if with_default_services:
		_register_default_services()
	for entry in _pending_services:
		if not bool(_registry.call("register", entry["name"], entry["service"], entry["dependencies"])):
			_enter_error(ERROR_SERVICE_REGISTRATION, "服务注册失败：%s" % str(entry["name"]))
			return false

	if not bool(_registry.call("start_all")):
		_enter_error(ERROR_SERVICE_START, _first_failure_detail())
		return false

	_wire_recovery_signals()
	_wire_model_key_signals()
	_ensure_dock()
	_state = STATE_READY
	_update_dock()
	PluginLog.info("plugin_ready", {"version": _plugin_version})
	return true


## 关闭顺序与启动逆序一致：停止服务 → 释放 Dock → 清空上下文。
## 单步失败只记录日志，不阻塞后续清理。
func disable(reason: String = "disabled") -> void:
	if _state == STATE_DISABLED or _state == STATE_DISABLING:
		return

	_state = STATE_DISABLING
	_update_dock()

	if _registry != null:
		_registry.call("stop_all", reason)
	_registry = null

	_release_dock()
	if _context != null:
		_context.call("release")
	_context = null
	_host = null

	_error_code = ""
	_detail = ""
	_state = STATE_DISABLED
	PluginLog.info("plugin_disabled", {"reason": reason})


func tick(delta: float) -> void:
	if _state != STATE_READY or _registry == null:
		return
	_registry.call("tick", delta)
	_update_connection_panel()
	_update_chat_panel()


func get_state() -> String:
	return _state


func get_context() -> Object:
	return _context


func status() -> Dictionary:
	return {
		"state": _state,
		"error_code": _error_code,
		"detail": _detail,
		"plugin_version": _plugin_version,
	}


func _enter_error(error_code: String, detail: String) -> void:
	_error_code = error_code
	_detail = detail
	_state = STATE_ERROR
	_ensure_dock()
	_update_dock()
	PluginLog.error("plugin_error", {
		"error_code": error_code,
		"detail": detail,
	})


func _first_failure_detail() -> String:
	if _registry == null:
		return "服务注册表不可用"
	var snapshot_value: Variant = _registry.call("snapshot")
	if typeof(snapshot_value) != TYPE_DICTIONARY:
		return "服务启动失败"
	var snapshot: Dictionary = snapshot_value
	var services: Dictionary = snapshot.get("services", {})
	for name in snapshot.get("order", []):
		var info: Dictionary = services.get(str(name), {})
		var state := str(info.get("state", ""))
		if state == ServiceBase.STATE_FAILED or state == ServiceBase.STATE_BLOCKED:
			return "%s: %s" % [
				str(name),
				str(info.get("error_code", "SERVICE_UNAVAILABLE")),
			]
	return "服务启动失败"


func _is_supported_godot(version: Dictionary) -> bool:
	var major := int(version.get("major", 0))
	var minor := int(version.get("minor", 0))
	return major == MIN_GODOT_MAJOR and minor >= MIN_GODOT_MINOR


func _ensure_dock() -> void:
	if _dock != null and is_instance_valid(_dock):
		_update_dock()
		return
	if _host == null or not _host.has_method("add_control_to_dock"):
		return
	_dock = StatusPanel.new()
	_host.call("add_control_to_dock", _dock_slot, _dock)
	# 面板控件在加入 Dock 时才构建，状态赋值必须放在其后，否则会丢失
	_dock.call("set_godot_version", _godot_version)
	_dock.call("set_backend_status", "未连接")
	if _with_default_services:
		_ensure_connection_panel()
		_ensure_chat_panel()
	_update_dock()


func _ensure_connection_panel() -> void:
	if _connection_panel != null and is_instance_valid(_connection_panel):
		return
	_connection_panel = ConnectionPanel.new()
	_connection_panel.connect("connect_requested", _on_connect_requested)
	_connection_panel.connect("disconnect_requested", _on_disconnect_requested)
	_connection_panel.connect("model_key_submitted", _on_model_key_submitted)
	_connection_panel.connect("agent_permission_changed", _on_agent_permission_changed)
	_host.call("add_control_to_dock", _dock_slot, _connection_panel)
	_update_connection_panel()


func _ensure_chat_panel() -> void:
	if _chat_panel != null and is_instance_valid(_chat_panel):
		return
	_chat_panel = ChatPanel.new()
	_chat_panel.connect("send_requested", _on_chat_send_requested)
	_chat_panel.connect("agent_requested", _on_chat_agent_requested)
	_chat_panel.connect("approval_decided", _on_chat_approval_decided)
	_chat_panel.connect("stop_requested", _on_chat_stop_requested)
	_chat_panel.connect("clear_requested", _on_chat_clear_requested)
	_chat_panel.connect("new_session_requested", _on_chat_new_session_requested)
	_chat_panel.connect("switch_session_requested", _on_chat_switch_session)
	_chat_panel.connect("delete_session_requested", _on_chat_delete_session_requested)
	_chat_panel.connect("model_key_submitted", _on_model_key_submitted)
	_host.call("add_control_to_dock", _dock_slot, _chat_panel)
	_wire_chat_signals()
	_update_connection_panel()
	_update_chat_panel()


func _wire_chat_signals() -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service == null:
		return
	_connect_chat_signal(service, "message_appended", _on_chat_message_appended)
	_connect_chat_signal(service, "sessions_loaded", _on_chat_sessions_loaded)
	_connect_chat_signal(service, "history_loaded", _on_chat_history_loaded)
	_connect_chat_signal(service, "stream_started", _on_chat_stream_started)
	_connect_chat_signal(service, "stream_delta", _on_chat_stream_delta)
	_connect_chat_signal(service, "stream_completed", _on_chat_stream_completed)
	_connect_chat_signal(service, "stream_failed", _on_chat_stream_failed)
	_connect_chat_signal(service, "stream_cancelled", _on_chat_stream_cancelled)
	_connect_chat_signal(service, "stream_tool_call", _on_chat_tool_call)
	_connect_chat_signal(service, "approval_required", _on_chat_approval_required)
	_connect_chat_signal(service, "approval_decision_sent", _on_chat_approval_decision_sent)
	_connect_chat_signal(service, "resume_completed", _on_chat_resume_completed)
	_connect_chat_signal(service, "state_changed", _on_chat_state_changed)
	_connect_chat_signal(service, "agent_permission_loaded", _on_agent_permission_loaded)
	_connect_chat_signal(service, "agent_permission_saved", _on_agent_permission_saved)
	_connect_chat_signal(service, "error_raised", _on_chat_error_raised)
	_connect_chat_signal(service, "error_raised", _on_agent_permission_error)


func _connect_chat_signal(service: Object, signal_name: String, handler: Callable) -> void:
	if not service.has_signal(signal_name):
		return
	if not service.is_connected(signal_name, handler):
		service.connect(signal_name, handler)


func _release_dock() -> void:
	if _chat_panel != null:
		if is_instance_valid(_chat_panel):
			if _host != null and _host.has_method("remove_control_from_docks"):
				_host.call("remove_control_from_docks", _chat_panel)
			_chat_panel.queue_free()
		_chat_panel = null
	if _connection_panel != null:
		if is_instance_valid(_connection_panel):
			if _host != null and _host.has_method("remove_control_from_docks"):
				_host.call("remove_control_from_docks", _connection_panel)
			_connection_panel.queue_free()
		_connection_panel = null
	if _dock == null:
		return
	if is_instance_valid(_dock):
		if _host != null and _host.has_method("remove_control_from_docks"):
			_host.call("remove_control_from_docks", _dock)
		_dock.queue_free()
	_dock = null


func _update_dock() -> void:
	if _dock == null or not is_instance_valid(_dock):
		return
	var text := "未启用"
	match _state:
		STATE_ENABLING, STATE_INITIALIZING:
			text = "初始化中"
		STATE_READY:
			text = "已启用 v%s" % _plugin_version
		STATE_DISABLING:
			text = "关闭中"
		STATE_ERROR:
			text = "错误：%s" % _error_code
	_dock.call("set_plugin_status", text)
	_update_connection_panel()


func _register_default_services() -> void:
	_register_default(SESSION_SERVICE_NAME, EditorSessionService, [])
	_register_default(HEARTBEAT_SERVICE_NAME, HeartbeatService, [SESSION_SERVICE_NAME])
	_register_default(EVENT_SERVICE_NAME, EventSyncService, [SESSION_SERVICE_NAME])
	_register_default(
		STATE_PROVIDER_SERVICE_NAME,
		EditorStateProvider,
		[SESSION_SERVICE_NAME]
	)
	_register_default(
		SNAPSHOT_SERVICE_NAME,
		SnapshotService,
		[SESSION_SERVICE_NAME, EVENT_SERVICE_NAME, STATE_PROVIDER_SERVICE_NAME]
	)
	_register_default(
		RECONNECTION_SERVICE_NAME,
		ReconnectionService,
		[SESSION_SERVICE_NAME, EVENT_SERVICE_NAME, SNAPSHOT_SERVICE_NAME]
	)
	_register_default(
		TOOL_COMMAND_SERVICE_NAME,
		ToolCommandService,
		[SESSION_SERVICE_NAME, RECONNECTION_SERVICE_NAME]
	)
	_register_default(
		CHAT_SERVICE_NAME,
		ChatService,
		[SESSION_SERVICE_NAME]
	)


func _register_default(name: String, script: Script, dependencies: Array) -> void:
	for entry in _pending_services:
		if entry["name"] == name:
			return
	_pending_services.append({
		"name": name,
		"service": script.new(),
		"dependencies": dependencies.duplicate(),
	})


func _session_service() -> Object:
	if _registry == null:
		return null
	return _registry.call("get_service", SESSION_SERVICE_NAME)


func _service(name: String) -> Object:
	if _registry == null:
		return null
	return _registry.call("get_service", name)


## 把心跳的失联/需重同步信号接入生产恢复链路（E3 恢复协议）。
func _wire_recovery_signals() -> void:
	var heartbeat := _service(HEARTBEAT_SERVICE_NAME)
	if heartbeat == null:
		return
	if heartbeat.has_signal("connection_lost") and not heartbeat.is_connected(
		"connection_lost", _on_heartbeat_connection_lost
	):
		heartbeat.connect("connection_lost", _on_heartbeat_connection_lost)
	if heartbeat.has_signal("resync_required") and not heartbeat.is_connected(
		"resync_required", _on_heartbeat_resync_required
	):
		heartbeat.connect("resync_required", _on_heartbeat_resync_required)


## 模型 Key 的保存结果由聊天服务回传，连接面板只负责提示。
func _wire_model_key_signals() -> void:
	var chat := _service(CHAT_SERVICE_NAME)
	if chat == null:
		return
	if chat.has_signal("model_key_saved") and not chat.is_connected(
		"model_key_saved", _on_model_key_saved
	):
		chat.connect("model_key_saved", _on_model_key_saved)
	if chat.has_signal("error_raised") and not chat.is_connected(
		"error_raised", _on_model_key_error
	):
		chat.connect("error_raised", _on_model_key_error)


func _on_model_key_submitted(api_key: String) -> void:
	var chat := _service(CHAT_SERVICE_NAME)
	if chat == null or not chat.has_method("save_model_key"):
		_set_model_key_status("聊天服务不可用。")
		return
	_model_key_pending = true
	_set_model_key_status("正在保存…")
	if not bool(chat.call("save_model_key", api_key)):
		_model_key_pending = false
		_set_model_key_status("请先连接后端并完成项目登记。")


func _on_model_key_saved(payload: Dictionary) -> void:
	if not _model_key_pending:
		return
	_model_key_pending = false
	var masked := str(payload.get("masked_key", ""))
	var warning := str(payload.get("warning", ""))
	var text := "已保存"
	if not masked.is_empty():
		text += "（%s）" % masked
	text += "，立即生效。"
	if not warning.is_empty():
		text += " " + warning
	_set_model_key_status(text)
	if _connection_panel != null and is_instance_valid(_connection_panel):
		_connection_panel.call("clear_model_key_input")
	if _chat_panel != null and is_instance_valid(_chat_panel):
		_chat_panel.call("clear_model_key_input")


func _on_model_key_error(_code: String, message: String) -> void:
	if not _model_key_pending:
		return
	_model_key_pending = false
	_set_model_key_status("保存失败：%s" % message)


func _set_model_key_status(text: String) -> void:
	if _connection_panel != null and is_instance_valid(_connection_panel):
		_connection_panel.call("set_model_key_status", text)
	if _chat_panel != null and is_instance_valid(_chat_panel):
		_chat_panel.call("set_model_key_status", text)


## 项目就绪后读取一次内置 Agent 权限上限（R2 / R3）。
func _refresh_agent_permission() -> void:
	var chat := _service(CHAT_SERVICE_NAME)
	if chat == null or not chat.has_method("load_agent_permission"):
		return
	_permission_pending = true
	_set_agent_permission_status("正在读取…")
	if not bool(chat.call("load_agent_permission")):
		_permission_pending = false
		_set_agent_permission_status("连接后加载")


## 面板切换后提交后端；失败时回退到上一次生效的选择。
func _on_agent_permission_changed(ceiling: String) -> void:
	var chat := _service(CHAT_SERVICE_NAME)
	if chat == null or not chat.has_method("set_agent_permission"):
		_revert_agent_permission()
		_set_agent_permission_status("聊天服务不可用。")
		return
	_permission_pending = true
	_set_agent_permission_status("正在保存…")
	if not bool(chat.call("set_agent_permission", ceiling)):
		_permission_pending = false
		_revert_agent_permission()
		_set_agent_permission_status("请先连接后端并完成项目登记。")


func _on_agent_permission_loaded(payload: Dictionary) -> void:
	_permission_pending = false
	_agent_permission_ceiling = str(payload.get("permission_ceiling", "R3"))
	_apply_agent_permission(payload, "当前：")


func _on_agent_permission_saved(payload: Dictionary) -> void:
	if not _permission_pending:
		return
	_permission_pending = false
	_agent_permission_ceiling = str(payload.get("permission_ceiling", "R3"))
	_apply_agent_permission(payload, "已切换：")


func _on_agent_permission_error(_code: String, message: String) -> void:
	if not _permission_pending:
		return
	_permission_pending = false
	_revert_agent_permission()
	_set_agent_permission_status("权限同步失败：%s" % message)


func _apply_agent_permission(payload: Dictionary, prefix: String) -> void:
	var ceiling := str(payload.get("permission_ceiling", "R3"))
	var labels: Variant = payload.get("labels", {})
	var label := ""
	if typeof(labels) == TYPE_DICTIONARY:
		label = str((labels as Dictionary).get(ceiling, ""))
	var text := "%s%s" % [prefix, ceiling]
	if not label.is_empty():
		text += " · %s" % label
	if _connection_panel != null and is_instance_valid(_connection_panel):
		_connection_panel.call("set_agent_permission", ceiling, text)


func _revert_agent_permission() -> void:
	if _agent_permission_ceiling.is_empty():
		return
	if _connection_panel != null and is_instance_valid(_connection_panel):
		_connection_panel.call("set_agent_permission", _agent_permission_ceiling)


func _set_agent_permission_status(text: String) -> void:
	if _connection_panel != null and is_instance_valid(_connection_panel):
		_connection_panel.call("set_agent_permission_status", text)


func _on_heartbeat_connection_lost(_detail: String) -> void:
	var reconnection := _service(RECONNECTION_SERVICE_NAME)
	if reconnection != null and reconnection.has_method("request_reconnect"):
		reconnection.call("request_reconnect")


func _on_heartbeat_resync_required() -> void:
	# 申报事件序列落后时需要重新走恢复：先断开，让会话进入失联并由重连服务补齐。
	var session := _session_service()
	if session != null and session.has_method("request_disconnect"):
		session.call("request_disconnect")


func _update_connection_panel() -> void:
	var service := _session_service()
	if service == null or not service.has_method("status"):
		return
	var status: Dictionary = service.call("status")
	if _connection_panel != null and is_instance_valid(_connection_panel):
		_connection_panel.call("render", status)
	if _dock != null and is_instance_valid(_dock):
		var connection := str(status.get("connection", "DISCONNECTED"))
		_dock.call("set_backend_status", str(BACKEND_STATE_TEXT.get(connection, connection)))
		_note_chat_connection(connection)


## 首次连接或重连成功后自动同步一次聊天历史。
func _note_chat_connection(connection: String) -> void:
	var previous := _last_chat_connection
	_last_chat_connection = connection
	if connection != "CONNECTED" or previous == "CONNECTED":
		return
	var chat := _service(CHAT_SERVICE_NAME)
	if chat != null and chat.has_method("refresh_sessions"):
		chat.call("refresh_sessions")
		_pending_chat_resume = true


func _update_chat_panel() -> void:
	if _chat_panel == null or not is_instance_valid(_chat_panel):
		return
	var service := _service(CHAT_SERVICE_NAME)
	if service == null or not service.has_method("status"):
		return
	var status: Dictionary = service.call("status")
	var connection := str(status.get("connection", "DISCONNECTED"))
	_chat_panel.call("set_model", str(status.get("model", "")))
	_chat_panel.call("set_session", _format_chat_session(status))
	_chat_panel.call("set_usage", _format_chat_usage(
		status.get("usage", {}), status.get("last_usage", {})
	))
	_chat_panel.call("set_status", _chat_state_text(status))
	_chat_panel.call("set_input_enabled", connection == "CONNECTED")
	_chat_panel.call("set_streaming", bool(status.get("streaming", false)))
	_chat_panel.call("set_hint", _chat_hint(
		str(status.get("error_code", "")),
		str(status.get("message", "")),
		connection
	))


func _format_chat_session(status: Dictionary) -> String:
	var session_id := str(status.get("session_id", ""))
	if session_id.is_empty():
		return "未创建"
	var prefix := session_id.substr(0, 8) if session_id.length() > 8 else session_id
	return "%s…（%d 条）" % [prefix, int(status.get("message_count", 0))]


func _format_chat_usage(value: Variant, last_value: Variant = {}) -> String:
	var usage: Dictionary = value if typeof(value) == TYPE_DICTIONARY else {}
	var last_usage: Dictionary = last_value if typeof(last_value) == TYPE_DICTIONARY else {}
	var total_tokens := int(usage.get("total_tokens", 0))
	var turn_tokens := int(last_usage.get("total_tokens", 0))
	var cost := float(usage.get("estimated_cost", 0.0))
	if turn_tokens > 0:
		return "累计 %d tokens（本轮 %d）· 费用 %.4f" % [total_tokens, turn_tokens, cost]
	return "累计 %d tokens · 费用 %.4f" % [total_tokens, cost]


func _chat_state_text(status: Dictionary) -> String:
	match str(status.get("chat_state", "IDLE")):
		"STREAMING":
			return "生成中"
		"LOADING":
			return "同步中"
		"ERROR":
			return "错误：%s" % str(status.get("error_code", ""))
		"READY":
			return "就绪"
		_:
			return "待发送" if str(status.get("connection", "")) == "CONNECTED" else "未连接"


func _chat_hint(code: String, message: String, connection: String) -> String:
	match code:
		"AUTH_REQUIRED":
			return "认证已失效，请在连接面板重新连接。"
		"PROJECT_ACCESS_DENIED":
			return "当前会话无项目访问权限，请确认项目已登记。"
		"NOT_CONNECTED":
			return "未连接后端，请先在连接面板完成连接。"
		"BACKEND_UNREACHABLE":
			return "后端不可达，请确认后端服务已启动。"
		"REQUEST_TIMEOUT":
			return "后端响应超时，请稍后重试。"
		"GENERATION_IN_PROGRESS":
			return "正在生成中，请先点击停止。"
		"SESSION_NOT_READY":
			return "会话尚未就绪，正在同步…"
		"STREAM_INTERRUPTED":
			return "流式连接中断，请重试。"
		"BUDGET_NOT_SET", "QUOTA_EXCEEDED", "BUDGET_EXCEEDED":
			return "尚未确认本轮额度，请先设置或确认预算。"
		_:
			if not code.is_empty():
				return message if not message.is_empty() else code
			if connection != "CONNECTED":
				return "未连接后端，请先在连接面板完成连接。"
			return "输入需求后点击发送。"


func _on_chat_send_requested(text: String) -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service == null:
		if _chat_panel != null:
			_chat_panel.call("set_hint", "聊天服务不可用。")
		return
	if bool(service.call("send_message", text)) and _chat_panel != null:
		_chat_panel.call("set_input_text", "")
	_update_chat_panel()


func _on_chat_agent_requested(text: String, budget: Dictionary) -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service == null:
		if _chat_panel != null:
			_chat_panel.call("set_hint", "聊天服务不可用。")
		return
	if bool(service.call("send_message", text, budget)) and _chat_panel != null:
		_chat_panel.call("set_input_text", "")
	_update_chat_panel()


func _on_chat_approval_decided(approval_id: String, decision: String) -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("decide_approval"):
		service.call("decide_approval", approval_id, decision)


func _on_chat_approval_decision_sent(_approval_id: String, _decision: String) -> void:
	# 断线恢复场景没有活动流，审批结果需要再次触发 /resume 才会继续执行；
	# 正常流式场景 resume_generation() 会因 _streaming 直接返回 false。
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("resume_generation"):
		service.call("resume_generation")


func _on_chat_tool_call(payload: Dictionary) -> void:
	if _chat_panel != null:
		_chat_panel.call("append_status_line", _format_tool_event(payload))


func _on_chat_approval_required(payload: Dictionary) -> void:
	if _chat_panel != null:
		_chat_panel.call("show_approval", payload)


func _on_chat_resume_completed(result: Dictionary) -> void:
	if bool(result.get("resumed", false)):
		var service := _service(CHAT_SERVICE_NAME)
		if service != null and service.has_method("refresh_sessions"):
			service.call("refresh_sessions")
	elif _chat_panel != null:
		_chat_panel.call("set_hint", "没有待恢复的 Agent 执行。")


func _format_tool_event(payload: Dictionary) -> String:
	var phase := str(payload.get("phase", ""))
	var tool_name := str(payload.get("tool_name", payload.get("tool_id", "工具")))
	match phase:
		"started":
			return "→ 调用工具 %s" % tool_name
		"completed":
			return "✓ %s 完成" % tool_name
		"failed":
			return "✗ %s 失败：%s" % [tool_name, str(payload.get("error", ""))]
		"approved":
			return "已批准 %s" % tool_name
		"rejected":
			return "已拒绝 %s" % tool_name
		"rolled_back":
			return "写入校验失败，已回退 %s" % str(payload.get("path", ""))
		_:
			return "工具事件：%s" % phase


func _on_chat_stop_requested() -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service == null or not service.has_method("cancel_generation"):
		return
	var accepted := bool(service.call("cancel_generation"))
	if _chat_panel != null:
		# 取消在长工具调用中可能延迟生效，先给出即时反馈，避免误以为点击无效。
		_chat_panel.call(
			"set_stream_note",
			"正在停止…" if accepted else "停止请求未能发送，请稍后重试。"
		)


func _on_chat_clear_requested() -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("clear_messages"):
		service.call("clear_messages")


func _on_chat_new_session_requested() -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("new_session"):
		service.call("new_session")


func _on_chat_switch_session(session_id: String) -> void:
	if session_id.is_empty():
		return
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("switch_session"):
		service.call("switch_session", session_id)


func _on_chat_delete_session_requested(session_id: String) -> void:
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("delete_session"):
		service.call("delete_session", session_id)


func _on_chat_sessions_loaded(sessions: Array) -> void:
	# 项目登记在会话同步时完成，此时才能读取项目级权限设置。
	_refresh_agent_permission()
	if _chat_panel == null:
		return
	var service := _service(CHAT_SERVICE_NAME)
	var current := ""
	if service != null and service.has_method("current_session"):
		var session: Dictionary = service.call("current_session")
		current = str(session.get("session_id", ""))
	_chat_panel.call("set_sessions", sessions, current)


func _on_chat_message_appended(message: Dictionary) -> void:
	if _chat_panel == null:
		return
	_chat_panel.call("append_message", str(message.get("role", "assistant")), str(
		message.get("content", "")
	))


func _on_chat_history_loaded(messages: Array) -> void:
	if _chat_panel == null:
		return
	_chat_panel.call("clear_messages")
	for message in messages:
		if typeof(message) == TYPE_DICTIONARY:
			_chat_panel.call(
				"append_message",
				str((message as Dictionary).get("role", "assistant")),
				str((message as Dictionary).get("content", ""))
			)
	var service := _service(CHAT_SERVICE_NAME)
	if service != null and service.has_method("sessions"):
		var session: Dictionary = service.call("current_session")
		_chat_panel.call(
			"set_sessions",
			service.call("sessions"),
			str(session.get("session_id", ""))
		)
	if _pending_chat_resume:
		_pending_chat_resume = false
		if service != null and service.has_method("resume_generation"):
			service.call("resume_generation")


func _on_chat_stream_started(_message_id: String) -> void:
	if _chat_panel != null:
		_chat_panel.call("begin_stream")


func _on_chat_stream_delta(delta: String) -> void:
	if _chat_panel != null:
		_chat_panel.call("append_delta", delta)


func _on_chat_stream_completed(message: Dictionary) -> void:
	if _chat_panel != null:
		_chat_panel.call("clear_pending_approval")
		_chat_panel.call(
			"finish_stream", "本轮已结束", str(message.get("content", ""))
		)
	_update_chat_panel()


func _on_chat_stream_failed(code: String, message: String) -> void:
	if _chat_panel != null:
		_chat_panel.call("clear_pending_approval")
		_chat_panel.call("finish_stream", "本轮已结束（生成失败）", message)
		_chat_panel.call("set_hint", _chat_hint(code, message, "CONNECTED"))
	_update_chat_panel()


func _on_chat_stream_cancelled() -> void:
	if _chat_panel != null:
		_chat_panel.call("clear_pending_approval")
		_chat_panel.call("finish_stream", "本轮已结束（已停止）")
	_update_chat_panel()


func _on_chat_state_changed(_state: String, _detail: String) -> void:
	_update_chat_panel()


func _on_chat_error_raised(code: String, message: String) -> void:
	if _chat_panel != null:
		_chat_panel.call("set_hint", _chat_hint(code, message, _last_chat_connection))
	_update_chat_panel()


func _on_connect_requested() -> void:
	var service := _session_service()
	if service != null and service.has_method("request_connect"):
		service.call("request_connect")
	_update_connection_panel()


func _on_disconnect_requested() -> void:
	var service := _session_service()
	if service != null and service.has_method("request_disconnect"):
		service.call("request_disconnect")
	_update_connection_panel()
