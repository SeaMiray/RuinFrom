# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare paired surfaces, then publish the Rust thin-shell result."""

import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.interpolate import poly_3d_calc

from . import corrosion, session
from .native import GenerationError
from .weather_geometry import WeatherError


VERSION = 4
BLISTER_DEFAULT = 0.6
DETAIL = {"STANDARD": 1.55, "FINE": 1.22, "ULTRA": 1.0}
MASKS = ("rf_thinning", "rf_blister", "rf_flow", "rf_stress")

class UnsupportedShell(WeatherError):
    pass


def upgrade(effect):
    settings = corrosion.upgrade(effect)
    return dict(settings, corrosion=VERSION, blister=effect.get("blister", BLISTER_DEFAULT))


def frame(points):
    array = np.asarray(points, dtype=np.float64)
    center = array.mean(axis=0)
    centered = array - center
    _, axes = np.linalg.eigh(centered.T @ centered)
    extent = np.ptp(centered @ axes, axis=0)
    plate = extent[0] < extent[1] * 0.42
    axis = Vector(axes[:, 0 if plate else 2]).normalized()
    if axis[max(range(3), key=lambda i: abs(axis[i]))] < 0:
        axis.negate()
    return plate, Vector(center), axis, float(max(extent))


def triangle_uv(mesh, tri, uv):
    if uv:
        return [tuple(uv.uv[i].vector) for i in tri.loops]
    return [(0, 0)] * 3


def pair_surfaces(mesh, points, matrix, thickness):
    opened = corrosion.is_open(mesh)
    plate, center, axis, extent = frame(points)
    epsilon = max(1e-8, extent * 2e-7)
    if opened and not plate:
        raise WeatherError("開いた入力は薄い板として認識できる形状にしてください")
    mesh.calc_loop_triangles()
    tris = list(mesh.loop_triangles)
    if opened:
        occupied = sum((matrix.to_3x3().inverted().transposed() @ p.normal for p in mesh.polygons),
                       Vector((0, 0, 0)))
        if occupied.dot(axis) < 0:
            axis.negate()
    normal_matrix = matrix.to_3x3().inverted().transposed()
    positive, negative = [], []
    for tri in tris:
        p = sum((points[i] for i in tri.vertices), Vector((0, 0, 0))) / 3
        direction = axis if plate else (p - center - axis * (p - center).dot(axis)).normalized()
        normal = (normal_matrix @ mesh.polygons[tri.polygon_index].normal).normalized()
        side = normal.dot(direction)
        if side >= 0.27:
            positive.append(tri)
        elif side <= -0.27:
            negative.append(tri)
        elif opened:
            raise WeatherError("表裏を対応付けられる向きに板を修正してください")
    if not positive or (opened and negative) or (not opened and not negative):
        raise UnsupportedShell("表裏を対応付けられません。鋼板・直管か、旧方式を選んでください")

    back_ids = {i for tri in negative for i in tri.vertices}
    front_ids = {i for tri in positive for i in tri.vertices}
    if front_ids & back_ids:
        raise WeatherError("壁の表裏が独立していません。薄肉材の接続を確認してください")
    back_tree = BVHTree.FromPolygons(points, [tuple(t.vertices) for t in negative], all_triangles=True) if negative else None
    front_tree = BVHTree.FromPolygons(points, [tuple(t.vertices) for t in positive], all_triangles=True)
    links = {}
    if back_tree is not None:
        # Direct edges across the factory rim preserve the exact caps and square corners.
        for edge in mesh.edges:
            i, j = edge.vertices
            if i in back_ids:
                i, j = j, i
            if i in front_ids and j in back_ids:
                links.setdefault(i, []).append(j)

    columns = {}
    back_reference = {}
    uv = mesh.uv_layers.active
    normals = [(normal_matrix @ v.normal).normalized() for v in mesh.vertices]
    adjacency = {i: [] for i in front_ids}
    for triangle in positive:
        for i in triangle.vertices:
            adjacency[i].extend(j for j in triangle.vertices if i != j)
    wetness = {i: 0.0 for i in front_ids}
    catchment = {}
    for i in front_ids:
        peer = set(adjacency[i])
        avg_height = sum(points[j].z for j in peer) / max(1, len(peer))
        scale = max((points[i] - points[j]).length for j in peer)
        catchment[i] = min(1.0, max(0.0, normals[i].z * (avg_height - points[i].z) * 4 / max(scale, epsilon))
                           if normals[i].z > 0.0 else 0.0)
        wetness[i] = catchment[i]
    for i in sorted(front_ids, key=lambda i: (-points[i].z, i)):
        below = [j for j in sorted(set(adjacency[i])) if points[j].z < points[i].z - epsilon]
        if below:
            wetness[i] = min(1.0, wetness[i] + (0.21 if not any(
                points[j].z > points[i].z + epsilon for j in adjacency[i]) else 0))
            for j in below:
                wetness[j] = min(1.0, wetness[j] + wetness[i] * 0.74 / len(below))
    for i in sorted(front_ids):
        p = points[i]
        inward = -axis if plate else -(p - center - axis * (p - center).dot(axis)).normalized()
        if back_tree is None:
            q = p - normals[i] * thickness
            record = None
        else:
            q, _, record, _ = back_tree.ray_cast(p + inward * epsilon, inward, extent)
            candidates = links.get(i)
            if candidates:
                # Rim diagonals can also join the paired sides. Prefer the actual cross-wall edge.
                paired = min((points[j] for j in candidates),
                             key=lambda v: (v - p).length * (2.05 - (v - p).normalized().dot(inward)))
                if q is None or (q - paired).length < max(epsilon * 32, (p - paired).length * 0.55):
                    q, _, record, _ = back_tree.find_nearest(paired, epsilon * 16)
            if q is None:
                # Rays along a cut end can miss by one float ulp. Retry just inside the section.
                tangent = center - p
                tangent -= inward * tangent.dot(inward)
                offset = tangent.normalized() * epsilon * 4
                contact, _, record, _ = back_tree.ray_cast(p + offset + inward * epsilon, inward, extent)
                if contact is not None:
                    q, _, record, _ = back_tree.find_nearest(contact - offset, epsilon * 32)
            if q is None or record is None:
                raise WeatherError("壁厚を計測できない箇所があります。厚みや継手を確認してください")
            gauge = (q - p).length
            checked, _, _, _ = front_tree.ray_cast(q - inward * epsilon, -inward, extent)
            if checked is not None and (checked - p).length > max(gauge * 0.60, epsilon * 32):
                raise WeatherError("壁の表裏対応が一対一になりません。重なりや分岐を確認してください")
        if (q - p).length <= epsilon:
            raise WeatherError("厚みがゼロの壁に残存肉厚を設定できません")
        columns[i] = [tuple(p), tuple(q), [catchment[i], 0.0, wetness[i]]]
        back_reference[i] = record

    lookup = {i: offset for offset, i in enumerate(columns)}
    mirrored = matrix.to_3x3().determinant() < 0
    result = []
    for tri in positive:
        ids = list(tri.vertices)
        coordinates = triangle_uv(mesh, tri, uv)
        if mirrored:
            ids.reverse()
            coordinates.reverse()
        front_mat = mesh.polygons[tri.polygon_index].material_index
        back_mat = front_mat
        back_coords = coordinates
        if negative:
            mid = sum((Vector(columns[i][1]) for i in ids), Vector((0, 0, 0))) / 3
            _, _, record, _ = back_tree.find_nearest(mid)
            back_face = negative[record]
            back_mat = mesh.polygons[back_face.polygon_index].material_index
            # Use the same source face at all three corners when possible so UV seams
            # stay per-corner even when adjacent triangles share a geometric vertex.
            def uv_at(i):
                original = back_face if back_reference[i] == record else negative[back_reference[i]]
                weights = poly_3d_calc([points[j] for j in original.vertices], Vector(columns[i][1]))
                coords = triangle_uv(mesh, original, uv)
                return tuple(sum(w * co[axis] for w, co in zip(weights, coords)) for axis in range(2))
            back_coords = [uv_at(i) for i in ids]
        result.append({"corners": [{"node": lookup[i], "uv": [a, b]}
                                    for i, a, b in zip(ids, coordinates, back_coords)],
                       "materials": [front_mat, back_mat]})
    return list(columns.values()), result


def contact_samples(columns, triangles, trees, radius):
    """Resolve contact in the middle of a source face as well as along its vertices."""
    if not trees:
        return []
    samples = {}
    cell = radius * 0.3
    for side in (0, 1):
        surface = [Vector(column[side]) for column in columns]
        for tree in trees:
            stack = [tuple(surface[c["node"]] for c in tri["corners"]) for tri in triangles]
            while stack:
                a, b, c = stack.pop()
                p = (a + b + c) / 3
                span = max((v - p).length for v in (a, b, c))
                _, _, _, distance = tree.find_nearest(p, radius + span)
                if distance is None:
                    continue
                if span > radius * 0.65:
                    ab, bc, ca = (a+b)/2, (b+c)/2, (c+a)/2
                    stack.extend(((a, ab, ca), (ab, b, bc), (ca, bc, c), (ab, bc, ca)))
                elif distance < radius:
                    key = tuple(round(v / cell) for v in p)
                    strength = (1 - distance / radius) ** 2
                    if key not in samples or samples[key][3] < strength:
                        samples[key] = [*p, strength]
    return list(samples.values())


def apply(obj, points, to_local, effect, key, materials, nearby, folds, additional=()):
    effects = (effect, *additional)
    selected = [e for e in effects if e["loss"] > 0 and e["amount"] > 0.17 and
                (e.get("exposure") != "PICKED" or e["wet_faces"].get(key))]
    if not selected:
        return False
    nominal = max(e.get("thickness", 0) for e in selected)
    if nominal <= 0 and corrosion.is_open(obj.data):
        return False
    columns, triangles = pair_surfaces(obj.data, points, to_local.inverted(), nominal)
    radius = max(0.003, min(max(e["size"] for e in selected) * 0.32, 0.035))
    contacts = contact_samples(columns, triangles, nearby, radius)
    def field(effect):
        values = {k: effect[k] for k in ("low", "high", "feather", "amount", "loss", "size", "seed")}
        return dict(values, blister=effect.get("blister", BLISTER_DEFAULT), relief=effect.get("relief", 0.9),
                    exposure={"OUTSIDE": 0, "PICKED": 1, "ALL": 2}[effect["exposure"]],
                    wet=effect["wet_faces"].get(key, []), origins=effect["pit_origins"].get(key, []), folds=folds)
    spacing_floor = min(0.020, max(hi - lo for lo, hi in corrosion.bounds(points)) * 0.04)
    step = min(max(spacing_floor, min(e["size"] * 0.44, 0.027)) * DETAIL[e["precision"]] for e in selected)
    settings = dict(field(selected[0]),
                    nodes=[dict(front=a, back=b, environment=env) for a, b, env in columns],
                    triangles=triangles, contact_radius=radius, contacts=contacts, step=max(0.005, step), additional=[field(e) for e in selected[1:]])
    try:
        positions, faces, uv, rgba, material_ids = session.core.shell(settings)
    except GenerationError as exc:
        raise WeatherError(str(exc)) from exc
    if not len(faces):
        return True
    topology = verify(positions, faces)
    publish(obj, positions, faces, uv, rgba, material_ids, to_local, materials, topology)
    return False


def publish(obj, positions, faces, uv, rgba, material_ids, to_local, materials, topology):
    if to_local.to_3x3().determinant() < 0:
        faces = faces[:, [0, 2, 1]]
        uv = uv.reshape(-1, 3, 2)[:, [0, 2, 1], :].reshape(-1, 2)
        rgba = rgba.reshape(-1, 3, 4)[:, [0, 2, 1], :].reshape(-1, 4)
    old = obj.data
    mesh = bpy.data.meshes.new(old.name)
    try:
        mesh.from_pydata([to_local @ Vector(p) for p in positions], [], faces.tolist())
        for mat in old.materials:
            mesh.materials.append(mat)
        if not mesh.materials:
            mesh.materials.append(None)
        indices = material_ids.copy()
        for tag in (-1, -2, -3):
            mask = material_ids == tag
            if tag == -1:
                mask |= material_ids == -4
            if mask.any():
                indices[mask] = len(mesh.materials)
                mesh.materials.append(materials[tag])
        if np.any(indices < 0):
            raise WeatherError("腐食面の材質番号が無効です")
        mesh.polygons.foreach_set("material_index", indices)
        smooth = np.full(len(faces), True, dtype=np.bool_)
        mesh.polygons.foreach_set("use_smooth", smooth)
        mark_creases(mesh, positions, faces, material_ids, topology)
        target_uv = mesh.uv_layers.new(name=old.uv_layers.active.name if old.uv_layers.active else "RuinFrom UV")
        target_uv.uv.foreach_set("vector", uv.ravel())
        for i, name in enumerate(MASKS):
            layer = mesh.attributes.new(name, "FLOAT", "CORNER")
            layer.data.foreach_set("value", np.ascontiguousarray(rgba[:, i]))
        layer = mesh.attributes.new("rf_oxide_layer", "INT", "FACE")
        layer.data.foreach_set("value", np.where(material_ids == -4, 0, np.maximum(0, -material_ids - 1)))
        step = mesh.attributes.new("rf_paint_step", "BOOLEAN", "FACE")
        step.data.foreach_set("value", material_ids == -4)
        export = mesh.color_attributes.new(name="rf_material_masks", type="FLOAT_COLOR", domain="CORNER")
        export.data.foreach_set("color", rgba.ravel())
        mesh.color_attributes.active_color = export
        mesh.update()
    except Exception:
        bpy.data.meshes.remove(mesh)
        raise
    obj.data = mesh
    if not old.users:
        bpy.data.meshes.remove(old)
    if len(faces) > 25_000:
        obj["rf_shell_budget_excess"] = len(faces) - 25_000
    elif "rf_shell_budget_excess" in obj:
        del obj["rf_shell_budget_excess"]


def edge_keys(a, b, vertex_count):
    return np.minimum(a, b).astype(np.int64) * vertex_count + np.maximum(a, b)


def mark_creases(mesh, positions, faces, material_ids, topology):
    # Metric angles matter on assets whose thickness is set by object scale.
    # Measuring angles in local coordinates would mark shallow waves as creases.
    a, b, c = positions[faces].transpose(1, 0, 2).astype(np.float64)
    normals = np.cross(b - a, c - a)
    normals /= np.linalg.norm(normals, axis=1)[:, None]
    keys, neighbors = topology
    incident = normals[neighbors]
    cosine = np.einsum("ij,ij->i", incident[:, 0], incident[:, 1])
    tags = material_ids[neighbors]
    hard_boundary = (tags[:, 0] != tags[:, 1]) & np.any(np.isin(tags, [-1, -4]), axis=1)
    sharp = (cosine < np.cos(np.deg2rad(35))) | hard_boundary
    endpoints = np.empty((len(mesh.edges), 2), dtype=np.int32)
    mesh.edges.foreach_get("vertices", endpoints.ravel())
    mesh_keys = edge_keys(endpoints[:, 0], endpoints[:, 1], len(positions))
    attr = mesh.attributes.get("sharp_edge") or mesh.attributes.new("sharp_edge", "BOOLEAN", "EDGE")
    attr.data.foreach_set("value", sharp[np.searchsorted(keys, mesh_keys)])


def verify(positions, faces):
    if faces.size and (faces.min() < 0 or faces.max() >= len(positions)):
        raise WeatherError("腐食面の頂点番号が無効です")
    a, b, c = positions[faces].transpose(1, 0, 2).astype(np.float64)
    normals = np.cross(b - a, c - a)
    if not np.all(np.isfinite(normals)) or np.any(np.einsum("ij,ij->i", normals, normals) == 0):
        raise WeatherError("薄肉腐食で面積ゼロの面が発生しました。直前の形状を保持します")
    # Three consecutive directed edges belong to each triangle. A closed mesh
    # has exactly two entries per key, traversed in opposite directions.
    start = faces.ravel()
    end = faces[:, [1, 2, 0]].ravel()
    keys = edge_keys(start, end, len(positions))
    order = np.argsort(keys)
    keys = keys[order]
    unique = keys[::2]
    forward = (start < end)[order]
    if (len(keys) % 2 or np.any(unique != keys[1::2]) or np.any(unique[1:] == unique[:-1])
            or np.any(forward[::2] == forward[1::2])):
        raise WeatherError("薄肉腐食の境界を閉じられませんでした。直前の形状を保持します")
    return unique.copy(), (order // 3).reshape(-1, 2)
