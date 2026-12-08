# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometry operations on independent Blender work meshes."""

import hashlib
import math
import random

import bmesh
import bpy
from mathutils import Matrix, Quaternion, Vector
from mathutils.geometry import delaunay_2d_cdt
from mathutils.interpolate import poly_3d_calc


class WeatherError(ValueError):
    pass


def rng(seed, part):
    return random.Random(hashlib.sha256(f"{seed}:{part}".encode()).digest())


def bounds(points):
    return tuple((min(p[i] for p in points), max(p[i] for p in points)) for i in range(3))


def islands(mesh):
    """Index sets for disconnected vertex islands, including loose geometry."""
    adjacent = [[] for _ in mesh.vertices]
    for edge in mesh.edges:
        a, b = edge.vertices
        adjacent[a].append(b)
        adjacent[b].append(a)
    remaining = set(range(len(adjacent)))
    groups = []
    for start in range(len(adjacent)):
        if start not in remaining:
            continue
        group = {start}
        remaining.remove(start)
        queue = [start]
        while queue:
            for other in adjacent[queue.pop()]:
                if other in remaining:
                    remaining.remove(other)
                    queue.append(other)
                    group.add(other)
        groups.append(group)
    return groups


def extract(mesh, members):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if v.index not in members], context="VERTS")
        bm.to_mesh(mesh)
        mesh.update()
    finally:
        bm.free()


def band_weight(height, low, high, feather):
    if feather <= 0:
        return float(low <= height <= high)
    t = max(0.0, min(1.0, (height - low) / feather, (high - height) / feather))
    return t * t * (3 - 2 * t)


def mode(mesh, points, override):
    if override != "AUTO":
        return override
    extents = sorted(hi - lo for lo, hi in bounds(points))
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        boundary = any(edge.is_boundary for edge in bm.edges)
        if any(not (edge.is_boundary or edge.is_manifold) for edge in bm.edges):
            raise WeatherError("閉じていない接続や面を持たない辺があります")
    finally:
        bm.free()
    if boundary:
        return "SHEET"
    if extents[2] > 3.5 * extents[1] and extents[0] > 0.45 * extents[1]:
        return "BAR"
    return "SOLID"


def profile(generator, x, y, radius):
    return [
        Vector((x + math.cos(i * math.tau / 12) * radius * rough,
                y + math.sin(i * math.tau / 12) * radius * rough))
        for i, rough in enumerate(generator.uniform(0.8, 1.15) for _ in range(12))
    ]


def sheet_frame(mesh, to_local):
    normal_local = max(mesh.polygons, key=lambda face: face.area).normal
    normal = (to_local.to_3x3().transposed() @ normal_local).normalized()
    raised = Vector((0, 0, 1))
    vertical = raised - normal * raised.dot(normal)
    if vertical.length < 1e-5:
        vertical = Vector((0, 1, 0))
    vertical.normalize()
    horizontal = vertical.cross(normal).normalized()
    return Matrix((horizontal, vertical, normal)).to_4x4()


def hole_profiles(points, normal_axis, effect, key, frame=None):
    box = bounds(points)
    axes = [i for i in range(3) if i != normal_axis]
    u, v = axes
    left, right = box[u]
    bottom, top = box[v]
    low, high = effect["low"], effect["high"]
    rise = frame[1][2] if frame is not None else 0.0
    intercept = frame[2][2] * (sum(box[2]) / 2) if frame is not None else 0.0
    if frame is not None and rise > 1e-5:
        bottom, top = max(bottom, (low - intercept) / rise), min(top, (high - intercept) / rise)
    if frame is None and u == 2:
        left, right = max(left, low), min(right, high)
    if frame is None and v == 2:
        bottom, top = max(bottom, low), min(top, high)
    if right <= left or top <= bottom:
        return []
    size = min(right - left, top - bottom)
    generator = rng(effect["seed"], key)
    result = []
    for i in range(12):
        start = 0.2 + i * 0.052
        amount = max(0.0, min(1.0, (effect["loss"] - start) / (1 - start)))
        x = generator.uniform(left + 0.12 * size, right - 0.12 * size)
        y = generator.uniform(bottom + 0.12 * size, top - 0.12 * size)
        height = x if u == 2 else y if v == 2 else sum(box[2]) / 2
        if frame is not None:
            height = rise * y + intercept
        weight = band_weight(height, low, high, effect["feather"])
        radius = min(size * 0.19, effect["size"]) * amount * weight
        if frame is None and u == 2:
            radius = min(radius, (x - low) / 1.2, (high - x) / 1.2)
        if frame is None and v == 2:
            radius = min(radius, (y - low) / 1.2, (high - y) / 1.2)
        if frame is not None and rise > 1e-5:
            radius = min(radius, (height - low) / (rise * 1.2), (high - height) / (rise * 1.2))
        polygon = profile(generator, x, y, max(0, radius))
        if radius > size * 1e-4:
            result.append(polygon)
    return result


def prism(profile_points, axes, normal_axis, near, far):
    points = []
    for depth in (near, far):
        for projected in profile_points:
            point = Vector((0, 0, 0))
            point[axes[0]], point[axes[1]] = projected
            point[normal_axis] = depth
            points.append(point)
    count = len(profile_points)
    faces = [tuple(reversed(range(count))), tuple(range(count, 2 * count))]
    faces += [(i, (i + 1) % count, (i + 1) % count + count, i + count) for i in range(count)]
    return points, faces


def difference(context, obj, cutters, material, to_local, meters, *, corrosion=False):
    if not cutters:
        return
    previous_volume = None
    if corrosion:
        original = bmesh.new()
        try:
            original.from_mesh(obj.data)
            previous_volume = original.calc_volume(signed=True)
        finally:
            original.free()
    temporary = bpy.data.collections.new("RuinFrom cutters")
    context.scene.collection.children.link(temporary)
    result = None
    modifier = None
    cutter_objects = []
    try:
        for points, faces in cutters:
            mesh = bpy.data.meshes.new("RuinFrom cutter")
            cutter = bpy.data.objects.new(mesh.name, mesh)
            cutter_objects.append((cutter, mesh))
            temporary.objects.link(cutter)
            cutter.matrix_world = obj.matrix_world
            mesh.from_pydata([to_local @ p for p in points], [], faces)
            mesh.materials.append(material)
            bm = bmesh.new()
            try:
                bm.from_mesh(mesh)
                bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
                bm.to_mesh(mesh)
            finally:
                bm.free()
        modifier = obj.modifiers.new("RuinFrom", "BOOLEAN")
        solvers = ("MANIFOLD", "EXACT") if corrosion else ("EXACT",)
        modifier.solver = solvers[0]
        modifier.operation = "DIFFERENCE"
        modifier.material_mode = "TRANSFER"
        modifier.operand_type = "COLLECTION"
        modifier.collection = temporary
        depsgraph = context.evaluated_depsgraph_get()
        for solver in solvers:
            if modifier.solver != solver:
                if len(obj.data.polygons) + sum(len(faces) for _, faces in cutters) > 35_000:
                    raise WeatherError("腐食面の接続を確定できません。加工範囲か精度を下げてください")
                modifier.solver = solver
                depsgraph.update()
            result = bpy.data.meshes.new_from_object(
                obj.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph)
            bm = bmesh.new()
            try:
                bm.from_mesh(result)
                zero_faces = [f for f in bm.faces if f.calc_area() <= 0]
                if corrosion and zero_faces:
                    # At fine resolution Blender can round distinct intersection points onto
                    # the same float coordinates. Limit cleanup to edges of zero-area faces.
                    edges = {edge for face in zero_faces for edge in face.edges}
                    scale = max(abs(value) for edge in edges for vert in edge.verts for value in vert.co)
                    bmesh.ops.dissolve_degenerate(bm, dist=max(scale * 2e-7, 1e-12), edges=list(edges))
                    bm.to_mesh(result)
                    result.update()
                valid = (all(e.is_manifold and (e.is_contiguous or not corrosion) for e in bm.edges)
                         and all(f.calc_area() > 0 for f in bm.faces))
                if corrosion and bm.faces:
                    volume = bm.calc_volume(signed=True)
                    valid = valid and 0 < volume <= previous_volume * (1 + 2e-6)
            finally:
                bm.free()
            has_cut = any(face.material_index < len(result.materials)
                          and result.materials[face.material_index] == material for face in result.polygons)
            if valid and (has_cut or not result.polygons):
                break
            if solver == "MANIFOLD":
                bpy.data.meshes.remove(result)
                result = None
                continue
            if not valid:
                raise WeatherError("切断結果の境界が閉じていません")
            if not corrosion:
                raise WeatherError("切断面を作れません。位置や大きさを調整してください")
            return
        if material.name in result.materials:
            if not result.uv_layers:
                result.uv_layers.new(name="RuinFrom UV")
            to_asset = to_local.inverted()
            normals = to_local.to_3x3().transposed()
            for face in result.polygons:
                if result.materials[face.material_index] == material:
                    normal = normals @ face.normal
                    axes = sorted(range(3), key=lambda axis: abs(normal[axis]))[:2]
                    for i in face.loop_indices:
                        point = to_asset @ result.vertices[result.loops[i].vertex_index].co
                        result.uv_layers.active.uv[i].vector = (point[axes[0]] * meters, point[axes[1]] * meters)
        previous = obj.data
        obj.data = result
        result = None
        if not previous.users:
            bpy.data.meshes.remove(previous)
    finally:
        if modifier is not None:
            obj.modifiers.remove(modifier)
        for cutter, mesh in cutter_objects:
            bpy.data.objects.remove(cutter, do_unlink=True)
            if not mesh.users:
                bpy.data.meshes.remove(mesh)
        bpy.data.collections.remove(temporary)
        if result is not None and not result.users:
            bpy.data.meshes.remove(result)


def sheet(obj, points, axis, holes, to_local):
    if not holes:
        return
    axes = [i for i in range(3) if i != axis]
    source = obj.data
    bm = bmesh.new()
    try:
        bm.from_mesh(source)
        bm.verts.ensure_lookup_table()
        original_wires = {e for e in bm.edges if e.is_wire}
        original_loose = {v for v in bm.verts if not v.link_edges}
        needs_interpolation = set()
        tolerance = max((max(hi - lo for lo, hi in bounds(points))) * 1e-7, 1e-9)
        positions = {tuple(round(c / tolerance) for c in points[v.index]): v for v in bm.verts}
        for face in list(bm.faces):
            coords = [points[v.index] for v in face.verts]
            projected = [Vector((p[axes[0]], p[axes[1]])) for p in coords]
            extent = bounds(coords)
            relevant = [poly for poly in holes if all(
                min(p[i] for p in poly) <= extent[axes[i]][1] and
                max(p[i] for p in poly) >= extent[axes[i]][0] for i in range(2))]
            if not relevant:
                continue
            xy = projected[:]
            winding = sum(a.x * b.y - b.x * a.y
                          for a, b in zip(projected, projected[1:] + projected[:1]))
            indices = list(range(len(projected)))
            if winding < 0:
                indices.reverse()
            regions = [indices]
            for poly in relevant:
                regions.append(list(range(len(xy), len(xy) + len(poly))))
                xy.extend(poly)
            verts, _, triangles, _, _, origins = delaunay_2d_cdt(xy, [], regions, 0, tolerance)
            triangles = [tri for tri, ids in zip(triangles, origins) if ids == [0]]
            original_normal = face.normal.copy()
            for tri in triangles:
                generated = []
                weights = []
                for index in tri:
                    v2 = verts[index]
                    sample = Vector((v2.x, v2.y, 0))
                    w = poly_3d_calc([Vector((v.x, v.y, 0)) for v in projected], sample)
                    point = sum((p * weight for p, weight in zip(coords, w)), Vector((0, 0, 0)))
                    key = tuple(round(c / tolerance) for c in point)
                    if key not in positions:
                        new_vert = bm.verts.new(to_local @ point)
                        needs_interpolation.add(new_vert)
                        positions[key] = new_vert
                    generated.append(positions[key])
                    weights.append(w)
                if len(set(generated)) != 3:
                    continue
                new_face = bm.faces.get(generated)
                if new_face is not None:
                    continue
                new_face = bm.faces.new(generated, face)
                new_face.normal_update()
                if new_face.normal.dot(original_normal) < 0:
                    new_face.normal_flip()
                for loop in new_face.loops:
                    loop.copy_from_face_interp(face, loop.vert in needs_interpolation, False)
                    needs_interpolation.discard(loop.vert)
                    w = weights[generated.index(loop.vert)]
                    for layer in bm.loops.layers.uv.values():
                        loop[layer].uv = sum(
                            (old[layer].uv * weight for old, weight in zip(face.loops, w)),
                            Vector((0, 0)))
            bm.faces.remove(face)
        for edge in list(bm.edges):
            if edge.is_wire and edge not in original_wires:
                bm.edges.remove(edge)
        for vert in list(bm.verts):
            if not vert.link_edges and vert not in original_loose:
                bm.verts.remove(vert)
        bm.to_mesh(source)
        source.update()
    finally:
        bm.free()


def bar_cutters(points, axis, effect, key, seed_frame=None):
    # The frame maps the selected rod axis to Z for interval calculations.
    aligned = [seed_frame @ point for point in points] if seed_frame else points
    if seed_frame:
        axis = 2
    box = bounds(aligned)
    u, v = [i for i in range(3) if i != axis]
    low, high = effect["low"], effect["high"]
    generator = rng(effect["seed"], key)
    candidates = list(range(1, 32))
    generator.shuffle(candidates)
    if not effect["loss"] > 0.27:
        return []
    mid = Vector(tuple((a + b) / 2 for a, b in box))
    widths = [b - a for a, b in box]
    result = []
    for candidate in candidates:
        center = box[axis][0] + widths[axis] * candidate / 32
        point = mid.copy()
        point[axis] = center
        height = (seed_frame.inverted() @ point).z if seed_frame else point.z
        clearance = min(height - low, high - height)
        if clearance <= 0:
            continue
        size = min(max(widths[u], widths[v]), effect["size"])
        radius = min(size * 0.85, clearance * 0.30)
        radius *= min(1.0, (effect["loss"] - 0.27) / 0.73)
        if radius <= size * 0.005:
            continue
        span = max(widths[u], widths[v]) * 0.65
        advance = min(1.0, (effect["loss"] - 0.27) / 0.38)
        near = mid[u] + widths[u] * (0.5 - 1.15 * advance)
        far = mid[u] + span
        polygon = [Vector(p) for p in ((near, mid[v] - span), (far, mid[v] - span),
                                       (far, mid[v] + span), (near, mid[v] + span))]
        cutter, faces = prism(polygon, [u, v], axis, center - radius, center + radius)
        if seed_frame:
            inverse = seed_frame.inverted()
            cutter = [inverse @ p for p in cutter]
        if min(p.z for p in cutter) >= low and max(p.z for p in cutter) <= high:
            result.append((cutter, faces))
        if len(result) >= 1:
            break
    return result


def deform(obj, points, to_local, effect):
    origin = Vector(effect["point"])
    axis = Vector(effect["axis"]).normalized()
    side = Vector(effect["side"]).normalized()
    strength = effect["loss"]
    radius = effect["size"]
    if strength <= 0:
        return
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        bm.verts.ensure_lookup_table()
        wanted = [v for v in bm.verts if (points[v.index] - origin).length < radius]
        if not wanted:
            wanted = [min(bm.verts, key=lambda v: (points[v.index] - origin).length_squared)]
        edges = {edge for vert in wanted for edge in vert.link_edges}
        if edges and max(edge.calc_length() for edge in edges) > radius * 0.4:
            bmesh.ops.subdivide_edges(bm, edges=list(edges), cuts=3, use_grid_fill=True)
        to_asset = to_local.inverted()
        for vert in bm.verts:
            p = to_asset @ vert.co
            distance = (p - origin).length
            if distance >= radius:
                continue
            weight = (1 - (distance / radius) ** 2) ** 2
            if effect["kind"] == "BEND":
                offset = p - origin
                across = offset.dot(side)
                if across <= 0:
                    continue
                if effect.get("bend_model"):
                    crease_width = radius * 0.24
                    crease = max(0.0, 1 - across / crease_width) ** 2 * weight
                    offset -= side * across * strength * crease * 0.22
                    normal = axis.cross(side).normalized()
                    ripple = math.sin(offset.dot(axis) * 6 / radius) * math.sin(
                        min(1.0, across / crease_width) * math.pi)
                    offset += normal * (radius * 0.024 * strength ** 2 * crease * ripple)
                p = origin + Quaternion(axis, strength * weight * math.pi / 2) @ offset
            else:
                p -= side * radius * strength * weight * 0.35
            vert.co = to_local @ p
        bm.normal_update()
        bm.to_mesh(obj.data)
        obj.data.update()
    finally:
        bm.free()
