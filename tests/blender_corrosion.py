# SPDX-License-Identifier: GPL-3.0-or-later
"""Numerical/integration cases for the steel corrosion tool in Blender 5.3."""

from importlib import import_module
import json
from math import pi
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bmesh
import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree

if "--" in sys.argv:
    package = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
    repo = next(r for r in bpy.context.preferences.extensions.repos if not r.use_remote_url)
    assert bpy.ops.extensions.package_install_files(
        filepath=str(package), repo=repo.module, enable_on_install=True) == {"FINISHED"}
    addon = import_module(f"bl_ext.{repo.module}.ruinfrom")
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    addon = import_module("addon")
    addon.register()

ctx = bpy.context
weather = addon.weather


def root_mesh(name, vertices, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, [], faces)
    obj = bpy.data.objects.new(name, mesh)
    ctx.collection.objects.link(obj)
    return obj


def start(obj, model=2):
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    ctx.view_layer.objects.active = obj
    assert bpy.ops.ruinfrom.weather_begin(evaluated=False) == {"FINISHED"}
    owner = ctx.active_object
    effects = weather.effects(owner)
    assert effects[0]["corrosion"] == 4 and effects[0]["precision"] == "ULTRA"
    if model != 4:
        effects[0].update(corrosion=model, precision="STANDARD" if model == 2 else "ULTRA")
        effects[0].pop("relief")
        weather.store(owner, effects)
    return owner


def preview(owner, **changes):
    effects = weather.effects(owner)
    effects[0].update(changes)
    weather.store(owner, effects)
    weather.load_controls(owner)
    at = perf_counter()
    weather.rebuild(ctx, owner)
    print(f"{owner.name}: {changes} ({perf_counter() - at:.3f}s)", flush=True)
    return next(obj for obj in owner["rf_edit_collection"].objects if obj.get(weather.ROLE) == "PREVIEW")


def ray_hits(obj, start, direction):
    direction = Vector(direction)
    point = Vector(start)
    vertices = [obj.matrix_world @ v.co for v in obj.data.vertices]
    tree = BVHTree.FromPolygons(vertices, [tuple(p.vertices) for p in obj.data.polygons])
    hits = []
    for _ in range(20):
        contact, _, _, _ = tree.ray_cast(point, direction)
        if contact is None:
            return hits
        hits.append(contact.y)
        point = contact + direction * 1e-6
    raise AssertionError("Too many ray intersections")


def stats(obj):
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        assert all(e.is_manifold and e.is_contiguous for e in bm.edges)
        bm.transform(obj.matrix_world)
        return abs(bm.calc_volume(signed=True)), len(weather.geometry.islands(obj.data))
    finally:
        bm.free()


def shape(obj):
    return ([tuple(v.co) for v in obj.data.vertices], [tuple(p.vertices) for p in obj.data.polygons])


def openings(obj, y, original_area):
    mesh = obj.data
    points = [obj.matrix_world @ v.co for v in mesh.vertices]
    mesh.calc_loop_triangles()
    coplanar = {i for i, v in enumerate(points) if abs(v.y - y) < 5e-7}
    area = 0
    edges = {}
    for triangle in mesh.loop_triangles:
        indices = list(triangle.vertices)
        if all(i in coplanar for i in indices):
            a, b, c = (points[i] for i in indices)
            area += (b - a).cross(c - a).length / 2
            for i, j in zip(indices, indices[1:] + indices[:1]):
                edge = tuple(sorted((i, j)))
                edges[edge] = edges.get(edge, 0) + 1
    inner_rim = []
    for (i, j), count in edges.items():
        a, b = points[i], points[j]
        outer = ((abs(a.x - b.x) < 5e-7 and abs(abs(a.x) - 0.22) < 5e-7)
                 or (abs(a.z - b.z) < 5e-7 and abs(abs(a.z) - 0.25) < 5e-7))
        if count == 1 and not outer:
            inner_rim.append((b - a).length)
    return original_area - area, sum(inner_rim)


def picked(y):
    return {"0": [[[0, y, 0], [0, -1, 0]]]}


common = dict(low=-0.18, high=0.18, feather=0.015, size=0.036, exposure="PICKED")


def plate():
    bpy.ops.mesh.primitive_cube_add(size=1)
    obj = ctx.object
    obj.name = "Closed steel plate"
    obj.scale = (0.44, 0.01, 0.50)
    original = shape(obj)
    layer = obj.data.uv_layers.active or obj.data.uv_layers.new()
    for loop in obj.data.loops:
        point = obj.data.vertices[loop.vertex_index].co
        layer.uv[loop.index].vector = (point.x + 0.5, point.z + 0.5)
    uv = [tuple(item.vector) for item in layer.uv]
    owner = start(obj)
    wet = dict(common, wet_faces=picked(-0.005), pit_origins=picked(-0.005))
    initial = preview(owner, amount=0.1, **wet)
    assert shape(initial) == original
    initial_volume, _ = stats(initial)
    shallow = preview(owner, amount=0.25)
    shallow_volume, _ = stats(shallow)
    ray = ray_hits(shallow, (0, -0.5, 0), (0, 1, 0))
    assert len(ray) == 2 and ray[0] > -0.004 and abs(ray[1] - 0.005) < 1e-6, ray
    assert shallow.data.attributes.get("rf_corrosion_surface")
    assert shallow.data.attributes.get("rf_rust_stain")
    two_sides = {"0": [*picked(-0.005)["0"], [[0, 0.005, 0], [0, 1, 0]]]}
    both = preview(owner, wet_faces=two_sides, pit_origins=two_sides)
    assert not ray_hits(both, (0, -0.5, 0), (0, 1, 0))
    severe = preview(owner, amount=0.95, **wet)
    severe_volume, _ = stats(severe)
    assert not ray_hits(severe, (0, -0.5, 0), (0, 1, 0))
    assert initial_volume > shallow_volume > severe_volume > 0
    measurements = [(severe_volume, *openings(severe, 0.005, 0.22))]
    production_face_limit = addon.corrosion.MAX_CUTTER_FACES
    try:
        # The third, offline reference resolution is above the interactive mesh budget.
        addon.corrosion.MAX_CUTTER_FACES = 750_000
        for divisions in (20, 40):
            addon.corrosion.DIVISIONS["FINE"] = divisions
            refined = preview(owner, precision="FINE")
            volume, count = stats(refined)
            assert count == 1
            assert not ray_hits(refined, (0, -0.5, 0), (0, 1, 0))
            measurements.append((volume, *openings(refined, 0.005, 0.22)))
    finally:
        addon.corrosion.DIVISIONS["FINE"] = 20
        addon.corrosion.MAX_CUTTER_FACES = production_face_limit
    assert abs(measurements[1][0] - measurements[2][0]) < initial_volume * 0.01
    assert abs(measurements[1][1] - measurements[2][1]) < 0.22 * 0.01
    radii = [(area / pi) ** 0.5 for _, area, _ in measurements]
    assert abs(radii[1] - radii[2]) <= common["size"] / 20
    print(f"Plate (volume, opening area, internal rim length): {measurements}", flush=True)
    severe = preview(owner, precision="STANDARD")
    assert shape(obj) == original
    assert uv == [tuple(item.vector) for item in layer.uv]
    baked_uv = severe.data.uv_layers.active
    cut_faces = severe.data.attributes["rf_corrosion_surface"].data
    for face in severe.data.polygons:
        if cut_faces[face.index].value == 1:
            continue
        for index in face.loop_indices:
            point = severe.data.vertices[severe.data.loops[index].vertex_index].co
            assert (baked_uv.uv[index].vector - Vector((point.x + 0.5, point.z + 0.5))).length < 2e-4
    previous_shape = shape(severe)
    assert shape(preview(owner)) == previous_shape
    valid = owner["rf_current"]
    try:
        addon.corrosion.MAX_CUTTER_FACES = 1
        try:
            preview(owner, seed=21)
        except weather.WeatherError as error:
            assert "上限" in str(error) and "Closed steel plate" in str(error)
        else:
            raise AssertionError("Preview beyond the face budget unexpectedly succeeded")
        assert valid == owner["rf_current"]
        displayed = next(obj for obj in owner["rf_edit_collection"].objects if obj.get(weather.ROLE) == "PREVIEW")
        assert shape(displayed) == previous_shape
    finally:
        addon.corrosion.MAX_CUTTER_FACES = production_face_limit
    preview(owner, seed=0)
    assert bpy.ops.ruinfrom.weather_edit(action="CONFIRM") == {"FINISHED"}
    result = ctx.active_object
    assert json.loads(result["rf_recipe"])["geometry"] == 2
    assert shape(result) == previous_shape
    with TemporaryDirectory() as folder:
        scene = str(Path(folder) / "corrosion.blend")
        name = result.name
        bpy.ops.wm.save_as_mainfile(filepath=scene)
        bpy.ops.wm.open_mainfile(filepath=scene)
        weather.choose(ctx, bpy.data.objects[name])
        assert bpy.ops.ruinfrom.weather_restore() == {"FINISHED"}
        assert shape(preview(ctx.active_object)) == previous_shape
    print(f"Plate volumes: {initial_volume:.8f}, {shallow_volume:.8f}, {severe_volume:.8f}", flush=True)


def square_tube(model=2):
    outer = [(-0.052, -0.052), (0.052, -0.052), (0.052, 0.052), (-0.052, 0.052)]
    inner = [(x * 0.80, y * 0.80) for x, y in outer]
    vertices = [(x, y, z) for z in (-0.30, 0.30) for ring in (outer, inner) for x, y in ring]
    faces = []
    for i in range(4):
        j = (i + 1) % 4
        faces.extend([(i, j, j + 8, i + 8), (i + 4, i + 12, j + 12, j + 4),
                      (i, i + 4, j + 4, j), (i + 8, j + 8, j + 12, i + 12)])
    tube = root_mesh("Square steel tube", vertices, faces)
    owner = start(tube, model)
    front = preview(owner, amount=1, **common, wet_faces=picked(-0.052), pit_origins=picked(-0.052))
    hits = ray_hits(front, (0, -0.5, 0), (0, 1, 0))
    assert len(hits) == 2 and abs(hits[0] - 0.0416) < 1e-6 and abs(hits[1] - 0.052) < 1e-6, hits
    stats(front)
    print(f"Square tube remaining wall faces at y={hits}", flush=True)


def open_sheet():
    opened = root_mesh("Open steel plate", [(-0.2, 0, -0.25), (0.2, 0, -0.25),
                       (0.2, 0, 0.25), (-0.2, 0, 0.25)], [(0, 1, 2, 3)])
    owner = start(opened)
    surface = preview(owner, amount=1, **common, wet_faces=picked(0), pit_origins=picked(0))
    assert shape(surface) == shape(opened)
    thick = preview(owner, thickness=0.008)
    stats(thick)
    assert not ray_hits(thick, (0, -0.5, 0), (0, 1, 0))
    outside = ray_hits(thick, (0, -0.5, 0.21), (0, 1, 0))
    assert len(outside) == 2 and abs(outside[1] - outside[0] - 0.008) < 1e-6, outside


def rod(model=2):
    bpy.ops.mesh.primitive_cylinder_add(vertices=24, radius=0.030, depth=0.65)
    stock = ctx.object
    stock.name = "Solid steel rod"
    owner = start(stock, model)
    early = preview(owner, amount=0.25, low=-0.12, high=0.12, size=0.035)
    first = stats(early)
    mesh = early.data
    mesh.calc_loop_triangles()
    groups = weather.geometry.islands(mesh)
    indices = {v: index for index, group in enumerate(groups) for v in group}
    volumes = [0.0] * len(groups)
    for tri in mesh.loop_triangles:
        i, j, k = tri.vertices
        a, b, c = (mesh.vertices[index].co for index in (i, j, k))
        volumes[indices[i]] += a.dot(b.cross(c)) / 6
    assert sum(abs(volume) > first[0] * 0.001 for volume in volumes) == 1, volumes
    main = groups[max(range(len(groups)), key=lambda i: abs(volumes[i]))]
    assert min(mesh.vertices[i].co.z for i in main) < -0.20
    assert max(mesh.vertices[i].co.z for i in main) > 0.20
    late = preview(owner, amount=1)
    second = stats(late)
    assert second[1] >= 2 and second[0] < first[0], (first, second)
    extents = [(min(late.data.vertices[i].co.z for i in island), max(late.data.vertices[i].co.z for i in island))
               for island in weather.geometry.islands(late.data)]
    assert not any(lo < -0.20 and hi > 0.20 for lo, hi in extents), extents
    print(f"Solid rod volume and components: {first} → {second}", flush=True)


def legacy():
    bpy.ops.mesh.primitive_cube_add(size=0.4)
    owner = start(ctx.object)
    effects = weather.effects(owner)
    effects[0].pop("corrosion")
    weather.store(owner, effects)
    entry = preview(owner, amount=0.10)
    before = shape(entry)
    assert bpy.ops.ruinfrom.weather_edit(action="CONFIRM") == {"FINISHED"}
    old = ctx.active_object
    record = old["rf_recipe"]
    assert json.loads(record)["geometry"] == 1
    assert bpy.ops.ruinfrom.weather_restore() == {"FINISHED"}
    previous = ctx.active_object
    assert shape(preview(previous)) == before
    assert bpy.ops.ruinfrom.weather_edit(action="UPGRADE") == {"FINISHED"}
    assert weather.effects(ctx.active_object)[0]["corrosion"] == 4
    assert old["rf_recipe"] == record and not weather.effects(previous)[0].get("corrosion")


def detailed():
    bpy.ops.mesh.primitive_cube_add(size=1)
    stock = ctx.object
    stock.name = "High detail steel plate"
    stock.scale = (0.44, 0.010, 0.50)
    owner = start(stock, model=3)
    pit = picked(-0.005)
    settings = dict(common, amount=0.92, wet_faces=pit, pit_origins=pit)
    reference = preview(owner, **settings, corrosion=2, precision="STANDARD")

    def cut_triangles(obj):
        mesh = obj.data
        mesh.calc_loop_triangles()
        faces = mesh.attributes["rf_corrosion_surface"].data
        return sum(faces[tri.polygon_index].value != 0 for tri in mesh.loop_triangles)

    coarse = cut_triangles(reference)
    detail = preview(owner, corrosion=3, precision="ULTRA")
    high = cut_triangles(detail)
    assert high >= coarse * 8, (coarse, high)
    assert not ray_hits(detail, (0, -0.5, 0), (0, 1, 0))
    _, connected = stats(detail)
    assert connected >= 1
    assert len(ray_hits(detail, (0, -0.5, 0.22), (0, 1, 0))) == 2
    assert bpy.ops.ruinfrom.weather_edit(action="CONFIRM") == {"FINISHED"}
    result = ctx.active_object
    assert json.loads(result["rf_recipe"])["geometry"] == 3
    assert cut_triangles(result) == high
    print(f"Corrosion face triangle count: {coarse} → {high}", flush=True)


plate()
square_tube()
open_sheet()
rod()
legacy()
detailed()
square_tube(3)
rod(3)
print("RuinFrom steel corrosion tests passed", flush=True)
