@tool
extends RefCounted
## 最小 HTTP/1.1 测试服务端（仅 E3 测试使用）。
##
## 只解析请求行并返回预置 JSON，用于验证 Discovery 的真实 TCP/HTTP 路径。


var port := 0
## 已接收请求记录（method / path / body），供审批与恢复用例断言。
var requests: Array = []

var _server := TCPServer.new()
var _clients: Array = []
var _responses: Dictionary = {}


func start(port_hint: int = 0) -> int:
	for attempt in 20:
		var candidate := port_hint if port_hint > 0 else 20000 + (randi() % 20000)
		if _server.listen(candidate, "127.0.0.1") == OK:
			port = candidate
			return port
	return 0


func set_json(path: String, status: int, body: String) -> void:
	_responses[path] = {"status": status, "body": body}


## 按 HTTP 方法登记响应；同一路径的 GET/POST 可返回不同内容。
func set_json_for(method: String, path: String, status: int, body: String) -> void:
	_responses["%s %s" % [method.to_upper(), path]] = {"status": status, "body": body}


func _lookup_response(method: String, path: String) -> Dictionary:
	var key := "%s %s" % [method, path]
	if _responses.has(key):
		return _responses[key]
	if _responses.has(path):
		return _responses[path]
	var query_index := path.find("?")
	if query_index >= 0:
		var bare := path.substr(0, query_index)
		var bare_key := "%s %s" % [method, bare]
		if _responses.has(bare_key):
			return _responses[bare_key]
		if _responses.has(bare):
			return _responses[bare]
	return {"status": 404, "body": "{}"}


func stop() -> void:
	for client in _clients:
		var peer: StreamPeerTCP = client["peer"]
		peer.disconnect_from_host()
	_clients.clear()
	_server.stop()
	port = 0


func poll() -> void:
	while _server.is_connection_available():
		var peer := _server.take_connection()
		if peer != null:
			_clients.append({"peer": peer, "buffer": ""})

	var alive: Array = []
	for client in _clients:
		var peer: StreamPeerTCP = client["peer"]
		peer.poll()
		if peer.get_status() != StreamPeerTCP.STATUS_CONNECTED:
			continue
		var available := peer.get_available_bytes()
		if available > 0:
			var chunk := peer.get_partial_data(available)
			if int(chunk[0]) == OK:
				client["buffer"] = str(client["buffer"]) + (chunk[1] as PackedByteArray).get_string_from_utf8()
		if str(client["buffer"]).find("\r\n\r\n") == -1:
			alive.append(client)
			continue
		var raw := str(client["buffer"])
		var request_line := raw.split("\r\n")[0]
		var parts := request_line.split(" ")
		var method := parts[0].to_upper() if parts.size() > 0 else "GET"
		var path := parts[1] if parts.size() > 1 else "/"
		var body_start := raw.find("\r\n\r\n")
		var request_body := raw.substr(body_start + 4) if body_start >= 0 else ""
		requests.append({"method": method, "path": path, "body": request_body})
		var spec: Dictionary = _lookup_response(method, path)
		var body := str(spec["body"])
		var response := "HTTP/1.1 %d OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % [
			int(spec["status"]), body.to_utf8_buffer().size(), body,
		]
		peer.put_data(response.to_utf8_buffer())
		client["buffer"] = ""
		alive.append(client)
	_clients = alive
