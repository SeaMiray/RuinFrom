# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise direct shell corrosion from Blender's public edit operators."""

from importlib import import_module
import json
from math import cos, pi, sin
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree

if "--" in sys.argv:
    package = str(Path(sys.argv[sys.argv.index("--") + 1]).resolve())
    repo = next(r for r in bpy.context.preferences.extensions.repos if not r.use_remote_url)
    assert bpy.ops.extensions.package_install_files(
        filepath=package, repo=repo.module, enable_on_install=True) == {"FINISHED"}
    addon = import_module(f"bl_ext.{repo.module}.ruinfrom")
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = import_module("addon")
    addon.register()

ctx = bpy.context
weather = addon.weather


def mesh_object(name, points, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(points, [], faces)
    obj = bpy.data.objects.new(name, mesh)
    ctx.collection.objects.link(obj)
    return obj


def edit(obj):
    weather.choose(ctx, obj)
    assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
    owner = ctx.active_object
    assert weather.effects(owner)[0]["corrosion"] == 4
    return owner


def update(owner, **kwargs):
    effects = weather.effects(owner)
    effects[0].update(kwargs)
    weather.store(owner, effects)
    start = perf_counter()
    weather.rebuild(ctx, owner)
    result = next(obj for obj in owner["rf_edit_collection"].objects if obj.get(weather.ROLE) == "PREVIEW")
    print(f"{result['rf_label']}: {len(result.data.polygons)} faces, {perf_counter() - start:.2f}s", flush=True)
    return result


def rays(obj, x=0, z=0):
    layer = obj.data.attributes.get("rf_oxide_layer")
    tree = BVHTree.FromPolygons([obj.matrix_world @ v.co for v in obj.data.vertices],
        [tuple(p.vertices) for p in obj.data.polygons if layer is None or not layer.data[p.index].value])
    p = Vector((x, -1, z))
    direction = Vector((0, 1, 0))
    hit = []
    for _ in range(10):
        point, _, _, _ = tree.ray_cast(p, direction)
        if point is None:
            break
        hit.append(point.y)
        p = point + direction * 1e-6
    return hit


def settings(y):
    face = {"0": [[[0, y, 0], [0, -1, 0]]]}
    return dict(low=-0.18, high=0.18, feather=0.018, size=0.042,
                exposure="PICKED", wet_faces=face, pit_origins=face)


def plate():
    bpy.ops.mesh.primitive_cube_add(size=1)
    obj = ctx.active_object
    obj.name = "Plate 44 × 50 cm"
    obj.scale = (0.44, 0.010, 0.50)
    owner = edit(obj)
    normal = update(owner, amount=0.22, **settings(-0.005))
    hits = rays(normal)
    assert len(hits) == 2 and hits[0] > -0.005 and abs(hits[1] - 0.005) < 1e-6, hits
    late = update(owner, amount=0.92)
    assert not rays(late)
    assert len(rays(late, z=0.22)) == 2
    assert set(d.value for d in late.data.attributes["rf_oxide_layer"].data) == {0, 1, 2}
    assert all(late.data.attributes.get(name) for name in addon.shell.MASKS)
    mesh = late.data
    # These layers occupy separate faces and must also differ in a render.
    finishes = []
    for role in ("腐食面", "錆層", "剥離片"):
        mat = next(m for m in mesh.materials if m and m.name.startswith("RuinFrom · " + role))
        shader = mat.node_tree.nodes.get("Principled BSDF")
        ramp = shader.inputs["Base Color"].links[0].from_node.color_ramp
        finishes.append((tuple(ramp.elements[1].color), shader.inputs["Roughness"].default_value))
    assert len({color for color, _ in finishes}) == len(finishes)
    assert len({roughness for _, roughness in finishes}) == len(finishes)
    thin = mesh.attributes["rf_thinning"]
    sharp = mesh.attributes["sharp_edge"]
    paint = mesh.attributes["rf_paint_step"]
    assert any(f.value for f in paint.data)
    rim_faces = [f for f in mesh.polygons if all(thin.data[j].value > 0.99999 for j in f.loop_indices)
                 and not mesh.attributes["rf_oxide_layer"].data[f.index].value]
    assert rim_faces
    vertical = []
    for f in rim_faces:
        for j in f.loop_indices:
            edge = mesh.edges[mesh.loops[j].edge_index]
            a,b = [late.matrix_world @ mesh.vertices[i].co for i in edge.vertices]
            if abs(a.x-b.x) + abs(a.z-b.z) < 1e-7 and abs(a.y-b.y) > 1e-6:
                vertical.append(abs(a.y-b.y))
    assert vertical and 0.00029 < min(vertical) < 0.00031
    assert any(sharp.data[mesh.loops[j].edge_index].value for f in rim_faces for j in f.loop_indices)
    assert len(mesh.polygons) <= 25_000
    count = len(late.data.polygons)
    assert bpy.ops.ruinfrom.weather_edit(action="CONFIRM") == {"FINISHED"}
    confirmed = ctx.active_object
    assert len(confirmed.data.polygons) == count
    assert json.loads(confirmed["rf_recipe"])["geometry"] == 4
    verify_exchange(confirmed)
    weather.choose(ctx, confirmed)
    assert bpy.ops.ruinfrom.weather_restore() == {"FINISHED"}
    restored = next(obj for obj in ctx.active_object["rf_edit_collection"].objects if obj.get(weather.ROLE) == "PREVIEW")
    assert len(restored.data.polygons) == count
    assert [tuple(v.co) for v in restored.data.vertices] == [tuple(v.co) for v in confirmed.data.vertices]


def verify_exchange(confirmed):
    def rgba(mesh):
        color = mesh.color_attributes.active_color or mesh.color_attributes[0]
        values = np.empty(len(color.data) * 4, dtype=np.float32)
        color.data.foreach_get("color", values)
        return values.reshape(-1, 4)

    before = rgba(confirmed.data)
    assert before.shape[1] == 4 and before[:, 0].max() > 0.9
    with TemporaryDirectory() as folder:
        for suffix in ("glb", "fbx"):
            weather.choose(ctx, confirmed)
            target = str(Path(folder) / f"masks.{suffix}")
            objects = set(ctx.scene.objects)
            if suffix == "glb":
                assert bpy.ops.export_scene.gltf(filepath=target, export_format="GLB",
                                                 use_selection=True, export_vertex_color="ACTIVE") == {"FINISHED"}
                assert bpy.ops.import_scene.gltf(filepath=target) == {"FINISHED"}
            else:
                assert bpy.ops.export_scene.fbx(filepath=target, use_selection=True,
                                                colors_type="LINEAR", prioritize_active_color=True) == {"FINISHED"}
                assert bpy.ops.import_scene.fbx(filepath=target, colors_type="LINEAR") == {"FINISHED"}
            imported = next(obj for obj in ctx.scene.objects if obj not in objects and obj.type == "MESH")
            after = rgba(imported.data)
            assert np.isfinite(after).all()
            np.testing.assert_allclose(after.max(axis=0), before.max(axis=0), atol=0.006)
            bpy.data.objects.remove(imported, do_unlink=True)


def tube(circular):
    outer = ([(0.052 * cos(2*pi*i/20), 0.052 * sin(2*pi*i/20)) for i in range(20)] if circular
             else [(-0.052, -0.052), (0.052, -0.052), (0.052, 0.052), (-0.052, 0.052)])
    n = len(outer)
    inner = [(x * 0.8, y * 0.8) for x, y in outer]
    points = [(x, y, z) for z in (-0.30, 0.30) for ring in (outer, inner) for x, y in ring]
    faces = []
    for i in range(n):
        j = (i + 1) % n
        faces.extend([(i, j, j + 2*n, i + 2*n), (i + n, i + 3*n, j + 3*n, j + n),
                      (i, i + n, j + n, j), (i + 2*n, j + 2*n, j + 3*n, i + 3*n)])
    name = "Round tube" if circular else "Square tube"
    owner = edit(mesh_object(name, points, faces))
    late = update(owner, amount=1, **settings(-0.052))
    hits = rays(late)
    assert len(hits) == 2 and abs(hits[0] - 0.0416) < 1e-6 and abs(hits[1] - 0.052) < 1e-6, hits


def wave():
    points = [(i * 0.018 - 0.198, 0.009 * sin(i * pi / 3), z) for i in range(23) for z in (-0.22, 0.22)]
    faces = [(2*i, 2*i+2, 2*i+3, 2*i+1) for i in range(22)]
    owner = edit(mesh_object("Corrugated sheet", points, faces))
    out = update(owner, amount=0.86, thickness=0.006, exposure="OUTSIDE",
                 low=-0.19, high=0.06, feather=0.018, size=0.038)
    assert out.data.attributes.get("rf_thinning")
    assert len(out.data.polygons) > 22


def unsupported():
    bpy.ops.mesh.primitive_cylinder_add(radius=0.03, depth=0.65, end_fill_type="NOTHING")
    owner = edit(ctx.active_object)
    try:
        update(owner, amount=0.78, thickness=0.008)
    except weather.WeatherError as error:
        assert "開いた入力" in str(error)
    else:
        raise AssertionError("Open irregular shell was accepted")
    assert bpy.ops.ruinfrom.weather_edit(action="LEGACY") == {"FINISHED"}
    assert weather.effects(owner)[0]["corrosion"] == 3


def solids():
    bpy.ops.mesh.primitive_cylinder_add(radius=0.03, depth=0.65, vertices=24)
    owner = edit(ctx.active_object)
    update(owner, amount=0.38, low=-0.14, high=0.14, feather=0.02, size=0.035)
    result = update(owner, amount=1)
    assert result.data.attributes.get("rf_thinning")
    assert len(weather.geometry.islands(result.data)) >= 2
    bpy.ops.mesh.primitive_cube_add(size=1)
    timber = ctx.active_object
    timber.scale = (0.07, 0.095, 0.54)
    owner = edit(timber)
    result = update(owner, kind="ROT", rot_model=1, amount=0.93,
                    low=-0.14, high=0.14, feather=0.02, size=0.030)
    assert result.data.attributes.get("rf_stress")


old_difference = weather.geometry.difference

def forbidden(*_args, **_kwargs):
    raise AssertionError("The new shell invoked Blender's Boolean path")

weather.geometry.difference = forbidden
try:
    corners = [(-0.22,0,-0.25),(0.22,0,-0.25),(0.22,0,0.25)]
    columns = [[p,p,[0,0,0]] for p in corners]
    bolt = BVHTree.FromPolygons([(0.08,0.001,-0.10),(0.09,0.001,-0.10),(0.08,0.001,-0.09)],[(0,1,2)])
    contact = addon.shell.contact_samples(columns,[{"corners":[{"node":i} for i in range(3)]}],[bolt],0.005)
    assert contact and max(s[3] for s in contact) > 0.5
    plate()
    tube(False)
    tube(True)
    wave()
    unsupported()
    solids()
finally:
    weather.geometry.difference = old_difference

print("RuinFrom direct thin-shell tests passed", flush=True)
