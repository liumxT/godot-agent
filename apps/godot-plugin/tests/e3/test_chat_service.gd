@tool
extends "res://tests/test_case.gd"
## E5-P3 聊天服务探针：真实 HTTPClient + SSE 流程。

const ChatService := preload("res://addons/godot_ai_agent/services/chat_service.gd")
const PluginContext := preload("res://addons/godot_ai_agent/core/plugin_context.gd")
const FakeHttpServer := preload("res://tests/e3/fakes/fake_http_server.gd")

const SSE_BODY := (
	"event: chat.started\n"
	+ "data: {\"type\":\"chat.started\",\"message_id\":\"msg_asst\","
	+ "\"payload\":{\"message_id\":\"msg_asst\"}}\n\n"
	+ "event: chat.delta\n"
	+ "data: {\"type\":\"chat.delta\",\"payload\":{\"delta\":\"你好\"}}\n\n"
	+ "event: chat.delta\n"
	+ "data: {\"type\":\"chat.delta\",\"payload\":{\"delta\":\"，世界\"}}\n\n"
	+ "event: chat.usage\n"
	+ "data: {\"type\":\"chat.usage\",\"payload\":{\"input_tokens\":10,"
	+ "\"output_tokens\":5,\"total_tokens\":15,\"estimated_cost\":0.0001}}\n\n"
	+ "event: chat.completed\n"
	+ "data: {\"type\":\"chat.completed\",\"payload\":{}}\n\n"
)


class FakeSession extends RefCounted:
	var connected := true
	var data := {"session_token": "gds_test", "project_id": "prj_test"}

	func is_session_connected() -> bool:
		return connected

	func session_data() -> Dictionary:
		return data.duplicate(true)


class FakeRegistry extends RefCounted:
	var session: Object = null

	func get_service(_name: String) -> Object:
		return session


func _init() -> void:
	suite_name = "p3_chat_service"


func test_send_without_connection_fails() -> void:
	var context := PluginContext.new(null, "0.1.0", "4.5.1")
	context.set_config("backend_url", "http://127.0.0.1:1")
	context.set_config("project_root", "D:/fake/project")
	context.set_config("project_name", "fake")
	var service = ChatService.new()
	assert_true(service.initialize(context))
	assert_true(service.start())

	var errors: Array = []
	service.error_raised.connect(func(code, _message): errors.append(code))
	assert_false(service.send_message("你好"))
	assert_eq(errors.size(), 1)
	assert_eq(str(errors[0]), "NOT_CONNECTED")
	assert_false(service.cancel_generation())
	assert_false(service.save_model_key("sk-test"))
	assert_eq(str(errors[1]), "NOT_CONNECTED")


## 模型 Key 通过 PUT /providers/credential 提交，且项目未登记时先登记。
func test_save_model_key_posts_credential() -> void:
	var server := FakeHttpServer.new()
	var port := server.start(0)
	assert_true(port > 0, "测试服务端启动失败")
	if port <= 0:
		return
	server.set_json_for(
		"POST", "/api/v1/projects", 201, "{\"project_id\":\"prj_test\"}"
	)
	server.set_json_for(
		"PUT",
		"/api/v1/providers/credential",
		200,
		"{\"provider_id\":\"mdp_test\",\"provider_name\":\"deepseek\","
		+ "\"credential_ref\":\"deepseek.api_key\",\"configured\":true}"
	)
	var service = _make_service(server)
	var saved: Array = []
	service.model_key_saved.connect(func(payload): saved.append(payload))

	assert_true(service.save_model_key("  sk-demo  "))
	assert_true(_pump(service, server, func(): return saved.size() > 0), "模型 Key 未保存")
	assert_eq(str(saved[0].get("provider_name", "")), "deepseek")
	var body := ""
	for request in server.requests:
		if str(request.get("path", "")) == "/api/v1/providers/credential":
			body = str(request.get("body", ""))
	assert_true(body.contains("\"api_key\":\"sk-demo\""), "请求体未携带 Key")

	service.stop("done")
	service.dispose()
	server.stop()


func test_refresh_sessions_and_stream_reply() -> void:
	var server := FakeHttpServer.new()
	var port := server.start(0)
	assert_true(port > 0, "测试服务端启动失败")
	if port <= 0:
		return
	server.set_json_for("POST", "/api/v1/projects", 201, "{\"project_id\":\"prj_test\"}")
	server.set_json(
		"/api/v1/chat/sessions",
		200,
		"{\"items\":[{\"session_id\":\"ses_test\",\"project_id\":\"prj_test\","
		+ "\"model\":\"deepseek-chat\"}],\"total\":1}"
	)
	server.set_json(
		"/api/v1/chat/sessions/ses_test/messages",
		200,
		"{\"items\":[{\"message_id\":\"msg_old\",\"session_id\":\"ses_test\","
		+ "\"role\":\"user\",\"content\":\"旧消息\",\"status\":\"COMPLETED\","
		+ "\"usage\":{}}],\"total\":1}"
	)
	server.set_json_for(
		"POST", "/api/v1/chat/sessions/ses_test/messages", 200, SSE_BODY
	)

	var session := FakeSession.new()
	var registry := FakeRegistry.new()
	registry.session = session
	var context := PluginContext.new(null, "0.1.0", "4.5.1")
	context.set_config("backend_url", "http://127.0.0.1:%d" % port)
	context.set_config("project_root", "D:/fake/project")
	context.set_config("project_name", "fake")
	context.set_config("service_registry", registry)

	var service = ChatService.new()
	assert_true(service.initialize(context))
	assert_true(service.start())

	var deltas: Array = []
	var completed: Array = []
	var sessions_seen: Array = []
	service.stream_delta.connect(func(delta): deltas.append(str(delta)))
	service.stream_completed.connect(func(message): completed.append(message))
	service.sessions_loaded.connect(func(items): sessions_seen.append(items.size()))

	assert_true(service.refresh_sessions())
	assert_true(
		_pump(service, server, func(): return service.is_ready() and service.messages().size() == 1),
		"历史未同步完成"
	)
	assert_eq(sessions_seen.size(), 1)
	assert_eq(int(sessions_seen[0]), 1)
	assert_eq(str(service.current_session().get("session_id", "")), "ses_test")
	assert_eq(str(service.current_session().get("model", "")), "deepseek-chat")

	assert_true(service.send_message("新问题"))
	assert_true(_pump(service, server, func(): return completed.size() > 0), "流式回复未完成")
	assert_eq("".join(deltas), "你好，世界")
	assert_eq(service.messages().size(), 3)
	var usage: Dictionary = service.usage_summary()
	assert_eq(int(usage.get("total_tokens", 0)), 15)
	assert_true(float(usage.get("estimated_cost", 0.0)) > 0.0)
	assert_eq(str(service.messages()[2].get("content", "")), "你好，世界")

	service.clear_messages()
	assert_eq(service.messages().size(), 0)

	service.stop("done")
	service.dispose()
	server.stop()


## 切换会话后必须更新当前 session_id，并把新会话历史加载到面板。
func test_switch_session_updates_current_and_history() -> void:
	var server := FakeHttpServer.new()
	var port := server.start(0)
	assert_true(port > 0, "测试服务端启动失败")
	if port <= 0:
		return
	server.set_json_for("POST", "/api/v1/projects", 201, "{\"project_id\":\"prj_test\"}")
	server.set_json(
		"/api/v1/chat/sessions",
		200,
		"{\"items\":[{\"session_id\":\"ses_a\",\"project_id\":\"prj_test\"},"
		+ "{\"session_id\":\"ses_b\",\"project_id\":\"prj_test\"}],\"total\":2}"
	)
	server.set_json(
		"/api/v1/chat/sessions/ses_a/messages",
		200,
		"{\"session_id\":\"ses_a\",\"items\":[],\"total\":0}"
	)
	server.set_json(
		"/api/v1/chat/sessions/ses_b/messages",
		200,
		"{\"session_id\":\"ses_b\",\"items\":[{\"message_id\":\"msg_b\","
		+ "\"session_id\":\"ses_b\",\"role\":\"user\",\"content\":\"B 的历史\","
		+ "\"status\":\"COMPLETED\",\"usage\":{}}],\"total\":1}"
	)
	var service = _make_service(server)
	assert_true(service.refresh_sessions())
	assert_true(_pump(service, server, func(): return service.is_ready()), "初始会话未就绪")

	assert_true(service.switch_session("ses_b"))
	assert_true(
		_pump(service, server, func(): return service.messages().size() == 1),
		"切换后历史未加载"
	)
	assert_eq(str(service.current_session().get("session_id", "")), "ses_b")
	assert_true(str(service.messages()[0].get("content", "")).contains("B 的历史"))

	service.stop("done")
	service.dispose()
	server.stop()


## 删除当前会话后应回退到剩余会话，并向后端发送 DELETE。
func test_delete_current_session_switches_to_next() -> void:
	var server := FakeHttpServer.new()
	var port := server.start(0)
	assert_true(port > 0, "测试服务端启动失败")
	if port <= 0:
		return
	server.set_json_for("POST", "/api/v1/projects", 201, "{\"project_id\":\"prj_test\"}")
	server.set_json(
		"/api/v1/chat/sessions",
		200,
		"{\"items\":[{\"session_id\":\"ses_a\",\"project_id\":\"prj_test\"},"
		+ "{\"session_id\":\"ses_b\",\"project_id\":\"prj_test\"}],\"total\":2}"
	)
	server.set_json(
		"/api/v1/chat/sessions/ses_a/messages",
		200,
		"{\"session_id\":\"ses_a\",\"items\":[],\"total\":0}"
	)
	server.set_json(
		"/api/v1/chat/sessions/ses_b/messages",
		200,
		"{\"session_id\":\"ses_b\",\"items\":[],\"total\":0}"
	)
	server.set_json_for(
		"DELETE",
		"/api/v1/chat/sessions/ses_a",
		200,
		"{\"session_id\":\"ses_a\",\"deleted\":true}"
	)
	var service = _make_service(server)
	assert_true(service.refresh_sessions())
	assert_true(_pump(service, server, func(): return service.is_ready()), "初始会话未就绪")
	assert_eq(str(service.current_session().get("session_id", "")), "ses_a")

	assert_true(service.delete_session())
	assert_true(
		_pump(
			service,
			server,
			func(): return service.is_ready() and service.sessions().size() == 1
		),
		"删除后未切换到剩余会话"
	)
	assert_eq(str(service.current_session().get("session_id", "")), "ses_b")
	var deleted_path := ""
	for request in server.requests:
		if str(request.get("method", "")) == "DELETE":
			deleted_path = str(request.get("path", ""))
	assert_eq(deleted_path, "/api/v1/chat/sessions/ses_a")

	service.stop("done")
	service.dispose()
	server.stop()


const AGENT_SSE_BODY := (
	"event: chat.started\n"
	+ "data: {\"type\":\"chat.started\",\"message_id\":\"msg_agent\","
	+ "\"payload\":{\"message_id\":\"msg_agent\"}}\n\n"
	+ "event: chat.tool_call\n"
	+ "data: {\"type\":\"chat.tool_call\",\"payload\":{\"phase\":\"started\","
	+ "\"tool_id\":\"tol_1\",\"tool_name\":\"file.write\"}}\n\n"
	+ "event: chat.approval_required\n"
	+ "data: {\"type\":\"chat.approval_required\",\"payload\":{\"approval_id\":\"apr_1\","
	+ "\"kind\":\"changeset\",\"tool_name\":\"file.write\",\"risk_level\":\"R2\","
	+ "\"target_path\":\"res://scripts/demo.gd\",\"diff_preview\":\"+extends Node\","
	+ "\"sensitive\":false,\"default_decision\":\"APPROVE_ONCE\"}}\n\n"
	+ "event: chat.tool_call\n"
	+ "data: {\"type\":\"chat.tool_call\",\"payload\":{\"phase\":\"completed\","
	+ "\"tool_id\":\"tol_1\",\"tool_name\":\"file.write\"}}\n\n"
	+ "event: chat.completed\n"
	+ "data: {\"type\":\"chat.completed\",\"payload\":{\"content\":\"已改写 demo.gd\"}}\n\n"
)


func _make_service(server: Object) -> Object:
	var session := FakeSession.new()
	var registry := FakeRegistry.new()
	registry.session = session
	var context := PluginContext.new(null, "0.1.0", "4.5.1")
	context.set_config("backend_url", "http://127.0.0.1:%d" % int(server.port))
	context.set_config("project_root", "D:/fake/project")
	context.set_config("project_name", "fake")
	context.set_config("service_registry", registry)
	var service = ChatService.new()
	assert_true(service.initialize(context))
	assert_true(service.start())
	return service


func _bind_existing_session(server: Object, service: Object) -> void:
	server.set_json_for("POST", "/api/v1/projects", 201, "{\"project_id\":\"prj_test\"}")
	server.set_json(
		"/api/v1/chat/sessions",
		200,
		"{\"items\":[{\"session_id\":\"ses_test\",\"project_id\":\"prj_test\"}],\"total\":1}"
	)
	server.set_json(
		"/api/v1/chat/sessions/ses_test/messages",
		200,
		"{\"items\":[],\"total\":0}"
	)
	assert_true(service.refresh_sessions())
	assert_true(_pump(service, server, func(): return service.is_ready()), "会话未就绪")


func test_agent_stream_emits_tool_and_approval() -> void:
	var server := FakeHttpServer.new()
	var port := server.start(0)
	assert_true(port > 0, "测试服务端启动失败")
	if port <= 0:
		return
	server.set_json_for("POST", "/api/v1/chat/sessions/ses_test/messages", 200, AGENT_SSE_BODY)
	var service = _make_service(server)
	_bind_existing_session(server, service)

	var tool_events: Array = []
	var approvals: Array = []
	var completed: Array = []
	service.stream_tool_call.connect(func(payload): tool_events.append(payload))
	service.approval_required.connect(func(payload): approvals.append(payload))
	service.stream_completed.connect(func(message): completed.append(message))

	assert_true(service.send_message("把 demo.gd 改成打印 Hello", {"max_tokens": 1000}))
	assert_true(_pump(service, server, func(): return completed.size() > 0), "Agent 流未完成")
	assert_eq(tool_events.size(), 2)
	assert_eq(str(tool_events[0].get("phase", "")), "started")
	assert_eq(str(tool_events[1].get("phase", "")), "completed")
	assert_eq(approvals.size(), 1)
	assert_eq(str(approvals[0].get("target_path", "")), "res://scripts/demo.gd")
	assert_eq(str(approvals[0].get("diff_preview", "")), "+extends Node")
	assert_eq(str(completed[0].get("content", "")), "已改写 demo.gd")
	var last_body := str(server.requests[server.requests.size() - 1].get("body", ""))
	assert_true(last_body.contains("\"agent\":true"), "Agent 请求未携带 agent 标记")
	assert_true(last_body.contains("\"max_tokens\":1000"), "预算未随请求发送")

	service.dispose()
	server.stop()


## Agent 模式完成事件同时包含执行轨迹与最终结论时，优先把结论作为回复展示。
func test_completed_prefers_agent_summary() -> void:
	var service = ChatService.new()
	var completed: Array = []
	service.stream_completed.connect(func(message): completed.append(message))
	service.call("_dispatch_event", {
		"type": "chat.completed",
		"payload": {
			"content": "→ 调用工具 file.write\n已改写 demo.gd",
			"summary": "已改写 demo.gd",
		},
	})
	assert_eq(completed.size(), 1)
	assert_eq(str(completed[0].get("content", "")), "已改写 demo.gd")
	service.free()


func test_approval_decision_and_resume_requests() -> void:
	var server := FakeHttpServer.new()
	var port := server.start(0)
	assert_true(port > 0, "测试服务端启动失败")
	if port <= 0:
		return
	var service = _make_service(server)
	_bind_existing_session(server, service)
	server.set_json_for(
		"POST",
		"/api/v1/chat/sessions/ses_test/approvals/apr_1",
		200,
		"{\"approval_id\":\"apr_1\",\"decision\":\"APPROVE_ONCE\",\"status\":\"APPROVED\"}"
	)
	server.set_json_for(
		"POST",
		"/api/v1/chat/sessions/ses_test/resume",
		200,
		"{\"session_id\":\"ses_test\",\"resumed\":true,\"instance_id\":\"ins_1\"}"
	)

	var decisions: Array = []
	var resumed: Array = []
	service.approval_decision_sent.connect(
		func(approval_id, decision): decisions.append([approval_id, decision])
	)
	service.resume_completed.connect(func(result): resumed.append(result))

	assert_true(service.decide_approval("apr_1", "APPROVE_ONCE"))
	assert_true(_pump(service, server, func(): return decisions.size() > 0), "审批请求未完成")
	assert_eq(str(decisions[0][0]), "apr_1")
	assert_eq(str(decisions[0][1]), "APPROVE_ONCE")
	var approval_request: Dictionary = server.requests[server.requests.size() - 1]
	assert_eq(str(approval_request.get("method", "")), "POST")
	assert_true(str(approval_request.get("path", "")).contains("/approvals/apr_1"))
	assert_true(str(approval_request.get("body", "")).contains("APPROVE_ONCE"))

	assert_true(service.resume_generation())
	assert_true(_pump(service, server, func(): return resumed.size() > 0), "恢复请求未完成")
	assert_true(bool(resumed[0].get("resumed", false)))

	service.dispose()
	server.stop()


func _pump(service: Object, server: Object, predicate: Callable, timeout_ms: int = 4000) -> bool:
	var started := Time.get_ticks_msec()
	while Time.get_ticks_msec() - started < timeout_ms:
		server.poll()
		service.tick(0.016)
		if bool(predicate.call()):
			return true
		OS.delay_msec(2)
	return false
