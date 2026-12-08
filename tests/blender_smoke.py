# SPDX-License-Identifier: GPL-3.0-or-later
"""Run with Blender 5.3: -b --factory-startup --python-exit-code 1 --python tests/blender_smoke.py"""
import math
from importlib import import_module
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bpy
import numpy as np

def load_addon():
    if "--" in sys.argv:
        path = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
        repo = next(repo for repo in bpy.context.preferences.extensions.repos if not repo.use_remote_url)
        result = bpy.ops.extensions.package_install_files(filepath=str(path), repo=repo.module, enable_on_install=True)
        assert result == {"FINISHED"}, result
        return import_module(f"bl_ext.{repo.module}.ruinfrom")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    module = import_module("addon")
    module.register()
    return module


addon = load_addon()
session = addon.session


def fingerprint(obj):
    return obj.data["rf_fingerprint"]


def masks(obj):
    mesh = obj.data
    mask = mesh.color_attributes["rf_damage"]
    assert (mask.domain, mask.data_type) == ("CORNER", "FLOAT_COLOR")
    assert len(mesh.uv_layers["RuinFrom UV"].uv) == len(mesh.loops)
    rgba = np.empty(len(mesh.loops) * 4, dtype=np.float32)
    mask.data.foreach_get("color", rgba)
    assert np.all(np.isfinite(rgba))
    assert np.all(rgba[2::4] == rgba[2])
    assert np.all(rgba[3::4] == 1)
    return max(rgba[0::4]), max(rgba[1::4])


def refresh(obj, desc):
    assert session.refresh(obj), f"{desc}: {session.messages.get(obj.session_uid)}"


def check():
    assert session.core.library, session.core.error
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    obj = bpy.context.active_object
    cfg = obj.rf_settings
    assert masks(obj) == (0, 0)
    assert len(obj.data.materials) == 2
    cfg.kind = "1"
    for edge in range(4):
        cfg.notch.edge = str(edge)
        refresh(obj, f"edge {edge}")
        assert masks(obj) == (1, 0)

    cfg.kind = "2"
    for corner in range(4):
        cfg.fold.corner = str(corner)
        for direction in ("FRONT", "BACK"):
            cfg.fold.direction = direction
            refresh(obj, f"fold {corner} {direction}")
            red, green = masks(obj)
            assert red == 0 and green > 0
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    first = next(o for o in bpy.context.scene.objects if o.get("rf_role") == "baked")
    old_hash = fingerprint(first)
    assert first.data != obj.data

    cfg.kind = "3"
    cfg.combined_fold.tilt = 12
    refresh(obj, "angled fold crossing a clipped notch")
    red, green = masks(obj)
    assert red == 1 and green > 0
    tags = {x.value for x in obj.data.attributes["rf_surface"].data}
    assert tags == {0, 1, 2, 3}
    cfg.combined_fold.radius = 0.5
    assert not session.refresh(obj)
    assert session.messages[obj.session_uid].field == 16
    assert bpy.ops.ruinfrom.revert() == {"FINISHED"}
    assert math.isclose(cfg.combined_fold.radius, 25)
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    baked = next(o for o in bpy.context.scene.objects if o.get("rf_role") == "baked" and o != first)
    assert fingerprint(first) == old_hash
    assert baked.location.x > first.location.x > obj.location.x
    assert fingerprint(baked) == fingerprint(obj)
    assert bpy.ops.ruinfrom.select_baked() == {"FINISHED"}
    assert bpy.context.active_object == baked
    saved_hash = fingerprint(baked)
    baked.data.vertices[0].co.y -= 0.1
    assert bpy.ops.ruinfrom.restore() == {"FINISHED"}
    restored = bpy.context.active_object
    assert fingerprint(restored) == saved_hash
    assert (restored.data.vertices[0].co - baked.data.vertices[0].co).length > 0.09
    assert restored.location.x > baked.location.x

    session.activate(bpy.context, obj)
    obj.rf_settings.kind = "1"
    obj.rf_settings.notch.edge = "2"
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    siblings = [output for output in bpy.context.scene.objects if output.get("rf_source") == obj["rf_id"]]
    assert len(siblings) == 3 and len({output.data for output in siblings}) == 3
    third = next(output for output in siblings if output not in {first, baked})
    assert masks(third) == (1, 0)
    assert third.location.x > baked.location.x and fingerprint(first) == old_hash
    session.activate(bpy.context, restored)

    cfg = restored.rf_settings
    cfg.thickness = 0.27
    refresh(restored, "thin sheet")
    timings = []
    for seed in range(30):
        cfg.combined_notch.seed = seed
        start = perf_counter()
        refresh(restored, f"seed {seed}")
        timings.append((perf_counter() - start) * 1000)
    timings.sort()
    print(f"Blender mesh generation and update p95: {timings[28]:.1f} ms, {len(restored.data.polygons)} triangles")

    reloaded_fingerprint = fingerprint(restored)
    with TemporaryDirectory() as directory:
        scene = str(Path(directory) / "test.blend")
        bpy.ops.wm.save_as_mainfile(filepath=scene)
        bpy.ops.wm.open_mainfile(filepath=scene)
        assert fingerprint(bpy.context.active_object) == reloaded_fingerprint
        assert masks(bpy.context.active_object)[0] == 1
    if "--" in sys.argv:
        assert bpy.ops.preferences.addon_disable(module=addon.__name__) == {"FINISHED"}
    else:
        addon.unregister()
    print("RuinFrom smoke test passed")


if __name__ == "__main__":
    check()
