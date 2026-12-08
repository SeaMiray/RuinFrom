# SPDX-License-Identifier: GPL-3.0-or-later
"""Sparse surface samples for the native solid and timber solvers."""

from itertools import product
import math

import bmesh
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.interpolate import poly_3d_calc

from . import session, shell
from .native import GenerationError
from .weather_geometry import WeatherError, bounds


def volume_fraction(mesh, points, matrix):
    scale = math.prod(hi - lo for lo, hi in bounds(points))
    if scale <= 0:
        return 0
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        if any(not e.is_manifold or not e.is_contiguous for e in bm.edges):
            return 0
        return bm.calc_volume(signed=True) * abs(matrix.to_3x3().determinant()) / scale
    finally:
        bm.free()


def sample_grid(input_tree, low, high, step, reach, effect, key, wood):
    # Keep a halo around the interface; brick rejection also skips deep
    # interior and exterior regions that cannot reach the new zero surface.
    origin = Vector(low) - Vector((3, 3, 3)) * step
    dims = [math.ceil((high[i] - origin[i]) / step) + 4 for i in range(3)]
    if math.prod(dims) > 5_000_000:
        raise WeatherError("局所ボクセルの計算範囲が広すぎます。腐食帯を狭めてください")
    roots = [range(0, size - 1, 7) for size in dims]
    wet = effect.get("wet_faces", {}).get(key, [])
    selected = effect.get("exposure") == "PICKED" and not wood
    radius = reach * 0.70
    values = {}
    for brick in product(*roots):
        upper = tuple(min(dims[i] - 1, brick[i] + 7) for i in range(3))
        center = origin + (Vector(brick) + Vector(upper)) * (0.5 * step)
        _, _, _, distance = input_tree.find_nearest(center)
        if distance > (Vector(upper) - Vector(brick)).length * (step * 0.5) + reach * 1.7 + step * 4:
            continue
        for q in product(*(range(a, b + 1) for a, b in zip(brick, upper))):
            if q in values:
                continue
            p = origin + Vector(q) * step
            contact, normal, _, distance = input_tree.find_nearest(p)
            sign = -1 if (p - contact).dot(normal) < 0 else 1
            if selected:
                factors = []
                for place, direction in wet:
                    direction = Vector(direction)
                    gap = abs((contact - Vector(place)).dot(direction))
                    factors.append(max(0, 1 - gap / radius) * max(0, normal.dot(direction)))
                weight = max(factors, default=0)
            else:
                weight = 1
            values[q] = (sign * distance, weight)
        if len(values) > 600_000:
            raise WeatherError("局所ボクセルが処理上限を超えました。腐食帯か詳細度を下げてください")
    return origin, sorted((q, *value) for q, value in values.items())


def apply(obj, points, to_local, effect, key, materials, wood=False):
    amount = effect["amount"]
    if amount <= 0.17 or effect["loss"] <= 0:
        return False
    mesh = obj.data
    matrix = to_local.inverted()
    if volume_fraction(mesh, points, matrix) < (0.02 if wood else 0.43):
        raise WeatherError("中実材として安全に扱えない形状です。表裏・継手を確認するか、従来方式を選んでください")
    mesh.calc_loop_triangles()
    triangles = list(mesh.loop_triangles)
    flipped = matrix.to_3x3().determinant() < 0
    ids = [tuple(reversed(t.vertices)) if flipped else tuple(t.vertices) for t in triangles]
    tree = BVHTree.FromPolygons(points, ids, all_triangles=True)
    selection = effect.get("exposure") == "PICKED" and not wood
    if selection and not effect["wet_faces"].get(key):
        return False
    low, high = map(list, zip(*bounds(points)))
    span = [hi - lo for lo, hi in zip(low, high)]
    reach = min(span) * (0.72 if wood else 0.68)
    step = max(0.0024, min(0.012, effect["size"] * (0.09 if wood else 0.13), min(span) * 0.11))
    step *= shell.DETAIL.get(effect.get("precision"), 1.0)
    lo = effect["low"]
    hi = effect["high"]
    lower = [lo - 4.31 * step, lo - 1.37 * step] if lo - low[2] > 6 * step else None
    upper = [hi + 4.31 * step, hi + 1.37 * step] if high[2] - hi > 6 * step else None
    if lower:
        low[2] = lower[1] - step * 1.65
    if upper:
        high[2] = upper[1] + step * 1.65
    if low[2] >= high[2]:
        return False
    origin, samples = sample_grid(tree, low, high, step, reach, effect, key, wood)
    grain = None
    if wood:
        grain = effect.get("axes", {}).get(key)
        if grain is None:
            coords = np.asarray(points, dtype=np.float64)
            centered = coords - coords.mean(axis=0)
            _, axes = np.linalg.eigh(centered.T @ centered)
            grain = axes[:, -1].tolist()
    data = {k: effect[k] for k in ("low", "high", "feather", "amount", "loss", "size", "seed")}
    data.update(vertices=[list(p) for p in points], triangles=ids, origin=list(origin), step=step,
                samples=samples, low_join=lower, high_join=upper, reach=reach, grain=grain)
    try:
        positions, faces, _, colors, source_tags = session.core.shell(data, solid=True)
    except GenerationError as exc:
        raise WeatherError(str(exc)) from exc
    if not len(faces):
        return True
    topology = shell.verify(positions, faces)
    uv = mesh.uv_layers.active
    coords = np.zeros((len(faces) * 3, 2), dtype=np.float32)
    material_ids = np.empty(len(faces), dtype=np.int32)
    for index, face in enumerate(faces):
        vertices = [Vector(positions[i]) for i in face]
        center = sum(vertices, Vector((0, 0, 0))) / 3
        tag = int(source_tags[index])
        if tag >= 0:
            source = tag
        else:
            _, _, source, _ = tree.find_nearest(center)
        tri = triangles[source]
        material_ids[index] = mesh.polygons[tri.polygon_index].material_index if tag != -1 else -1
        if uv:
            texture = shell.triangle_uv(mesh, tri, uv)
            face_points = [points[i] for i in tri.vertices]
            for i, position in enumerate(vertices):
                weights = poly_3d_calc(face_points, position)
                coords[index * 3 + i] = [
                    sum(w * co[axis] for w, co in zip(weights, texture)) for axis in range(2)]
    shell.publish(obj, positions, faces, coords, colors, material_ids, to_local, materials, topology)
    return False
