@tool
extends RefCounted
## SSE 增量解析器（E5-P3）。
##
## 网络分块可能把一行、甚至一个多字节字符截断，因此内部按字节缓冲，
## 只在遇到换行时解码整行，避免 UTF-8 被错误拆分。
## 输出统一事件字典（见 models/chat_stream_event.gd）。

const EventModel := preload("res://addons/godot_ai_agent/models/chat_stream_event.gd")

const NEWLINE := 10

var _buffer := PackedByteArray()
var _event_name := ""
var _data_lines: Array = []
var _last_id := ""


func reset() -> void:
	_buffer = PackedByteArray()
	_event_name = ""
	_data_lines.clear()
	_last_id = ""


## 喂入网络分块，返回本次可以完整分发的全部事件。
func feed(chunk: PackedByteArray) -> Array:
	if chunk.size() > 0:
		_buffer.append_array(chunk)
	var events: Array = []
	while true:
		var index := _buffer.find(NEWLINE)
		if index < 0:
			break
		var line_bytes := _buffer.slice(0, index)
		_buffer = _buffer.slice(index + 1)
		_consume_line(line_bytes.get_string_from_utf8(), events)
	return events


## 文本入口，便于测试与本地重放。
func feed_text(chunk: String) -> Array:
	return feed(chunk.to_utf8_buffer())


## 流结束时调用：处理末尾没有空行的事件。
func finish() -> Array:
	var events: Array = []
	if _buffer.size() > 0:
		var text := _buffer.get_string_from_utf8()
		_buffer = PackedByteArray()
		_consume_line(text, events)
	_dispatch(events)
	return events


func pending_bytes() -> int:
	return _buffer.size()


func _consume_line(raw_line: String, events: Array) -> void:
	var line := raw_line
	if line.ends_with("\r"):
		line = line.substr(0, line.length() - 1)
	if line.is_empty():
		_dispatch(events)
		return
	if line.begins_with(":"):
		return
	var separator := line.find(":")
	var field := line if separator < 0 else line.substr(0, separator)
	var value := "" if separator < 0 else line.substr(separator + 1)
	if value.begins_with(" "):
		value = value.substr(1)
	match field:
		"event":
			_event_name = value
		"data":
			_data_lines.append(value)
		"id":
			_last_id = value
		_:
			pass


func _dispatch(events: Array) -> void:
	if _event_name.is_empty() and _data_lines.is_empty():
		return
	var data_text := "\n".join(_data_lines)
	events.append(EventModel.parse(_event_name, data_text))
	_event_name = ""
	_data_lines.clear()
