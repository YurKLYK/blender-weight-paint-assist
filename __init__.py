# SPDX-License-Identifier: GPL-3.0-or-later

from array import array
from collections import OrderedDict
from pathlib import Path
from time import monotonic

import blf
import bpy
import gpu
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, IntProperty, StringProperty
from gpu_extras.batch import batch_for_shader


_SETTING = "wp_bone_assist_enabled"
_SELECTION_INTERVAL = 0.20
_MAX_CACHED_MESHES = 4
_SELECTED = b"\x01"
_AMBER = (1.0, 0.67, 0.16, 1.0)
_selections = OrderedDict()
_draw_handles = []
_font_id = None
_font_path = None
_line_shader = None
_fill_shader = None


class _Selection:
    def __init__(self):
        self.flags = b""
        self.index = -1
        self.count = 0
        self.scanned_at = float("-inf")
        self.dirty = True


def _paint_object(context):
    obj = context.weight_paint_object
    if context.mode == "PAINT_WEIGHT" and obj and obj.type == "MESH":
        return obj
    return None


def _enabled(context):
    return getattr(context.window_manager, _SETTING, False)


def _rigs(obj):
    seen = set()
    for modifier in obj.modifiers:
        if modifier.type != "ARMATURE":
            continue
        rig = modifier.object
        if modifier.show_viewport and modifier.use_vertex_groups and rig and rig not in seen:
            seen.add(rig)
            yield rig


def _group_bone(rigs, name, *, deform_only=False):
    for rig in rigs:
        bone = rig.pose.bones.get(name)
        if bone and (bone.bone.use_deform or not deform_only):
            return rig, bone
    return None, None


def _redraw_viewports():
    wm = bpy.context.window_manager
    if wm:
        for window in wm.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()


def _redraw_after_selection_delay():
    _redraw_viewports()
    return None


def _refresh_selection(mesh, state):
    count = len(mesh.vertices)
    flags = b""
    if count and mesh.attributes.get(".select_vert") is not None:
        buffer = array("b", [0]) * count
        mesh.vertices.foreach_get("select", buffer)
        flags = buffer.tobytes()
        if mesh.attributes.get(".hide_vert") is not None:
            mesh.vertices.foreach_get("hide", buffer)
            visible = int.from_bytes(flags, "little") & ~int.from_bytes(buffer, "little")
            flags = visible.to_bytes(count, "little")

    if flags != state.flags:
        # Keep the inspected vertex unless the selection gains a vertex.
        selected = int.from_bytes(flags, "little")
        added = selected & ~int.from_bytes(state.flags, "little")
        if added:
            state.index = (added.bit_length() - 1) // 8
        elif not 0 <= state.index < len(flags) or not flags[state.index]:
            state.index = flags.find(_SELECTED)
        state.flags = flags
        state.count = flags.count(_SELECTED)
    state.scanned_at = monotonic()
    state.dirty = False


def _selection(mesh):
    key = mesh.session_uid
    state = _selections.get(key)
    if state is None:
        state = _Selection()
        _selections[key] = state
        if len(_selections) > _MAX_CACHED_MESHES:
            _selections.popitem(last=False)
    _selections.move_to_end(key)

    if state.dirty or (state.flags and len(state.flags) != len(mesh.vertices)):
        elapsed = monotonic() - state.scanned_at
        if elapsed >= _SELECTION_INTERVAL:
            _refresh_selection(mesh, state)
        elif not bpy.app.timers.is_registered(_redraw_after_selection_delay):
            bpy.app.timers.register(
                _redraw_after_selection_delay, first_interval=_SELECTION_INTERVAL - elapsed
            )
    return state


@persistent
def _mesh_updated(_scene, depsgraph):
    if not _selections or not depsgraph.id_type_updated("MESH"):
        return
    for update in depsgraph.updates:
        original = update.id.original
        if isinstance(original, bpy.types.Mesh):
            state = _selections.get(original.session_uid)
            if state is not None:
                state.dirty = True


@persistent
def _reset_selection(*_args):
    _selections.clear()


def _toggle_changed(_self, _context):
    _reset_selection()
    _redraw_viewports()


def _influences(obj, index, rigs):
    influences = []
    for weight in obj.data.vertices[index].groups:
        if weight.weight <= 0 or weight.group >= len(obj.vertex_groups):
            continue
        group = obj.vertex_groups[weight.group]
        _rig, bone = _group_bone(rigs, group.name, deform_only=True)
        if bone:
            influences.append((group.name, weight.weight))
    return sorted(influences, key=lambda item: (-item[1], item[0]))


class WPBA_OT_activate_group(bpy.types.Operator):
    bl_idname = "wp_bone_assist.activate_group"
    bl_label = "頂点グループに切り替え"
    bl_description = "このボーンの頂点グループを編集対象にする"

    group_name: StringProperty(options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return _enabled(context) and _paint_object(context) is not None

    def execute(self, context):
        obj = _paint_object(context)
        group = obj.vertex_groups.get(self.group_name)
        if group is None:
            self.report({"WARNING"}, "頂点グループが見つかりません")
            return {"CANCELLED"}
        obj.vertex_groups.active_index = group.index
        _redraw_viewports()
        return {"FINISHED"}


class WPBA_OT_browse_vertex(bpy.types.Operator):
    bl_idname = "wp_bone_assist.browse_vertex"
    bl_label = "表示する頂点を切り替え"
    bl_description = "選択中の別の頂点を表示する"

    direction: IntProperty(default=1, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        obj = _paint_object(context)
        return bool(_enabled(context) and obj and obj.data.use_paint_mask_vertex)

    def execute(self, context):
        state = _selection(_paint_object(context).data)
        if state.count < 2:
            return {"CANCELLED"}
        if self.direction > 0:
            index = state.flags.find(_SELECTED, state.index + 1)
            state.index = index if index >= 0 else state.flags.find(_SELECTED)
        else:
            index = state.flags.rfind(_SELECTED, 0, state.index)
            state.index = index if index >= 0 else state.flags.rfind(_SELECTED)
        _redraw_viewports()
        return {"FINISHED"}


class WPBA_PT_sidebar(bpy.types.Panel):
    bl_idname = "WPBA_PT_sidebar"
    bl_label = "ウェイトペイント支援"
    bl_category = "ウェイト支援"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"

    @classmethod
    def poll(cls, context):
        return _paint_object(context) is not None

    def draw(self, context):
        layout = self.layout
        layout.prop(context.window_manager, _SETTING, text="支援表示を有効にする", toggle=True)
        if not _enabled(context):
            return

        obj = _paint_object(context)
        rigs = tuple(_rigs(obj))
        if not rigs:
            layout.label(text="アーマチュアが見つかりません", icon="INFO")
            return

        mesh = obj.data
        if not mesh.use_paint_mask_vertex:
            layout.label(text="頂点選択マスクが必要です", icon="INFO")
            return

        state = _selection(mesh)
        if not 0 <= state.index < len(mesh.vertices):
            layout.label(text="頂点を選択してください", icon="VERTEXSEL")
            return

        header = layout.row(align=True)
        header.label(text=f"頂点 #{state.index}", icon="VERTEXSEL")
        if state.count > 1:
            header.label(text=f"{state.count} 頂点を選択中")
            header.operator(WPBA_OT_browse_vertex.bl_idname, text="", icon="TRIA_LEFT").direction = -1
            header.operator(WPBA_OT_browse_vertex.bl_idname, text="", icon="TRIA_RIGHT").direction = 1

        influences = _influences(obj, state.index, rigs)
        if not influences:
            layout.label(text="ボーンのウェイトがありません")
            return

        active = obj.vertex_groups.active
        for name, value in influences:
            row = layout.split(factor=0.72, align=True)
            button = row.operator(
                WPBA_OT_activate_group.bl_idname,
                text=name,
                icon="BONE_DATA",
                depress=bool(active and active.name == name),
                translate=False,
            )
            button.group_name = name
            value_label = row.row()
            value_label.alignment = "RIGHT"
            value_label.label(text=f"{value:.5g}", translate=False)


def _active_group():
    context = bpy.context
    if not _enabled(context):
        return None, None, None
    obj = _paint_object(context)
    if obj is None or obj.vertex_groups.active is None:
        return None, None, None
    name = obj.vertex_groups.active.name
    rig, bone = _group_bone(_rigs(obj), name)
    return name, rig, bone


def _draw_bone():
    global _line_shader
    _name, rig, bone = _active_group()
    if not bone or bone.bone.hide:
        return
    context = bpy.context
    if not rig.visible_get(view_layer=context.view_layer, viewport=context.space_data):
        return

    evaluated = rig.evaluated_get(context.evaluated_depsgraph_get())
    pose = evaluated.pose.bones.get(bone.name)
    if not pose:
        return
    matrix = evaluated.matrix_world
    points = (matrix @ pose.head, matrix @ pose.tail)
    if _line_shader is None:
        _line_shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    batch = batch_for_shader(_line_shader, "LINES", {"pos": points})
    previous_depth = gpu.state.depth_test_get()
    previous_mask = gpu.state.depth_mask_get()
    previous_blend = gpu.state.blend_get()
    try:
        gpu.state.depth_test_set("NONE")
        gpu.state.depth_mask_set(False)
        gpu.state.blend_set("ALPHA")
        _line_shader.bind()
        _line_shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
        for width, color in ((8.0, (0.09, 0.05, 0.02, 0.9)), (5.0, _AMBER)):
            _line_shader.uniform_float("lineWidth", width)
            _line_shader.uniform_float("color", color)
            batch.draw(_line_shader)
    finally:
        gpu.state.blend_set(previous_blend)
        gpu.state.depth_mask_set(previous_mask)
        gpu.state.depth_test_set(previous_depth)


def _hud_font():
    global _font_id, _font_path
    if _font_id is None:
        directory = bpy.utils.system_resource("DATAFILES", path="fonts")
        path = Path(directory) / "Noto Sans CJK Regular.woff2" if directory else None
        _font_id = 0
        if path and path.is_file():
            loaded = blf.load(str(path))
            if loaded != -1:
                _font_id, _font_path = loaded, str(path)
    return _font_id


def _draw_hud():
    global _fill_shader
    context = bpy.context
    if not _enabled(context) or _paint_object(context) is None:
        return
    name, rig, _bone = _active_group()
    if rig:
        label = f"編集中のボーン  {name}"
    elif name:
        label = f"対応するボーンなし  {name}"
    else:
        label = "編集中のボーンなし"

    region = context.region
    space = context.space_data
    right = region.width
    bottom = 0
    for other in context.area.regions:
        if space.show_region_ui and other.type == "UI" and other.width > 1 and other.x > region.x:
            right = min(right, other.x - region.x)
        if (
            space.show_region_asset_shelf
            and other.type in {"ASSET_SHELF", "ASSET_SHELF_HEADER"}
            and other.height > 1
        ):
            bottom = max(bottom, other.y + other.height - region.y)

    scale = context.preferences.system.ui_scale
    margin, padding = 12 * scale, 9 * scale
    max_width = right - 2 * (margin + padding)
    height = 31 * scale
    if max_width <= 30 or bottom + height + 2 * margin > region.height:
        return

    font = _hud_font()
    blf.size(font, 14 * scale)
    text_width, _ = blf.dimensions(font, label)
    if text_width > max_width:
        while label and blf.dimensions(font, label + "…")[0] > max_width:
            label = label[:-1]
        label += "…"
        text_width, _ = blf.dimensions(font, label)

    x = right - margin - padding * 2 - text_width
    y = bottom + margin
    width = text_width + padding * 2
    if _fill_shader is None:
        _fill_shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    batch = batch_for_shader(
        _fill_shader, "TRI_FAN",
        {"pos": ((x, y), (x + width, y), (x + width, y + height), (x, y + height))},
    )
    previous_blend = gpu.state.blend_get()
    try:
        gpu.state.blend_set("ALPHA")
        _fill_shader.bind()
        _fill_shader.uniform_float("color", (0.035, 0.04, 0.05, 0.92))
        batch.draw(_fill_shader)
    finally:
        gpu.state.blend_set(previous_blend)
    blf.position(font, x + padding, y + 9 * scale, 0)
    blf.color(font, *(_AMBER if rig else (0.9, 0.9, 0.9, 1.0)))
    blf.draw(font, label)


_CLASSES = (WPBA_OT_activate_group, WPBA_OT_browse_vertex, WPBA_PT_sidebar)
_HANDLERS = (
    (bpy.app.handlers.depsgraph_update_post, _mesh_updated),
    (bpy.app.handlers.load_pre, _reset_selection),
    (bpy.app.handlers.undo_post, _reset_selection),
    (bpy.app.handlers.redo_post, _reset_selection),
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    setattr(
        bpy.types.WindowManager,
        _SETTING,
        BoolProperty(
            name="支援表示を有効にする",
            description="ボーンの強調表示と頂点ウェイトの確認を有効にする",
            default=True,
            update=_toggle_changed,
        ),
    )
    for handlers, callback in _HANDLERS:
        handlers.append(callback)
    for callback, phase in ((_draw_bone, "POST_VIEW"), (_draw_hud, "POST_PIXEL")):
        _draw_handles.append(bpy.types.SpaceView3D.draw_handler_add(callback, (), "WINDOW", phase))
    _redraw_viewports()


def unregister():
    global _font_id, _font_path, _line_shader, _fill_shader
    for handle in _draw_handles:
        bpy.types.SpaceView3D.draw_handler_remove(handle, "WINDOW")
    _draw_handles.clear()
    for handlers, callback in _HANDLERS:
        handlers.remove(callback)
    if bpy.app.timers.is_registered(_redraw_after_selection_delay):
        bpy.app.timers.unregister(_redraw_after_selection_delay)
    _reset_selection()
    delattr(bpy.types.WindowManager, _SETTING)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
    if _font_path is not None:
        blf.unload(_font_path)
    _font_id = _font_path = _line_shader = _fill_shader = None
    _redraw_viewports()
