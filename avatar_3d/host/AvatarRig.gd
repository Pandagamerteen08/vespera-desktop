extends Node3D
## Rig adapter.
##
## Loads a VRM/FBX model when one is configured and forwards blendshape, viseme
## and gaze intent to it. With no model present it builds a neutral placeholder
## so the transparent overlay, protocol and click regions can be exercised.
##
## VRM support requires the godot-vrm addon (https://github.com/V-Sekai/godot-vrm)
## enabled in this project. Without it the placeholder is used and a warning is
## logged once. FBX models load through Godot's built-in importer but need their
## blendshape names remapped to the ARKit names in avatar_3d/expressions.py.

const BLENDSHAPE_NAMES := [
	"eyeBlinkLeft", "eyeBlinkRight", "eyeLookDownLeft", "eyeLookDownRight",
	"eyeLookInLeft", "eyeLookInRight", "eyeLookOutLeft", "eyeLookOutRight",
	"eyeLookUpLeft", "eyeLookUpRight", "eyeSquintLeft", "eyeSquintRight",
	"eyeWideLeft", "eyeWideRight", "jawForward", "jawLeft", "jawRight", "jawOpen",
	"mouthClose", "mouthDimpleLeft", "mouthDimpleRight", "mouthFrownLeft",
	"mouthFrownRight", "mouthFunnel", "mouthLeft", "mouthLowerDownLeft",
	"mouthLowerDownRight", "mouthPressLeft", "mouthPressRight", "mouthPucker",
	"mouthRight", "mouthRollLower", "mouthRollUpper", "mouthShrugLower",
	"mouthShrugUpper", "mouthSmileLeft", "mouthSmileRight", "mouthStretchLeft",
	"mouthStretchRight", "mouthUpperUpLeft", "mouthUpperUpRight", "browDownLeft",
	"browDownRight", "browInnerUp", "browOuterUpLeft", "browOuterUpRight",
	"cheekPuff", "cheekSquintLeft", "cheekSquintRight", "noseSneerLeft",
	"noseSneerRight", "tongueOut",
]

@export var model_path := ""
@export var idle_motion := true

var _blendshapes: Dictionary = {}
var _viseme := "sil"
var _viseme_amplitude := 0.0
var _mouth := 0.0
var _gaze := Vector2.ZERO
var _time := 0.0
var _meshes: Array[MeshInstance3D] = []
var _head: Node3D
var _torso: Node3D
var _vrma: Node


func _ready() -> void:
	_build_placeholder()
	if not model_path.is_empty():
		_try_load_model(model_path)


func _build_placeholder() -> void:
	var body := MeshInstance3D.new()
	body.name = "PlaceholderBody"
	var capsule := CapsuleMesh.new()
	capsule.radius = 0.34
	capsule.height = 1.45
	body.mesh = capsule
	body.position = Vector3(0, 0.75, 0)
	var skin := StandardMaterial3D.new()
	skin.albedo_color = Color(0.93, 0.82, 0.78)
	skin.roughness = 0.7
	body.material_override = skin
	add_child(body)
	_meshes.append(body)
	_torso = body

	var head := MeshInstance3D.new()
	head.name = "PlaceholderHead"
	var sphere := SphereMesh.new()
	sphere.radius = 0.26
	sphere.height = 0.52
	head.mesh = sphere
	head.position = Vector3(0, 1.62, 0)
	var hair := StandardMaterial3D.new()
	hair.albedo_color = Color(0.16, 0.13, 0.18)
	head.material_override = hair
	add_child(head)
	_meshes.append(head)
	_head = head


func _try_load_model(path: String) -> void:
	if path.get_extension().to_lower() == "vrm" and not ClassDB.class_exists("VrmLoader"):
		push_warning(
			"Vespera: VRM addon not installed. Add godot-vrm to load %s; using placeholder." % path
		)
		return
	var resource := ResourceLoader.load(path)
	if resource == null:
		push_warning("Vespera: could not load avatar model at %s" % path)
		return
	if resource is PackedScene:
		var instance := (resource as PackedScene).instantiate()
		add_child(instance)
		for child in _meshes:
			child.queue_free()
		_meshes.clear()
		_collect_meshes(instance)
		_head = instance.find_child("Head", true, false)
		_torso = instance.find_child("Spine", true, false)
	else:
		push_warning("Vespera: %s is not a PackedScene; keep the imported .res/.scn path" % path)


func _collect_meshes(node: Node) -> void:
	if node is MeshInstance3D:
		_meshes.append(node)
	for child in node.get_children():
		_collect_meshes(child)


func apply_frame(frame: Dictionary) -> void:
	var shapes = frame.get("blendshapes", {})
	if typeof(shapes) == TYPE_DICTIONARY:
		for key in shapes.keys():
			_blendshapes[String(key)] = float(shapes[key])
	var gaze = frame.get("gaze", [0.0, 0.0])
	if typeof(gaze) == TYPE_ARRAY and gaze.size() >= 2:
		_gaze = Vector2(float(gaze[0]), float(gaze[1])).clamp(Vector2(-1, -1), Vector2(1, 1))
	_apply_blendshapes()


func set_viseme(viseme: String, amplitude: float) -> void:
	_viseme = viseme.to_lower()
	_viseme_amplitude = clampf(amplitude, 0.0, 1.0)
	_apply_blendshapes()


func tick(delta: float) -> void:
	_time += delta
	var speaking := _viseme != "sil" and _viseme_amplitude > 0.02
	var target := _viseme_amplitude if speaking else 0.0
	_mouth = lerpf(_mouth, target, clampf(delta * 14.0, 0.0, 1.0))
	if idle_motion:
		var breath := sin(_time * 1.6) * 0.008
		position.y = breath
		if _torso != null:
			_torso.rotation.x = sin(_time * 1.1) * 0.012
	if _head != null:
		_head.rotation.y = lerpf(_head.rotation.y, -_gaze.x * 0.28, clampf(delta * 6.0, 0.0, 1.0))
		_head.rotation.x = lerpf(_head.rotation.x, _gaze.y * 0.18, clampf(delta * 6.0, 0.0, 1.0))
	_apply_blendshapes()


func _apply_blendshapes() -> void:
	for mesh_instance in _meshes:
		var mesh := mesh_instance.mesh
		if mesh == null or mesh.get_blend_shape_count() == 0:
			continue
		for index in mesh.get_blend_shape_count():
			var shape_name := mesh.get_blend_shape_name(index)
			var value := float(_blendshapes.get(shape_name, 0.0))
			if shape_name == "jawOpen" or shape_name == "mouthFunnel":
				value = maxf(value, _mouth * (0.8 if shape_name == "jawOpen" else 0.25))
			mesh_instance.set_blend_shape_value(index, clampf(value, 0.0, 1.0))
