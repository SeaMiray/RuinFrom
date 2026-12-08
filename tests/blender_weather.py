# SPDX-License-Identifier: GPL-3.0-or-later
"""Run in Blender 5.3, optionally with -- <extension zip>."""

from importlib import import_module
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree


if "--" in sys.argv:
    zip_path = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
    repo = next(repo for repo in bpy.context.preferences.extensions.repos if not repo.use_remote_url)
    assert bpy.ops.extensions.package_install_files(
        filepath=str(zip_path), repo=repo.module, enable_on_install=True) == {"FINISHED"}
    addon = import_module(f"bl_ext.{repo.module}.ruinfrom")
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = import_module("addon")
    addon.register()

weather = addon.weather
ctx = bpy.context


def cube(name, location, scale):
    bpy.ops.mesh.primitive_cube_add(size=1, location=location)
    obj = ctx.object
    obj.name = name
    obj.scale = scale
    return obj


def plate(name, x):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([(-1, 0, 0), (1, 0, 0), (1, 0, 2), (-1, 0, 2)], [], [(0, 1, 2, 3)])
    uv = mesh.uv_layers.new()
    for i, coord in enumerate(((0, 0), (1, 0), (1, 1), (0, 1))):
        uv.uv[i].vector = coord
    obj = bpy.data.objects.new(name, mesh)
    ctx.collection.objects.link(obj)
    obj.location.x = x
    return obj


def select(*objects):
    bpy.ops.object.select_all(action="DESELECT")
    for obj in objects:
        obj.hide_set(False)
        obj.select_set(True)
    ctx.view_layer.objects.active = objects[0]
    ctx.view_layer.update()


def shape(obj):
    return (tuple(tuple(v.co) for v in obj.data.vertices),
            tuple(tuple(p.vertices) for p in obj.data.polygons),
            tuple(tuple(layer.uv[i].vector) for layer in obj.data.uv_layers for i in range(len(obj.data.loops))))


def part_by_label(owner):
    return {obj["rf_label"]: obj for obj in owner.users_collection[0].objects
            if obj.get(weather.ROLE) == "PREVIEW"}


def misses(obj, x_coords, z_coords):
    bvh = BVHTree.FromPolygons([obj.matrix_world @ v.co for v in obj.data.vertices],
                              [tuple(p.vertices) for p in obj.data.polygons])
    return {(x, z) for x in x_coords for z in z_coords
            if bvh.ray_cast(Vector((x, -4, z)), Vector((0, 1, 0)))[0] is None}


def apply(owner, **overrides):
    effects = weather.effects(owner)
    effects[0].update(overrides)
    # Continue exercising the geometry saved by the 0.3 series.
    effects[0].pop("corrosion", None)
    weather.store(owner, effects)
    weather.load_controls(owner)
    start = perf_counter()
    weather.rebuild(ctx, owner)
    print(f"weather {effects[0]['kind']} {effects[0]['amount']:.2f}: {perf_counter() - start:.3f} s", flush=True)
    ctx.view_layer.update()
    return part_by_label(owner)


bpy.ops.object.select_all(action="SELECT")
bpy.ops.object.delete()
post = cube("protected post", (-1, 0, 1), (0.14, 0.15, 2))
bpy.ops.mesh.primitive_cylinder_add(vertices=24, radius=0.045, depth=2, location=(-0.5, 0, 1))
rod = ctx.object
rod.name = "wire"
strap = cube("strap", (0.5, 0, 1), (0.22, 0.04, 2))
solid = cube("closed door", (4, 0, 1), (2, 0.04, 2))
open_sheet = plate("open door", 7)

select(post, rod, strap, solid, open_sheet)
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
keys = {p["rf_label"]: p["rf_part"] for p in weather.parts(owner["rf_basis"])}
base = {p["rf_label"]: shape(p) for p in weather.parts(owner["rf_basis"])}
settings = dict(low=-0.86, high=-0.15, feather=0.015, size=0.16,
                protected=[keys[post.name]])
light = apply(owner, amount=0.1, **settings)
assert shape(light[rod.name]) == base[rod.name]
assert shape(light[open_sheet.name]) == base[open_sheet.name]
assert light[rod.name].data.attributes.get("rf_paint_loss")
assert not light[post.name].data.attributes.get("rf_paint_loss")
light_rod = misses(light[rod.name], [-0.5], [i / 100 for i in range(15, 85)])
light_door = misses(light[solid.name], [3 + i / 40 for i in range(1, 80)], [i / 50 for i in range(8, 43)])
mid = apply(owner, amount=0.68)
mid_door = misses(mid[solid.name], [3 + i / 40 for i in range(1, 80)], [i / 50 for i in range(8, 43)])
severe = apply(owner, amount=1.0)
assert shape(severe[post.name]) == base[post.name]
assert severe[rod.name].data.attributes.get("rf_exposed_cut")
assert severe[solid.name].data.attributes.get("rf_exposed_cut")
assert misses(severe[rod.name], [-0.5], [i / 100 for i in range(15, 85)]) > light_rod
severe_door = misses(severe[solid.name], [3 + i / 40 for i in range(1, 80)], [i / 50 for i in range(8, 43)])
assert severe_door > mid_door > light_door
assert misses(severe[open_sheet.name], [6 + i / 40 for i in range(1, 80)],
              [i / 50 for i in range(8, 43)])
for polygon in severe[open_sheet.name].data.polygons:
    assert polygon.area > 0
    layer = severe[open_sheet.name].data.uv_layers.active
    for loop in polygon.loop_indices:
        coord = severe[open_sheet.name].data.vertices[severe[open_sheet.name].data.loops[loop].vertex_index].co
        assert (layer.uv[loop].vector - Vector(((coord.x + 1) / 2, coord.z / 2))).length < 1e-4

expected = {name: shape(obj) for name, obj in severe.items()}
assert bpy.ops.ruinfrom.weather_edit(action="CONFIRM") == {"FINISHED"}
result = ctx.active_object
assert result.get(weather.ROLE) == "RESULT"
assert all(shape(obj) == expected[obj["rf_label"]] for obj in result.users_collection[0].objects)
result_name = result.name
variants = [result.users_collection[0]]
assert bpy.ops.ruinfrom.weather_restore(resume=True) == {"FINISHED"}
for _ in range(2):
    assert bpy.ops.ruinfrom.weather_edit(action="VARIANT") == {"FINISHED"}
    assert bpy.ops.ruinfrom.weather_edit(action="CONFIRM") == {"FINISHED"}
    current = ctx.active_object
    variants.append(current["rf_result_collection"])
    assert current["rf_recipe"] != result["rf_recipe"]
    assert bpy.ops.ruinfrom.weather_restore(resume=True) == {"FINISHED"}
assert len({obj.data for collection in variants for obj in collection.objects}) == 15
assert [c.objects[0].matrix_world.translation.x for c in variants] == sorted(
    c.objects[0].matrix_world.translation.x for c in variants)
with TemporaryDirectory() as directory:
    path = str(Path(directory) / "weather.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    ctx = bpy.context
    result = bpy.data.objects[result_name]
    select(result)
    assert bpy.ops.ruinfrom.weather_restore() == {"FINISHED"}
    owner = ctx.active_object
    assert {name: shape(obj) for name, obj in part_by_label(owner).items()} == expected
    assert bpy.ops.ruinfrom.weather_edit(action="CLOSE") == {"FINISHED"}

beam = cube("keep beam", (0, 5, 1), (3, 0.16, 0.3))
board = cube("loose board", (0, 5, 1.15), (0.25, 1.7, 0.05))
select(beam, board)
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
keys = {p["rf_label"]: p["rf_part"] for p in weather.parts(owner["rf_basis"])}
rotten = apply(owner, kind="ROT", low=0.10, high=0.21, amount=1, protected=[keys[beam.name]])
assert set(rotten) == {beam.name}

step = cube("stair", (0, 8, 1), (2, 1, 1))
select(step)
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
worn = apply(owner, kind="WEAR", placed=True, point=[0, -0.5, 0.45], side=[0, -1, 0], size=0.25, amount=0.8)
assert worn[step.name].data.attributes.get("rf_exposed_cut")

sign = plate("sign", 0)
sign.location.y = 11
select(sign)
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
bent = apply(owner, kind="BEND", placed=True, axis=[0, 0, 1], side=[1, 0, 0], point=[0, 0, 0.8],
             size=1.25, amount=0.65)
assert max(abs(v.co.y) for v in bent[sign.name].data.vertices) > 0.01
assert bpy.ops.ruinfrom.weather_edit(action="ADD", kind="DENT") == {"FINISHED"}
assert bpy.ops.ruinfrom.weather_edit(action="UP") == {"FINISHED"}
assert [e["kind"] for e in weather.effects(owner)] == ["DENT", "BEND"]
assert bpy.ops.ruinfrom.weather_edit(action="REFRESH") == {"FINISHED"}

previous = part_by_label(owner)[sign.name].data
stack = weather.effects(owner)
stack[0].update(kind="RUST", high=0.1, low=0.2)
weather.store(owner, stack)
try:
    weather.rebuild(ctx, owner)
except weather.WeatherError:
    pass
else:
    raise AssertionError("Invalid range was accepted")
assert part_by_label(owner)[sign.name].data == previous

# One mesh with disconnected islands follows the same part protection rules.
select(beam, board)
bpy.ops.object.join()
unified = ctx.active_object
unified.name = "joined pier"
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
first, second = weather.parts(owner["rf_basis"])
islands = apply(owner, kind="ROT", low=-0.20, high=0.30, amount=1, protected=[first["rf_part"]])
assert set(islands) == {first["rf_label"]}

# A slanted panel with reflected scale still has holes in the world-height band.
angled = plate("angled panel", -4)
angled.rotation_euler.z = 0.65
angled.rotation_euler.x = 0.15
angled.scale.x = -1.15
select(angled)
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
angled_result = apply(owner, low=0.12, high=0.88, amount=1, size=0.18)[angled.name]
assert len(angled_result.data.polygons) > 1
assert sum(p.area for p in angled_result.data.polygons) < angled.data.polygons[0].area

# A radial through-cut creates annular ends while retaining the bore.
verts = [(math.cos(2 * math.pi * i / 24) * radius, math.sin(2 * math.pi * i / 24) * radius, z)
         for z, radius in ((0, .065), (2, .065), (0, .039), (2, .039)) for i in range(24)]
faces = []
for i in range(24):
    j = (i + 1) % 24
    faces.extend(((i, j, j+24, i+24), (i+48, i+72, j+72, j+48),
                  (i+48, j+48, j, i), (i+24, j+24, j+72, i+72)))
tube_mesh = bpy.data.meshes.new("tube")
tube_mesh.from_pydata(verts, [], faces)
tube = bpy.data.objects.new("tube", tube_mesh)
ctx.collection.objects.link(tube)
select(tube)
assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
owner = ctx.active_object
cut_tube = apply(owner, low=0.1, high=1.5, amount=1)[tube.name]
assert cut_tube.data.attributes.get("rf_exposed_cut")
tube_tree = BVHTree.FromPolygons([v.co for v in cut_tube.data.vertices],
                                 [tuple(p.vertices) for p in cut_tube.data.polygons])
assert tube_tree.ray_cast(Vector((0, 0, -1)), Vector((0, 0, 1)))[0] is None
print("RuinFrom weathering tests passed", flush=True)
