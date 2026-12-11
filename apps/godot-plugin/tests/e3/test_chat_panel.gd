@tool
extends "res://tests/test_case.gd"
## E5-P3 聊天面板探针。

const ChatPanel := preload("res://addons/godot_ai_agent/ui/chat_panel.gd")


func _init() -> void:
	suite_name = "p3_chat_panel"


func test_initial_state() -> void:
	var panel = ChatPanel.new()
	assert_eq(str(panel.name), "AI 助手")
	assert_eq(panel.message_count(), 0)
	assert_false(panel.is_send_enabled(), "未连接时发送禁用")
	assert_false(panel.is_stop_enabled(), "未生成时停止禁用")
	assert_true(panel.hint_text().contains("未连接"))
	panel.free()


func test_send_and_stop_signals() -> void:
	var panel = ChatPanel.new()
	var sent: Array = []
	var stops: Array = []
	panel.send_requested.connect(func(text): sent.append(text))
	panel.stop_requested.connect(func(): stops.append("stop"))
	panel.set_input_enabled(true)
	panel.set_input_text("帮我加一个玩家节点")
	assert_true(panel.is_send_enabled())
	panel.press_send()
	assert_eq(sent.size(), 1)
	assert_eq(str(sent[0]), "帮我加一个玩家节点")

	panel.set_streaming(true)
	assert_false(panel.is_send_enabled())
	assert_true(panel.is_stop_enabled())
	panel.press_stop()
	assert_eq(stops.size(), 1)
	panel.free()


## 模型 Key 行：未连接时禁用，非空才提交，密钥输入为密码模式。
func test_model_key_row_submits() -> void:
	var panel = ChatPanel.new()
	var keys: Array = []
	panel.model_key_submitted.connect(func(key): keys.append(key))
	assert_true(panel.model_key_secret())
	assert_false(panel.is_model_key_enabled(), "未连接时保存禁用")

	panel.set_input_enabled(true)
	assert_true(panel.is_model_key_enabled())
	panel.set_model_key_text("   ")
	panel.press_save_model_key()
	assert_eq(keys.size(), 0)
	assert_true(panel.model_key_status_text().contains("请输入"))

	panel.set_model_key_text("  sk-demo  ")
	panel.press_save_model_key()
	assert_eq(keys.size(), 1)
	assert_eq(str(keys[0]), "sk-demo")

	panel.set_model_key_status("已保存")
	panel.clear_model_key_input()
	assert_eq(panel.get_model_key_text(), "")
	assert_eq(panel.model_key_status_text(), "已保存")
	panel.free()


func test_stream_rendering() -> void:
	var panel = ChatPanel.new()
	panel.begin_stream("m1")
	panel.append_delta("你")
	panel.append_delta("好")
	assert_eq(panel.last_message_role(), "assistant")
	assert_eq(panel.last_message_text(), "你好")
	panel.finish_stream("已完成")
	assert_eq(panel.message_count(), 1)
	panel.free()


## Agent 模式不发送增量 delta，完成事件一次性携带完整回复；
## 气泡为空时必须补齐内容，否则用户只看到工具调用轨迹。
func test_finish_stream_renders_completed_content() -> void:
	var panel = ChatPanel.new()
	panel.begin_stream("m1")
	panel.finish_stream("本轮已结束", "已创建 res://scripts/player.gd")
	assert_eq(panel.message_count(), 1)
	assert_eq(panel.last_message_text(), "已创建 res://scripts/player.gd")

	panel.begin_stream("m2")
	panel.append_delta("流式内容")
	panel.finish_stream("本轮已结束", "不应覆盖")
	assert_eq(panel.last_message_text(), "流式内容")

	panel.finish_stream("本轮已结束", "补建气泡")
	assert_eq(panel.message_count(), 3)
	assert_eq(panel.last_message_text(), "补建气泡")
	panel.free()


## 工具轨迹折叠在正文上方且默认收起，避免压在最终回答下面。
func test_execution_process_is_folded_above_body() -> void:
	var panel = ChatPanel.new()
	panel.begin_stream("m1")
	panel.append_status_line("→ 调用工具 file.list")
	panel.append_status_line("✓ file.list 完成")
	assert_eq(panel.process_step_count(), 2)
	assert_false(panel.is_process_expanded(), "执行过程默认收起")
	assert_true(panel.process_is_before_body(), "执行过程位于正文上方")
	panel.finish_stream("本轮已结束", "最终回答")
	assert_eq(panel.last_message_text(), "最终回答")
	panel.free()


func test_history_render_and_info() -> void:
	var panel = ChatPanel.new()
	panel.append_message("user", "你好")
	panel.append_message("assistant", "有什么可以帮你？")
	assert_eq(panel.message_count(), 2)
	assert_eq(panel.last_message_role(), "assistant")
	panel.clear_messages()
	assert_eq(panel.message_count(), 0)
	panel.set_status("就绪")
	panel.set_usage("15 tokens · 费用 0.0001")
	assert_eq(panel.status_text(), "就绪")
	assert_true(panel.usage_text().contains("15 tokens"))
	panel.free()


func test_budget_send_emits_agent_request() -> void:
	var panel = ChatPanel.new()
	var agent_requests: Array = []
	var plain: Array = []
	panel.agent_requested.connect(func(text, budget): agent_requests.append([text, budget]))
	panel.send_requested.connect(func(text): plain.append(text))
	panel.set_input_enabled(true)
	panel.set_input_text("改一下脚本")
	panel.set_budget_text("2000")
	panel.press_send()
	assert_eq(plain.size(), 0)
	assert_eq(agent_requests.size(), 1)
	assert_eq(str(agent_requests[0][0]), "改一下脚本")
	assert_eq(int((agent_requests[0][1] as Dictionary).get("max_tokens", 0)), 2000)

	panel.set_budget_text("")
	panel.set_input_text("普通聊天")
	panel.press_send()
	assert_eq(plain.size(), 1)
	panel.free()


func test_approval_panel_flow() -> void:
	var panel = ChatPanel.new()
	var decisions: Array = []
	panel.approval_decided.connect(func(id, decision): decisions.append([id, decision]))
	assert_false(panel.has_pending_approval())

	panel.show_approval({
		"approval_id": "apr_1",
		"tool_name": "file.write",
		"risk_level": "R2",
		"target_path": "res://scripts/demo.gd",
		"summary": "写入 demo.gd",
		"diff_preview": "+extends Node\n",
		"sensitive": false,
	})
	assert_true(panel.has_pending_approval())
	assert_true(panel.is_approval_visible())
	assert_eq(panel.approval_default_decision(), "APPROVE_ONCE")
	assert_true(panel.approval_diff_text().contains("+extends Node"))
	panel.choose_approval("APPROVE_ONCE")
	assert_false(panel.has_pending_approval())
	assert_eq(decisions.size(), 1)
	assert_eq(str(decisions[0][0]), "apr_1")
	assert_eq(str(decisions[0][1]), "APPROVE_ONCE")

	panel.show_approval({
		"approval_id": "apr_2",
		"tool_name": "file.write",
		"target_path": "res://secrets.env",
		"sensitive": true,
		"diff_preview": "SECRET=1",
	})
	assert_true(panel.approval_default_decision() == "REJECT", "敏感文件默认拒绝")
	assert_true(panel.approval_meta_text().contains("敏感"))
	assert_true(panel.approval_diff_text().contains("敏感"), "敏感文件不展示 diff")
	panel.choose_approval("REJECT")
	assert_eq(decisions.size(), 2)
	assert_eq(str(decisions[1][1]), "REJECT")
	panel.free()


func test_session_picker_emits_switch() -> void:
	var panel = ChatPanel.new()
	var switches: Array = []
	panel.switch_session_requested.connect(func(session_id): switches.append(session_id))
	panel.set_sessions([
		{"session_id": "ses_a", "title": "会话 A"},
		{"session_id": "ses_b", "title": ""},
	], "ses_b")
	assert_eq(panel.session_count(), 2)
	panel.select_session_at(0)
	assert_eq(switches.size(), 1)
	assert_eq(str(switches[0]), "ses_a")
	panel.free()


func test_session_picker_null_title_falls_back_to_id() -> void:
	var panel = ChatPanel.new()
	panel.set_sessions([
		{"session_id": "ses_null_title", "title": null},
	], "ses_null_title")
	assert_eq(panel.session_count(), 1)
	var label := panel.session_label_at(0)
	assert_false(label.contains("<null>"), "null 标题不应显示为 <null>")
	assert_true(label.contains("ses_null"), "无标题会话应回退到会话 ID 前缀")
	panel.free()


func test_session_delete_emits_selected_id() -> void:
	var panel = ChatPanel.new()
	var deleted: Array = []
	panel.delete_session_requested.connect(func(session_id): deleted.append(session_id))
	panel.set_sessions([
		{"session_id": "ses_a", "title": "会话 A"},
		{"session_id": "ses_b", "title": "会话 B"},
	], "ses_b")
	assert_eq(panel.selected_session_id(), "ses_b")
	panel.press_delete_session()
	assert_eq(deleted.size(), 1)
	assert_eq(str(deleted[0]), "ses_b")
	panel.free()
