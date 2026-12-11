@tool
extends PanelContainer
## 聊天面板（E5-P3）。
##
## 只负责展示与发出用户意图，不直接访问网络；所有请求由 chat_service 处理。
## 面板在 `_init()` 中设置控件名，Godot 会把它作为 Dock 标签标题。

signal send_requested(text: String)
signal agent_requested(text: String, budget: Dictionary)
signal approval_decided(approval_id: String, decision: String)
signal stop_requested
signal clear_requested
signal new_session_requested
signal switch_session_requested(session_id: String)
signal delete_session_requested(session_id: String)
signal model_key_submitted(api_key: String)

const ChatMessage := preload("res://addons/godot_ai_agent/models/chat_message.gd")

const DECISION_APPROVE_ONCE := "APPROVE_ONCE"
const DECISION_APPROVE_SESSION := "APPROVE_SESSION"
const DECISION_REJECT := "REJECT"
const APPROVAL_OPTIONS := [
	DECISION_APPROVE_ONCE, DECISION_APPROVE_SESSION, DECISION_REJECT,
]

var _scroll: ScrollContainer
var _messages_box: VBoxContainer
var _input: TextEdit
var _send_button: Button
var _stop_button: Button
var _clear_button: Button
var _new_button: Button
var _model_label: Label
var _status_label: Label
var _usage_label: Label
var _session_label: Label
var _session_picker: OptionButton
var _session_ids: Array = []
var _delete_button: Button
var _delete_confirm: ConfirmationDialog
var _pending_delete_session_id := ""
var _model_key_input: LineEdit
var _save_key_button: Button
var _model_key_status: Label
var _hint_label: Label

var _budget_input: LineEdit
var _approval_panel: PanelContainer
var _approval_title: Label
var _approval_meta: Label
var _approval_diff: TextEdit
var _approval_allow_once: Button
var _approval_allow_session: Button
var _approval_reject: Button
var _approval_window: Window
var _approval_window_title: Label
var _approval_window_meta: Label
var _approval_window_diff: TextEdit
var _pending_approval: Dictionary = {}
var _approval_default_decision := DECISION_APPROVE_ONCE

var _active_body: Label = null
var _active_status: Label = null
var _process_wrapper: VBoxContainer = null
var _process_toggle: Button = null
var _process_lines: VBoxContainer = null
var _process_steps := 0
var _message_roles: Array = []
var _message_bodies: Array = []
var _streaming := false
var _input_enabled := false
var _ui_built := false


func _init() -> void:
	# 必须在加入 Dock 之前设置名称，否则标签可能为空
	name = "AI 助手"
	_ensure_ui()


func _ready() -> void:
	_ensure_ui()


func _ensure_ui() -> void:
	if _ui_built:
		return
	_ui_built = true
	custom_minimum_size = Vector2(340, 0)

	var margin := MarginContainer.new()
	for side in ["left", "right", "top", "bottom"]:
		margin.add_theme_constant_override("margin_%s" % side, 8)
	add_child(margin)

	var box := VBoxContainer.new()
	box.add_theme_constant_override("separation", 6)
	margin.add_child(box)

	var header := HBoxContainer.new()
	var title := Label.new()
	title.text = "AI 助手"
	title.add_theme_font_size_override("font_size", 15)
	header.add_child(title)
	var spacer := Control.new()
	spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	header.add_child(spacer)
	_model_label = Label.new()
	_model_label.text = "-"
	_model_label.modulate = Color(1, 1, 1, 0.6)
	header.add_child(_model_label)
	box.add_child(header)

	_status_label = _add_info_row(box, "状态")
	_session_label = _add_info_row(box, "会话")
	_usage_label = _add_info_row(box, "用量")

	var switch_row := HBoxContainer.new()
	var switch_caption := Label.new()
	switch_caption.text = "切换"
	switch_caption.custom_minimum_size = Vector2(40, 0)
	switch_caption.modulate = Color(1, 1, 1, 0.55)
	_session_picker = OptionButton.new()
	_session_picker.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_session_picker.item_selected.connect(_on_session_selected)
	switch_row.add_child(switch_caption)
	switch_row.add_child(_session_picker)
	_delete_button = Button.new()
	_delete_button.text = "删除"
	_delete_button.tooltip_text = "删除当前选中的会话"
	_delete_button.pressed.connect(_on_delete_session_pressed)
	switch_row.add_child(_delete_button)
	box.add_child(switch_row)

	_delete_confirm = ConfirmationDialog.new()
	_delete_confirm.title = "删除会话"
	_delete_confirm.dialog_text = "删除后将无法恢复，确定删除这个会话吗？"
	_delete_confirm.confirmed.connect(_confirm_delete_session)
	add_child(_delete_confirm)

	var key_row := HBoxContainer.new()
	var key_caption := Label.new()
	key_caption.text = "模型 Key"
	key_caption.custom_minimum_size = Vector2(56, 0)
	key_caption.modulate = Color(1, 1, 1, 0.55)
	_model_key_input = LineEdit.new()
	_model_key_input.secret = true
	_model_key_input.placeholder_text = "sk-...（回车保存）"
	_model_key_input.tooltip_text = "保存后立即生效，无需重启后端；输入框不会回显明文。"
	_model_key_input.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_model_key_input.text_submitted.connect(func(_text): _submit_model_key())
	key_row.add_child(key_caption)
	key_row.add_child(_model_key_input)
	_save_key_button = _add_action(key_row, "保存", _submit_model_key)
	box.add_child(key_row)

	_model_key_status = Label.new()
	_model_key_status.text = ""
	_model_key_status.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_model_key_status.modulate = Color(1, 1, 1, 0.55)
	_model_key_status.add_theme_font_size_override("font_size", 11)
	box.add_child(_model_key_status)

	var budget_row := HBoxContainer.new()
	var budget_caption := Label.new()
	budget_caption.text = "预算"
	budget_caption.custom_minimum_size = Vector2(40, 0)
	budget_caption.modulate = Color(1, 1, 1, 0.55)
	_budget_input = LineEdit.new()
	_budget_input.placeholder_text = "本轮 Token 上限（填写后发送将触发 Agent）"
	_budget_input.tooltip_text = "Agent 执行前必须确认额度上限；留空则按普通聊天发送。"
	_budget_input.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_budget_input.text_submitted.connect(func(_text): press_send())
	budget_row.add_child(budget_caption)
	budget_row.add_child(_budget_input)
	box.add_child(budget_row)
	box.add_child(HSeparator.new())

	_scroll = ScrollContainer.new()
	_scroll.size_flags_vertical = Control.SIZE_EXPAND_FILL
	_scroll.horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	_scroll.custom_minimum_size = Vector2(0, 160)
	box.add_child(_scroll)

	_messages_box = VBoxContainer.new()
	_messages_box.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_messages_box.add_theme_constant_override("separation", 6)
	_scroll.add_child(_messages_box)

	_build_approval_panel(box)
	_build_approval_dialog()

	_input = TextEdit.new()
	_input.custom_minimum_size = Vector2(0, 72)
	_input.placeholder_text = "描述你希望 AI 完成的任务…"
	_input.wrap_mode = TextEdit.LINE_WRAPPING_BOUNDARY
	box.add_child(_input)

	_hint_label = Label.new()
	_hint_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_hint_label.modulate = Color(1, 0.85, 0.4)
	box.add_child(_hint_label)

	var actions := HBoxContainer.new()
	_send_button = _add_action(actions, "发送", _on_send_pressed)
	_stop_button = _add_action(actions, "停止", _on_stop_pressed)
	_clear_button = _add_action(actions, "清空", _on_clear_pressed)
	_new_button = _add_action(actions, "新会话", _on_new_session_pressed)
	box.add_child(actions)

	_input_enabled = false
	_streaming = false
	_refresh_actions()
	set_hint("未连接后端，请先在连接面板完成连接")


func _add_info_row(parent: VBoxContainer, caption: String) -> Label:
	var row := HBoxContainer.new()
	var name_label := Label.new()
	name_label.text = caption
	name_label.custom_minimum_size = Vector2(40, 0)
	name_label.modulate = Color(1, 1, 1, 0.55)
	var value_label := Label.new()
	value_label.text = "-"
	value_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	value_label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	value_label.add_theme_font_size_override("font_size", 12)
	row.add_child(name_label)
	row.add_child(value_label)
	parent.add_child(row)
	return value_label


func _add_action(parent: HBoxContainer, text: String, handler: Callable) -> Button:
	var button := Button.new()
	button.text = text
	button.pressed.connect(handler)
	parent.add_child(button)
	return button


## 审批面板：展示工具名、风险、目标路径与 diff 预览；敏感文件默认拒绝。
func _build_approval_panel(parent: VBoxContainer) -> void:
	_approval_panel = PanelContainer.new()
	_approval_panel.visible = false

	var margin := MarginContainer.new()
	for side in ["left", "right", "top", "bottom"]:
		margin.add_theme_constant_override("margin_%s" % side, 6)
	_approval_panel.add_child(margin)

	var column := VBoxContainer.new()
	column.add_theme_constant_override("separation", 4)
	margin.add_child(column)

	_approval_title = Label.new()
	_approval_title.text = "需要你确认本次改动"
	_approval_title.add_theme_font_size_override("font_size", 13)
	column.add_child(_approval_title)

	_approval_meta = Label.new()
	_approval_meta.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_approval_meta.add_theme_font_size_override("font_size", 11)
	column.add_child(_approval_meta)

	_approval_diff = TextEdit.new()
	_approval_diff.editable = false
	_approval_diff.custom_minimum_size = Vector2(0, 110)
	_approval_diff.wrap_mode = TextEdit.LINE_WRAPPING_BOUNDARY
	_approval_diff.add_theme_font_size_override("font_size", 11)
	column.add_child(_approval_diff)

	var actions := HBoxContainer.new()
	_approval_allow_once = _add_action(actions, "允许一次", func(): choose_approval(DECISION_APPROVE_ONCE))
	_approval_allow_session = _add_action(
		actions, "允许本会话", func(): choose_approval(DECISION_APPROVE_SESSION)
	)
	_approval_reject = _add_action(actions, "拒绝", func(): choose_approval(DECISION_REJECT))
	column.add_child(actions)

	parent.add_child(_approval_panel)


## 审批弹窗：置顶显示，避免审批请求藏在面板底部被忽略。
func _build_approval_dialog() -> void:
	_approval_window = Window.new()
	_approval_window.title = "需要你确认本次改动"
	_approval_window.size = Vector2i(560, 360)
	_approval_window.visible = false
	_approval_window.close_requested.connect(
		func():
			choose_approval(DECISION_REJECT)
			if is_instance_valid(_approval_window):
				_approval_window.hide()
	)

	var margin := MarginContainer.new()
	margin.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	for side in ["left", "right", "top", "bottom"]:
		margin.add_theme_constant_override("margin_%s" % side, 12)
	_approval_window.add_child(margin)

	var column := VBoxContainer.new()
	column.add_theme_constant_override("separation", 6)
	margin.add_child(column)

	_approval_window_title = Label.new()
	_approval_window_title.add_theme_font_size_override("font_size", 14)
	column.add_child(_approval_window_title)

	_approval_window_meta = Label.new()
	_approval_window_meta.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_approval_window_meta.add_theme_font_size_override("font_size", 12)
	column.add_child(_approval_window_meta)

	_approval_window_diff = TextEdit.new()
	_approval_window_diff.editable = false
	_approval_window_diff.size_flags_vertical = Control.SIZE_EXPAND_FILL
	_approval_window_diff.custom_minimum_size = Vector2(0, 150)
	_approval_window_diff.wrap_mode = TextEdit.LINE_WRAPPING_BOUNDARY
	_approval_window_diff.add_theme_font_size_override("font_size", 11)
	column.add_child(_approval_window_diff)

	var actions := HBoxContainer.new()
	actions.add_child(_dialog_action("允许一次", DECISION_APPROVE_ONCE))
	actions.add_child(_dialog_action("允许本会话", DECISION_APPROVE_SESSION))
	actions.add_child(_dialog_action("拒绝", DECISION_REJECT))
	column.add_child(actions)

	add_child(_approval_window)


func _dialog_action(text: String, decision: String) -> Button:
	var button := Button.new()
	button.text = text
	button.pressed.connect(func(): choose_approval(decision))
	return button


# --- 消息渲染 ---


## 追加一条消息气泡，返回正文 Label。
func append_message(role: String, content: String) -> Label:
	var wrapper := PanelContainer.new()
	var margin := MarginContainer.new()
	for side in ["left", "right", "top", "bottom"]:
		margin.add_theme_constant_override("margin_%s" % side, 6)
	wrapper.add_child(margin)

	var column := VBoxContainer.new()
	column.add_theme_constant_override("separation", 2)
	margin.add_child(column)

	var caption := Label.new()
	caption.text = ChatMessage.role_label(role)
	caption.add_theme_font_size_override("font_size", 11)
	caption.modulate = Color(0.65, 0.85, 1.0) if role == ChatMessage.ROLE_USER \
		else Color(0.75, 0.95, 0.75)
	column.add_child(caption)

	var body := Label.new()
	body.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	body.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	body.text = content
	column.add_child(body)

	_messages_box.add_child(wrapper)
	_message_roles.append(role)
	_message_bodies.append(body)
	_scroll_to_bottom()
	return body


## 开始一条助手流式气泡。
func begin_stream(_message_id: String = "") -> void:
	# 执行过程折叠区放在正文上方，默认收起，避免工具轨迹压在最终回答下面。
	_process_wrapper = VBoxContainer.new()
	_process_wrapper.add_theme_constant_override("separation", 2)
	_messages_box.add_child(_process_wrapper)

	_process_toggle = Button.new()
	_process_toggle.flat = true
	_process_toggle.toggle_mode = true
	_process_toggle.alignment = HORIZONTAL_ALIGNMENT_LEFT
	_process_toggle.add_theme_font_size_override("font_size", 11)
	_process_toggle.modulate = Color(1, 1, 1, 0.62)
	_process_toggle.toggled.connect(_on_process_toggled)
	_process_wrapper.add_child(_process_toggle)

	_process_lines = VBoxContainer.new()
	_process_lines.add_theme_constant_override("separation", 1)
	_process_lines.visible = false
	_process_wrapper.add_child(_process_lines)
	_process_steps = 0
	_update_process_toggle()

	_active_body = append_message(ChatMessage.ROLE_ASSISTANT, "")
	_active_status = Label.new()
	_active_status.text = "生成中…"
	_active_status.add_theme_font_size_override("font_size", 11)
	_active_status.modulate = Color(1, 1, 1, 0.6)
	_messages_box.add_child(_active_status)
	_scroll_to_bottom()


func append_delta(delta: String) -> void:
	if _active_body == null and _active_status == null:
		begin_stream()
	if _active_body != null:
		_active_body.text += delta
		_scroll_to_bottom()


## 结束当前流式气泡；status_text 显示在气泡下方。
## Agent 模式不会逐字下发 delta，完整回复随 chat.completed 一次性返回，
## 因此在气泡正文为空时用 final_content 补齐，避免用户只看到工具调用轨迹。
func finish_stream(status_text: String = "已完成", final_content: String = "") -> void:
	var has_content := not final_content.strip_edges().is_empty()
	if _active_body != null:
		if _active_body.text.strip_edges().is_empty() and has_content:
			_active_body.text = final_content
	elif has_content:
		append_message(ChatMessage.ROLE_ASSISTANT, final_content)
	# 本轮没有任何工具调用时，不残留空的「执行过程」折叠区。
	if _process_wrapper != null and is_instance_valid(_process_wrapper):
		if _process_steps == 0:
			_process_wrapper.free()
		else:
			_update_process_toggle()
	_process_wrapper = null
	_process_toggle = null
	_process_lines = null
	_process_steps = 0
	if _active_status != null and is_instance_valid(_active_status):
		# “生成中…”位于气泡下方、工具轨迹上方；结束后移除它，
		# 把结束标记追加到消息区末尾，确保最后一行就是本轮结束状态。
		_active_status.queue_free()
	if not status_text.is_empty():
		var end_line := Label.new()
		end_line.text = status_text
		end_line.add_theme_font_size_override("font_size", 11)
		end_line.modulate = Color(1, 1, 1, 0.75)
		_messages_box.add_child(end_line)
	_active_body = null
	_active_status = null
	_scroll_to_bottom()


## 更新当前流式气泡下方的进度提示（不影响已展示的正文）。
func set_stream_note(text: String) -> void:
	if _active_status != null:
		_active_status.text = text


func clear_messages() -> void:
	for child in _messages_box.get_children():
		child.queue_free()
	_message_roles.clear()
	_message_bodies.clear()
	_active_body = null
	_active_status = null
	_process_wrapper = null
	_process_toggle = null
	_process_lines = null
	_process_steps = 0
	_clear_approval()


func set_streaming(streaming: bool) -> void:
	_streaming = streaming
	_refresh_actions()


func set_input_enabled(enabled: bool) -> void:
	_input_enabled = enabled
	_refresh_actions()


func set_status(text: String) -> void:
	_set_label(_status_label, text)


func set_model(text: String) -> void:
	_set_label(_model_label, text if not text.is_empty() else "-")


func set_usage(text: String) -> void:
	_set_label(_usage_label, text)


func set_session(text: String) -> void:
	_set_label(_session_label, text)


## 用最近会话填充切换下拉框；current_session_id 对应的项会被选中。
func set_sessions(sessions: Array, current_session_id: String) -> void:
	if not is_instance_valid(_session_picker):
		return
	_session_ids.clear()
	_session_picker.clear()
	for value in sessions:
		if typeof(value) != TYPE_DICTIONARY:
			continue
		var session_id := str((value as Dictionary).get("session_id", ""))
		if session_id.is_empty():
			continue
		var title_value: Variant = (value as Dictionary).get("title", "")
		var title := "" if title_value == null else str(title_value).strip_edges()
		var label := title if not title.is_empty() else "未命名会话 %s" % session_id.substr(0, 8)
		_session_picker.add_item(label)
		var index := _session_picker.item_count - 1
		_session_picker.set_item_metadata(index, session_id)
		_session_ids.append(session_id)
		if session_id == current_session_id:
			_session_picker.select(index)
	_session_picker.disabled = _streaming or _session_ids.is_empty()
	if is_instance_valid(_delete_button):
		_delete_button.disabled = _streaming or _session_ids.is_empty()


func session_count() -> int:
	return _session_ids.size()


## 第 index 个会话在下拉框中的显示文本；越界或未初始化时返回空串。
func session_label_at(index: int) -> String:
	if not is_instance_valid(_session_picker):
		return ""
	if index < 0 or index >= _session_picker.item_count:
		return ""
	return _session_picker.get_item_text(index)


## 当前下拉框中选中的会话 ID；无选中项时返回空串。
func selected_session_id() -> String:
	if not is_instance_valid(_session_picker):
		return ""
	var index := _session_picker.selected
	if index < 0 or index >= _session_ids.size():
		return ""
	return str(_session_ids[index])


## 选择第 index 个会话并发出切换请求（供 UI 与测试共用）。
func select_session_at(index: int) -> void:
	if index < 0 or index >= _session_ids.size():
		return
	switch_session_requested.emit(str(_session_ids[index]))


func set_hint(text: String) -> void:
	_set_label(_hint_label, text)


func get_input_text() -> String:
	return str(_input.text) if is_instance_valid(_input) else ""


func set_input_text(text: String) -> void:
	if is_instance_valid(_input):
		_input.text = text


func set_budget_text(text: String) -> void:
	if is_instance_valid(_budget_input):
		_budget_input.text = text


func get_budget_text() -> String:
	return str(_budget_input.text).strip_edges() if is_instance_valid(_budget_input) else ""


## 模型 Key 输入行：非空时提交，成功后由生命周期清空。
func set_model_key_text(value: String) -> void:
	if is_instance_valid(_model_key_input):
		_model_key_input.text = value


func model_key_secret() -> bool:
	return is_instance_valid(_model_key_input) and _model_key_input.secret


func is_model_key_enabled() -> bool:
	return is_instance_valid(_save_key_button) and not _save_key_button.disabled


func press_save_model_key() -> void:
	if is_instance_valid(_save_key_button):
		_save_key_button.pressed.emit()


func clear_model_key_input() -> void:
	set_model_key_text("")


func get_model_key_text() -> String:
	return str(_model_key_input.text) if is_instance_valid(_model_key_input) else ""


func set_model_key_status(text: String) -> void:
	_set_label(_model_key_status, text)


func model_key_status_text() -> String:
	return str(_model_key_status.text) if is_instance_valid(_model_key_status) else ""


func _submit_model_key() -> void:
	if not is_instance_valid(_model_key_input):
		return
	var api_key := _model_key_input.text.strip_edges()
	if api_key.is_empty():
		set_model_key_status("请输入模型 Key。")
		return
	model_key_submitted.emit(api_key)


## 读取预算输入；未填或非法时返回空字典（按普通聊天发送）。
func get_budget() -> Dictionary:
	var text := get_budget_text()
	if text.is_empty():
		return {}
	var tokens := int(text)
	if tokens <= 0:
		return {}
	return {"max_tokens": tokens}


## 展示审批面板：工具名、风险、目标路径与 diff 预览。
func show_approval(details: Dictionary) -> void:
	# 没有合法审批 ID（后端异常或旧版本事件）时不能展示可点击卡片，
	# 否则会把 "<null>" 当成审批 ID 提交回后端。
	if bool(details.get("auto_reject", false)) \
		or not _is_valid_approval_id(details.get("approval_id", "")):
		# 已有合法审批卡片时忽略异常事件，避免把真实待审批动作一起关掉。
		if not has_pending_approval():
			_clear_approval()
		return
	_pending_approval = details.duplicate(true)
	var sensitive := bool(details.get("sensitive", false))
	var fallback := DECISION_REJECT if sensitive else DECISION_APPROVE_ONCE
	_approval_default_decision = str(details.get("default_decision", fallback))
	if not APPROVAL_OPTIONS.has(_approval_default_decision):
		_approval_default_decision = fallback
	var tool_name := str(details.get("tool_name", "工具调用"))
	var summary := str(details.get("summary", tool_name))
	_approval_title.text = "需要你确认：%s" % summary
	var meta := "工具 %s · 风险 %s · 目标 %s" % [
		tool_name,
		str(details.get("risk_level", "-")),
		str(details.get("target_path", "-")),
	]
	if sensitive:
		meta += "\n敏感文件：默认拒绝，请确认后再允许。"
	var expires := str(details.get("expires_at", ""))
	if not expires.is_empty():
		meta += "\n确认截止：%s" % expires
	_approval_meta.text = meta
	_approval_diff.text = "（敏感文件不展示内容）" if sensitive \
		else str(details.get("diff_preview", ""))
	_approval_panel.visible = true
	if is_instance_valid(_approval_window):
		_approval_window_title.text = _approval_title.text
		_approval_window_meta.text = _approval_meta.text
		_approval_window_diff.text = _approval_diff.text
		if is_inside_tree():
			_approval_window.popup_centered(Vector2i(560, 360))
	if is_inside_tree():
		if _approval_default_decision == DECISION_REJECT:
			_approval_reject.grab_focus()
		else:
			_approval_allow_once.grab_focus()
	_scroll_to_bottom()


## 提交审批决策（供按钮与测试共用）；未展示审批时忽略。
func choose_approval(decision: String) -> void:
	if _pending_approval.is_empty() or not APPROVAL_OPTIONS.has(decision):
		return
	var approval_id := pending_approval_id()
	_clear_approval()
	if approval_id.is_empty():
		return
	approval_decided.emit(approval_id, decision)


func has_pending_approval() -> bool:
	return not _pending_approval.is_empty()


func pending_approval_id() -> String:
	var value: Variant = _pending_approval.get("approval_id", "")
	if typeof(value) != TYPE_STRING:
		return ""
	return value


## 审批 ID 必须是 apr_ 前缀字符串，避免把 JSON null 渲染成可提交值。
func _is_valid_approval_id(value: Variant) -> bool:
	if typeof(value) != TYPE_STRING:
		return false
	return String(value).begins_with("apr_")


## 关闭审批面板并丢弃待决策状态（流结束或事件无效时调用）。
func clear_pending_approval() -> void:
	_clear_approval()


func approval_default_decision() -> String:
	return _approval_default_decision


func approval_diff_text() -> String:
	return str(_approval_diff.text) if is_instance_valid(_approval_diff) else ""


func approval_meta_text() -> String:
	return str(_approval_meta.text) if is_instance_valid(_approval_meta) else ""


func is_approval_visible() -> bool:
	return is_instance_valid(_approval_panel) and _approval_panel.visible


## 追加一行执行轨迹（工具调用 / 审批结果 / 校验回退）。
func append_status_line(text: String) -> void:
	var line := Label.new()
	line.text = text
	line.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	line.add_theme_font_size_override("font_size", 11)
	line.modulate = Color(1, 1, 1, 0.62)
	if _process_lines != null and is_instance_valid(_process_lines):
		_process_lines.add_child(line)
		_process_steps += 1
		_update_process_toggle()
	else:
		_messages_box.add_child(line)
	_scroll_to_bottom()


func _on_process_toggled(pressed: bool) -> void:
	if _process_lines != null and is_instance_valid(_process_lines):
		_process_lines.visible = pressed
	_update_process_toggle()


func _update_process_toggle() -> void:
	if _process_toggle == null or not is_instance_valid(_process_toggle):
		return
	var arrow := "▽" if _process_toggle.button_pressed else "▷"
	_process_toggle.text = "%s 执行过程（%d 步）" % [arrow, _process_steps]


func process_step_count() -> int:
	return _process_steps


func is_process_expanded() -> bool:
	return _process_lines != null and is_instance_valid(_process_lines) and _process_lines.visible


## 执行过程容器是否位于正文气泡上方（供探针断言）。
func process_is_before_body() -> bool:
	if _process_wrapper == null or not is_instance_valid(_process_wrapper) or _active_body == null:
		return false
	var body_wrapper: Node = _active_body.get_parent()
	while body_wrapper != null and not (body_wrapper is PanelContainer):
		body_wrapper = body_wrapper.get_parent()
	if body_wrapper == null:
		return false
	return _process_wrapper.get_index() < body_wrapper.get_index()


func _clear_approval() -> void:
	_pending_approval = {}
	_approval_diff.text = ""
	_approval_meta.text = ""
	if is_instance_valid(_approval_panel):
		_approval_panel.visible = false
	if is_instance_valid(_approval_window):
		_approval_window.hide()


func is_send_enabled() -> bool:
	return is_instance_valid(_send_button) and not _send_button.disabled


func is_stop_enabled() -> bool:
	return is_instance_valid(_stop_button) and not _stop_button.disabled


func message_count() -> int:
	return _message_bodies.size()


func last_message_role() -> String:
	if _message_roles.is_empty():
		return ""
	return str(_message_roles[_message_roles.size() - 1])


func last_message_text() -> String:
	if _message_bodies.is_empty():
		return ""
	var body: Variant = _message_bodies[_message_bodies.size() - 1]
	return str((body as Label).text) if is_instance_valid(body as Object) else ""


func status_text() -> String:
	return str(_status_label.text) if is_instance_valid(_status_label) else ""


func usage_text() -> String:
	return str(_usage_label.text) if is_instance_valid(_usage_label) else ""


func hint_text() -> String:
	return str(_hint_label.text) if is_instance_valid(_hint_label) else ""


# --- 交互 ---


func press_send() -> void:
	var text := get_input_text().strip_edges()
	if text.is_empty():
		return
	if has_pending_approval():
		return
	var budget := get_budget()
	if budget.is_empty():
		send_requested.emit(text)
	else:
		agent_requested.emit(text, budget)


func press_stop() -> void:
	stop_requested.emit()


func press_clear() -> void:
	clear_requested.emit()


func press_new_session() -> void:
	new_session_requested.emit()


## 请求删除当前选中会话（供 UI 与测试共用，不弹确认框）。
func press_delete_session() -> void:
	var session_id := selected_session_id()
	if session_id.is_empty():
		return
	delete_session_requested.emit(session_id)


func _on_delete_session_pressed() -> void:
	if _streaming:
		return
	_pending_delete_session_id = selected_session_id()
	if _pending_delete_session_id.is_empty():
		return
	_delete_confirm.popup_centered()


func _confirm_delete_session() -> void:
	if _pending_delete_session_id.is_empty():
		return
	var session_id := _pending_delete_session_id
	_pending_delete_session_id = ""
	delete_session_requested.emit(session_id)


func _on_send_pressed() -> void:
	press_send()


func _on_stop_pressed() -> void:
	press_stop()


func _on_clear_pressed() -> void:
	press_clear()


func _on_new_session_pressed() -> void:
	press_new_session()


func _on_session_selected(index: int) -> void:
	select_session_at(index)


func _refresh_actions() -> void:
	if is_instance_valid(_send_button):
		_send_button.disabled = not _input_enabled or _streaming
	if is_instance_valid(_stop_button):
		_stop_button.disabled = not _streaming
	if is_instance_valid(_clear_button):
		_clear_button.disabled = _streaming
	if is_instance_valid(_new_button):
		_new_button.disabled = _streaming
	if is_instance_valid(_input):
		_input.editable = _input_enabled and not _streaming
	if is_instance_valid(_budget_input):
		_budget_input.editable = _input_enabled and not _streaming
	if is_instance_valid(_model_key_input):
		_model_key_input.editable = _input_enabled and not _streaming
	if is_instance_valid(_save_key_button):
		_save_key_button.disabled = not _input_enabled or _streaming
	if is_instance_valid(_session_picker):
		_session_picker.disabled = _streaming or _session_ids.is_empty()
	if is_instance_valid(_delete_button):
		_delete_button.disabled = _streaming or _session_ids.is_empty()


func _scroll_to_bottom() -> void:
	if _scroll == null:
		return
	_scroll.scroll_vertical = int(_scroll.get_v_scroll_bar().max_value)


func _set_label(label: Label, text: String) -> void:
	if is_instance_valid(label):
		label.text = text
