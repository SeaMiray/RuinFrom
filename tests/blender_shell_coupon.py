# SPDX-License-Identifier: GPL-3.0-or-later
"""Public-entry-point measurements for the 44 x 50 cm reference coupon."""
import json
import os
from pathlib import Path
import sys
from time import perf_counter

import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import addon

addon.register()
ctx = bpy.context
bpy.ops.object.select_all(action="SELECT")
bpy.ops.object.delete()
panels = []
results = []


def measure(version, mm, amount):
    bpy.ops.mesh.primitive_cube_add(size=1)
    original = ctx.object
    original.scale = (0.44, mm / 1000, 0.50)
    owner = addon.weather.begin(ctx, False)
    effects = addon.weather.effects(owner)
    effects[0].update(corrosion=version, amount=amount, size=0.036, seed=0,
                      low=-0.25, high=0.06, feather=0.015, exposure="OUTSIDE")
    addon.weather.store(owner, effects)
    start = perf_counter()
    addon.weather.rebuild(ctx, owner)
    ms = round(1000 * (perf_counter() - start))
    obj = addon.weather.confirm(ctx, owner, True)[0]
    mesh = obj.data
    mesh.calc_loop_triangles()
    triangles = len(mesh.loop_triangles)
    xyz = [obj.matrix_world @ v.co for v in mesh.vertices]
    layer = mesh.attributes.get("rf_oxide_layer")
    steel = [tuple(f.vertices) for f in mesh.polygons if not layer or not layer.data[f.index].value]
    tree = BVHTree.FromPolygons(xyz, steel)

    def gauge(x, z):
        direction = Vector((0, 1, 0))
        hit = tree.ray_cast(Vector((x, -0.02, z)), direction)[0]
        if hit is None:
            return 0
        back = tree.ray_cast(hit + direction * 1e-7, direction)[0]
        return (back - hit).length * 1000 if back else 0

    missing = sum(gauge(x, -0.2498) == 0 for x in np.linspace(-0.219, 0.219, 221))
    values = [gauge(x,z) for x in np.linspace(-0.219,0.219,151) for z in np.linspace(-0.249,0.246,121)]
    minimum = min((v for v in values if v), default=None)
    center = sum(gauge(x,z) == 0 for x in np.linspace(-0.13,0.13,35) for z in np.linspace(-0.09,0.12,31))
    record = dict(version=version, thickness_mm=mm, amount=amount, triangles=triangles,
                  rebuild_ms=ms, bottom_missing=missing, sampled_min_mm=round(minimum,4), center_missing=center)
    if version == 4:
        addon.shell.verify(np.array(xyz), np.array([tuple(f.vertices) for f in mesh.polygons]))
        hard = mesh.attributes["sharp_edge"]
        paint = mesh.attributes["rf_paint_step"]
        steps = [f for f in mesh.polygons if paint.data[f.index].value]
        assert steps and any(hard.data[mesh.loops[j].edge_index].value for f in steps for j in f.loop_indices)
        vertical = [abs(xyz[a].y - xyz[b].y) for f in steps for a,b in f.edge_keys]
        assert any(0.00059 < h < 0.00061 for h in vertical)
        thin = mesh.attributes["rf_thinning"]
        walls = [f for f in mesh.polygons if not layer.data[f.index].value and
                 all(thin.data[j].value > 0.99999 for j in f.loop_indices)]
        rim = [abs(xyz[a].y-xyz[b].y) for f in walls for a,b in f.edge_keys
               if abs(xyz[a].x-xyz[b].x)+abs(xyz[a].z-xyz[b].z) < 1e-7]
        assert rim and 0.00029 < min(rim) < 0.00031
        record["rim_mm"] = round(1000 * min(rim), 4)
        angles = [np.arctan2(abs(xyz[a].z-xyz[b].z), abs(xyz[a].x-xyz[b].x)) for f in walls for a,b in f.edge_keys
                  if abs(xyz[a].y-xyz[b].y) < 0.00029 and (xyz[a]-xyz[b]).length > 0.0002]
        aligned = np.abs(np.sin(4*np.array(angles))) < np.sin(np.deg2rad(8))
        assert len(angles) > 20 and np.mean(aligned) < 0.40
        # Compare upper paint-step heights across the width, excluding factory side walls.
        heights = [[] for _ in range(16)]
        for f in steps:
            c = xyz[f.vertices[0]]
            k = int((c.x + 0.20) / 0.025)
            if 0 <= k < len(heights):
                heights[k].append(c.z)
        tops = [max(h) for h in heights if h]
        assert len(tops) >= 5 and max(tops)-min(tops) > 0.005
    print("COUPON", json.dumps(record), flush=True)
    results.append(record)
    original.hide_render = True
    obj.hide_render = True
    if version == 4 and mm == 10:
        panels.append(obj)


for model in (3,4):
    for thickness in (2,10):
        for progress in (0.25,0.75):
            measure(model, thickness, progress)

if os.environ.get("RF_COUPON_IMAGE"):
    mat = bpy.data.materials.new("Unpainted inspection")
    mat.use_nodes = True
    shader = mat.node_tree.nodes.get("Principled BSDF")
    shader.inputs["Base Color"].default_value = (0.55,0.55,0.55,1)
    shader.inputs["Roughness"].default_value = 0.57
    for i,obj in enumerate(panels):
        obj.hide_render = False
        obj.location.x += (i-0.5)*0.50
    scene = ctx.scene
    scene.view_layers[0].material_override = mat
    scene.render.engine = "CYCLES"
    scene.cycles.samples = 12
    scene.cycles.use_denoising = True
    def aim(obj):
        obj.rotation_euler = (-obj.location).to_track_quat("-Z","Y").to_euler()
    bpy.ops.object.camera_add(location=(0.65,2.3,0.38))
    camera = ctx.object
    aim(camera)
    camera.data.type = "ORTHO"
    camera.data.ortho_scale = 1.05
    scene.camera = camera
    for position,power,size in [((-0.6,0.5,1.1),65,0.5),((0.8,0.4,0.25),23,0.35)]:
        bpy.ops.object.light_add(type="AREA",location=position)
        aim(ctx.object)
        ctx.object.data.energy = power
        ctx.object.data.size = size
    scene.render.resolution_x, scene.render.resolution_y = 1200,720
    scene.render.resolution_percentage = 100
    scene.render.filepath = os.environ["RF_COUPON_IMAGE"]
    bpy.ops.render.render(write_still=True)
    # Grazing view of the high-progression coupon, centred on its exposed lower edge.
    target = panels[1].location + Vector((-0.055, 0, -0.18))
    camera.location = target + Vector((0.44,0.33,0.10))
    camera.rotation_euler = (target-camera.location).to_track_quat("-Z","Y").to_euler()
    camera.data.ortho_scale = 0.24
    scene.render.filepath = str(Path(scene.render.filepath).with_stem("ruinfrom-shell-lip"))
    bpy.ops.render.render(write_still=True)

for rec in results:
    if rec["version"] == 4:
        assert 8000 <= rec["triangles"] <= 30000, rec
        assert 0 < rec["bottom_missing"] <= 221, rec
        if rec["amount"] == 0.25:
            assert rec["center_missing"] == 0, rec
