@tool
extends RefCounted
## 流式事件模型（E5-P3）。
##
## 把 SSE 帧归一化为统一事件字典；`event:` 行优先于 data.type。
## 事件类型与 P2 契约一致：chat.started / chat.delta / chat.usage /
## chat.completed / chat.failed / chat.cancelled；P5 增加 Agent 执行事件
## chat.tool_call / chat.approval_required。

const TYPE_STARTED := "chat.started"
const TYPE_DELTA := "chat.delta"
const TYPE_USAGE := "chat.usage"
const TYPE_COMPLETED := "chat.completed"
const TYPE_FAILED := "chat.failed"
const TYPE_CANCELLED := "chat.cancelled"
const TYPE_TOOL_CALL := "chat.tool_call"
const TYPE_APPROVAL_REQUIRED := "chat.approval_required"

const KNOWN_TYPES := [
	TYPE_STARTED,
	TYPE_DELTA,
	TYPE_USAGE,
	TYPE_COMPLETED,
	TYPE_FAILED,
	TYPE_CANCELLED,
	TYPE_TOOL_CALL,
	TYPE_APPROVAL_REQUIRED,
]


## 解析一条 SSE 事件；data 非 JSON 时保留原文并标记 valid=false。
static func parse(event_name: String, data_text: String) -> Dictionary:
	var parsed: Variant = JSON.parse_string(data_text) if not data_text.is_empty() else {}
	var source: Dictionary = parsed if typeof(parsed) == TYPE_DICTIONARY else {}
	var type := event_name
	if type.is_empty():
		type = str(source.get("type", ""))
	var payload: Dictionary = {}
	if typeof(source.get("payload")) == TYPE_DICTIONARY:
		payload = (source.get("payload") as Dictionary).duplicate(true)
	return {
		"type": type,
		"event_id": str(source.get("event_id", "")),
		"session_id": str(source.get("session_id", "")),
		"message_id": str(source.get("message_id", "")),
		"sequence": int(source.get("sequence", -1)),
		"timestamp": str(source.get("timestamp", "")),
		"payload": payload,
		"raw_data": data_text,
		"valid": typeof(parsed) == TYPE_DICTIONARY,
	}


static func is_known(type: String) -> bool:
	return KNOWN_TYPES.has(type)
