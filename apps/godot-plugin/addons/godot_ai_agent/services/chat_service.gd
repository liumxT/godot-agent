@tool
extends "res://addons/godot_ai_agent/core/service.gd"
## 聊天服务（E5-P3）。
##
## 复用 Editor Session 的 Session Token 访问后端 HTTP API，不新增凭证分发路径。
## 网络采用 HTTPClient 逐帧轮询：连接、请求、读响应体都在主线程完成，
## 但每一步都是非阻塞的，因此流式输出不会卡住编辑器。
##
## 调用顺序：ensure_project（注册项目并授予当前 Session 访问）→
## 列会话 / 建会话 → 拉历史 → POST 消息（SSE 流）。

signal state_changed(state: String, detail: String)
signal session_ready(session: Dictionary)
signal sessions_loaded(sessions: Array)
signal history_loaded(messages: Array)
signal message_appended(message: Dictionary)
signal stream_started(message_id: String)
signal stream_delta(delta: String)
signal stream_usage(usage: Dictionary)
signal stream_completed(message: Dictionary)
signal stream_failed(code: String, message: String)
signal stream_cancelled()
signal stream_tool_call(payload: Dictionary)
signal approval_required(payload: Dictionary)
signal approval_decision_sent(approval_id: String, decision: String)
signal resume_completed(result: Dictionary)
signal runs_loaded(runs: Array)
signal usage_updated(summary: Dictionary)
signal model_key_saved(payload: Dictionary)
signal agent_permission_loaded(payload: Dictionary)
signal agent_permission_saved(payload: Dictionary)
signal error_raised(code: String, message: String)

const PluginLog := preload("res://addons/godot_ai_agent/core/logger.gd")
const ChatMessage := preload("res://addons/godot_ai_agent/models/chat_message.gd")
const ChatStreamEvent := preload("res://addons/godot_ai_agent/models/chat_stream_event.gd")
const ChatSseParser := preload("res://addons/godot_ai_agent/services/chat_sse_parser.gd")
const ProjectIdentity := preload("res://addons/godot_ai_agent/state/project_identity.gd")

const SESSION_SERVICE_NAME := "editor_session_service"

const STATE_IDLE := "IDLE"
const STATE_LOADING := "LOADING"
const STATE_READY := "READY"
const STATE_STREAMING := "STREAMING"
const STATE_ERROR := "ERROR"

const ERROR_NOT_CONNECTED := "NOT_CONNECTED"
const ERROR_SESSION_NOT_READY := "SESSION_NOT_READY"
const ERROR_GENERATION_IN_PROGRESS := "GENERATION_IN_PROGRESS"
const ERROR_INVALID_RESPONSE := "INVALID_RESPONSE"
const ERROR_BACKEND_UNREACHABLE := "BACKEND_UNREACHABLE"
const ERROR_REQUEST_TIMEOUT := "REQUEST_TIMEOUT"
const ERROR_STREAM_INTERRUPTED := "STREAM_INTERRUPTED"

const JSON_TIMEOUT_MS := 30000
const STREAM_IDLE_TIMEOUT_MS := 90000
const HISTORY_LIMIT := 200

var _session: Object = null
var _project_root := ""
var _project_name := ""
var _godot_version := ""
var _base_url := ""
var _project_id := ""
var _session_id := ""
var _current_model := ""
var _sessions: Array = []
var _messages: Array = []
var _usage_totals := {
	"input_tokens": 0,
	"output_tokens": 0,
	"total_tokens": 0,
	"estimated_cost": 0.0,
}
var _last_usage: Dictionary = {}
var _chat_state := STATE_IDLE
var _state_detail := ""
var _last_error_code := ""
var _last_error_message := ""

var _queue: Array = []
var _operation: Dictionary = {}
var _client: HTTPClient = null
var _body_buffer := PackedByteArray()
var _parser: Object = null

var _control_client: HTTPClient = null
var _control_operation: Dictionary = {}

var _streaming := false
var _stream_text := ""
var _stream_message_id := ""
var _stream_finished_event := false


func _initialize() -> bool:
	_parser = ChatSseParser.new()
	_project_root = str(context.get_config("project_root", ""))
	if _project_root.is_empty():
		_project_root = ProjectIdentity.new().root_path()
	_project_name = str(context.get_config("project_name", ""))
	if _project_name.is_empty():
		_project_name = ProjectIdentity.new().project_name()
	_godot_version = str(context.get_config("godot_version", ""))
	if _godot_version.is_empty():
		_godot_version = _safe_godot_version()
	_base_url = _normalize_base_url(str(context.get_config(
		"backend_url", "http://127.0.0.1:8877"
	)))
	_attach_session()
	return true


func _start() -> bool:
	if _session == null:
		_attach_session()
	_set_state(STATE_IDLE, "等待连接")
	return true


func _tick(_delta: float) -> void:
	_poll_client()
	_poll_control()


func _stop(_reason: String) -> void:
	_close_client()
	_close_control()
	_queue.clear()
	_operation.clear()
	_streaming = false
	_set_state(STATE_IDLE, "已停止")


func _dispose() -> void:
	_session = null
	_session_id = ""
	_project_id = ""
	_messages.clear()
	_sessions.clear()
	_parser = null


## 同步项目访问并拉取最近会话；打开面板或重新连接后调用。
func refresh_sessions() -> bool:
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _streaming:
		return false
	_clear_error()
	_queue.clear()
	_queue.append({"kind": "ensure_project", "next": "list_sessions"})
	_set_state(STATE_LOADING, "正在同步会话")
	_start_next()
	return true


## 保存模型 API Key（默认 Provider：deepseek）；项目未注册时先完成登记。
func save_model_key(api_key: String) -> bool:
	var trimmed := api_key.strip_edges()
	if trimmed.is_empty():
		return false
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	_clear_error()
	if _project_id.is_empty():
		_queue.push_front({
			"kind": "ensure_project",
			"next": "save_model_key",
			"api_key": trimmed,
		})
	else:
		_queue.push_front({"kind": "save_model_key", "api_key": trimmed})
	_set_state(STATE_LOADING, "正在保存模型 Key")
	_start_next()
	return true


## 读取内置通用 Agent 的权限上限（R2 只读写文件 / R3 允许执行命令）。
##
## 需要已登记项目，否则后端无法完成项目级授权。走普通请求队列，
## 不占用控制通道，避免与断线恢复/审批互相阻塞。
func load_agent_permission() -> bool:
	if not _is_connected() or _project_id.is_empty():
		return false
	_queue.append({"kind": "load_agent_permission"})
	_start_next()
	return true


## 切换内置通用 Agent 权限上限；后端立即生效并持久化到偏好文件。
func set_agent_permission(ceiling: String) -> bool:
	var normalized := ceiling.strip_edges().to_upper()
	if normalized != "R2" and normalized != "R3" and normalized != "R4":
		return false
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _project_id.is_empty():
		_emit_error(ERROR_SESSION_NOT_READY, "会话尚未就绪，正在同步…")
		return false
	if _control_client != null:
		return false
	return _begin_control(
		"PUT",
		"/agents/builtin/permission?project_id=%s" % _project_id,
		JSON.stringify({"permission_ceiling": normalized})
	)


## 发送一条用户消息并开始 SSE 流。
##
## 默认以 Agent 模式执行（可读写项目、调用工具）；budget 只作为可选的
## 本轮 token/费用上限，留空表示不限制。
func send_message(content: String, budget: Dictionary = {}) -> bool:
	var text := content.strip_edges()
	if text.is_empty():
		return false
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _streaming:
		_emit_error(ERROR_GENERATION_IN_PROGRESS, "正在生成中，请先停止")
		return false
	if _session_id.is_empty() or _project_id.is_empty():
		_emit_error(ERROR_SESSION_NOT_READY, "会话尚未就绪，正在同步…")
		refresh_sessions()
		return false

	_clear_error()
	var user_message := ChatMessage.from_dict({
		"role": ChatMessage.ROLE_USER,
		"content": text,
		"status": ChatMessage.STATUS_COMPLETED,
		"created_at": _timestamp(),
	})
	_messages.append(user_message)
	message_appended.emit(user_message.duplicate(true))

	_stream_text = ""
	_stream_message_id = ""
	_last_usage = {}
	_stream_finished_event = false
	_streaming = true
	_queue.clear()
	_queue.append({"kind": "send", "content": text, "body": _message_body(text, budget)})
	_set_state(STATE_STREAMING, "正在生成")
	_start_next()
	return true


## Agent 模式下回复审批：允许一次 / 允许本会话 / 拒绝。
func decide_approval(approval_id: String, decision: String) -> bool:
	if approval_id.is_empty() or decision.is_empty():
		return false
	# 防御：审批 ID 必须以 apr_ 开头；"<null>" 之类的字符串来自异常事件，
	# 提交后会得到 404，必须在客户端直接拦下。
	if not approval_id.begins_with("apr_"):
		return false
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _session_id.is_empty():
		_emit_error(ERROR_SESSION_NOT_READY, "会话尚未就绪，正在同步…")
		return false
	if _control_client != null:
		return false
	return _begin_control(
		"POST",
		"/chat/sessions/%s/approvals/%s" % [_session_id, approval_id],
		JSON.stringify({"decision": decision})
	)


## 断线恢复：仅在后端存在已批准的待执行动作时重放，不会重复执行已完成动作。
func resume_generation() -> bool:
	if not _is_connected():
		return false
	if _session_id.is_empty() or _streaming:
		return false
	if _control_client != null:
		return false
	return _begin_control("POST", "/chat/sessions/%s/resume" % _session_id)


## 拉取执行轨迹（Agent 实例、执行记录与事件时间线）。
func refresh_runs() -> bool:
	if not _is_connected() or _session_id.is_empty():
		return false
	if _streaming:
		return false
	_queue.clear()
	_queue.append({"kind": "load_runs"})
	_set_state(STATE_LOADING, "正在同步执行轨迹")
	_start_next()
	return true


## 取消当前生成；无进行中的生成时返回 false。
func cancel_generation() -> bool:
	if not _streaming or _session_id.is_empty():
		return false
	if _control_client != null:
		return false
	return _begin_control("POST", "/chat/sessions/%s/cancel" % _session_id)


## 新建会话并清空当前消息。
func new_session() -> bool:
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _streaming:
		_emit_error(ERROR_GENERATION_IN_PROGRESS, "正在生成中，请先停止")
		return false
	_clear_error()
	_queue.clear()
	_queue.append({"kind": "ensure_project", "next": "create_session"})
	_messages.clear()
	_usage_totals = _empty_usage()
	_last_usage = {}
	history_loaded.emit([])
	usage_updated.emit(usage_summary())
	_set_state(STATE_LOADING, "正在创建会话")
	_start_next()
	return true


## 仅清空面板与服务内的消息缓存，不删除后端历史、不新建会话。
func clear_messages() -> void:
	if _streaming:
		_emit_error(ERROR_GENERATION_IN_PROGRESS, "正在生成中，请先停止")
		return
	_messages.clear()
	_usage_totals = _empty_usage()
	_last_usage = {}
	history_loaded.emit([])
	usage_updated.emit(usage_summary())


## 切换到指定会话并加载历史。
func switch_session(target_session_id: String) -> bool:
	if target_session_id.is_empty():
		return false
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _streaming:
		_emit_error(ERROR_GENERATION_IN_PROGRESS, "正在生成中，请先停止")
		return false
	_clear_error()
	_queue.clear()
	_queue.append({
		"kind": "ensure_project",
		"next": "load_history",
		"session_id": target_session_id,
	})
	_set_state(STATE_LOADING, "正在加载历史")
	_start_next()
	return true


## 删除指定会话；省略时删除当前会话。删除当前会话后自动切到下一个或新建。
func delete_session(target_session_id: String = "") -> bool:
	var session_id := target_session_id.strip_edges()
	if session_id.is_empty():
		session_id = _session_id
	if session_id.is_empty():
		return false
	if not _is_connected():
		_emit_error(ERROR_NOT_CONNECTED, "未连接后端，请先连接")
		return false
	if _streaming:
		_emit_error(ERROR_GENERATION_IN_PROGRESS, "正在生成中，请先停止")
		return false
	_clear_error()
	var operation := {"kind": "delete_session", "session_id": session_id}
	if _project_id.is_empty():
		_queue.push_front({
			"kind": "ensure_project",
			"next": "delete_session",
			"session_id": session_id,
		})
	else:
		_queue.push_front(operation)
	_set_state(STATE_LOADING, "正在删除会话")
	_start_next()
	return true


func is_streaming() -> bool:
	return _streaming


func is_ready() -> bool:
	return _chat_state == STATE_READY and not _session_id.is_empty()


func chat_state() -> String:
	return _chat_state


func messages() -> Array:
	return _messages.duplicate(true)


func sessions() -> Array:
	return _sessions.duplicate(true)


func current_session() -> Dictionary:
	return {
		"session_id": _session_id,
		"project_id": _project_id,
		"model": _current_model,
	}


func usage_summary() -> Dictionary:
	return _usage_totals.duplicate(true)


func status() -> Dictionary:
	var base: Dictionary = super.status()
	base["connection"] = "CONNECTED" if _is_connected() else "DISCONNECTED"
	base["chat_state"] = _chat_state
	base["detail_text"] = _state_detail
	base["session_id"] = _session_id
	base["project_id"] = _project_id
	base["model"] = _current_model
	base["streaming"] = _streaming
	base["message_count"] = _messages.size()
	base["usage"] = _usage_totals.duplicate(true)
	base["last_usage"] = _last_usage.duplicate(true)
	base["error_code"] = _last_error_code
	base["message"] = _last_error_message
	return base


# --- 请求编排 ---


func _start_next() -> void:
	if not _operation.is_empty() or _client != null:
		return
	if _queue.is_empty():
		if _streaming:
			return
		if _last_error_code.is_empty():
			_set_state(STATE_READY, "就绪")
		else:
			_set_state(STATE_ERROR, _last_error_message)
		return

	_operation = _queue.pop_front()
	var kind := str(_operation.get("kind", ""))
	var started := false
	match kind:
		"ensure_project":
			started = _begin(
				"POST",
				"/projects",
				_project_payload(),
				"json",
				"application/json"
			)
		"list_sessions":
			started = _begin(
				"GET",
				"/chat/sessions?project_id=%s" % _project_id,
				"",
				"json",
				"application/json"
			)
		"create_session":
			started = _begin(
				"POST",
				"/chat/sessions",
				JSON.stringify({"project_id": _project_id}),
				"json",
				"application/json"
			)
		"load_history":
			started = _begin(
				"GET",
				"/chat/sessions/%s/messages?limit=%d" % [
					str(_operation.get("session_id", "")), HISTORY_LIMIT,
				],
				"",
				"json",
				"application/json"
			)
		"send":
			started = _begin(
				"POST",
				"/chat/sessions/%s/messages" % _session_id,
				str(_operation.get("body", JSON.stringify({
					"content": str(_operation.get("content", "")),
				}))),
				"stream",
				"text/event-stream"
			)
		"load_runs":
			started = _begin(
				"GET",
				"/chat/sessions/%s/runs" % _session_id,
				"",
				"json",
				"application/json"
			)
		"save_model_key":
			started = _begin(
				"PUT",
				"/providers/credential",
				JSON.stringify({
					"project_id": _project_id,
					"api_key": str(_operation.get("api_key", "")),
				}),
				"json",
				"application/json"
			)
		"load_agent_permission":
			started = _begin(
				"GET",
				"/agents/builtin/permission?project_id=%s" % _project_id,
				"",
				"json",
				"application/json"
			)
		"delete_session":
			started = _begin(
				"DELETE",
				"/chat/sessions/%s" % str(_operation.get("session_id", "")),
				"",
				"json",
				"application/json"
			)
	if not started:
		var failed := _operation
		_operation = {}
		if str(failed.get("mode", "json")) == "stream":
			_streaming = false
			_stream_finished_event = true
			stream_failed.emit(ERROR_BACKEND_UNREACHABLE, "无法连接后端")
		_queue.clear()
		_start_next()


## 建立 HTTPClient 并登记请求参数；失败时返回 false。
func _begin(method: String, path: String, body: String, mode: String, accept: String) -> bool:
	_operation["method"] = method
	_operation["body"] = body
	_operation["mode"] = mode
	_operation["accept"] = accept
	_operation["sent"] = false
	var url := _api_url(path)
	var parts := _parse_url(url)
	if parts.is_empty():
		_emit_error(ERROR_BACKEND_UNREACHABLE, "后端地址无效")
		return false
	var client := HTTPClient.new()
	var tls: TLSOptions = null
	if bool(parts["tls"]):
		tls = TLSOptions.client()
	var err := client.connect_to_host(str(parts["host"]), int(parts["port"]), tls)
	if err != OK:
		_emit_error(ERROR_BACKEND_UNREACHABLE, "无法连接后端")
		return false
	_client = client
	_body_buffer = PackedByteArray()
	_parser.reset()
	_operation["request_path"] = str(parts["path"])
	_operation["deadline_ms"] = context.now_ms() + _timeout_for(mode)
	return true


func _begin_control(method: String, path: String, body: String = "") -> bool:
	var parts := _parse_url(_api_url(path))
	if parts.is_empty():
		return false
	var client := HTTPClient.new()
	var tls: TLSOptions = null
	if bool(parts["tls"]):
		tls = TLSOptions.client()
	if client.connect_to_host(str(parts["host"]), int(parts["port"]), tls) != OK:
		return false
	_control_client = client
	_control_operation = {
		"method": method,
		"request_path": str(parts["path"]),
		"sent": false,
		"body_out": body,
		"body": PackedByteArray(),
		"deadline_ms": context.now_ms() + JSON_TIMEOUT_MS,
	}
	return true


# --- 网络轮询 ---


func _poll_client() -> void:
	if _client == null:
		return
	_client.poll()
	if _operation.is_empty():
		_close_client()
		return

	var deadline := int(_operation.get("deadline_ms", 0))
	if deadline > 0 and context.now_ms() > deadline:
		_abort_operation(ERROR_REQUEST_TIMEOUT, "后端响应超时")
		return

	var status := _client.get_status()
	if not bool(_operation.get("sent", false)):
		match status:
			HTTPClient.STATUS_CONNECTED:
				_send_operation_request()
			HTTPClient.STATUS_CANT_RESOLVE, HTTPClient.STATUS_CANT_CONNECT, \
			HTTPClient.STATUS_CONNECTION_ERROR:
				_abort_operation(ERROR_BACKEND_UNREACHABLE, "后端不可达")
			_:
				pass
		return

	match status:
		HTTPClient.STATUS_BODY:
			_read_response_body()
		HTTPClient.STATUS_CONNECTED, HTTPClient.STATUS_DISCONNECTED:
			_finish_operation()
		HTTPClient.STATUS_CANT_RESOLVE, HTTPClient.STATUS_CANT_CONNECT, \
		HTTPClient.STATUS_CONNECTION_ERROR:
			_abort_operation(ERROR_BACKEND_UNREACHABLE, "后端连接中断")
		_:
			pass


func _send_operation_request() -> void:
	var headers := PackedStringArray([
		"Content-Type: application/json",
		"Accept: %s" % str(_operation.get("accept", "application/json")),
		"Authorization: Bearer %s" % _session_token(),
	])
	var err := _client.request(
		_method_enum(str(_operation.get("method", "GET"))),
		str(_operation.get("request_path", "/")),
		headers,
		str(_operation.get("body", ""))
	)
	if err != OK:
		_abort_operation(ERROR_BACKEND_UNREACHABLE, "请求发送失败")
		return
	_operation["sent"] = true


func _read_response_body() -> void:
	var chunk := _client.read_response_body_chunk()
	if chunk.size() > 0:
		_operation["deadline_ms"] = context.now_ms() + _timeout_for(
			str(_operation.get("mode", "json"))
		)
		var streaming_body := (
			str(_operation.get("mode", "json")) == "stream"
			and int(_client.get_response_code()) == 200
		)
		if streaming_body:
			_consume_events(_parser.feed(chunk))
		else:
			_body_buffer.append_array(chunk)
	if _client.get_status() != HTTPClient.STATUS_BODY:
		_finish_operation()


func _finish_operation() -> void:
	if _client == null:
		return
	var response_code := int(_client.get_response_code())
	var operation := _operation.duplicate(true)
	var body_text := _body_buffer.get_string_from_utf8()
	_close_client()
	_operation = {}
	if str(operation.get("mode", "json")) == "stream":
		_finish_stream(response_code, body_text)
	else:
		_handle_json_response(operation, response_code, body_text)
	_start_next()


func _abort_operation(code: String, message: String) -> void:
	var operation := _operation.duplicate(true)
	_close_client()
	_operation = {}
	_emit_error(code, message)
	_queue.clear()
	if str(operation.get("mode", "json")) == "stream":
		_streaming = false
		_stream_finished_event = true
		stream_failed.emit(code, message)
	_set_state(STATE_ERROR, message)
	_start_next()


func _poll_control() -> void:
	if _control_client == null:
		return
	_control_client.poll()
	if _control_operation.is_empty():
		_close_control()
		return
	if int(_control_operation.get("deadline_ms", 0)) > 0 \
		and context.now_ms() > int(_control_operation.get("deadline_ms", 0)):
		_finish_control(-1)
		return
	var status := _control_client.get_status()
	if not bool(_control_operation.get("sent", false)):
		if status == HTTPClient.STATUS_CONNECTED:
			var headers := PackedStringArray([
				"Content-Type: application/json",
				"Accept: application/json",
				"Authorization: Bearer %s" % _session_token(),
			])
			var err := _control_client.request(
				_method_enum(str(_control_operation.get("method", "POST"))),
				str(_control_operation.get("request_path", "/")),
				headers,
				str(_control_operation.get("body_out", ""))
			)
			if err != OK:
				_finish_control(-1)
				return
			_control_operation["sent"] = true
		elif status == HTTPClient.STATUS_CANT_RESOLVE \
			or status == HTTPClient.STATUS_CANT_CONNECT \
			or status == HTTPClient.STATUS_CONNECTION_ERROR:
			_finish_control(-1)
		return

	match status:
		HTTPClient.STATUS_BODY:
			var chunk := _control_client.read_response_body_chunk()
			if chunk.size() > 0:
				var buffered: PackedByteArray = _control_operation.get(
					"body", PackedByteArray()
				)
				buffered.append_array(chunk)
				_control_operation["body"] = buffered
			if _control_client.get_status() != HTTPClient.STATUS_BODY:
				_finish_control(int(_control_client.get_response_code()))
		HTTPClient.STATUS_CONNECTED, HTTPClient.STATUS_DISCONNECTED:
			_finish_control(int(_control_client.get_response_code()))
		HTTPClient.STATUS_CANT_RESOLVE, HTTPClient.STATUS_CANT_CONNECT, \
		HTTPClient.STATUS_CONNECTION_ERROR:
			_finish_control(-1)
		_:
			pass


func _finish_control(response_code: int) -> void:
	var operation := _control_operation.duplicate(true)
	var body_text := ""
	if operation.has("body"):
		body_text = (operation.get("body", PackedByteArray()) as PackedByteArray).get_string_from_utf8()
	_close_control()
	var path := str(operation.get("request_path", ""))
	if response_code < 200 or response_code >= 300:
		if path.ends_with("/resume"):
			_emit_error("RESUME_FAILED", "恢复执行失败，请重试")
		elif path.contains("/approvals/"):
			_emit_error("APPROVAL_FAILED", "审批提交失败，请重试")
		elif path.contains("/agents/builtin/permission"):
			var failure := _parse_error(response_code, body_text)
			_emit_error("AGENT_PERMISSION_FAILED", str(failure["message"]))
		else:
			_emit_error("CANCEL_FAILED", "停止生成失败，请重试")
		return
	var parsed: Variant = JSON.parse_string(body_text) if not body_text.is_empty() else {}
	var data: Dictionary = parsed if typeof(parsed) == TYPE_DICTIONARY else {}
	if path.contains("/agents/builtin/permission"):
		if str(operation.get("method", "GET")) == "PUT":
			agent_permission_saved.emit(data)
		else:
			agent_permission_loaded.emit(data)
		return
	if path.ends_with("/resume"):
		var approval: Variant = data.get("approval", null)
		if typeof(approval) == TYPE_DICTIONARY and not (approval as Dictionary).is_empty():
			approval_required.emit(approval as Dictionary)
		resume_completed.emit(data)
	elif path.contains("/approvals/"):
		var segments := path.split("/")
		var approval_id := str(segments[segments.size() - 1]) if segments.size() > 0 else ""
		var decision := ""
		var source: Variant = data.get("decision", "")
		if typeof(source) == TYPE_STRING:
			decision = str(source)
		approval_decision_sent.emit(approval_id, decision)


# --- 响应处理 ---


func _handle_json_response(operation: Dictionary, response_code: int, body_text: String) -> void:
	if response_code < 200 or response_code >= 300:
		var failure := _parse_error(response_code, body_text)
		_emit_error(str(failure["code"]), str(failure["message"]))
		_queue.clear()
		_set_state(STATE_ERROR, str(failure["message"]))
		return

	var parsed: Variant = JSON.parse_string(body_text)
	if typeof(parsed) != TYPE_DICTIONARY:
		_emit_error(ERROR_INVALID_RESPONSE, "后端响应无法解析")
		_queue.clear()
		_set_state(STATE_ERROR, "后端响应无法解析")
		return
	var data: Dictionary = parsed

	match str(operation.get("kind", "")):
		"ensure_project":
			_project_id = str(data.get("project_id", ""))
			if _project_id.is_empty():
				_emit_error(ERROR_INVALID_RESPONSE, "项目标识缺失")
				_queue.clear()
				_set_state(STATE_ERROR, "项目标识缺失")
				return
			var next_operation := {"kind": str(operation.get("next", "list_sessions"))}
			if operation.has("session_id"):
				next_operation["session_id"] = operation["session_id"]
			if operation.has("api_key"):
				next_operation["api_key"] = operation["api_key"]
			_queue.push_front(next_operation)
		"list_sessions":
			var items: Variant = data.get("items", [])
			_sessions = (items as Array).duplicate(true) if typeof(items) == TYPE_ARRAY else []
			if _sessions.is_empty():
				sessions_loaded.emit([])
				_queue.push_front({"kind": "create_session"})
			else:
				_apply_session(_sessions[0])
				sessions_loaded.emit(_sessions.duplicate(true))
				_queue.push_front({
					"kind": "load_history",
					"session_id": _session_id,
				})
		"create_session":
			_apply_session(data)
			_sessions.push_front(data.duplicate(true))
			sessions_loaded.emit(_sessions.duplicate(true))
			_messages.clear()
			_usage_totals = _empty_usage()
			_last_usage = {}
			history_loaded.emit([])
			usage_updated.emit(usage_summary())
			_set_state(STATE_READY, "新会话已创建")
		"load_history":
			_load_history_response(data)
		"load_runs":
			var runs: Variant = data.get("items", [])
			runs_loaded.emit((runs as Array).duplicate(true) if typeof(runs) == TYPE_ARRAY else [])
			_set_state(STATE_READY, "执行轨迹已同步")
		"save_model_key":
			model_key_saved.emit(data)
			_set_state(STATE_READY, "模型 Key 已保存")
		"load_agent_permission":
			agent_permission_loaded.emit(data)
		"delete_session":
			_handle_delete_session(str(operation.get("session_id", "")), data)
		_:
			pass


func _load_history_response(data: Dictionary) -> void:
	var items: Variant = data.get("items", [])
	var loaded: Array = []
	if typeof(items) == TYPE_ARRAY:
		for item in items:
			if typeof(item) == TYPE_DICTIONARY:
				loaded.append(ChatMessage.from_dict(item))
	_messages = loaded
	var loaded_session_id := str(data.get("session_id", ""))
	if not loaded_session_id.is_empty():
		_session_id = loaded_session_id
	_last_usage = {}
	_recalculate_usage()
	history_loaded.emit(_messages.duplicate(true))
	usage_updated.emit(usage_summary())
	_set_state(STATE_READY, "历史已同步")


func _handle_delete_session(requested_session_id: String, data: Dictionary) -> void:
	var deleted_id := str(data.get("session_id", requested_session_id))
	for index in range(_sessions.size() - 1, -1, -1):
		if str((_sessions[index] as Dictionary).get("session_id", "")) == deleted_id:
			_sessions.remove_at(index)
	if deleted_id == _session_id:
		_session_id = ""
		_messages.clear()
		_usage_totals = _empty_usage()
		_last_usage = {}
		history_loaded.emit([])
		usage_updated.emit(usage_summary())
		if _sessions.is_empty():
			sessions_loaded.emit([])
			_queue.push_front({"kind": "create_session"})
		else:
			_apply_session(_sessions[0])
			sessions_loaded.emit(_sessions.duplicate(true))
			_queue.push_front({"kind": "load_history", "session_id": _session_id})
	else:
		sessions_loaded.emit(_sessions.duplicate(true))
		_set_state(STATE_READY, "会话已删除")


func _finish_stream(response_code: int, body_text: String) -> void:
	if response_code != 200:
		var failure := _parse_error(response_code, body_text)
		_streaming = false
		_stream_finished_event = true
		_emit_error(str(failure["code"]), str(failure["message"]))
		stream_failed.emit(str(failure["code"]), str(failure["message"]))
		_set_state(STATE_ERROR, str(failure["message"]))
		return

	_consume_events(_parser.finish())
	_streaming = false
	if not _stream_finished_event:
		_stream_finished_event = true
		_emit_error(ERROR_STREAM_INTERRUPTED, "流式连接中断，请重试")
		stream_failed.emit(ERROR_STREAM_INTERRUPTED, "流式连接中断，请重试")
		_set_state(STATE_ERROR, "流式连接中断")
		return
	_set_state(STATE_READY, "就绪")


func _consume_events(events: Array) -> void:
	for event in events:
		if typeof(event) == TYPE_DICTIONARY:
			_dispatch_event(event)


func _dispatch_event(event: Dictionary) -> void:
	var event_type := str(event.get("type", ""))
	var payload: Dictionary = {}
	if typeof(event.get("payload")) == TYPE_DICTIONARY:
		payload = event["payload"]

	match event_type:
		ChatStreamEvent.TYPE_STARTED:
			_stream_message_id = str(payload.get("message_id", event.get("message_id", "")))
			stream_started.emit(_stream_message_id)
		ChatStreamEvent.TYPE_DELTA:
			var delta := str(payload.get("delta", ""))
			_stream_text += delta
			stream_delta.emit(delta)
		ChatStreamEvent.TYPE_USAGE:
			_last_usage = ChatMessage.normalize_usage(payload)
			_add_usage(_last_usage)
			stream_usage.emit(_last_usage.duplicate(true))
			usage_updated.emit(usage_summary())
		ChatStreamEvent.TYPE_TOOL_CALL:
			stream_tool_call.emit(payload.duplicate(true))
		ChatStreamEvent.TYPE_APPROVAL_REQUIRED:
			approval_required.emit(payload.duplicate(true))
		ChatStreamEvent.TYPE_COMPLETED:
			_stream_finished_event = true
			var final_text := _stream_text
			if final_text.is_empty():
				# Agent 模式优先展示模型给出的最终结论，避免把工具轨迹当作回复。
				final_text = str(payload.get("summary", ""))
			if final_text.is_empty() or final_text == "AGENT_COMPLETED":
				final_text = str(payload.get("content", ""))
			var message := ChatMessage.from_dict({
				"message_id": _stream_message_id,
				"session_id": _session_id,
				"role": ChatMessage.ROLE_ASSISTANT,
				"content": final_text,
				"status": ChatMessage.STATUS_COMPLETED,
				"created_at": _timestamp(),
				"usage": _last_usage,
			})
			_messages.append(message)
			stream_completed.emit(message.duplicate(true))
		ChatStreamEvent.TYPE_FAILED:
			_stream_finished_event = true
			var code := str(payload.get("error_code", "CHAT_FAILED"))
			var message_text := str(payload.get("message", "生成失败"))
			_emit_error(code, message_text)
			stream_failed.emit(code, message_text)
		ChatStreamEvent.TYPE_CANCELLED:
			_stream_finished_event = true
			var partial := ChatMessage.from_dict({
				"message_id": _stream_message_id,
				"session_id": _session_id,
				"role": ChatMessage.ROLE_ASSISTANT,
				"content": _stream_text,
				"status": ChatMessage.STATUS_CANCELLED,
				"created_at": _timestamp(),
				"usage": _last_usage,
			})
			_messages.append(partial)
			stream_cancelled.emit()
		_:
			pass


# --- 辅助 ---


func _attach_session() -> void:
	if _session != null or context == null:
		return
	var registry: Variant = context.get_config("service_registry", null)
	if registry != null and registry.has_method("get_service"):
		_session = registry.call("get_service", SESSION_SERVICE_NAME)
	if _session == null:
		_session = context.get_config("editor_session_service", null)


func _is_connected() -> bool:
	if _session == null or not _session.has_method("is_session_connected"):
		return false
	return bool(_session.call("is_session_connected"))


func _session_token() -> String:
	if _session == null or not _session.has_method("session_data"):
		return ""
	var data: Variant = _session.call("session_data")
	if typeof(data) != TYPE_DICTIONARY:
		return ""
	return str((data as Dictionary).get("session_token", ""))


func _apply_session(data: Dictionary) -> void:
	_session_id = str(data.get("session_id", ""))
	var project_id := str(data.get("project_id", ""))
	if not project_id.is_empty():
		_project_id = project_id
	_current_model = str(data.get("model", ""))
	session_ready.emit(data.duplicate(true))


func _message_body(text: String, budget: Dictionary) -> String:
	var body := {"content": text, "agent": true}
	var max_tokens := int(budget.get("max_tokens", 0))
	var max_cost := float(budget.get("max_cost", 0.0))
	var payload := {}
	if max_tokens > 0:
		payload["max_tokens"] = max_tokens
	if max_cost > 0.0:
		payload["max_cost"] = max_cost
	if not payload.is_empty():
		body["budget"] = payload
	return JSON.stringify(body)


func _project_payload() -> String:
	return JSON.stringify({
		"project_root": _project_root,
		"name": _project_name,
		"project_type": "GODOT_UNKNOWN",
		"godot_version": _godot_version.left(32),
	})


func _api_url(path: String) -> String:
	var base := _base_url
	if base.ends_with("/api/v1"):
		return base + path
	return base + "/api/v1" + path


func _normalize_base_url(url: String) -> String:
	var text := url.strip_edges()
	while text.ends_with("/"):
		text = text.substr(0, text.length() - 1)
	return text


## 解析 http(s) URL；失败返回空字典。
func _parse_url(url: String) -> Dictionary:
	var text := url.strip_edges()
	var tls := text.begins_with("https://")
	if text.begins_with("https://"):
		text = text.substr(8)
	elif text.begins_with("http://"):
		text = text.substr(7)
	elif not text.begins_with("http"):
		return {}
	var slash := text.find("/")
	var host_port := text if slash < 0 else text.substr(0, slash)
	var path := "/" if slash < 0 else text.substr(slash)
	var host := host_port
	var port := 443 if tls else 80
	var colon := host_port.rfind(":")
	if colon > 0 and not host_port.substr(colon + 1).contains("]"):
		host = host_port.substr(0, colon)
		port = int(host_port.substr(colon + 1))
	if host.is_empty():
		return {}
	return {"host": host, "port": port, "tls": tls, "path": path}


func _method_enum(method: String) -> int:
	match method.to_upper():
		"POST":
			return HTTPClient.METHOD_POST
		"PUT":
			return HTTPClient.METHOD_PUT
		"DELETE":
			return HTTPClient.METHOD_DELETE
		"PATCH":
			return HTTPClient.METHOD_PATCH
		_:
			return HTTPClient.METHOD_GET


func _timeout_for(mode: String) -> int:
	return STREAM_IDLE_TIMEOUT_MS if mode == "stream" else JSON_TIMEOUT_MS


## 从后端错误体提取错误码与消息，兼容顶层与 error 包裹两种格式。
func _parse_error(response_code: int, body_text: String) -> Dictionary:
	var code := _http_error_code(response_code)
	var message := "请求失败（HTTP %d）" % response_code
	var parsed: Variant = JSON.parse_string(body_text) if not body_text.is_empty() else null
	if typeof(parsed) == TYPE_DICTIONARY:
		var source: Dictionary = parsed
		var nested: Variant = source.get("error", null)
		if typeof(nested) == TYPE_DICTIONARY:
			source = nested
		code = str(source.get("code", code))
		message = str(source.get("message", message))
	elif typeof(parsed) == TYPE_STRING and str(parsed).length() > 0:
		message = str(parsed)
	return {"code": code, "message": message}


func _http_error_code(response_code: int) -> String:
	match response_code:
		401:
			return "AUTH_REQUIRED"
		403:
			return "PROJECT_ACCESS_DENIED"
		404:
			return "NOT_FOUND"
		409:
			return "RESOURCE_LOCK_CONFLICT"
		429:
			return "RATE_LIMITED"
		-1:
			return ERROR_BACKEND_UNREACHABLE
		_:
			return "HTTP_%d" % response_code


func _empty_usage() -> Dictionary:
	return {
		"input_tokens": 0,
		"output_tokens": 0,
		"total_tokens": 0,
		"estimated_cost": 0.0,
	}


func _add_usage(usage: Dictionary) -> void:
	_usage_totals["input_tokens"] = int(_usage_totals["input_tokens"]) + int(
		usage.get("input_tokens", 0)
	)
	_usage_totals["output_tokens"] = int(_usage_totals["output_tokens"]) + int(
		usage.get("output_tokens", 0)
	)
	_usage_totals["total_tokens"] = int(_usage_totals["total_tokens"]) + int(
		usage.get("total_tokens", 0)
	)
	_usage_totals["estimated_cost"] = float(_usage_totals["estimated_cost"]) + float(
		usage.get("estimated_cost", 0.0)
	)


func _recalculate_usage() -> void:
	_usage_totals = _empty_usage()
	for message in _messages:
		_add_usage(ChatMessage.normalize_usage(message.get("usage", {})))


func _set_state(state: String, detail: String) -> void:
	if _chat_state == state and _state_detail == detail:
		return
	_chat_state = state
	_state_detail = detail
	state_changed.emit(state, detail)


func _clear_error() -> void:
	_last_error_code = ""
	_last_error_message = ""


func _emit_error(code: String, message: String) -> void:
	_last_error_code = code
	_last_error_message = message
	PluginLog.warn("chat_error", {"error_code": code, "message": message})
	error_raised.emit(code, message)


func _close_client() -> void:
	if _client != null:
		_client.close()
	_client = null
	_body_buffer = PackedByteArray()


func _close_control() -> void:
	if _control_client != null:
		_control_client.close()
	_control_client = null
	_control_operation = {}


func _safe_godot_version() -> String:
	if context == null or not context.has_method("godot_version"):
		return ""
	return str(context.call("godot_version"))


func _timestamp() -> String:
	return Time.get_datetime_string_from_unix_time(
		int(Time.get_unix_time_from_system())
	) + "Z"
