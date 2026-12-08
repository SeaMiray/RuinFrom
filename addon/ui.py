# SPDX-License-Identifier: GPL-3.0-or-later
import bpy
import gpu
from bpy.props import BoolProperty, EnumProperty, StringProperty
from bpy_extras.view3d_utils import location_3d_to_region_2d, region_2d_to_location_3d
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

from . import session, settings
from .native import GenerationError


class ObjectMode:
    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and session.core is not None and session.core.library is not None


class PreviewMode(ObjectMode):
    @classmethod
    def poll(cls, context):
        return super().poll(context) and session.editable(context.active_object)


def run(operator, action):
    try:
        action()
        return {"FINISHED"}
    except GenerationError as exc:
        operator.report({"WARNING"}, str(exc))
        return {"CANCELLED"}
    except (RuntimeError, ValueError, TypeError, KeyError) as exc:
        print(f"RuinFrom: {exc}")
        operator.report({"ERROR"}, "RuinFrom の操作を完了できませんでした。")
        return {"CANCELLED"}


class RFCreate(ObjectMode, bpy.types.Operator):
    bl_idname = "ruinfrom.create"
    bl_label = "丸波トタンの原板を作成"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        return run(self, lambda: session.create(context))


class RFBake(PreviewMode, bpy.types.Operator):
    bl_idname = "ruinfrom.bake"
    bl_label = "この形を確定複製"
    bl_description = "現在の設定で、編集できる独立したメッシュを作成します"
    bl_options = {"UNDO"}

    def execute(self, context):
        obj = context.active_object
        return run(self, lambda: session.capture(context, obj, obj.rf_settings.placement))


class RFRestore(ObjectMode, bpy.types.Operator):
    bl_idname = "ruinfrom.restore"
    bl_label = "設定から原板を作成"
    bl_description = "確定時の生成設定を編集できる新しい原板に読み込みます"
    bl_options = {"UNDO"}

    placement: EnumProperty(items=settings.PLACEMENT)
    upgrade: BoolProperty(default=False, options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return super().poll(context) and obj is not None and obj.type == "MESH" and obj.get("rf_role") == "baked"

    def execute(self, context):
        obj = context.active_object
        return run(self, lambda: session.create(context, session.read_record(obj, self.upgrade), obj, self.placement))


class RFReplace(ObjectMode, bpy.types.Operator):
    bl_idname = "ruinfrom.replace"
    bl_label = "既存原板の設定を置き換え"
    bl_options = {"UNDO"}
    target_name: StringProperty(name="置き換える原板")

    @classmethod
    def poll(cls, context):
        return RFRestore.poll(context)

    def invoke(self, context, event):
        source = context.active_object.get("rf_source")
        self.target_name = next((o.name for o in context.scene.objects
                                 if session.editable(o) and o.get("rf_id") == source), "")
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop_search(self, "target_name", context.scene, "objects")
        self.layout.label(text="選択した確定品の設定で、原板の形を更新します。")

    def execute(self, context):
        target = context.view_layer.objects.get(self.target_name)
        if not session.editable(target):
            self.report({"WARNING"}, "置き換える原板を選んでください。")
            return {"CANCELLED"}

        return run(self, lambda: session.replace(context, target, session.read_record(context.active_object)))


class RFMigrate(PreviewMode, bpy.types.Operator):
    bl_idname = "ruinfrom.migrate"
    bl_label = "現行版で原板を更新"
    bl_description = "現行の生成器で更新を試します。形が変わる場合があります"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        return super().poll(context) and session.needs_migration(context.active_object)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        return run(self, lambda: session.migrate_preview(context.active_object))


class RFRevert(PreviewMode, bpy.types.Operator):
    bl_idname = "ruinfrom.revert"
    bl_label = "有効な設定に戻す"
    bl_description = "直前に表示できた形と同じ設定を読み込みます"
    bl_options = {"UNDO"}

    def execute(self, context):
        obj = context.active_object

        def revert():
            record = session.read_record(obj)
            settings.apply(obj, record["settings"])
            obj["rf_display_input"] = session.input_token(obj)
            session.clear_error(obj)

        return run(self, revert)


class RFSelect(PreviewMode, bpy.types.Operator):
    bl_idname = "ruinfrom.choose_place"
    bl_label = "傷める場所を選択"
    bl_options = {"UNDO"}
    value: StringProperty()

    def execute(self, context):
        cfg = context.active_object.rf_settings
        if self.value in {"H", "V"} and cfg.kind == "3":
            notch = cfg.combined_notch
            if notch.axis == self.value:
                return {"CANCELLED"}
            position = notch.position_mm
            notch.axis = self.value
            notch.position_mm = position
        elif self.value in {"0", "1", "2", "3"}:
            if cfg.kind == "3":
                group, field_name = cfg.combined_fold, "corner"
            elif cfg.kind == "2":
                group, field_name = cfg.fold, "corner"
            elif cfg.kind == "1":
                group, field_name = cfg.notch, "edge"
            else:
                return {"CANCELLED"}
            if getattr(group, field_name) == self.value:
                return {"CANCELLED"}
            setattr(group, field_name, self.value)
        else:
            return {"CANCELLED"}
        return {"FINISHED"}


class RFSeed(PreviewMode, bpy.types.Operator):
    bl_idname = "ruinfrom.change_seed"
    bl_label = "別の輪郭"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        return super().poll(context) and context.active_object.rf_settings.kind in {"1", "3"}

    def execute(self, context):
        cfg = context.active_object.rf_settings
        n = cfg.combined_notch if cfg.kind == "3" else cfg.notch
        n.seed = (n.seed + 1) % (2**31)
        return {"FINISHED"}


class RFSelectBaked(ObjectMode, bpy.types.Operator):
    bl_idname = "ruinfrom.select_baked"
    bl_label = "今の確定品を選択"

    def execute(self, context):
        obj = context.active_object
        uid = session.completed.get(obj.session_uid) if obj else None
        new = next((o for o in context.view_layer.objects if o.session_uid == uid), None)
        if not new:
            return {"CANCELLED"}
        session.activate(context, new)
        return {"FINISHED"}


def source_preview(context, baked):
    source_id = baked.get("rf_source") if baked else None
    if not source_id:
        return None
    candidates = [obj for obj in context.view_layer.objects
                  if obj.get("rf_role") == "preview" and obj.get("rf_id") == source_id]
    return min(candidates, key=lambda obj: obj.session_uid, default=None)


class RFRevealPreview(bpy.types.Operator):
    bl_idname = "ruinfrom.reveal_preview"
    bl_label = "元の原板を表示して選択"
    bl_description = "元の原板を表示し、調整に戻ります"
    bl_options = {"UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (context.mode == "OBJECT" and obj is not None and obj.get("rf_role") == "baked"
                and source_preview(context, obj) is not None)

    def execute(self, context):
        obj = source_preview(context, context.active_object)
        if obj is None:
            return {"CANCELLED"}
        layer = context.view_layer
        viewport = context.space_data if context.area and context.area.type == "VIEW_3D" else None
        was_hidden = obj.hide_get(view_layer=layer)
        obj.hide_set(False, view_layer=layer)
        if not obj.visible_get(view_layer=layer, viewport=viewport):
            obj.hide_set(was_hidden, view_layer=layer)
            self.report({"WARNING"}, "原板のコレクションまたはビューポートの表示設定を確認してください。")
            return {"CANCELLED"}
        session.activate(context, obj)
        return {"FINISHED"}


class RFViewFront(bpy.types.Operator):
    bl_idname = "ruinfrom.view_front"
    bl_label = "板の正面を見る"
    bl_description = "この板の正面を向き、板全体を表示します"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return (context.area is not None and context.area.type == "VIEW_3D"
                and obj is not None and obj.type == "MESH" and obj.get("rf_role") in {"preview", "baked"}
                and bool(obj.data.vertices))

    def execute(self, context):
        obj = context.active_object
        view = context.space_data.region_3d
        transform = obj.matrix_world
        basis = transform.to_3x3()
        try:
            outward = (basis.inverted().transposed() @ Vector((0, -1, 0))).normalized()
        except ValueError:
            outward = Vector((0, 0, 0))
        right = (basis @ Vector((0, 0, 1))).cross(outward).normalized()
        if not outward.length or not right.length:
            self.report({"WARNING"}, "板のスケールを確認してください。")
            return {"CANCELLED"}
        up = outward.cross(right)
        center = sum((Vector(point) for point in obj.bound_box), Vector((0, 0, 0))) / 8
        extent = max((basis @ (Vector(point) - center)).length for point in obj.bound_box)
        view.view_rotation = Matrix((right, up, outward)).transposed().to_quaternion()
        view.view_perspective = "ORTHO"
        world_center = transform @ center
        view.view_location = world_center
        view.view_distance = max(0.01, extent * 3.2)
        space = context.space_data
        regions = {region.type: region for region in context.area.regions}
        region = regions.get("WINDOW")
        sidebar = regions.get("UI")
        toolbar = regions.get("TOOLS")
        if region and sidebar and space.show_region_ui and context.preferences.system.use_region_overlap:
            left = toolbar.width if toolbar and space.show_region_toolbar else 0
            right = region.width - sidebar.width
            if right - left >= 80:
                view.update()
                projected = [location_3d_to_region_2d(region, view, transform @ Vector(p)) for p in obj.bound_box]
                if all(point is not None for point in projected):
                    board_width = max(point.x for point in projected) - min(point.x for point in projected)
                    view.view_distance *= max(1.0, board_width / (right - left - 24))
                    view.update()
                    visible_center = ((left + right) / 2, region.height / 2)
                    at_visible_center = region_2d_to_location_3d(region, view, visible_center, world_center)
                    view.view_location = 2 * world_center - at_visible_center
        context.area.tag_redraw()
        return {"FINISHED"}


def chosen(layout, value, label, current):
    layout.operator(RFSelect.bl_idname, text=label, depress=value == current,
                    icon="CHECKMARK" if value == current else "NONE").value = value


def wrapped(layout, message, icon="NONE"):
    layout.label_multiline(text=message, icon=icon, max_lines=0)


def panel_width():
    ctx = bpy.context
    return ctx.region.width / ctx.preferences.system.ui_scale if ctx.region else 230


def field(layout, group, prop, error, key, unit="", label=None):
    layout.use_property_split = False
    name = label or group.bl_rna.properties[prop].name
    column = layout.column(align=True)
    caption = f"{name} ({unit})" if unit else name
    width = panel_width()
    label_width = sum(6 if char.isascii() else 13 for char in caption)
    if width >= 195 and label_width <= (width - 45) * 0.56:
        controls = column.split(factor=0.57, align=True)
    else:
        controls = column
    controls.label(text=caption)
    controls.prop(group, prop, text="", slider=prop in {"roughness", "crush", "angle"})
    if error and error.field == key:
        wrapped(column, str(error), "ERROR")


def draw_board(layout, cfg, error):
    header, panel = layout.panel("board", default_closed=cfg.kind != "0")
    title = f"板の寸法  {cfg.width:g} × {cfg.height:g} mm" if panel_width() >= 215 else "板の寸法"
    header.label(text=title)
    if panel:
        for name, key in (("width", 1), ("height", 2), ("thickness", 5)):
            field(panel, cfg, name, error, key, "mm")
        panel.separator()
        panel.label(text="波形")
        field(panel, cfg, "pitch", error, 3, "mm")
        field(panel, cfg, "wave_height", error, 4, "mm")


def draw_damage(layout, cfg, error):
    f = cfg.combined_fold if cfg.kind == "3" else cfg.fold
    n = cfg.combined_notch if cfg.kind == "3" else cfg.notch
    if cfg.kind != "0":
        layout.label(text="場所（板の正面から）")
    if cfg.kind in {"2", "3"}:
        for indices in ((3, 2), (0, 1)):
            row = layout.row(align=True)
            for i in indices:
                chosen(row, str(i), settings.CORNERS[i], f.corner)
    if cfg.kind == "1":
        for indices in ((2,), (3, 1), (0,)):
            row = layout.row(align=True)
            for i in indices:
                chosen(row, str(i), settings.EDGES[i], n.edge)
    if cfg.kind == "3":
        corner = int(f.corner)
        row = layout.row(align=True)
        chosen(row, "H", settings.EDGES[2 if corner >= 2 else 0], n.axis)
        chosen(row, "V", settings.EDGES[1 if corner in (1, 2) else 3], n.axis)

    if cfg.kind in {"1", "3"}:
        box = layout.box()
        if cfg.kind == "3":
            box.label(text="欠け")
            origin = settings.CORNERS[int(f.corner)] + "の角から"
        else:
            origin = "左端から" if int(n.edge) % 2 == 0 else "下端から"
        field(box, n, "position_mm", error, 7, "mm", origin + "の距離")
        field(box, n, "width", error, 8, "mm")
        field(box, n, "depth", error, 9, "mm")
        header, details = layout.panel("notch", default_closed=True)
        header.label(text="欠けの詳細")
        if details:
            field(details, n, "roughness", error, 10)
            details.prop(n, "seed")
            details.operator(RFSeed.bl_idname)
            field(details, n, "rust_width", error, 11, "mm")
    if cfg.kind in {"2", "3"}:
        box = layout.box()
        if cfg.kind == "3":
            box.label(text="めくれ")
        field(box, f, "size", error, 15, "mm")
        box.row(align=True).prop(f, "direction", expand=True)
        field(box, f, "angle", error, 12, "°")
        header, details = layout.panel("fold", default_closed=True)
        header.label(text="曲げの詳細")
        if details:
            field(details, f, "tilt", error, 13, "°")
            field(details, f, "radius", error, 16, "mm")
            field(details, f, "crush", error, 14)


class RFPanel(bpy.types.Panel):
    bl_idname = "VIEW3D_PT_ruinfrom"
    bl_label = "RuinFrom"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RuinFrom"

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        role = obj.get("rf_role") if obj and obj.type == "MESH" else None
        if role in {"preview", "baked"}:
            wrapped(layout, ("原板" if role == "preview" else "確定品") + " · " + obj.name)
        if context.mode != "OBJECT":
            layout.label(text="調整はオブジェクトモードで行います。")
            return
        from . import weather_ui
        if weather_ui.draw(layout, context, obj):
            return
        if role in {"preview", "baked"}:
            layout.operator(RFViewFront.bl_idname, icon="VIEW_ORTHO")
        if role == "baked":
            original = source_preview(context, obj)
            if original and original.hide_get(view_layer=context.view_layer):
                layout.operator(RFRevealPreview.bl_idname, icon="HIDE_OFF")
        if session.core.error:
            wrapped(layout, session.core.error, "ERROR")
            return
        if role == "baked":
            try:
                session.read_record(obj)
            except GenerationError as exc:
                wrapped(layout, str(exc), "ERROR")
                try:
                    session.read_record(obj, True)
                except GenerationError:
                    return
                layout.operator(RFRestore.bl_idname, text="現行版で原板を作成").upgrade = True
                return
            layout.label(text="確定時の設定を使用")
            layout.operator(RFRestore.bl_idname, icon="DUPLICATE")
            header, panel = layout.panel("restore_options", default_closed=True)
            header.label(text="その他の操作")
            if panel:
                panel.operator(RFRestore.bl_idname, text="同じ位置に原板を作成").placement = "SAME"
                panel.operator(RFReplace.bl_idname)
            return
        if role != "preview":
            header, legacy = layout.panel("legacy_board", default_closed=True)
            header.label(text="丸波トタンの試作")
            if legacy:
                legacy.operator(RFCreate.bl_idname, icon="ADD")
            return
        if not session.editable(obj):
            layout.label(text="この原板の設定は読み取り専用です。")
            return
        if session.needs_migration(obj):
            wrapped(layout, "この原板は以前の生成器で作られています。更新すると形が変わる場合があります。")
            layout.operator(RFMigrate.bl_idname)
            error = session.preview_error(obj)
            if error:
                wrapped(layout, str(error), "ERROR")
            return
        cfg = obj.rf_settings
        changed = session.input_token(obj) != obj.get("rf_display_input")
        error = session.preview_error(obj)
        layout.prop(cfg, "kind", text="傷み方")
        if error:
            box = layout.box()
            wrapped(box, str(error), "ERROR")
            box.label(text="直前の形を表示中")
            box.operator(RFRevert.bl_idname)
        elif changed:
            layout.label(text="プレビュー更新待ち", icon="TIME")
        layout.prop(cfg, "placement")
        row = layout.row()
        row.enabled = error is None
        row.scale_y = 1.35
        row.operator(RFBake.bl_idname, icon="DUPLICATE")
        uid = session.completed.get(obj.session_uid)
        baked = next((o for o in context.view_layer.objects if o.session_uid == uid), None) if uid else None
        if baked and not changed and not error:
            wrapped(layout, baked.name + " を作成", "CHECKMARK")
            layout.operator(RFSelectBaked.bl_idname)
        layout.separator()
        draw_damage(layout, cfg, error)
        draw_board(layout, cfg, error)
        header, panel = layout.panel("masks", default_closed=True)
        header.label(text="マスク設定")
        if panel:
            panel.prop(cfg, "appearance_seed")


def draw_guides():
    ctx = bpy.context
    obj = ctx.active_object
    if not session.editable(obj) or not ctx.space_data.overlay.show_overlays:
        return
    cfg = obj.rf_settings
    if cfg.kind == "0" or "rf_record" not in obj:
        return
    try:
        meters = session.read_record(obj)["meters"]
    except GenerationError:
        return
    w, h = cfg.width / 2000, cfg.height / 1000
    if not (w > 0.0 and h > 0.0):
        return
    corners = [Vector(p) for p in [(-w, 0, 0), (w, 0, 0), (w, 0, h), (-w, 0, h)]]
    shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    shader.bind()
    shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    shader.uniform_float("lineWidth", 2.5)

    def lines(points, color):
        if not points:
            return
        coords = [obj.matrix_world @ (Vector(p) / meters) for p in points]
        batch = batch_for_shader(shader, "LINES", {"pos": coords})
        shader.uniform_float("color", color)
        batch.draw(shader)

    if cfg.kind in {"1", "3"}:
        n = cfg.combined_notch if cfg.kind == "3" else cfg.notch
        edge = settings.edge_number(n, cfg)
        a, b = corners[edge], corners[(edge + 1) % 4]
        corner = int(cfg.combined_fold.corner) if cfg.kind == "3" else None
        position = 1 - n.position if settings.reverse_position(edge, corner) else n.position
        half = n.width / (b - a).length / 2000
        center = a.lerp(b, position)
        inward = Vector((-(b - a).z, 0, (b - a).x)).normalized()
        marker = min(0.026, (b - a).length * 0.15)
        lines([a.lerp(b, max(0, position - half)), a.lerp(b, min(1, position + half)),
               center - inward * marker * 0.35, center + inward * marker],
              (1.0, 0.89, 0.24, 1.0))
    if cfg.kind in {"2", "3"}:
        points = []
        f = cfg.combined_fold if cfg.kind == "3" else cfg.fold
        corner = int(f.corner)
        pt = corners[corner]
        marker = min(w * 0.28, h * 0.15)
        for near in ((corner + 1) % 4, (corner + 3) % 4):
            points.extend([pt, pt + (corners[near] - pt).normalized() * marker])
        if session.input_token(obj) == obj.get("rf_display_input"):
            guides = obj.get("rf_guides", [])
            points.extend(guides[i:i + 3] for i in range(0, len(guides), 3))
        lines(points, (0.31, 0.76, 1.0, 1.0))


CLASSES = (RFCreate, RFBake, RFRestore, RFReplace, RFMigrate, RFRevert, RFSelect, RFSeed,
           RFSelectBaked, RFRevealPreview, RFViewFront, RFPanel)
