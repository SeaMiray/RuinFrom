# SPDX-License-Identifier: GPL-3.0-or-later
"""State regressions. Run with Blender 5.3 in background mode."""
from pathlib import Path
import math
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blender_smoke import addon, session


def active():
    return bpy.context.active_object


def last_hash(obj):
    return obj.data["rf_fingerprint"]


def baked():
    return [obj for obj in bpy.context.scene.objects if obj.get("rf_role") == "baked"]


def evaluate_queue():
    # Blender does not run app timers between Python statements in a background script.
    session.tick()
    time.sleep(0.07)
    for _ in range(8):
        session.tick()


def active_matches_preview(obj):
    assert session.input_token(obj) == obj["rf_display_input"]
    saved = session.read_record(obj)
    assert last_hash(obj) == saved["fingerprint"]
    return saved


def check_empty_queue_and_bake():
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    source = active()
    initial = last_hash(source)
    source_id = source["rf_id"]
    assert source.hide_render
    evaluate_queue()

    # Shift-D and Alt-D are distinct Blender duplication paths. Simulate the
    # shared datablock and inherited custom properties of Alt-D.
    clone = source.copy()
    bpy.context.collection.objects.link(clone)
    assert clone["rf_id"] == source_id and clone.data == source.data
    session.activate(bpy.context, clone)
    clone.rf_settings.width = 739
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    first = baked()[0]
    assert clone["rf_id"] != source_id
    assert first["rf_source"] == clone["rf_id"]
    assert first.data != clone.data and clone.data != source.data
    assert first.data.name == first.name
    assert last_hash(source) == initial and source.rf_settings.width == 655
    assert active_matches_preview(clone)["settings"]["width"] == 0.739

    # An edit followed by immediate reselection still reaches the original.
    clone.rf_settings.width = 747
    session.activate(bpy.context, source)
    evaluate_queue()
    assert active() == source
    assert active_matches_preview(clone)["settings"]["width"] == 0.747
    assert last_hash(source) == initial
    session.activate(bpy.context, clone)
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    sibling = next(obj for obj in baked() if obj != first and obj["rf_source"] == first["rf_source"])
    session.activate(bpy.context, first)
    assert bpy.ops.ruinfrom.restore() == {"FINISHED"}
    assert active().location.x > sibling.location.x
    session.activate(bpy.context, source)

    source.rf_settings.kind = "2"
    source.rf_settings.fold.radius = 0.5
    assert not session.refresh(source)
    error = session.preview_error(source)
    assert error is not None and error.field == 16
    assert last_hash(source) == initial
    source.rf_settings.fold.radius = 25
    assert session.preview_error(source) is None

    # The preview is modifier-free, but Blender's direct Mesh API can still
    # edit an underlying vertex. Capture must reproduce the recorded input.
    other_layer = bpy.context.scene.view_layers.new("State regression")
    assert session.refresh(source)
    valid_vertex = source.data.vertices[0].co.copy()
    source.data.vertices[0].co.y += 0.3
    source.rf_settings.placement = "SAME"
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    same = active()
    assert same.get("rf_role") == "baked" and not same.hide_render
    assert source.hide_get(view_layer=bpy.context.view_layer)
    assert not source.hide_get(view_layer=other_layer)
    assert (same.data.vertices[0].co - valid_vertex).length < 1e-6
    assert not same.hide_get(view_layer=bpy.context.view_layer)
    assert bpy.ops.ruinfrom.reveal_preview() == {"FINISHED"}
    assert active() == source and not source.hide_get(view_layer=bpy.context.view_layer)
    bpy.context.scene.view_layers.remove(other_layer)
    return source, clone, first


def check_migration(source, saved_baked):
    session.activate(bpy.context, source)
    fingerprint = last_hash(source)
    successful_token = source["rf_display_input"]
    saved = session.read_record(source)
    saved["generator"] = "0.1.0"
    source["rf_record"] = session.encode(saved)
    source.rf_settings.fold.radius = 0.5
    assert session.needs_migration(source)
    assert not session.refresh(source)
    assert last_hash(source) == fingerprint
    assert source.rf_settings.fold.radius == 0.5

    prior = source.data
    old_raw = source["rf_record"]
    with patch.object(session.mesh, "build", side_effect=session.GenerationError("test")):
        try:
            session.migrate_preview(source)
        except session.GenerationError:
            pass
        else:
            raise AssertionError("Migration should fail when geometry generation fails.")
    assert source.data == prior and source["rf_record"] == old_raw
    assert source.rf_settings.fold.radius == 0.5

    session.migrate_preview(source)
    assert not session.needs_migration(source)
    assert source.rf_settings.fold.radius == 0.5
    assert source["rf_display_input"] == successful_token
    evaluate_queue()
    assert session.preview_error(source).field == 16

    target_raw = source["rf_record"]
    target_data = source.data
    target_draft = session.input_token(source)
    replacement = session.read_record(saved_baked)
    session.activate(bpy.context, saved_baked)
    source.hide_set(True, view_layer=bpy.context.view_layer)
    with patch.object(session, "write_preview", side_effect=RuntimeError("test")):
        try:
            session.replace(bpy.context, source, replacement)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Replacement should fail when Blender publication fails.")
    assert source.data == target_data and source["rf_record"] == target_raw
    assert session.input_token(source) == target_draft
    assert active() == saved_baked and source.hide_get(view_layer=bpy.context.view_layer)
    session.replace(bpy.context, source, replacement)
    assert active() == source and not source.hide_get(view_layer=bpy.context.view_layer)
    assert active_matches_preview(source)["fingerprint"] == replacement["fingerprint"]


def check_save(source, other):
    # The visible object can be invalid while an inactive object has a valid
    # pending edit. The save must retain both drafts and the last valid mesh.
    source.rf_settings.kind = "2"
    source.rf_settings.fold.radius = 0.5
    other.rf_settings.width = 748
    # A copied object may be saved before a timer or addon operator has run.
    # Deliberately reverse name order to catch owner selection by file order.
    copy = source.copy()
    copy.name = "AA-state copy"
    bpy.context.collection.objects.link(copy)
    copy_name = copy.name
    source_id = source["rf_id"]
    generation = last_hash(source)
    source_name, other_name = source.name, other.name
    with TemporaryDirectory() as folder:
        filepath = str(Path(folder) / "pending.blend")
        assert bpy.ops.wm.save_as_mainfile(filepath=filepath) == {"FINISHED"}
        assert bpy.ops.wm.open_mainfile(filepath=filepath) == {"FINISHED"}
    source, other = bpy.data.objects[source_name], bpy.data.objects[other_name]
    copy = bpy.data.objects[copy_name]
    assert source["rf_id"] == source_id and copy["rf_id"] != source_id and copy.data != source.data
    assert last_hash(source) == generation
    assert source.rf_settings.fold.radius == 0.5
    assert active_matches_preview(other)["settings"]["width"] == 0.748
    evaluate_queue()
    assert session.preview_error(source).field == 16
    assert bpy.ops.ruinfrom.revert() == {"FINISHED"}
    assert active_matches_preview(source)
    assert source.rf_settings.kind == "0" and source.rf_settings.fold.radius == 0.5


def check_undo():
    bpy.context.preferences.edit.use_global_undo = True
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    original_name = active().name
    baseline = last_hash(active())
    # Headless execution has no UI event history. Push the memfile snapshots
    # at the same stages as an interactive input and a completed operator.
    assert bpy.ops.ed.undo_push(message="RuinFrom before slider") == {"FINISHED"}
    active().rf_settings.width = 771
    assert bpy.ops.ed.undo_push(message="RuinFrom slider release") == {"FINISHED"}
    evaluate_queue()
    assert last_hash(active()) != baseline
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert active().name == original_name and active().rf_settings.width == 655
    evaluate_queue()
    assert last_hash(active()) == baseline
    assert bpy.ops.ed.redo() == {"FINISHED"}
    assert active().rf_settings.width == 771
    evaluate_queue()
    assert active_matches_preview(active())["settings"]["width"] == 0.771

    active().rf_settings.placement = "SAME"
    assert bpy.ops.ed.undo_push(message="RuinFrom before bake") == {"FINISHED"}
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    baked_name = active().name
    assert bpy.ops.ed.undo_push(message="RuinFrom baked") == {"FINISHED"}
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert active().name == original_name and not active().hide_get(view_layer=bpy.context.view_layer)
    assert bpy.data.objects.get(baked_name) is None
    assert bpy.ops.ed.redo() == {"FINISHED"}
    assert active().name == baked_name and active()["rf_role"] == "baked"
    assert bpy.data.objects[original_name].hide_get(view_layer=bpy.context.view_layer)

    fingerprint = last_hash(active())
    assert bpy.ops.ruinfrom.restore() == {"FINISHED"}
    restored_name = active().name
    assert active_matches_preview(active())["fingerprint"] == fingerprint
    assert bpy.ops.ed.undo_push(message="RuinFrom restore") == {"FINISHED"}
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert active().name == baked_name and bpy.data.objects.get(restored_name) is None
    assert bpy.ops.ed.redo() == {"FINISHED"}
    assert active().name == restored_name and active_matches_preview(active())["fingerprint"] == fingerprint


def disable_addon():
    if "--" in sys.argv:
        assert bpy.ops.preferences.addon_disable(module=addon.__name__) == {"FINISHED"}
    else:
        addon.unregister()


def check_cancel_pending():
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    obj = active()
    base = last_hash(obj)
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    removed = active()
    removed.rf_settings.width = 801
    session.tick()
    bpy.data.objects.remove(removed, do_unlink=True)
    session.activate(bpy.context, obj)
    evaluate_queue()
    assert last_hash(obj) == base and obj.rf_settings.width == 655

    obj.rf_settings.width = 813
    disable_addon()
    assert not bpy.app.timers.is_registered(session.tick)
    assert last_hash(obj) == base
    if "--" in sys.argv:
        assert bpy.ops.preferences.addon_enable(module=addon.__name__) == {"FINISHED"}
    else:
        addon.register()
    assert obj.rf_settings.width == 813
    evaluate_queue()
    assert active_matches_preview(obj)["settings"]["width"] == 0.813


def check_adaptive_debounce():
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    obj = active()
    evaluate_queue()
    uid = obj.session_uid
    session._publication_time[uid] = 0.110
    clock = [10_000.0]
    with patch.object(session.time, "monotonic", side_effect=lambda: clock[0]):
        obj.rf_settings.width = 775
        session.tick()
        assert math.isclose(session._pending[uid] - clock[0], session._QUIET_PERIOD)
        clock[0] += 0.012
        obj.rf_settings.width = 779
        session.tick()
        assert math.isclose(session._pending[uid] - clock[0], session._SLOW_QUIET)
        clock[0] += 0.05
        session.tick()
        assert session.read_record(obj)["settings"]["width"] == 0.655
        clock[0] += 0.09
        session.tick()
        assert active_matches_preview(obj)["settings"]["width"] == 0.779


def check_placement_scale():
    ctx = bpy.context
    ctx.scene.unit_settings.system = "METRIC"
    ctx.scene.unit_settings.scale_length = 0.01
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    obj = active()
    meters = session.read_record(obj)["meters"]
    assert math.isclose(meters, 0.01, rel_tol=1e-6)

    parent = bpy.data.objects.new("Placement parent", None)
    ctx.collection.objects.link(parent)
    parent.rotation_euler.z = 0.31
    parent.scale = (1.1, 0.8, 1.4)
    obj.parent = parent
    obj.rotation_euler.y = 0.29
    obj.scale = (1.4, 1.1, 0.9)
    ctx.scene.unit_settings.scale_length = 0.1
    obj.rf_settings.kind = "1"
    assert session.refresh(obj)
    assert session.read_record(obj)["meters"] == meters
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    result = next(o for o in baked() if o.get("rf_source") == obj["rf_id"])
    ctx.view_layer.update()
    inverse = obj.matrix_world.inverted()
    source_right = max(v[0] for v in obj.bound_box)
    result_left = min((inverse @ result.matrix_world @ Vector(v)).x for v in result.bound_box)
    assert result.parent == parent
    assert math.isclose(result_left - source_right, 0.05 / meters, abs_tol=2e-4)


def check_local_view():
    ctx = bpy.context
    area = next(a for a in ctx.window.screen.areas if a.type == "VIEW_3D")
    region = next(r for r in area.regions if r.type == "WINDOW")
    with ctx.temp_override(area=area, region=region):
        assert bpy.ops.view3d.localview(frame_selected=False) == {"FINISHED"}
        viewport = area.spaces.active
        try:
            assert viewport.local_view
            assert bpy.ops.ruinfrom.create() == {"FINISHED"}
            original = active()
            assert original.local_view_get(viewport)
            original.rf_settings.placement = "SAME"
            assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
            assert active().local_view_get(viewport)
            assert active().visible_get(view_layer=ctx.view_layer, viewport=viewport)
            assert bpy.ops.ruinfrom.restore() == {"FINISHED"}
            assert active().local_view_get(viewport)
        finally:
            assert bpy.ops.view3d.localview(frame_selected=False) == {"FINISHED"}


def check_hidden_destination():
    ctx = bpy.context
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    source = active()
    old_layer = ctx.view_layer.active_layer_collection
    hidden = bpy.data.collections.new("Hidden RuinFrom destination")
    ctx.scene.collection.children.link(hidden)
    ctx.view_layer.update()
    hidden_layer = ctx.view_layer.layer_collection.children[hidden.name]
    hidden_layer.hide_viewport = True

    def refuse(operator, **kwargs):
        ctx.view_layer.active_layer_collection = hidden_layer
        assert ctx.collection == hidden
        previous_active = active()
        objects = set(bpy.data.objects)
        meshes = set(bpy.data.meshes)
        assert operator(**kwargs) == {"CANCELLED"}
        assert active() == previous_active and previous_active.visible_get()
        assert set(bpy.data.objects) == objects and set(bpy.data.meshes) == meshes

    try:
        refuse(bpy.ops.ruinfrom.create)

        previous = source.data
        committed = source["rf_record"]
        source.rf_settings.width = 691
        for placement in ("SIDE", "SAME"):
            source.rf_settings.placement = placement
            refuse(bpy.ops.ruinfrom.bake)
            assert source.data == previous and source["rf_record"] == committed
            assert source.rf_settings.width == 691 and not source.hide_get()

        ctx.view_layer.active_layer_collection = old_layer
        assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
        assert active().get("rf_role") == "baked"
        for placement in ("SIDE", "SAME"):
            refuse(bpy.ops.ruinfrom.restore, placement=placement)
    finally:
        ctx.view_layer.active_layer_collection = old_layer
        bpy.data.collections.remove(hidden)


def check():
    source, other, first = check_empty_queue_and_bake()
    check_migration(source, first)
    check_save(source, other)
    check_undo()
    check_cancel_pending()
    check_adaptive_debounce()
    check_placement_scale()
    check_local_view()
    check_hidden_destination()
    disable_addon()
    print("RuinFrom state tests passed")


if __name__ == "__main__":
    check()
