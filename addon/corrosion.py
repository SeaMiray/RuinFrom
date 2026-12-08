# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare wet steel surfaces and apply local volumetric corrosion in asset metres."""

from bisect import bisect_left
from itertools import accumulate
import math

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

from . import session
from .native import GenerationError
from .weather_geometry import WeatherError, band_weight, bounds, difference, rng


DEFAULTS = {"exposure": "OUTSIDE", "thickness": 0.0, "stain": 0.75, "precision": "ULTRA", "relief": 0.9}
DIVISIONS = {"STANDARD": 10, "FINE": 20, "ULTRA": 50}
MAX_CUTTER_FACES = 720_000


def upgrade(effect):
    settings = {**DEFAULTS, **effect}
    return dict(settings, corrosion=3, precision="ULTRA",
                wet_faces=effect.get("wet_faces", {}), pit_origins=effect.get("pit_origins", {}))


def growth(progress, onset, diffusion=True):
    active = max(0.0, (progress - onset) / (1 - onset))
    return math.sqrt(active) if diffusion else active


def is_open(mesh):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        if not bm.edges or any(not (e.is_boundary or e.is_manifold) for e in bm.edges):
            raise WeatherError("面のない辺や複数の面が重なる辺があります。接続を修正してください")
        if any(e.is_manifold and not e.is_contiguous for e in bm.edges):
            raise WeatherError("面の向きがそろっていません。法線を外側に再計算してください")
        if not any(e.is_boundary for e in bm.edges):
            if bm.calc_volume(signed=True) <= 0:
                raise WeatherError("閉じたメッシュの法線を外側に再計算してください")
            return False
        return True
    finally:
        bm.free()


def thicken(context, obj, matrix, nominal):
    # Solidify in physical coordinates so nonuniform object scale cannot alter the entered thickness.
    original = obj.data
    work = original.copy()
    result = None
    modifier = None
    complete = False
    try:
        work.transform(matrix)
        if matrix.to_3x3().determinant() < 0:
            work.flip_normals()
        obj.data = work
        modifier = obj.modifiers.new("RuinFrom plate thickness", "SOLIDIFY")
        modifier.thickness = nominal
        modifier.offset = -1
        modifier.use_even_offset = True
        depsgraph = context.evaluated_depsgraph_get()
        result = bpy.data.meshes.new_from_object(
            obj.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph)
        if is_open(result):
            raise WeatherError("指定板厚で閉じた板を作れません")
        result.transform(matrix.inverted())
        if matrix.to_3x3().determinant() < 0:
            result.flip_normals()
        complete = True
    finally:
        if modifier is not None:
            obj.modifiers.remove(modifier)
        if not complete:
            obj.data = original
            if result is not None:
                bpy.data.meshes.remove(result)
        else:
            obj.data = result
            if not original.users:
                bpy.data.meshes.remove(original)
        bpy.data.meshes.remove(work)


def clip_height(polygon, height, sign):
    clipped = []
    for a, b in zip(polygon[-1:] + polygon[:-1], polygon):
        da, db = (a.z - height) * sign, (b.z - height) * sign
        if (da >= 0) != (db >= 0):
            clipped.append(a.lerp(b, da / (da - db)))
        if db >= 0:
            clipped.append(b)
    return clipped


def in_picked_face(point, normal, faces, tolerance):
    for origin, direction in faces:
        n = Vector(direction)
        if n.dot(normal) >= 0.90 and abs((point - Vector(origin)).dot(n)) <= tolerance:
            return True
    return False


def wet(point, normal, effect, key, tree, epsilon, front=None):
    exposure = effect.get("exposure", "OUTSIDE")
    if exposure == "PICKED":
        return in_picked_face(point, normal, effect.get("wet_faces", {}).get(key, []), epsilon * 6)
    if exposure == "ALL":
        return True
    if front is not None:
        return normal.dot(front) >= 0.90
    # A cavity wall normally faces another wall. Make wetting that wall an explicit choice.
    return tree.ray_cast(point + normal * epsilon, normal)[0] is None


def wall_limits(tree, point, inward, epsilon):
    # Find the first exit from the wall, then the next entry into a different wall.
    exit_point, _, _, first = tree.ray_cast(point + inward * epsilon, inward)
    if exit_point is None:
        return None
    _, _, _, gap = tree.ray_cast(exit_point + inward * epsilon, inward)
    return first + epsilon, first + gap + 2 * epsilon if gap is not None else math.inf


def triangles_for_band(mesh, points, normal_matrix, low, high):
    mesh.calc_loop_triangles()
    entries = []
    for tri in mesh.loop_triangles:
        polygon = [points[i] for i in tri.vertices]
        polygon = clip_height(polygon, low, 1)
        polygon = clip_height(polygon, high, -1)
        normal = (normal_matrix @ mesh.polygons[tri.polygon_index].normal).normalized()
        for i in range(1, len(polygon) - 1):
            a, b, c = polygon[0], polygon[i], polygon[i + 1]
            area = (b - a).cross(c - a).length * 0.5
            if area > 0:
                entries.append((a, b, c, normal, area))
    return entries


def sites(entries, effect, key, tree, epsilon, front):
    random = rng(effect["seed"], key)
    cumulative = list(accumulate(entry[4] for entry in entries))
    accepted = []
    if cumulative:
        count = min(22, max(4, math.ceil(cumulative[-1] / (5 * effect["size"] ** 2))))
        for _ in range(count * 10):
            a, b, c, normal, _ = entries[bisect_left(cumulative, random.random() * cumulative[-1])]
            u, v = math.sqrt(random.random()), random.random()
            position = a * (1 - u) + b * (u * (1 - v)) + c * (u * v)
            if wet(position, normal, effect, key, tree, epsilon, front):
                accepted.append((position, normal, False))
                if len(accepted) == count:
                    break
    for origin, direction in effect.get("pit_origins", {}).get(key, []):
        position, _, _, _ = tree.find_nearest(Vector(origin), max(epsilon * 12, effect["size"] * 0.02))
        normal = Vector(direction).normalized()
        if position is not None and wet(position, normal, effect, key, tree, epsilon, front):
            accepted.insert(0, (position, normal, True))
    return accepted, random


def band_cluster(points, axis, tree, effect, key, epsilon, front):
    """Share one initiation region around a slender stock section."""
    projected = [p.dot(axis) for p in points]
    center = sum(points, Vector((0, 0, 0))) / len(points)
    axial = max(projected) - min(projected)
    radial = max(((p - center) - axis * (p - center).dot(axis)).length for p in points)
    if radial <= epsilon or axial <= 6 * radial:
        return []
    if abs(axis.z) > 0.25:
        a = (effect["low"] - center.z) / axis.z
        b = (effect["high"] - center.z) / axis.z
        low = max(min(a, b), min(projected) - center.dot(axis) + radial)
        high = min(max(a, b), max(projected) - center.dot(axis) - radial)
        if high <= low:
            return []
        center += axis * ((low + high) / 2)
    u = axis.orthogonal().normalized()
    v = axis.cross(u)
    found = []
    for i in range(8):
        angle = i * math.tau / 8
        direction = u * math.cos(angle) + v * math.sin(angle)
        position, normal, _, _ = tree.ray_cast(center + direction * (radial * 1.5), -direction)
        if (position is not None and effect["low"] <= position.z <= effect["high"]
                and wet(position, normal, effect, key, tree, epsilon, front)):
            found.append((position, normal, True))
    return found


def pit_clusters(locations, effect, key, tree, epsilon, front):
    random = rng(effect["seed"], key + "/pit clusters")
    companions = []
    size = effect["size"]
    for position, normal, focus in locations:
        u = normal.orthogonal().normalized()
        v = normal.cross(u)
        angle = random.random() * math.tau
        count = 5 if focus else 3
        for i in range(count):
            phase = angle + i * math.tau / count + random.uniform(-0.55, 0.55)
            radius = random.uniform(0.36, 0.91) * size
            target = position + (u * math.cos(phase) + v * math.sin(phase)) * radius
            center, surface_normal, _, _ = tree.find_nearest(target, radius * 0.55 + epsilon)
            scale = random.uniform(0.13, 0.34)
            if center is None or surface_normal.dot(normal) < 0.85:
                continue
            if (effect["low"] <= center.z <= effect["high"]
                    and wet(center, surface_normal, effect, key, tree, epsilon, front)):
                companions.append((center, surface_normal, focus, scale))
            if len(companions) == 64:
                return companions
    return companions


def cutters_for_effect(points, mesh, matrix, effect, key, front):
    faces = [tuple(p.vertices) for p in mesh.polygons]
    if matrix.to_3x3().determinant() < 0:
        faces = [face[::-1] for face in faces]
    tree = BVHTree.FromPolygons(points, faces)
    lows_highs = bounds(points)
    extents = [high - low for low, high in lows_highs]
    epsilon = max(1e-8, max(extents) * 2e-7)
    entries = triangles_for_band(mesh, points, matrix.to_3x3().inverted().transposed(),
                                 effect["low"], effect["high"])
    locations, random = sites(entries, effect, key, tree, epsilon, front)
    if effect.get("exposure") != "PICKED" and front is None:
        axis = effect.get("axes", {}).get(key)
        if axis is None:
            positions = np.asarray(points, dtype=np.float64)
            centered = positions - positions.mean(axis=0)
            _, axes = np.linalg.eigh(centered.T @ centered)
            axis = axes[:, -1]
        locations.extend(band_cluster(points, Vector(axis).normalized(), tree, effect, key, epsilon, front))
    detailed = effect.get("corrosion") == 3
    relief = effect.get("relief", DEFAULTS["relief"]) if detailed else 0.0
    precision = effect.get("precision", "ULTRA" if detailed else "STANDARD")
    sample_count = DIVISIONS[precision]
    if detailed and precision != "ULTRA":
        sample_count += 8
    sites_with_scale = [(*site, 1.0) for site in locations]
    if relief > 0:
        sites_with_scale.extend(pit_clusters(locations, effect, key, tree, epsilon, front))
    cutters = []
    face_count = 0
    for i, (position, normal, focus, detail_scale) in enumerate(sites_with_scale):
        depth_class = random.random()
        seed = random.getrandbits(32)
        angle = random.random() * math.tau
        aspect = 0.67 + 0.40 * random.random()
        onset = 0.17 if focus else 0.11 + 0.52 * random.random()
        smaller = detail_scale < 1
        if smaller:
            onset = 0.21 + 0.34 * depth_class
        activity = growth(effect["amount"], onset)
        weight = band_weight(position.z, effect["low"], effect["high"], effect["feather"])
        if activity * weight <= 0:
            continue
        inward = -normal
        interval = wall_limits(tree, position, inward, epsilon)
        if interval is None:
            continue
        wall, next_wall = interval
        shallow = not focus and i % 4 == 0
        reach = 2.15 if focus else (0.26 if shallow else 0.82 + 1.17 * depth_class)
        if smaller:
            reach = (0.14 + 1.27 * depth_class ** 2) * relief
        depth = wall * reach * activity * effect["loss"] * weight
        if depth < epsilon * 4:
            continue
        scale = 1.75 if shallow else 0.62 + 0.73 * depth_class
        full_width = effect["size"] * scale
        if focus:
            full_width = max(full_width, wall * 0.9)
        if smaller:
            full_width = effect["size"] * detail_scale * (0.4 + 0.6 * relief)
        width = full_width * activity ** 0.67
        length = width * aspect
        u = inward.orthogonal().normalized()
        v = inward.cross(u)
        u = (u * math.cos(angle) + v * math.sin(angle)).normalized()
        v = inward.cross(u).normalized()
        # The band is painted on the original surface and follows its normal into the steel.
        height_axis = (u.z, v.z, 0.0)
        # Check nearby rays before allowing the removal envelope to enter a hollow section.
        limit = next_wall - epsilon * 8
        for direction in range(8):
            phase = direction * math.tau / 8
            offset = u * (full_width * math.cos(phase)) + v * (full_width * aspect * math.sin(phase))
            for radius in ((0.36, 0.70, 0.89) if detailed else (0.36, 0.70)):
                start = position + offset * radius - inward * epsilon * 12
                first, face_normal, _, distance = tree.ray_cast(start, inward)
                if first is not None and face_normal.dot(inward) < -0.05:
                    neighbor = wall_limits(tree, first, inward, epsilon)
                    if neighbor is not None:
                        limit = min(limit, distance - epsilon * 20 + neighbor[1])
        try:
            vertices, triangles = session.core.corrosion_cavity(
                width, length, depth, min(max(limit, epsilon), depth * 1.01), height_axis,
                effect["low"] - position.z, effect["high"] - position.z, effect["feather"],
                0.05 if shallow else 0.22,
                relief * (0.48 if smaller else 1.0), activity, seed,
                max(12, sample_count // 3) if smaller else sample_count,
            )
        except GenerationError as exc:
            raise WeatherError(str(exc)) from exc
        if not len(triangles):
            continue
        face_count += len(triangles)
        if face_count > MAX_CUTTER_FACES:
            raise WeatherError("腐食計算の上限を超えました。加工範囲か精度を調整してください")
        frame = Matrix((u, v, inward)).transposed()
        cutters.append(([position + frame @ Vector(co) for co in vertices], triangles.tolist()))
    return cutters


def apply(context, obj, points, to_local, effect, key, corrosion_material):
    if effect["loss"] <= 0:
        return
    if (not math.isfinite(effect["size"]) or effect["size"] <= 0
            or effect.get("precision", "STANDARD") not in DIVISIONS):
        raise WeatherError("孔の大きさと計算精度を確認してください")
    matrix = to_local.inverted()
    front = None
    if is_open(obj.data):
        thickness = effect.get("thickness", 0)
        if thickness <= 0:
            return
        normal = max(obj.data.polygons, key=lambda face: face.area).normal
        front = (to_local.to_3x3().transposed() @ normal).normalized()
        if max(abs((p - points[0]).dot(front)) for p in points) > max(thickness * 0.25, 1e-6):
            raise WeatherError("開いた鋼板は平面に近い形にするか、先に閉じた板にしてください")
        thicken(context, obj, matrix, thickness)
        obj["rf_sheet_front"] = list(front)
        points = [matrix @ v.co for v in obj.data.vertices]
    if effect["amount"] <= 0.11:
        return
    cutters = cutters_for_effect(points, obj.data, matrix, effect, key, front)
    difference(context, obj, cutters, corrosion_material, to_local, 1.0, corrosion=True)


def finish_mask(obj, points, effect, key):
    mesh = obj.data
    normal_matrix = obj.matrix_world.to_3x3().inverted().transposed()
    front = Vector(obj["rf_sheet_front"]) if "rf_sheet_front" in obj else None
    eps = max(1e-8, max(hi - lo for lo, hi in bounds(points)) * 2e-7)
    tree = BVHTree.FromPolygons(points, [tuple(p.vertices) for p in mesh.polygons])
    mask = [0.0] * len(mesh.loops)
    for polygon in mesh.polygons:
        normal = (normal_matrix @ polygon.normal).normalized()
        center = sum((points[i] for i in polygon.vertices), Vector((0, 0, 0))) / len(polygon.vertices)
        exposed = float(wet(center, normal, effect, key, tree, eps, front))
        for index in polygon.loop_indices:
            mask[index] = exposed
    return mask


def near_corrosion(points, mesh, corrosion_faces, radius):
    faces = [tuple(p.vertices) for p, corrosion_face in zip(mesh.polygons, corrosion_faces) if corrosion_face]
    tree = BVHTree.FromPolygons(points, faces)
    values = []
    for point in points:
        _, _, _, distance = tree.find_nearest(point, radius)
        values.append(max(0, 1 - distance / radius) if distance is not None else 0)
    return values


def noise(nodes, links, coords, scale, seed):
    node = nodes.new("ShaderNodeTexNoise")
    node.noise_dimensions = "4D"
    node.inputs["Scale"].default_value = scale
    node.inputs["W"].default_value = (seed % 65521) / 113.0
    links.new(coords, node.inputs["Vector"])
    return node.outputs["Fac"]


def remap(nodes, links, value, low, high):
    node = nodes.new("ShaderNodeMapRange")
    node.clamp = True
    node.inputs["From Min"].default_value = low
    node.inputs["From Max"].default_value = high
    links.new(value, node.inputs["Value"])
    return node.outputs[0]


def combine(nodes, links, operation, a, b):
    node = nodes.new("ShaderNodeMath")
    node.operation = operation
    for index, factor in enumerate((a, b)):
        if isinstance(factor, (float, int)):
            node.inputs[index].default_value = factor
        else:
            links.new(factor, node.inputs[index])
    return node.outputs[0]


def finish_shader(nodes, links, outputs, position, effect, exposure_name, rim_name, native_field=False):
    coords = position.outputs["Vector"]
    separate = nodes.new("ShaderNodeSeparateXYZ")
    links.new(coords, separate.inputs[0])
    z = separate.outputs["Z"]
    low, high = effect["low"], effect["high"]
    feather = max(effect["feather"], 1e-7)
    band = combine(nodes, links, "MINIMUM",
                   remap(nodes, links, z, low, low + feather),
                   remap(nodes, links, z, high, high - feather))
    exposure = nodes.new("ShaderNodeAttribute")
    exposure.attribute_name = exposure_name
    region = combine(nodes, links, "MULTIPLY", band, exposure.outputs["Fac"])
    size = effect["size"]
    seed = effect["seed"]
    amount = effect["amount"]

    paint_noise = noise(nodes, links, coords, 4 / size, seed)
    paint = combine(nodes, links, "MULTIPLY", region,
                    remap(nodes, links, paint_noise, 0.76 - 0.39 * amount * effect["surface"], 0.79))
    paint = combine(nodes, links, "MULTIPLY", paint, effect["surface"])
    direction = nodes.new("ShaderNodeVectorMath")
    direction.operation = "MULTIPLY"
    direction.inputs[1].default_value = (3.5, 3.5, 0.34)
    links.new(coords, direction.inputs[0])
    flow = noise(nodes, links, direction.outputs["Vector"], 2 / size, seed + 7)
    runoff = remap(nodes, links, z, low - size * 2, low)
    runoff = combine(nodes, links, "MULTIPLY", runoff, remap(nodes, links, z, high, high - feather))
    runoff = combine(nodes, links, "MULTIPLY", runoff, exposure.outputs["Fac"])
    stain = combine(nodes, links, "MULTIPLY", runoff,
                    remap(nodes, links, flow, 0.68 - 0.24 * amount, 0.89))
    stain = combine(nodes, links, "MULTIPLY", stain, amount * effect["stain"])
    shell_mesh = effect.get("corrosion") == 4
    if shell_mesh:
        thinning, flow, stress = (nodes.new("ShaderNodeAttribute") for _ in range(3))
        thinning.attribute_name = "rf_thinning"
        flow.attribute_name = "rf_flow"
        stress.attribute_name = "rf_stress"
        pitting = noise(nodes, links, coords, 420, seed ^ 0xB1)
        weakness = combine(nodes, links, "MAXIMUM", thinning.outputs["Fac"], stress.outputs["Fac"])
        attack = combine(nodes, links, "MULTIPLY", weakness,
                         remap(nodes, links, pitting, 0.43, 0.75))
        attack = combine(nodes, links, "MULTIPLY", attack, exposure.outputs["Fac"])
        if native_field:
            paint = combine(nodes, links, "MULTIPLY", attack, effect["surface"])
        else:
            paint = combine(nodes, links, "MAXIMUM", paint,
                            combine(nodes, links, "MULTIPLY", attack, effect["surface"]))
        streak = combine(nodes, links, "MULTIPLY", flow.outputs["Fac"], effect["stain"] * 0.7)
        if native_field:
            stain = combine(nodes, links, "MULTIPLY", streak, exposure.outputs["Fac"])
        else:
            stain = combine(nodes, links, "MAXIMUM", stain, combine(nodes, links, "MULTIPLY", streak, attack))
    if rim_name and effect["stain"] > 0:
        rim = nodes.new("ShaderNodeAttribute")
        rim.attribute_name = rim_name
        mottled = remap(nodes, links, paint_noise, 0.23, 0.74)
        near_pits = combine(nodes, links, "MULTIPLY", rim.outputs["Fac"], mottled)
        near_pits = combine(nodes, links, "MULTIPLY", near_pits, exposure.outputs["Fac"])
        near_pits = combine(nodes, links, "MULTIPLY", near_pits, 0.60 * effect["stain"])
        stain = combine(nodes, links, "MAXIMUM", stain, near_pits)

    for color, roughness, metallic, factor in (
        ((0.23, 0.19, 0.15, 1), 0.64, 0.50, paint),
        ((0.29, 0.068, 0.017, 1), 0.88, 0.08, stain),
    ):
        finish = nodes.new("ShaderNodeBsdfPrincipled")
        finish.inputs["Base Color"].default_value = color
        finish.inputs["Roughness"].default_value = roughness
        finish.inputs["Metallic"].default_value = metallic
        if shell_mesh:
            bump = nodes.new("ShaderNodeBump")
            bump.inputs["Strength"].default_value = 0.32
            bump.inputs["Distance"].default_value = 0.0006
            links.new(pitting, bump.inputs["Height"])
            links.new(bump.outputs[0], finish.inputs["Normal"])
        for out in outputs:
            surface = out.inputs["Surface"]
            previous = surface.links[0].from_socket if surface.is_linked else None
            mix = nodes.new("ShaderNodeMixShader")
            if previous is not None:
                links.new(previous, mix.inputs[1])
            links.new(finish.outputs["BSDF"], mix.inputs[2])
            links.new(factor, mix.inputs[0])
            links.new(mix.outputs[0], surface)


def cut_material(make_material, *, name="RuinFrom · 腐食面", diffuse=(0.17, 0.070, 0.033, 1),
                 palette=((0.016, 0.009, 0.006), (0.068, 0.026, 0.011), (0.22, 0.071, 0.020)),
                 grain=84, roughness=0.86, metallic=0.29, relief=0.00045):
    material = make_material(name, diffuse)
    nodes, links = material.node_tree.nodes, material.node_tree.links
    shader = nodes.get("Principled BSDF")
    shader.inputs["Roughness"].default_value = roughness
    shader.inputs["Metallic"].default_value = metallic
    coord = nodes.new("ShaderNodeTexCoord")
    texture = noise(nodes, links, coord.outputs["Object"], grain, 31)
    ramp = nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements.new(0.49)
    for stop, rgb in zip(ramp.color_ramp.elements, palette):
        stop.color = (*rgb, 1)
    links.new(texture, ramp.inputs[0])
    links.new(ramp.outputs["Color"], shader.inputs["Base Color"])
    bump = nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.22
    bump.inputs["Distance"].default_value = relief
    links.new(texture, bump.inputs["Height"])
    links.new(bump.outputs[0], shader.inputs["Normal"])
    return material
