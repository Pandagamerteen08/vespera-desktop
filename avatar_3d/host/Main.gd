extends Node3D
## Vespera overlay host.
##
## Owns the transparent, always-on-top window and a loopback WebSocket bridge to
## the Python core. Rendering intent (blendshapes, visemes, gaze, FPS) arrives as
## JSON; this script applies it and never decides behaviour itself.

const DEFAULT_WS_URL := "ws://127.0.0.1:8788"
const PROTOCOL_VERSION := 1

@onready var _rig: Node3D = $AvatarRig

var _socket := WebSocketPeer.new()
var _ws_url := DEFAULT_WS_URL
var _connected := false
var _retry_timer := 0.0
var _frame_cap := 60
var _menu: PopupMenu
var _menu_ids: Array[String] = []
var _interactive_rect := Rect2()


func _ready() -> void:
	for arg in OS.get_cmdline_user_args():
		if arg.begins_with("--ws-url="):
			_ws_url = arg.trim_prefix("--ws-url=")

	# Transparent, frameless, always-on-top. Re-asserted here because a display
	# driver update or monitor hot-plug can drop these flags.
	get_window().transparent_bg = true
	DisplayServer.window_set_flag(DisplayServer.WINDOW_FLAG_BORDERLESS, true)
	DisplayServer.window_set_flag(DisplayServer.WINDOW_FLAG_ALWAYS_ON_TOP, true)
	DisplayServer.window_set_flag(DisplayServer.WINDOW_FLAG_TRANSPARENT, true)
	DisplayServer.window_set_flag(DisplayServer.WINDOW_FLAG_RESIZE_DISABLED, true)
	Engine.max_fps = _frame_cap

	_build_menu()
	_apply_interactive_rect(Rect2())
	_connect_socket()


func _connect_socket() -> void:
	var err := _socket.connect_to_url(_ws_url)
	if err != OK:
		push_warning("Vespera overlay: cannot reach %s (error %d)" % [_ws_url, err])
		return
	_retry_timer = 0.0


func _process(delta: float) -> void:
	_socket.poll()
	var state := _socket.get_ready_state()

	if state == WebSocketPeer.STATE_OPEN:
		if not _connected:
			_connected = true
			_send({"v": PROTOCOL_VERSION, "type": "host.hello",
				"fps_cap": _frame_cap, "screen": get_window().current_screen})
		while _socket.get_available_packet_count() > 0:
			_handle_message(_socket.get_packet().get_string_from_utf8())
	elif state == WebSocketPeer.STATE_CLOSED:
		_connected = false
		_retry_timer += delta
		if _retry_timer >= 2.0:
			_retry_timer = 0.0
			_connect_socket()

	_rig.tick(delta)


func _handle_message(text: String) -> void:
	var parsed = JSON.parse_string(text)
	if typeof(parsed) != TYPE_DICTIONARY:
		push_warning("Vespera overlay: dropping non-object message")
		return
	var message: Dictionary = parsed
	if int(message.get("v", 0)) != PROTOCOL_VERSION:
		push_warning("Vespera overlay: protocol mismatch, expected %d" % PROTOCOL_VERSION)
		return
	match String(message.get("type", "")):
		"avatar.frame":
			_rig.apply_frame(message.get("frame", {}))
		"avatar.viseme":
			_rig.set_viseme(String(message.get("viseme", "sil")), float(message.get("amplitude", 0.0)))
		"overlay.configure":
			_apply_settings(message.get("settings", {}))
		"overlay.menu":
			_refresh_menu(message)
		"avatar.hitmask":
			_apply_hitmask(message)
		"overlay.quit":
			get_tree().quit()
		_:
			pass


func _apply_settings(settings: Dictionary) -> void:
	if settings.has("fps"):
		_frame_cap = int(settings["fps"])
		Engine.max_fps = _frame_cap
	if settings.has("always_on_top"):
		DisplayServer.window_set_flag(
			DisplayServer.WINDOW_FLAG_ALWAYS_ON_TOP, bool(settings["always_on_top"])
		)
	if settings.has("monitor"):
		var monitor := int(settings["monitor"])
		if monitor >= 0 and monitor < DisplayServer.get_screen_count():
			get_window().current_screen = monitor
	# Resolution here means render scale; the window stays at the native
	# monitor size and the 3D viewport is scaled by the core's hitmask math.


func _apply_hitmask(message: Dictionary) -> void:
	# The full per-pixel alpha mask lives in Python (avatar_3d.hit_test) and is
	# used for petting/region classification. The OS-level interactive region is
	# approximated by the hotspot bounding box because Windows recomputes the
	# layered hit region from this polygon.
	var rect := Rect2()
	var hotspots = message.get("hotspots", [])
	if typeof(hotspots) == TYPE_ARRAY and hotspots.size() > 0:
		for spot in hotspots:
			if typeof(spot) != TYPE_DICTIONARY:
				continue
			var r := Rect2(
				float(spot.get("x", 0)), float(spot.get("y", 0)),
				float(spot.get("width", 0)), float(spot.get("height", 0))
			)
			rect = r if rect.size == Vector2.ZERO else rect.merge(r)
	_apply_interactive_rect(rect)


func _apply_interactive_rect(rect: Rect2) -> void:
	_interactive_rect = rect
	if rect.size == Vector2.ZERO:
		# Degenerate triangle: no meaningful interactive area until the core
		# sends the first hitmask.
		DisplayServer.window_set_mouse_passthrough(
			PackedVector2Array([Vector2.ZERO, Vector2.ONE, Vector2(2, 0)])
		)
		return
	DisplayServer.window_set_mouse_passthrough(
		PackedVector2Array([
			rect.position,
			rect.position + Vector2(rect.size.x, 0),
			rect.position + rect.size,
			rect.position + Vector2(0, rect.size.y),
		])
	)


func _build_menu() -> void:
	_menu = PopupMenu.new()
	_menu.name = "VesperaMenu"
	_menu.id_pressed.connect(_on_menu_item)
	add_child(_menu)


func _refresh_menu(message: Dictionary) -> void:
	_menu.clear()
	_menu_ids.clear()
	var menu = message.get("menu", {})
	var sections = menu.get("sections", [])
	if typeof(sections) != TYPE_ARRAY:
		return
	for section in sections:
		if typeof(section) != TYPE_DICTIONARY:
			continue
		_menu.add_separator(String(section.get("label", "")))
		for item in section.get("items", []):
			if typeof(item) != TYPE_DICTIONARY:
				continue
			var item_id := String(item.get("id", ""))
			if item_id.is_empty():
				continue
			var label := String(item.get("label", item_id))
			if item.get("kind", "") == "toggle":
				label += "  [on]" if bool(item.get("value", false)) else "  [off]"
			elif item.get("kind", "") == "choice":
				label += "  < %s >" % str(item.get("value", ""))
			elif item.get("kind", "") == "readout":
				label += "  (%s)" % str(item.get("value", ""))
			_menu.add_item(label)
			_menu_ids.append(item_id)


func _on_menu_item(index: int) -> void:
	if index < 0 or index >= _menu_ids.size():
		return
	_send({"v": PROTOCOL_VERSION, "type": "menu.select", "item": _menu_ids[index]})


func _unhandled_input(event: InputEvent) -> void:
	if event is InputEventMouseButton:
		var button := event as InputEventMouseButton
		if button.button_index == MOUSE_BUTTON_RIGHT and button.pressed:
			_send({"v": PROTOCOL_VERSION, "type": "menu.open"})
			_menu.position = Vector2i(button.position)
			_menu.popup()


func _send(payload: Dictionary) -> void:
	if _socket.get_ready_state() != WebSocketPeer.STATE_OPEN:
		return
	_socket.send_text(JSON.stringify(payload))
