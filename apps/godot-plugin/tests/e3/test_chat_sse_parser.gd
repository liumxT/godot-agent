@tool
extends "res://tests/test_case.gd"
## E5-P3 SSE 增量解析探针。

const Parser := preload("res://addons/godot_ai_agent/services/chat_sse_parser.gd")


func _init() -> void:
	suite_name = "p3_chat_sse_parser"


func test_single_event_split_across_chunks() -> void:
	var parser := Parser.new()
	var events: Array = []
	events.append_array(parser.feed_text(
		"event: chat.started\r\ndata: {\"type\":\"chat.started\",\"payload\":{\"message_id\":\"m1\"}}\r\n"
	))
	assert_eq(events.size(), 0, "未遇到空行不应分发")
	events.append_array(parser.feed_text("\r\n"))
	assert_eq(events.size(), 1)
	assert_eq(str(events[0].get("type", "")), "chat.started")
	assert_eq(str(events[0].get("payload", {}).get("message_id", "")), "m1")
	assert_true(bool(events[0].get("valid", false)))


func test_multiple_events_in_one_chunk() -> void:
	var parser := Parser.new()
	var events := parser.feed_text(
		"event: chat.delta\r\ndata: {\"type\":\"chat.delta\",\"payload\":{\"delta\":\"a\"}}\r\n\r\n"
		+ ": keep-alive comment\r\n"
		+ "event: chat.delta\r\ndata: {\"type\":\"chat.delta\",\"payload\":{\"delta\":\"b\"}}\r\n\r\n"
	)
	assert_eq(events.size(), 2)
	assert_eq(str(events[0].get("payload", {}).get("delta", "")), "a")
	assert_eq(str(events[1].get("payload", {}).get("delta", "")), "b")


func test_multibyte_split_is_not_broken() -> void:
	var parser := Parser.new()
	var text := (
		"event: chat.delta\ndata: {\"type\":\"chat.delta\",\"payload\":{\"delta\":\"你好\"}}\n\n"
	)
	var full := text.to_utf8_buffer()
	var prefix := text.substr(0, text.find("好"))
	var cut := prefix.to_utf8_buffer().size() + 1
	assert_eq(parser.feed(full.slice(0, cut)).size(), 0)
	var events := parser.feed(full.slice(cut))
	assert_eq(events.size(), 1)
	assert_eq(str(events[0].get("payload", {}).get("delta", "")), "你好")


func test_finish_dispatches_trailing_event() -> void:
	var parser := Parser.new()
	assert_eq(parser.feed_text("event: chat.completed\ndata: {}\n").size(), 0)
	var events := parser.finish()
	assert_eq(events.size(), 1)
	assert_eq(str(events[0].get("type", "")), "chat.completed")


func test_invalid_json_is_marked_invalid() -> void:
	var parser := Parser.new()
	var events := parser.feed_text("event: chat.delta\ndata: not-json\n\n")
	assert_eq(events.size(), 1)
	assert_false(bool(events[0].get("valid", true)))
	assert_eq(str(events[0].get("type", "")), "chat.delta")
	assert_eq(str(events[0].get("raw_data", "")), "not-json")
