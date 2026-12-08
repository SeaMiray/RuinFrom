# SPDX-License-Identifier: GPL-3.0-or-later
import json
import math
from threading import Lock
import time
from uuid import uuid4

import bpy
from bpy.app.handlers import persistent
from mathutils import Vector

from . import mesh, settings
from .native import GenerationError

VERSION = 1
GENERATOR = "0.2.0"
core = None
observed = {}
messages = {}
completed = {}
owners = {}
_error_input = {}
_pending = {}
_publication_time = {}
_queued = {}
_queue_lock = Lock()
_reconcile_all = True
_QUIET_PERIOD = 0.024
_SLOW_QUIET = 0.130
_SLOW_UPDATE = 0.100
_ACTIVE_POLL = 0.020
_IDLE_POLL = 0.040


def encode(values):
    return json.dumps(values, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def input_token(obj):
    # Preserve the identity of a malformed draft until the user changes it.
    return json.dumps(settings.collect(obj), sort_keys=True, separators=(",", ":"))


def is_number(value):
    return type(value) in (float, int) and math.isfinite(value)


def check_settings(values):
    def fields(data, numeric, integers, nested=()):
        return (isinstance(data, dict)
                and data.keys() == set(numeric) | set(integers) | set(nested)
                and all(is_number(data[key]) for key in numeric)
                and all(type(data[key]) is int for key in integers))

    if not fields(values, ("width", "height", "pitch", "wave_height", "thickness", "uv_scale"),
                  ("samples_per_wave", "appearance_seed"), ("notch", "fold")):
        raise ValueError
    notch, fold = values["notch"], values["fold"]
    if notch is not None and (not fields(notch, ("position", "width", "depth", "roughness", "rust_width"),
                                         ("edge", "seed")) or notch["edge"] not in range(4)):
        raise ValueError
    if fold is not None and (not fields(fold, ("size", "angle", "tilt", "radius", "crush"), ("corner",))
                             or fold["corner"] not in range(4)):
        raise ValueError
    if fold is not None and notch is not None and notch["edge"] not in (fold["corner"], (fold["corner"] - 1) % 4):
        raise ValueError


def read_record(obj, allow_new_core=False):
    try:
        data = json.loads(obj["rf_record"])
        if type(data["schema"]) is not int or data["schema"] != VERSION:
            raise ValueError
        if not is_number(data["meters"]) or data["meters"] <= 0:
            raise ValueError
        for key in ("generator", "core", "fingerprint"):
            if not isinstance(data[key], str) or not data[key]:
                raise ValueError
        check_settings(data["settings"])
        if not allow_new_core and not is_current(data):
            if obj.get("rf_role") == "preview":
                raise GenerationError("以前の生成コアで作られた原板です。現行版に更新できます。")
            raise GenerationError("確定時の生成コアがありません。現行版で復元を選べます。")
        return data
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        raise GenerationError("保存された生成設定を読み込めません。") from None


def is_current(record):
    return core is not None and record["generator"] == GENERATOR and record["core"] in core.plate_identities


def needs_migration(obj):
    try:
        return not is_current(read_record(obj, allow_new_core=True))
    except GenerationError:
        return False


def make_record(values, meters, generated):
    return encode(dict(schema=VERSION, generator=GENERATOR, core=core.identity, settings=values,
                       meters=meters, fingerprint=generated["rf_fingerprint"]))


def verify_fingerprint(generated, saved):
    if is_current(saved) and generated["rf_fingerprint"] != saved["fingerprint"]:
        raise GenerationError("生成した形が保存時の指紋と一致しません。")


def set_error(obj, token, error):
    uid = obj.session_uid
    messages[uid] = error
    _error_input[uid] = token


def clear_error(obj):
    uid = obj.session_uid
    messages.pop(uid, None)
    _error_input.pop(uid, None)


def preview_error(obj):
    uid = obj.session_uid
    return messages.get(uid) if _error_input.get(uid) == input_token(obj) else None


def write_preview(obj, generated, saved, guides, token):
    previous = obj.data
    keys = ("rf_record", "rf_display_input", "rf_guides")
    backup = {key: obj[key] for key in keys if key in obj}
    if "rf_guides" in backup:
        backup["rf_guides"] = list(backup["rf_guides"])
    try:
        obj["rf_record"] = saved
        obj["rf_display_input"] = token
        obj["rf_guides"] = guides
        obj.data = generated
    except Exception:
        if obj.data != previous:
            obj.data = previous
        for key in keys:
            if key in backup:
                obj[key] = backup[key]
            elif key in obj:
                del obj[key]
        raise
    remove_unused(previous)
    clear_error(obj)


def owner(obj):
    saved_key = obj.get("rf_id")
    key = saved_key if isinstance(saved_key, str) else None
    uid = obj.session_uid
    if key and key not in owners:
        # A duplicated Blender Object can be operated on before the next timer tick.
        candidates = (o.session_uid for o in bpy.data.objects if o.get("rf_role") == "preview"
                      and o.get("rf_id") == key)
        owners[key] = min(candidates, default=uid)
    if not key or owners[key] != uid:
        key = uuid4().hex
        obj["rf_id"] = key
    owners[key] = uid
    return key


def activate(ctx, obj):
    for other in ctx.selected_objects:
        if other != obj:
            other.select_set(False)
    obj.select_set(True)
    ctx.view_layer.objects.active = obj


def remove_unused(data):
    if data is not None and data.users == 0:
        bpy.data.meshes.remove(data)


def separate_preview_mesh(obj):
    if obj.data.users > 1:
        previous = obj.data
        obj.data = previous.copy()
        remove_unused(previous)


def place(ctx, obj, source, placement, source_id, meters):
    if source is None:
        obj.location = ctx.scene.cursor.location
        return
    ctx.view_layer.update()
    transform = source.matrix_world.copy()
    obj.parent = source.parent
    if source.parent:
        obj.parent_type = source.parent_type
        obj.parent_bone = source.parent_bone
        if source.parent_type in {"VERTEX", "VERTEX_3"}:
            obj.parent_vertices = source.parent_vertices
        obj.matrix_parent_inverse = source.matrix_parent_inverse
    if placement == "SIDE":
        try:
            inverse = transform.inverted()
        except ValueError:
            raise GenerationError("幅方向を計算できません。原板のスケールを確認してください。") from None
        related = [source]
        if source_id:
            related.extend(other for other in ctx.scene.objects if other.type == "MESH"
                           and other != source and other.get("rf_source") == source_id)
        right = max((inverse @ other.matrix_world @ Vector(point)).x
                    for other in related for point in other.bound_box)
        left = min(vertex.co.x for vertex in obj.data.vertices)
        transform.translation += transform.to_3x3() @ Vector((right - left + 0.05 / meters, 0, 0))
    obj.matrix_world = transform


def new_object(ctx, name, data):
    collection = ctx.collection
    layer = ctx.view_layer.active_layer_collection
    hidden_destination = "作成先のコレクションを表示してから、もう一度実行してください。"
    if layer.collection == collection and not layer.visible_get():
        raise GenerationError(hidden_destination)
    obj = bpy.data.objects.new(name, data)
    try:
        collection.objects.link(obj)
        ctx.view_layer.update()
        viewport = ctx.space_data if isinstance(ctx.space_data, bpy.types.SpaceView3D) else None
        if viewport and viewport.local_view:
            obj.local_view_set(viewport, True)
        if not obj.visible_get(view_layer=ctx.view_layer, viewport=viewport):
            raise GenerationError(hidden_destination)
        return obj
    except Exception:
        bpy.data.objects.remove(obj, do_unlink=True)
        raise


def create(ctx, restored=None, source=None, placement="SIDE"):
    unit = ctx.scene.unit_settings
    meters = restored["meters"] if restored else unit.scale_length if unit.system != "NONE" else 1.0
    data = bpy.data.meshes.new("RuinFrom · 作成中")
    obj = None
    try:
        obj = new_object(ctx, "丸波トタン · 原板", data)
        obj["rf_role"] = "preview"
        obj.hide_render = True
        settings.initialize_combined(obj)
        if restored:
            settings.apply(obj, restored["settings"])
        values = restored["settings"] if restored else settings.collect(obj)
        generated, guides = mesh.build(core, values, meters, obj.name, source)
        obj.data = generated
        if restored:
            verify_fingerprint(generated, restored)
        # A new object is unlinked entirely on failure, so a rollback of its fields is unnecessary.
        obj["rf_record"] = make_record(values, meters, generated)
        obj["rf_display_input"] = input_token(obj)
        obj["rf_guides"] = guides
        source_id = source.get("rf_source") if source else None
        place(ctx, obj, source, placement, source_id, meters)
        owner(obj)
        activate(ctx, obj)
        remove_unused(data)
        return obj
    except Exception:
        if obj:
            generated = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if generated != data:
                remove_unused(generated)
        remove_unused(data)
        raise


def refresh(obj, *, regenerate=False):
    token = input_token(obj)
    generated = None
    try:
        current = read_record(obj)
        unchanged = token == obj.get("rf_display_input")
        owner(obj)
        if not regenerate and unchanged and obj.data.get("rf_fingerprint") == current["fingerprint"]:
            separate_preview_mesh(obj)
            clear_error(obj)
            return True
        values = settings.collect(obj)
        if unchanged:
            values = current["settings"]
        else:
            for key in ("samples_per_wave", "uv_scale"):
                values[key] = current["settings"][key]
        meters = current["meters"]
        started = time.monotonic()
        generated, guides = mesh.build(core, values, meters, obj.name, obj)
        if unchanged:
            verify_fingerprint(generated, current)
        write_preview(obj, generated, make_record(values, meters, generated), guides, token)
        _publication_time[obj.session_uid] = time.monotonic() - started
        return True
    except GenerationError as exc:
        set_error(obj, token, exc)
        return False
    except (RuntimeError, ValueError, TypeError, OverflowError) as exc:
        set_error(obj, token, GenerationError("Blender にメッシュを反映できませんでした。"))
        print(f"RuinFrom: {exc}")
        return False
    finally:
        if generated is not None and generated != obj.data:
            remove_unused(generated)


def migrate_preview(obj):
    current = read_record(obj, allow_new_core=True)
    if is_current(current):
        return
    values = current["settings"]
    meters = current["meters"]
    generated = None
    token = input_token(obj)
    try:
        generated, guides = mesh.build(core, values, meters, obj.name, obj)
        # Migrate only the successful state. A draft that was invalid or still
        # pending remains available in RNA, independent of the displayed mesh.
        committed = obj.get("rf_display_input", encode(values))
        write_preview(obj, generated, make_record(values, meters, generated), guides, committed)
        owner(obj)
        obj.hide_render = True
        queue_update(obj.session_uid)
    except GenerationError as exc:
        set_error(obj, token, exc)
        raise
    finally:
        if generated is not None and generated != obj.data:
            remove_unused(generated)


def setting_snapshot(group):
    for prop in group.bl_rna.properties:
        if not prop.is_runtime:
            continue
        key = prop.identifier
        value = getattr(group, key)
        if isinstance(value, bpy.types.PropertyGroup):
            yield from setting_snapshot(value)
        elif not prop.is_readonly:
            yield group, key, value, group.is_property_set(key)


def restore_snapshot(snapshot):
    for group, key, value, was_set in snapshot:
        is_set = group.is_property_set(key)
        if was_set and (not is_set or getattr(group, key) != value):
            setattr(group, key, value)
        elif not was_set and is_set:
            group.property_unset(key)


def replace(ctx, target, saved):
    current = read_record(target, allow_new_core=True)
    values = saved["settings"]
    meters = current["meters"]
    layer = ctx.view_layer
    viewport = ctx.space_data if isinstance(ctx.space_data, bpy.types.SpaceView3D) else None
    hidden = target.hide_get(view_layer=layer)
    selected = tuple(ctx.selected_objects)
    previous_active = layer.objects.active
    generated, guides = mesh.build(core, values, meters, target.name, target)
    try:
        verify_fingerprint(generated, saved)
        prior = tuple(setting_snapshot(target.rf_settings))
        try:
            if hidden:
                target.hide_set(False, view_layer=layer)
            if target.hide_select or not target.visible_get(view_layer=layer, viewport=viewport):
                raise GenerationError("原板のコレクションまたはビューポートの表示設定を確認してください。")
            activate(ctx, target)
            settings.apply(target, values)
            owner(target)
            write_preview(target, generated, make_record(values, meters, generated), guides, input_token(target))
        except Exception:
            restore_snapshot(prior)
            target.select_set(target in selected, view_layer=layer)
            target.hide_set(hidden, view_layer=layer)
            for obj in selected:
                obj.select_set(True, view_layer=layer)
            layer.objects.active = previous_active
            raise
    finally:
        if generated != target.data:
            remove_unused(generated)


def capture(ctx, obj, placement):
    previous = obj.data
    new = None
    data = None
    try:
        # Confirm the destination before flushing a pending edit or hiding its source.
        new = new_object(ctx, "丸波トタン · 確定", previous)
        # Direct Blender edits can invalidate a preview without changing its recipe.
        if not refresh(obj, regenerate=True):
            raise messages[obj.session_uid]
        data = obj.data.copy()
        new.data = data
        source_id = owner(obj)
        place(ctx, new, obj, placement, source_id, read_record(obj)["meters"])
        data.name = new.name
        new["rf_role"] = "baked"
        new["rf_record"] = obj["rf_record"]
        new["rf_source"] = source_id
        if placement == "SAME":
            new["rf_overlap"] = True
            activate(ctx, new)
            obj.hide_set(True, view_layer=ctx.view_layer)
        observed[obj.session_uid] = input_token(obj)
        completed[obj.session_uid] = new.session_uid
        return new
    except Exception:
        if new:
            bpy.data.objects.remove(new, do_unlink=True)
        remove_unused(data)
        raise
    finally:
        remove_unused(previous)


def local_preview(obj):
    return (obj is not None and obj.type == "MESH" and obj.get("rf_role") == "preview"
            and obj.library is None and obj.override_library is None)


def editable(obj):
    return local_preview(obj) and obj.mode == "OBJECT"


def redraw():
    wm = bpy.context.window_manager
    if wm:
        for window in wm.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()


def queue_update(uid):
    # RNA callbacks can run off the main thread. Queue a number, without touching Blender data.
    with _queue_lock:
        _queued[uid] = time.monotonic()


def drain_queue():
    with _queue_lock:
        changed = _queued.copy()
        _queued.clear()
    return changed


def tick():
    global _reconcile_all
    if core is None:
        return None
    if not core.library:
        return 0.2
    # Process active objects across windows. A flush at capture also covers a pending edit.
    wm = bpy.context.window_manager
    if not wm:
        return 0.08
    now = time.monotonic()
    active = {}
    for window in wm.windows:
        obj = window.view_layer.objects.active
        if editable(obj):
            active[obj.session_uid] = obj
    queued = drain_queue()
    other = (_pending.keys() | queued.keys()) - active.keys()
    candidates = active.copy()
    if _reconcile_all or other:
        if _reconcile_all and not owners:
            index_owners()
        for obj in bpy.data.objects:
            uid = obj.session_uid
            if uid not in active and (_reconcile_all or uid in other) and editable(obj):
                candidates[uid] = obj
        _reconcile_all = False

    needs_redraw = False
    ready = None
    for uid, obj in candidates.items():
        token = input_token(obj)
        previous = observed.get(uid)
        if token != previous:
            observed[uid] = token
            if previous is not None:
                completed.pop(uid, None)
            if needs_migration(obj):
                _pending.pop(uid, None)
            else:
                # On a costly board, coalesce changes that arrive before the
                # previous input could be evaluated. An isolated edit stays prompt.
                superseded = uid in _pending and previous != obj.get("rf_display_input")
                slow = _publication_time.get(uid, 0) >= _SLOW_UPDATE
                delay = _SLOW_QUIET if superseded and slow else _QUIET_PERIOD
                _pending[uid] = queued.get(uid, now) + delay
            needs_redraw = True
        elif uid in queued and token != obj.get("rf_display_input") and not needs_migration(obj):
            _pending.setdefault(uid, queued[uid] + _QUIET_PERIOD)
        if ready is None and uid in _pending and _pending[uid] <= now:
            ready = (uid, obj)

    if ready is not None:
        uid, obj = ready
        _pending.pop(uid, None)
        if not refresh(obj):
            separate_preview_mesh(obj)
        needs_redraw = True
    for uid in tuple(_pending):
        if uid not in candidates:
            _pending.pop(uid)
    for uid in tuple(observed):
        if uid not in active and uid not in _pending:
            observed.pop(uid)
    if needs_redraw:
        redraw()
    return _ACTIVE_POLL if active or _pending else _IDLE_POLL


@persistent
def save_pre(*_):
    if core is None or not core.library:
        return
    for obj in bpy.data.objects:
        if not local_preview(obj):
            continue
        # A copy can be saved immediately after Blender duplicates the custom
        # properties. Give it its own identity before that ambiguity reaches disk.
        owner(obj)
        needs_refresh = obj.data.users > 1 or input_token(obj) != obj.get("rf_display_input")
        if obj.mode == "OBJECT" and needs_refresh:
            if needs_migration(obj) or not refresh(obj):
                separate_preview_mesh(obj)


@persistent
def reset(*_):
    global _reconcile_all
    _reconcile_all = True
    drain_queue()
    observed.clear()
    messages.clear()
    completed.clear()
    owners.clear()
    _error_input.clear()
    _pending.clear()
    _publication_time.clear()
    index_owners()


def index_owners():
    # Extension register/unregister can run while Blender restricts bpy.data.
    for obj in sorted(getattr(bpy.data, "objects", ()), key=lambda o: o.session_uid):
        key = obj.get("rf_id")
        if obj.get("rf_role") == "preview" and isinstance(key, str) and key:
            owners.setdefault(key, obj.session_uid)
