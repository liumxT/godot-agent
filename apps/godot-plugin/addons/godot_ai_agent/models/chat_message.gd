@tool
extends RefCounted
## 聊天消息模型（E5-P3）。
##
## 只做字段归一化与展示文案映射，不持有网络或 UI 引用。
## 后端消息字段：message_id / session_id / role / content / status /
## created_at / referenced_files / tool_calls / usage / error_code。

const ROLE_USER := "user"
const ROLE_ASSISTANT := "assistant"
const ROLE_TOOL := "tool"
const ROLE_SYSTEM := "system"

const STATUS_PENDING := "PENDING"
const STATUS_STREAMING := "STREAMING"
const STATUS_COMPLETED := "COMPLETED"
const STATUS_CANCELLED := "CANCELLED"
const STATUS_FAILED := "FAILED"

const ROLE_LABELS := {
	ROLE_USER: "我",
	ROLE_ASSISTANT: "AI 助手",
	ROLE_TOOL: "工具",
	ROLE_SYSTEM: "系统",
}


## 把后端/本地消息字典归一化为展示所需字段。
static func from_dict(data: Dictionary) -> Dictionary:
	var role := str(data.get("role", ROLE_ASSISTANT))
	if not ROLE_LABELS.has(role):
		role = ROLE_ASSISTANT
	return {
		"message_id": str(data.get("message_id", "")),
		"session_id": str(data.get("session_id", "")),
		"role": role,
		"content": str(data.get("content", "")),
		"status": str(data.get("status", STATUS_COMPLETED)),
		"created_at": str(data.get("created_at", "")),
		"referenced_files": _as_array(data.get("referenced_files", [])),
		"tool_calls": _as_array(data.get("tool_calls", [])),
		"usage": normalize_usage(data.get("usage", {})),
		"error_code": str(data.get("error_code", "")),
	}


static func role_label(role: String) -> String:
	return str(ROLE_LABELS.get(role, role))


## usage 字段可能为 null、缺字段或字符串数字，统一成数值字典。
static func normalize_usage(value: Variant) -> Dictionary:
	var source: Dictionary = value if typeof(value) == TYPE_DICTIONARY else {}
	return {
		"input_tokens": int(source.get("input_tokens", 0)),
		"output_tokens": int(source.get("output_tokens", 0)),
		"total_tokens": int(source.get("total_tokens", 0)),
		"estimated_cost": float(source.get("estimated_cost", 0.0)),
	}


static func _as_array(value: Variant) -> Array:
	if typeof(value) == TYPE_ARRAY:
		return (value as Array).duplicate(true)
	return []
