# SPDX-License-Identifier: GPL-3.0-or-later
"""RuinFrom tools for weathering existing assets."""

import bpy
import gpu
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Vector
from mathutils.geometry import intersect_line_plane
import json

from . import corrosion, shell, weather
from .weather import WeatherError


KINDS = [
    ("RUST", "錆び落ち", "鋼の孔食、減肉、貫通、腐食による分離"),
    ("ROT", "木腐れ", "木目に沿った減肉と裂け"),
    ("WEAR", "縁の摩耗", "指定位置を削って角や縁を欠く"),
    ("BEND", "曲げ・めくれ", "折り線と動かす側を指定"),
    ("DENT", "打痕", "表面の一箇所を押し込む"),
]
LABELS = {key: label for key, label, _ in KINDS}


class RFWeatherControls(bpy.types.PropertyGroup):
    index: bpy.props.IntProperty(min=0)
    kind: bpy.props.EnumProperty(items=KINDS, update=weather.changed)
    enabled: bpy.props.BoolProperty(name="有効", default=True, update=weather.changed)
    amount: bpy.props.FloatProperty(name="進み具合", min=0, max=1, subtype="FACTOR", update=weather.changed)
    surface: bpy.props.FloatProperty(name="表面の広がり", min=0, max=1, subtype="FACTOR", update=weather.changed)
    loss: bpy.props.FloatProperty(name="失われる量", min=0, max=1, subtype="FACTOR", update=weather.changed)
    seed: bpy.props.IntProperty(name="Seed", min=0, update=weather.changed)
    low: bpy.props.FloatProperty(name="帯の下端 (m)", precision=4, update=weather.changed)
    high: bpy.props.FloatProperty(name="帯の上端 (m)", precision=4, update=weather.changed)
    feather: bpy.props.FloatProperty(name="境界のぼかし (m)", min=0, precision=4, update=weather.changed)
    size: bpy.props.FloatProperty(name="模様・加工の大きさ (m)", min=0.00001, precision=4, update=weather.changed)
    exposure: bpy.props.EnumProperty(
        name="水が届く面", default="OUTSIDE", update=weather.changed,
        items=[("OUTSIDE", "外面", "管の内面や開いた板の裏側を除く"),
               ("PICKED", "指定した面", "ビューで選んだ面から腐食させる"),
               ("ALL", "表裏・内外", "開いた板の裏側や管の内面も濡れる")],
    )
    thickness: bpy.props.FloatProperty(
        name="開いた板の厚み (m)", min=0, precision=5, update=weather.changed,
        description="閉じたメッシュの厚みは形状から取得。開いた板は 0 で表面仕上げのみ",
    )
    stain: bpy.props.FloatProperty(
        name="錆だれ", min=0, max=1, subtype="FACTOR", update=weather.changed)
    blister: bpy.props.FloatProperty(
        name="錆層の膨れ（板厚比）", min=0, max=1.5, default=0.6, update=weather.changed)
    precision: bpy.props.EnumProperty(
        name="メッシュの詳細度", default="ULTRA", update=weather.changed,
        items=[("STANDARD", "標準", "調整中のプレビュー向け"),
               ("FINE", "高精細", "孔の縁と断面の細部を生成する"),
               ("ULTRA", "最高精細", "薄い縁や細かい凹凸を実メッシュで生成する")],
    )
    relief: bpy.props.FloatProperty(
        name="腐食面の凹凸", min=0, max=1, subtype="FACTOR", update=weather.changed,
        description="孔の深さ方向の段差、縁の細かい凹凸、周囲の小さな孔食を調整します",
    )
    display: bpy.props.EnumProperty(
        name="表示",
        items=[("ORIGINAL", "元の形", ""), ("RANGE", "影響範囲", ""),
               ("SHAPE", "形状のみ", ""), ("FINAL", "仕上がり", "")],
        default="FINAL", update=weather.display_changed)
    same_position: bpy.props.BoolProperty(name="元の位置に確定", default=False)


def editing(context):
    active = context.active_object
    return weather.controller(active) if context.mode == "OBJECT" else None


class RFWeatherBegin(bpy.types.Operator):
    bl_idname = "ruinfrom.weather_begin"
    bl_label = "選択から始める"
    bl_options = {"REGISTER", "UNDO"}

    evaluated: bpy.props.BoolProperty(name="評価済みの見た目を取り込む", default=True)

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and any(o.type in {"MESH", "CURVE"} for o in context.selected_objects)

    def invoke(self, context, _event):
        if any(o.type == "CURVE" or o.modifiers for o in context.selected_objects):
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def execute(self, context):
        try:
            weather.begin(context, self.evaluated)
        except (WeatherError, RuntimeError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}


class RFWeatherRestore(bpy.types.Operator):
    bl_idname = "ruinfrom.weather_restore"
    bl_label = "劣化設定を開く"
    bl_options = {"REGISTER", "UNDO"}
    resume: bpy.props.BoolProperty(default=False)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == "OBJECT" and obj is not None and obj.get(weather.ROLE) == "RESULT"

    def execute(self, context):
        try:
            obj = context.active_object
            source = obj.get("rf_edit_source")
            if self.resume and source is not None:
                weather.reveal(context, source)
            else:
                weather.restore(context, obj)
        except (WeatherError, RuntimeError, ValueError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}


class RFWeatherEdit(bpy.types.Operator):
    bl_idname = "ruinfrom.weather_edit"
    bl_label = "劣化を編集"
    bl_options = {"REGISTER", "UNDO"}

    action: bpy.props.EnumProperty(items=[(key, key, "") for key in (
        "ADD", "REMOVE", "NEXT", "PREVIOUS", "UP", "DOWN", "VARIANT", "UPGRADE",
        "LEGACY", "CLEAR_WET", "CLEAR_PITS", "REFRESH", "CONFIRM", "CLOSE", "REVERT")])
    kind: bpy.props.EnumProperty(items=KINDS)

    @classmethod
    def poll(cls, context):
        return editing(context) is not None

    def execute(self, context):
        owner = editing(context)
        cfg = owner.rf_weather
        uid = owner.session_uid
        action = self.action
        try:
            if action == "CLOSE":
                weather.close(context, owner)
                return {"FINISHED"}
            if action == "CONFIRM":
                if owner["rf_effects"] != owner.get("rf_current") or uid in weather.errors:
                    raise WeatherError("設定を反映してから確定してください")
                weather.confirm(context, owner, cfg.same_position)
                return {"FINISHED"}
            if action in {"VARIANT", "UPGRADE"}:
                basis = owner["rf_basis"]
                stack = weather.effects(owner)
                if action == "UPGRADE":
                    stack = [shell.upgrade(effect) if effect["kind"] == "RUST" and effect.get("corrosion") != shell.VERSION
                             else effect for effect in stack]
                else:
                    for effect in stack:
                        effect["seed"] = (effect["seed"] + 1) % (2 ** 31)
                new = weather.activate(context, basis, owner.name.removesuffix(" · 劣化編集"), stack)
                try:
                    weather.rebuild(context, new)
                except Exception:
                    weather.close(context, new)
                    weather.choose(context, owner)
                    raise
                # Leave the preceding variant saved, and isolate the new preview.
                for obj in owner["rf_edit_collection"].objects:
                    obj.hide_set(True, view_layer=context.view_layer)
                new["rf_previous_edit"] = owner
                return {"FINISHED"}
            stack = weather.effects(owner)
            at = min(cfg.index, len(stack) - 1)
            if action == "ADD":
                stack.append(weather.default_effect(owner, self.kind))
                at = len(stack) - 1
            elif action == "REMOVE" and at >= 0:
                del stack[at]
                at = min(at, len(stack) - 1)
            elif action in {"NEXT", "PREVIOUS", "UP", "DOWN"} and stack:
                offset = -1 if action in {"PREVIOUS", "UP"} else 1
                other = min(len(stack) - 1, max(0, at + offset))
                if action in {"UP", "DOWN"}:
                    stack[at], stack[other] = stack[other], stack[at]
                at = other
            elif action == "REVERT":
                stack = json.loads(owner.get("rf_current", "[]"))
                at = min(at, len(stack) - 1)
            elif action == "LEGACY" and at >= 0 and stack[at]["kind"] == "RUST":
                stack[at] = corrosion.upgrade(stack[at])
            elif action in {"CLEAR_WET", "CLEAR_PITS"} and at >= 0:
                stack[at]["wet_faces" if action == "CLEAR_WET" else "pit_origins"] = {}
            weather.store(owner, stack)
            cfg.index = max(0, at)
            weather.load_controls(owner)
            if action == "REFRESH":
                weather.rebuild(context, owner)
                weather.pending.pop(uid, None)
            elif action not in {"NEXT", "PREVIOUS"}:
                weather.schedule(owner)
        except (WeatherError, RuntimeError, ValueError) as exc:
            weather.errors[uid] = str(exc)
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        return {"FINISHED"}


def viewport_ray(context, region, event):
    position = (event.mouse_x - region.x, event.mouse_y - region.y)
    rv = context.space_data.region_3d
    return (
        view3d_utils.region_2d_to_origin_3d(region, rv, position, clamp=1000),
        view3d_utils.region_2d_to_vector_3d(region, rv, position),
    )


def pick(context, owner, ray):
    origin, direction = ray
    best = None
    for obj in owner["rf_edit_collection"].objects:
        if obj.get(weather.ROLE) != "PREVIEW":
            continue
        matrix = obj.matrix_world
        inverse = matrix.inverted()
        success, point, normal, _ = obj.ray_cast(inverse @ origin, (inverse.to_3x3() @ direction).normalized())
        if success:
            world = matrix @ point
            distance = (world - origin).length_squared
            if best is None or distance < best[0]:
                best = (distance, obj["rf_part"], world, (inverse.to_3x3().transposed() @ normal).normalized())
    return best


class RFWeatherPick(bpy.types.Operator):
    bl_idname = "ruinfrom.weather_pick"
    bl_label = "ビューで指定"
    bl_options = {"REGISTER", "UNDO"}

    action: bpy.props.EnumProperty(items=[(key, key, "") for key in
        ("BAND", "PROTECT", "TARGET", "AXIS", "POINT", "FOLD", "WET", "PIT")])

    @classmethod
    def poll(cls, context):
        owner = editing(context)
        return owner is not None and weather.selected_effect(owner) is not None

    def invoke(self, context, _event):
        self.owner = editing(context)
        if not context.area or context.area.type != "VIEW_3D":
            return {"CANCELLED"}
        self.region = next((region for region in context.area.regions if region.type == "WINDOW"), None)
        if self.region is None or not context.space_data.region_3d:
            return {"CANCELLED"}
        self.hits = []
        self.previous_display = self.owner.rf_weather.display
        self.owner.rf_weather.display = (
            "ORIGINAL" if self.action in {"POINT", "AXIS", "FOLD", "WET", "PIT"} else "RANGE")
        try:
            weather.rebuild(context, self.owner)
        except (WeatherError, RuntimeError, ValueError) as exc:
            self.finish(context)
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        context.window_manager.modal_handler_add(self)
        self.hint(context)
        return {"RUNNING_MODAL"}

    def hint(self, context):
        labels = {
            "BAND": ("帯の下端をクリック", "帯の上端をクリック"),
            "PROTECT": ("保護する部品をクリック",),
            "TARGET": ("加工する部品をクリック",),
            "AXIS": ("棒の軸の始点をクリック", "同じ棒の軸の終点をクリック"),
            "POINT": ("加工箇所をクリック",),
            "FOLD": ("折り線の始点をクリック", "折り線の終点をクリック", "動かす側をクリック"),
            "WET": ("水が届く面をクリック",),
            "PIT": ("腐食孔の起点をクリック",),
        }
        context.area.header_text_set(labels[self.action][len(self.hits)] + "　Esc で戻る")

    def finish(self, context):
        if context.area:
            context.area.header_text_set(None)
            context.area.tag_redraw()
        if self.action not in {"PROTECT", "TARGET", "BAND"}:
            self.owner.rf_weather.display = self.previous_display
        weather.schedule(self.owner)

    def modal(self, context, event):
        if event.type in {"ESC", "RIGHTMOUSE"}:
            self.owner.rf_weather.display = self.previous_display
            self.finish(context)
            return {"CANCELLED"}
        if event.type not in {"LEFTMOUSE"} or event.value != "PRESS":
            return {"PASS_THROUGH"}
        if not (self.region.x <= event.mouse_x < self.region.x + self.region.width and
                self.region.y <= event.mouse_y < self.region.y + self.region.height):
            return {"PASS_THROUGH"}
        owner = self.owner
        basis = owner["rf_basis"]
        origin, step = Vector(basis["rf_origin"]), basis["rf_meters"]
        ray = viewport_ray(context, self.region, event)
        hit = pick(context, owner, ray)
        if self.action == "BAND":
            plane_normal = context.space_data.region_3d.view_rotation @ Vector((0, 0, 1))
            point = hit[2] if hit else intersect_line_plane(ray[0], ray[0] + ray[1], origin, plane_normal)
            if point is None:
                return {"RUNNING_MODAL"}
            hit = (None, None, point, None)
        if hit is None:
            self.report({"WARNING"}, "加工するメッシュ上を指定してください")
            return {"RUNNING_MODAL"}
        if self.action in {"FOLD", "AXIS"} and self.hits and hit[1] != self.hits[0][1]:
            self.report({"WARNING"}, "同じ部品上を指定してください")
            return {"RUNNING_MODAL"}
        self.hits.append(hit)
        count = {"BAND": 2, "AXIS": 2, "FOLD": 3}.get(self.action, 1)
        if len(self.hits) < count:
            self.hint(context)
            return {"RUNNING_MODAL"}
        stack = weather.effects(owner)
        effect = stack[owner.rf_weather.index]
        key = hit[1]
        first = (self.hits[0][2] - origin) * step
        if self.action == "BAND":
            effect["low"], effect["high"] = sorted(((p[2] - origin).z * step for p in self.hits))
        elif self.action in {"PROTECT", "TARGET"}:
            field = "protected" if self.action == "PROTECT" else "targets"
            keys = effect[field]
            keys.remove(key) if key in keys else keys.append(key)
        elif self.action == "POINT":
            effect["targets"] = [key]
            effect["point"] = list(first)
            effect["side"] = list(hit[3])
            effect["placed"] = True
        elif self.action in {"WET", "PIT"}:
            field = "wet_faces" if self.action == "WET" else "pit_origins"
            selected = effect.setdefault(field, {}).setdefault(key, [])
            location = [list(first), list(hit[3])]
            if self.action == "PIT" and location in selected:
                selected.remove(location)
            else:
                selected.append(location)
            if self.action == "WET":
                effect["exposure"] = "PICKED"
            elif effect.get("exposure") == "PICKED":
                wet_faces = effect["wet_faces"].setdefault(key, [])
                if location not in wet_faces:
                    wet_faces.append(location)
        else:
            axis = self.hits[1][2] - self.hits[0][2]
            if axis.length < 1e-7:
                self.hits.pop()
                return {"RUNNING_MODAL"}
            axis.normalize()
            if self.action == "AXIS":
                effect["axes"][key] = list(axis)
                effect["override"][key] = "BAR"
            else:
                side = self.hits[2][2] - self.hits[0][2]
                side -= axis * side.dot(axis)
                if side.length < 1e-7:
                    self.hits.pop()
                    return {"RUNNING_MODAL"}
                effect["targets"] = [key]
                effect["point"], effect["axis"], effect["side"] = list(first), list(axis), list(side.normalized())
                effect["placed"] = True
        weather.store(owner, stack)
        weather.load_controls(owner)
        self.finish(context)
        return {"FINISHED"}


def edit_button(layout, action, text, icon="NONE"):
    op = layout.operator(RFWeatherEdit.bl_idname, text=text, icon=icon)
    op.action = action
    return op


def pick_button(layout, action, text):
    layout.operator(RFWeatherPick.bl_idname, text=text, icon="EYEDROPPER").action = action


def draw(layout, context, obj):
    owner = editing(context)
    if owner is None:
        if obj and obj.get(weather.ROLE) == "RESULT":
            layout.operator(RFWeatherRestore.bl_idname, icon="RECOVER_LAST")
            if obj.get("rf_edit_source"):
                layout.operator(RFWeatherRestore.bl_idname, text="編集中の版へ戻る").resume = True
            return True
        if not obj or obj.get("rf_role") != "preview":
            layout.operator(RFWeatherBegin.bl_idname, icon="MODIFIER")
        return False
    cfg = owner.rf_weather
    stack = weather.effects(owner)
    effect = weather.selected_effect(owner)
    basis = owner.get("rf_basis")
    layout.label(text=f"対象 {len(basis.objects) if basis else 0} 部品")
    header, additions = layout.panel("weather_add", default_closed=bool(stack))
    header.label(text="劣化を追加")
    if additions:
        for key, label, _ in KINDS:
            edit_button(additions, "ADD", label).kind = key
    if effect:
        if len(stack) > 1:
            row = layout.row(align=True)
            edit_button(row, "PREVIOUS", "", "TRIA_LEFT")
            row.label(text=f"{cfg.index + 1}/{len(stack)}")
            edit_button(row, "NEXT", "", "TRIA_RIGHT")
        layout.prop(cfg, "kind", text="傷み方")
        if effect["kind"] in {"RUST", "ROT"}:
            pick_button(layout, "BAND", "高さの帯を指定")
        elif effect["kind"] == "BEND":
            pick_button(layout, "FOLD", "折り線と動かす側")
        else:
            pick_button(layout, "POINT", "加工箇所を指定")
        row = layout.row(align=True)
        pick_button(row, "PROTECT", f"保護 ({len(effect['protected'])})")
        pick_button(row, "TARGET", f"部品 ({len(effect['targets']) or '全'})")
        layout.prop(cfg, "amount", slider=True)
        if effect["kind"] == "RUST" and effect.get("corrosion") in {2, 3, shell.VERSION}:
            layout.prop(cfg, "exposure")
            row = layout.row(align=True)
            pick_button(row, "WET", "濡れる面を追加")
            pick_button(row, "PIT", "孔の起点を追加")
        if effect["kind"] == "RUST" and effect.get("corrosion") != shell.VERSION:
            edit_button(layout, "UPGRADE", "薄肉腐食で別案を作る", "DUPLICATE")
    layout.prop(cfg, "display")
    uid = owner.session_uid
    message = weather.errors.get(uid)
    stale = owner.get("rf_current") != owner.get("rf_effects")
    if message:
        box = layout.box()
        box.label(text="直前の形を表示中", icon="ERROR")
        from .ui import wrapped
        wrapped(box, message)
        edit_button(box, "REVERT", "表示中の設定へ戻す")
        if effect and effect["kind"] == "RUST" and effect.get("corrosion") == shell.VERSION:
            edit_button(box, "LEGACY", "この効果に従来方式を使う")
    elif stale or uid in weather.pending:
        layout.label(text="プレビュー更新待ち", icon="TIME")
    excess = sum(obj.get("rf_shell_budget_excess", 0) for obj in owner["rf_edit_collection"].objects
                 if obj.get(weather.ROLE) == "PREVIEW")
    if excess:
        layout.label(text=f"保護形状を保持 · 面数目安を {excess:,} 超過", icon="INFO")
    row = layout.row(align=True)
    row.enabled = not stale and not message and uid not in weather.pending
    edit_button(row, "VARIANT", "別案", "DUPLICATE")
    edit_button(row, "CONFIRM", "確定", "CHECKMARK")
    header, detail = layout.panel("weather_detail", default_closed=True)
    header.label(text="詳細設定")
    if detail:
        if effect:
            detail.prop(cfg, "enabled")
            detail.prop(cfg, "surface", slider=True)
            detail.prop(cfg, "loss", slider=True)
            detail.prop(cfg, "size")
            detail.prop(cfg, "seed")
            if effect["kind"] in {"RUST", "ROT"}:
                detail.prop(cfg, "low")
                detail.prop(cfg, "high")
                detail.prop(cfg, "feather")
            if effect["kind"] == "RUST":
                if effect.get("corrosion") in {2, 3, shell.VERSION}:
                    detail.prop(cfg, "thickness")
                    detail.prop(cfg, "stain", slider=True)
                    detail.prop(cfg, "precision")
                    if effect.get("corrosion") in {3, shell.VERSION}:
                        detail.prop(cfg, "relief", slider=True)
                    if effect.get("corrosion") == shell.VERSION:
                        detail.prop(cfg, "blister")
                        edit_button(detail, "LEGACY", "この効果に従来方式を使う")
                    if effect.get("wet_faces"):
                        edit_button(detail, "CLEAR_WET", "濡れる面の指定を消す")
                    if effect.get("pit_origins"):
                        edit_button(detail, "CLEAR_PITS", "孔の起点を消す")
                pick_button(detail, "AXIS", "棒の軸を指定")
            if effect["kind"] == "ROT" and effect.get("rot_model"):
                detail.prop(cfg, "precision")
                pick_button(detail, "AXIS", "木目の方向を指定")
            row = detail.row(align=True)
            edit_button(row, "UP", "", "TRIA_UP")
            edit_button(row, "DOWN", "", "TRIA_DOWN")
            edit_button(row, "REMOVE", "", "TRASH")
        detail.prop(cfg, "same_position")
        if cfg.same_position:
            detail.label(text="元のオブジェクトのレンダー表示を確認", icon="INFO")
        edit_button(detail, "REFRESH", "プレビューを更新", "FILE_REFRESH")
        edit_button(detail, "CLOSE", "編集を閉じる", "X")
    return True


def edges_of_box(obj, low=None, high=None):
    coords = [obj.matrix_world @ Vector(co) for co in obj.bound_box]
    if low is not None:
        bounds = [[min(p[i] for p in coords), max(p[i] for p in coords)] for i in range(3)]
        if low > bounds[2][1] or high < bounds[2][0]:
            return []
        bounds[2] = [max(low, bounds[2][0]), min(high, bounds[2][1])]
        coords = [Vector((bounds[0][x], bounds[1][y], bounds[2][z]))
                  for x, y, z in ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0),
                                  (1, 0, 0), (1, 0, 1), (1, 1, 1), (1, 1, 0))]
    return [coords[i] for edge in ((0, 1), (1, 2), (2, 3), (3, 0), (0, 4), (1, 5),
                                  (2, 6), (3, 7), (4, 5), (5, 6), (6, 7), (7, 4)) for i in edge]


def draw_guides():
    owner = editing(bpy.context)
    if not owner or owner.rf_weather.display != "RANGE":
        return
    effect = weather.selected_effect(owner)
    basis = owner.get("rf_basis")
    if not effect or not basis:
        return
    origin, meters = Vector(basis["rf_origin"]), basis["rf_meters"]
    low = origin.z + effect["low"] / meters
    high = origin.z + effect["high"] / meters
    protected, affected = [], []
    for obj in owner["rf_edit_collection"].objects:
        if obj.get(weather.ROLE) != "PREVIEW":
            continue
        key = obj["rf_part"]
        if key in effect["protected"]:
            protected.extend(edges_of_box(obj))
        elif weather.applies(effect, key):
            affected.extend(edges_of_box(obj, low, high))
    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    gpu.state.blend_set("ALPHA")
    try:
        for vertices, color in ((protected, (0.18, 0.65, 1.0, 0.9)), (affected, (1, 0.49, 0.08, 0.9))):
            if vertices:
                shader.bind()
                shader.uniform_float("color", color)
                batch_for_shader(shader, "LINES", {"pos": vertices}).draw(shader)
    finally:
        gpu.state.blend_set("NONE")


CLASSES = (RFWeatherControls, RFWeatherBegin, RFWeatherRestore, RFWeatherEdit, RFWeatherPick)
