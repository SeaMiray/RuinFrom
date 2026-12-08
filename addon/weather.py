# SPDX-License-Identifier: GPL-3.0-or-later
"""Snapshots, ordered effects and publication of weathered variants."""

import json
import math

import bpy
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

from . import corrosion, shell, solid, weather_geometry as geometry
from .weather_geometry import WeatherError


ROLE = "rf_weather_role"
FORMAT = 1
GEOMETRY_VERSION = shell.VERSION
pending = {}
errors = {}
busy = False


def controller(obj):
    return obj if obj and obj.get(ROLE) == "EDIT" else obj.get("rf_weather_owner") if obj else None


def remove_objects(objects):
    for obj in list(objects):
        mesh = obj.data if obj.type == "MESH" else None
        bpy.data.objects.remove(obj, do_unlink=True)
        if mesh is not None and not mesh.users:
            materials = [mat for mat in mesh.materials if mat and mat.get("rf_weather_temporary")]
            bpy.data.meshes.remove(mesh)
            for material in set(materials):
                if not material.users:
                    bpy.data.materials.remove(material)


def remove_collection(collection):
    remove_objects(collection.objects)
    bpy.data.collections.remove(collection)


def choose(context, obj):
    for selected in list(context.selected_objects):
        selected.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


def parts(basis):
    return sorted(basis.objects, key=lambda obj: obj["rf_part"])


def default_effect(owner, kind="RUST"):
    low, high = owner["rf_height"]
    height = high - low
    effect = dict(kind=kind, low=low, high=low + height * 0.62, feather=height * 0.03,
                amount=0.15, surface=1.0, loss=1.0, size=max(height * 0.09, 0.002),
                seed=0, enabled=True, targets=[], protected=[], override={}, axes={},
                point=[0.0, 0.0, (low + high) / 2], axis=[1.0, 0.0, 0.0],
                side=[0.0, 0.0, 1.0])
    if kind == "RUST":
        return shell.upgrade(effect)
    if kind == "ROT":
        effect.update(rot_model=1, precision="ULTRA")
    if kind == "BEND":
        effect["bend_model"] = 1
    return effect


def store(owner, effects):
    owner["rf_effects"] = json.dumps(effects, separators=(",", ":"), allow_nan=False)


def record(owner, effects):
    version = max((e.get("corrosion", 1) if e["kind"] == "RUST" else
                   shell.VERSION if (e.get("rot_model") and e["kind"] == "ROT")
                   or (e.get("bend_model") and e["kind"] == "BEND") else 1
                   for e in effects), default=1)
    return json.dumps(dict(format=FORMAT, geometry=version, effects=effects,
                           blender=list(bpy.app.version)), separators=(",", ":"), allow_nan=False)


def parse(obj):
    raw = obj.get("rf_recipe")
    if not raw:
        raise WeatherError("この確定品には劣化設定がありません")
    recipe = json.loads(raw)
    if (recipe.get("format") != FORMAT or recipe.get("geometry") not in {1, 2, 3, GEOMETRY_VERSION} or
            tuple(recipe.get("blender", ())) != bpy.app.version):
        raise WeatherError("この設定は別の演算版で保存されています")
    return recipe["effects"]


def activate(context, basis, label, effects=None):
    collection = bpy.data.collections.new(label + " · 劣化プレビュー")
    context.scene.collection.children.link(collection)
    collection.hide_render = True
    owner = bpy.data.objects.new(label + " · 劣化編集", None)
    collection.objects.link(owner)
    owner.empty_display_size = 0.001
    owner.location = basis["rf_origin"]
    owner[ROLE] = "EDIT"
    owner["rf_basis"] = basis
    owner["rf_edit_collection"] = collection
    owner["rf_height"] = list(basis["rf_height"])
    store(owner, effects or [default_effect(owner)])
    load_controls(owner)
    choose(context, owner)
    return owner


def begin(context, evaluated):
    sources = sorted((obj for obj in context.selected_objects
                      if obj.type == "MESH" or (evaluated and obj.type == "CURVE")),
                     key=lambda obj: obj.name_full)
    if not sources:
        raise WeatherError("加工するメッシュを選択してください")
    context.view_layer.update()
    origin = context.active_object.matrix_world.translation.copy() if context.active_object else Vector((0, 0, 0))
    meters = context.scene.unit_settings.scale_length if context.scene.unit_settings.system != "NONE" else 1.0
    if not math.isfinite(meters) or meters <= 0:
        raise WeatherError("シーンの単位スケールを確認してください")
    basis = bpy.data.collections.new("RuinFrom · 基準")
    basis["rf_origin"] = list(origin)
    basis["rf_meters"] = meters
    heights = []
    owner = None
    try:
        depsgraph = context.evaluated_depsgraph_get()
        source_ids = {src: i for i, src in enumerate(sources)}
        for i, src in enumerate(sources):
            if abs(src.matrix_world.to_3x3().determinant()) < 1e-12:
                raise WeatherError(f"{src.name} のスケールを確認してください")
            copied = src.copy()
            basis.objects.link(copied)
            if evaluated:
                mesh = bpy.data.meshes.new_from_object(
                    src.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph)
                if copied.type != "MESH":
                    converted = bpy.data.objects.new(src.name, mesh)
                    basis.objects.link(converted)
                    bpy.data.objects.remove(copied, do_unlink=True)
                    copied = converted
                else:
                    copied.data = mesh
            else:
                copied.data = src.data.copy()
            copied.animation_data_clear()
            copied.parent = None
            copied.constraints.clear()
            copied.modifiers.clear()
            copied.matrix_world = src.matrix_world.copy()
            if copied.data.shape_keys is not None:
                copied.shape_key_clear()
            for slot in copied.material_slots:
                if slot.link == "OBJECT":
                    assigned = slot.material
                    slot.link = "DATA"
                    slot.material = assigned
            copied.hide_render = False
            copied.hide_viewport = False
            copied.hide_select = False
            for key in list(copied.keys()):
                if key.startswith("rf_"):
                    del copied[key]
            copied["rf_part"] = str(i)
            copied["rf_label"] = src.name
            copied["rf_parent_part"] = str(source_ids[src.parent]) if src.parent in source_ids else ""
            copied["rf_source"] = src
            # Unlinked objects may not have a refreshed matrix_world on file reload.
            copied["rf_matrix"] = [value for row in src.matrix_world for value in row]
            if not copied.data.polygons:
                raise WeatherError(f"{src.name} に加工用の面がありません")
            heights.extend(((src.matrix_world @ v.co).z - origin.z) * meters for v in copied.data.vertices)
            components = geometry.islands(copied.data)
            if len(components) > 1:
                for index, members in enumerate(components):
                    component = copied.copy()
                    component.data = copied.data.copy()
                    basis.objects.link(component)
                    geometry.extract(component.data, members)
                    component["rf_label"] = f"{src.name} · {index + 1}"
                    if index:
                        component["rf_part"] = f"{i}.{index}"
                remove_objects([copied])
        low, high = min(heights), max(heights)
        basis["rf_height"] = [low - 1e-5, max(low + 1e-4, high + 1e-5)]
        owner = activate(context, basis, sources[0].name)
        rebuild(context, owner)
        for source in sources:
            source.hide_set(True, view_layer=context.view_layer)
        return owner
    except Exception:
        if owner is not None:
            remove_collection(owner.users_collection[0])
        remove_collection(basis)
        for source in sources:
            source.select_set(True)
        raise


def part_matrix(part):
    m = list(part["rf_matrix"])
    return Matrix([m[i:i + 4] for i in range(0, 16, 4)])


def material(name, rgba):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = rgba
    mat.use_nodes = True
    mat["rf_weather_temporary"] = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = rgba
    bsdf.inputs["Roughness"].default_value = 0.78
    return mat


def set_single_material(mesh, mat):
    mesh.materials.clear()
    mesh.materials.append(mat)
    for face in mesh.polygons:
        face.material_index = 0


def attribute(mesh, name, kind, domain, field, values):
    while mesh.attributes.get(name) is not None:
        name += "_"
    layer = mesh.attributes.new(name, kind, domain)
    layer.data.foreach_set(field, values)
    return name


def decorate(obj, points, active_effects, cut_material, corrosion_materials, display, created):
    mesh = obj.data
    surface = [mesh.materials[p.material_index] if p.material_index < len(mesh.materials) else None
               for p in mesh.polygons]
    cut_faces = [float(mat == cut_material or mat in corrosion_materials) for mat in surface]
    corrosion_faces = [float(mat in corrosion_materials) for mat in surface]
    if any(cut_faces):
        attribute(mesh, "rf_exposed_cut", "FLOAT", "FACE", "value", cut_faces)
    if any(corrosion_faces):
        attribute(mesh, "rf_corrosion_surface", "FLOAT", "FACE", "value", corrosion_faces)
    if display == "SHAPE":
        mat = material("RuinFrom · 無地", (0.52, 0.52, 0.52, 1))
        created.append(mat)
        set_single_material(mesh, mat)
        return
    if display == "RANGE":
        for effect in active_effects:
            weights = [geometry.band_weight(p.z, effect["low"], effect["high"], effect["feather"])
                       for p in points]
            if any(weights):
                obj.color = (0.95, 0.40, 0.08, 1)
                break
        return
    if display == "ORIGINAL":
        return
    if not active_effects:
        return
    coordinate = attribute(mesh, "rf_weather_position", "FLOAT_VECTOR", "POINT", "vector",
                           [float(c) for p in points for c in p])
    rim_name = ""
    rust_sizes = [effect["size"] for effect in active_effects
                  if effect["kind"] == "RUST" and effect.get("corrosion") in {2, 3, shell.VERSION}]
    if rust_sizes and any(corrosion_faces):
        proximity = corrosion.near_corrosion(points, mesh, corrosion_faces, min(rust_sizes) * 0.25)
        rim_name = attribute(mesh, "rf_corrosion_rim", "FLOAT", "POINT", "value", proximity)
    effects = []
    for effect in active_effects:
        strength = effect["amount"] * effect["surface"]
        updated_rust = effect["kind"] == "RUST" and effect.get("corrosion") in {2, 3, shell.VERSION}
        stain = effect["amount"] * effect.get("stain", 0) if updated_rust else 0
        if max(strength, stain) <= 0:
            continue
        if effect["kind"] in {"WEAR", "BEND", "DENT"}:
            anchor = Vector(effect["point"])
            weights = [max(0, 1 - (p - anchor).length / effect["size"]) for p in points]
        else:
            weights = [geometry.band_weight(p.z, effect["low"], effect["high"], effect["feather"])
                       for p in points]
        prefix = "rf_paint_loss" if effect["kind"] in {"RUST", "BEND", "DENT"} else "rf_surface_decay"
        if updated_rust:
            if effect.get("corrosion") == shell.VERSION and mesh.attributes.get("rf_thinning"):
                # Reuse the interpolated wet-side field on the displaced steel.
                # Testing displaced faces against the pristine wet plane loses the peeling lip.
                flow = mesh.attributes["rf_flow"].data
                oxide = mesh.attributes["rf_blister"].data
                mask = [min(1.0, 16 * max(w.value, b.value)) for w, b in zip(flow, oxide)]
                paint = [w * v.value * effect["surface"] for w, v in zip(mask, mesh.attributes["rf_thinning"].data)]
                runoff = [w * v.value * effect["stain"] for w, v in zip(mask, mesh.attributes["rf_flow"].data)]
            else:
                mask = corrosion.finish_mask(obj, points, effect, obj["rf_part"])
                paint = [w * weights[loop.vertex_index] * strength for w, loop in zip(mask, mesh.loops)]
                runoff = [w * weights[loop.vertex_index] * stain for w, loop in zip(mask, mesh.loops)]
            attribute(mesh, prefix, "FLOAT", "CORNER", "value", paint)
            attribute(mesh, "rf_rust_stain", "FLOAT", "CORNER", "value", runoff)
            exposure_name = attribute(mesh, "rf_wet_surface", "FLOAT", "CORNER", "value", mask)
            effects.append((effect, strength, exposure_name))
        else:
            attribute(mesh, prefix, "FLOAT", "POINT", "value", [w * strength for w in weights])
            effects.append((effect, strength, ""))
    if not effects:
        return
    if not mesh.materials:
        mesh.materials.append(None)
    copies = {}
    for i, original in enumerate(list(mesh.materials)):
        if original == cut_material or original in corrosion_materials:
            continue
        if original in copies:
            mesh.materials[i] = copies[original]
            continue
        mat = original.copy() if original else material("RuinFrom · 表面", (0.35, 0.38, 0.4, 1))
        mat["rf_weather_temporary"] = True
        created.append(mat)
        mat.use_nodes = True
        nodes = mat.node_tree.nodes
        links = mat.node_tree.links
        outputs = [node for node in nodes if node.type == "OUTPUT_MATERIAL" and node.is_active_output]
        if not outputs:
            outputs = [nodes.new("ShaderNodeOutputMaterial")]
        if original and not original.use_nodes:
            bsdf = nodes.get("Principled BSDF")
            if bsdf:
                bsdf.inputs["Base Color"].default_value = original.diffuse_color
        position = nodes.new("ShaderNodeAttribute")
        position.attribute_name = coordinate
        separate = nodes.new("ShaderNodeSeparateXYZ")
        links.new(position.outputs["Vector"], separate.inputs[0])
        for effect, strength, exposure_name in effects:
            if exposure_name:
                corrosion.finish_shader(nodes, links, outputs, position, effect, exposure_name, rim_name,
                                        native_field=bool(mesh.attributes.get("rf_thinning")))
                continue
            noise = nodes.new("ShaderNodeTexNoise")
            noise.noise_dimensions = "4D"
            noise.inputs["Scale"].default_value = 3 / effect["size"]
            noise.inputs["W"].default_value = (effect["seed"] % 65521) / 113.0
            links.new(position.outputs["Vector"], noise.inputs["Vector"])
            threshold = nodes.new("ShaderNodeMath")
            threshold.operation = "GREATER_THAN"
            links.new(noise.outputs["Fac"], threshold.inputs[0])
            threshold.inputs[1].default_value = 0.77 - 0.4 * strength
            if effect["kind"] in {"WEAR", "BEND", "DENT"}:
                distance = nodes.new("ShaderNodeVectorMath")
                distance.operation = "DISTANCE"
                links.new(position.outputs["Vector"], distance.inputs[0])
                distance.inputs[1].default_value = effect["point"]
                ramp = nodes.new("ShaderNodeMapRange")
                ramp.clamp = True
                ramp.inputs["From Min"].default_value = effect["size"]
                ramp.inputs["From Max"].default_value = 0
                links.new(distance.outputs["Value"], ramp.inputs["Value"])
                weight = ramp.outputs[0]
            else:
                ramps = []
                for a, b in ((effect["low"], effect["low"] + effect["feather"]),
                             (effect["high"], effect["high"] - effect["feather"])):
                    ramp = nodes.new("ShaderNodeMapRange")
                    ramp.clamp = True
                    ramp.inputs["From Min"].default_value = a
                    ramp.inputs["From Max"].default_value = (
                        b if abs(b - a) > 1e-8 else a + (1e-8 if b >= a else -1e-8))
                    links.new(separate.outputs["Z"], ramp.inputs["Value"])
                    ramps.append(ramp.outputs[0])
                band = nodes.new("ShaderNodeMath")
                band.operation = "MINIMUM"
                links.new(ramps[0], band.inputs[0])
                links.new(ramps[1], band.inputs[1])
                weight = band.outputs[0]
            factor = nodes.new("ShaderNodeMath")
            factor.operation = "MULTIPLY"
            links.new(weight, factor.inputs[0])
            links.new(threshold.outputs[0], factor.inputs[1])
            weathered = nodes.new("ShaderNodeBsdfPrincipled")
            weathered.inputs["Roughness"].default_value = 0.84
            weathered.inputs["Base Color"].default_value = {
                "RUST": (0.23, 0.051, 0.014, 1), "ROT": (0.12, 0.076, 0.038, 1),
                "WEAR": (0.29, 0.27, 0.24, 1), "BEND": (0.38, 0.35, 0.31, 1),
                "DENT": (0.33, 0.32, 0.3, 1),
            }[effect["kind"]]
            for out in outputs:
                surface = out.inputs["Surface"]
                previous = surface.links[0].from_socket if surface.is_linked else None
                mix = nodes.new("ShaderNodeMixShader")
                if previous:
                    links.new(previous, mix.inputs[1])
                links.new(weathered.outputs["BSDF"], mix.inputs[2])
                links.new(factor.outputs[0], mix.inputs[0])
                links.new(mix.outputs[0], surface)
        copies[original] = mat
        mesh.materials[i] = mat


def applies(effect, key):
    return (effect["enabled"] and key not in effect["protected"] and
            (not effect["targets"] or key in effect["targets"]))


def affected(effect, point_bounds, key):
    if not applies(effect, key):
        return False
    if effect["kind"] in {"BEND", "DENT", "WEAR"}:
        if not effect.get("placed"):
            return False
        return all(low - effect["size"] <= value <= high + effect["size"]
                   for (low, high), value in zip(point_bounds, effect["point"]))
    return point_bounds[2][0] <= effect["high"] and point_bounds[2][1] >= effect["low"]


def verify_anchor(obj, points, effect):
    tree = BVHTree.FromPolygons(points, [tuple(f.vertices) for f in obj.data.polygons])
    tolerance = max(effect["size"] * 0.015, 1e-6)
    anchor = Vector(effect["point"])
    if tree.find_nearest(anchor, tolerance)[0] is None:
        raise WeatherError(f"{obj['rf_label']} · 前の効果で指定面が移動または消失しました。加工位置を指定し直してください")


def geometry_effect(context, obj, points, to_local, meters, effect, key, cut_material):
    scaled = dict(effect, loss=effect["amount"] * effect["loss"])
    if scaled["loss"] <= 0:
        return False
    if scaled["kind"] in {"DENT", "BEND"}:
        geometry.deform(obj, points, to_local, scaled)
        return False
    box = geometry.bounds(points)
    overlap = min(box[2][1], scaled["high"]) - max(box[2][0], scaled["low"])
    if overlap < 0 and scaled["kind"] != "WEAR":
        return False
    if scaled["kind"] == "ROT":
        d = box[2][1] - box[2][0]
        if d <= 1e-6 or overlap / d > 0.45:
            threshold = geometry.rng(scaled["seed"], key).uniform(0.4, 0.9)
            return scaled["loss"] > threshold
        return False
    if scaled["loss"] <= 0.2:
        return False
    try:
        kind = geometry.mode(obj.data, points, scaled["override"].get(key, "AUTO"))
    except WeatherError as exc:
        raise WeatherError(f"{obj['rf_label']} · {exc}") from exc
    lengths = [hi - lo for lo, hi in box]
    if scaled["kind"] == "WEAR":
        # The picked normal points out of the original edge.
        origin = Vector(scaled["point"])
        if not all(lo - scaled["size"] <= value <= hi + scaled["size"]
                   for (lo, hi), value in zip(box, origin)):
            return False
        normal = Vector(scaled["side"]).normalized()
        axis = max(range(3), key=lambda i: abs(normal[i]))
        axes = [i for i in range(3) if i != axis]
        radius = scaled["size"]
        contour = geometry.profile(geometry.rng(scaled["seed"], key), origin[axes[0]], origin[axes[1]], radius)
        if kind == "SHEET":
            frame = geometry.sheet_frame(obj.data, to_local)
            center = frame @ origin
            holes = [geometry.profile(geometry.rng(scaled["seed"], key),
                                      center.x, center.y, radius * scaled["loss"])]
            geometry.sheet(obj, [frame @ p for p in points], 2, holes, to_local @ frame.transposed())
        else:
            inner = origin[axis] - normal[axis] * radius * scaled["loss"]
            outer = origin[axis] + normal[axis] * radius
            geometry.difference(context, obj, [geometry.prism(contour, axes, axis, min(inner, outer), max(inner, outer))],
                                cut_material, to_local, meters)
    elif kind == "BAR":
        frame = None
        if key in scaled["axes"]:
            direction = Vector(scaled["axes"][key])
            frame = direction.normalized().rotation_difference(Vector((0, 0, 1)))
        axis = max(range(3), key=lambda i: lengths[i])
        cutters = geometry.bar_cutters(points, axis, scaled, key, frame)
        geometry.difference(context, obj, cutters, cut_material, to_local, meters)
    elif kind == "SHEET":
        frame = geometry.sheet_frame(obj.data, to_local)
        projected = [frame @ p for p in points]
        projected_box = geometry.bounds(projected)
        extents = [hi - lo for lo, hi in projected_box]
        if extents[2] > max(extents) * 0.025:
            raise WeatherError(f"{obj['rf_label']} · 平面に近い板を指定してください")
        holes = geometry.hole_profiles(projected, 2, scaled, key, frame)
        geometry.sheet(obj, projected, 2, holes, to_local @ frame.transposed())
    else:
        axis = min(range(3), key=lambda i: lengths[i])
        holes = geometry.hole_profiles(points, axis, scaled, key)
        margin = max(max(lengths) * 0.005, 1e-6)
        axes = [i for i in range(3) if i != axis]
        geometry.difference(context, obj, [geometry.prism(poly, axes, axis,
                            box[axis][0] - margin, box[axis][1] + margin) for poly in holes],
                            cut_material, to_local, meters)
    return False


def build_parts(context, collection, basis, effects, display, owner=None):
    for effect in effects:
        if effect["enabled"] and effect["kind"] in {"RUST", "ROT"} and effect["high"] <= effect["low"]:
            raise WeatherError("帯の上端を下端より高く設定してください")
    meters = basis["rf_meters"]
    origin = Vector(basis["rf_origin"])
    to_basis = Matrix.Scale(meters, 4) @ Matrix.Translation(-origin)
    made = []
    created = []
    cut_material = material("RuinFrom · 露出断面", (0.18, 0.086, 0.050, 1))
    corrosion_material = corrosion.cut_material(material)
    scale_material = corrosion.cut_material(
        material, name="RuinFrom · 錆層", diffuse=(0.13, 0.040, 0.017, 1),
        palette=((0.013, 0.010, 0.009), (0.048, 0.019, 0.013), (0.16, 0.052, 0.025)),
        grain=52, roughness=0.82, metallic=0.12, relief=0.00062)
    flake_material = corrosion.cut_material(
        material, name="RuinFrom · 剥離片", diffuse=(0.19, 0.067, 0.023, 1),
        palette=((0.037, 0.012, 0.005), (0.16, 0.047, 0.013), (0.32, 0.115, 0.031)),
        grain=116, roughness=0.94, metallic=0.04, relief=0.00032)
    fiber_material = material("RuinFrom · 朽ちた木口", (0.13, 0.068, 0.028, 1))
    shell_materials = {-1: corrosion_material, -2: scale_material, -3: flake_material}
    corrosion_materials = set(shell_materials.values())
    created.extend((cut_material, fiber_material, *shell_materials.values()))
    try:
        source_parts = parts(basis)
        neighbors = {}
        if display in {"FINAL", "SHAPE"} and any(
                e["kind"] == "RUST" and e.get("corrosion") == shell.VERSION for e in effects):
            for part in source_parts:
                coords = to_basis @ part_matrix(part)
                neighbors[part["rf_part"]] = BVHTree.FromPolygons(
                    [coords @ v.co for v in part.data.vertices], [tuple(p.vertices) for p in part.data.polygons])
        for part in source_parts:
            key = part["rf_part"]
            obj = part.copy()
            obj.data = part.data.copy()
            made.append(obj)
            collection.objects.link(obj)
            obj.matrix_world = part_matrix(part)
            # Blender's depsgraph must see the temporary operand object.
            context.view_layer.update()
            obj.hide_set(False, view_layer=context.view_layer)
            obj.select_set(False, view_layer=context.view_layer)
            if "rf_source" in obj:
                del obj["rf_source"]
            obj[ROLE] = "PREVIEW" if owner else "RESULT"
            if owner:
                obj["rf_weather_owner"] = owner
            matrix = to_basis @ part_matrix(part)
            if not obj.data.polygons:
                continue
            baseline = [matrix @ v.co for v in obj.data.vertices]
            limits = geometry.bounds(baseline)
            active = [effect for effect in effects if affected(effect, limits, key)]
            if display == "RANGE":
                protected = any(key in e["protected"] for e in effects)
                obj.color = (0.14, 0.57, 0.8, 1) if protected else (0.22, 0.22, 0.22, 1)
            if display in {"FINAL", "SHAPE"}:
                skip_until = 0
                for index, effect in enumerate(active):
                    if index < skip_until:
                        continue
                    points = [matrix @ v.co for v in obj.data.vertices]
                    if index and effect.get("placed"):
                        verify_anchor(obj, points, effect)
                    if effect["kind"] == "RUST" and effect.get("corrosion") == shell.VERSION:
                        end = index + 1
                        while end < len(active) and active[end]["kind"] == "RUST" and active[end].get("corrosion") == shell.VERSION:
                            end += 1
                        folds = [
                            dict(origin=e["point"], axis=e["axis"], radius=e["size"], severity=e["amount"] * e["loss"])
                            for e in active[:index] if e["kind"] == "BEND" and e.get("placed")
                        ]
                        try:
                            removed = shell.apply(
                                obj, points, matrix.inverted(), effect, key, shell_materials,
                                [tree for other, tree in neighbors.items() if other != key], folds,
                                active[index + 1:end])
                            skip_until = end
                        except shell.UnsupportedShell:
                            try:
                                removed = solid.apply(obj, points, matrix.inverted(), effect, key, shell_materials)
                            except (WeatherError, RuntimeError, ValueError) as exc:
                                raise WeatherError(f"{obj['rf_label']} · {exc}") from exc
                        except (WeatherError, RuntimeError, ValueError) as exc:
                            raise WeatherError(f"{obj['rf_label']} · {exc}") from exc
                    elif effect["kind"] == "ROT" and effect.get("rot_model"):
                        try:
                            removed = solid.apply(obj, points, matrix.inverted(), effect, key,
                                                  {-1: fiber_material}, wood=True)
                        except (WeatherError, RuntimeError, ValueError) as exc:
                            raise WeatherError(f"{obj['rf_label']} · {exc}") from exc
                    elif effect["kind"] == "RUST" and effect.get("corrosion") in {2, 3}:
                        try:
                            corrosion.apply(context, obj, points, matrix.inverted(), effect, key, corrosion_material)
                        except (WeatherError, RuntimeError, ValueError) as exc:
                            raise WeatherError(f"{obj['rf_label']} · {exc}") from exc
                        removed = False
                    else:
                        removed = geometry_effect(context, obj, points, matrix.inverted(), 1.0,
                                                  effect, key, cut_material)
                    if removed or not obj.data.polygons:
                        made.pop()
                        remove_objects([obj])
                        break
                else:
                    decorate(obj, [matrix @ v.co for v in obj.data.vertices],
                             active, cut_material, corrosion_materials, display, created)
            elif display == "RANGE":
                region_effects = [e for e in active if key not in e["protected"]]
                decorate(obj, [matrix @ v.co for v in obj.data.vertices],
                         region_effects, cut_material, corrosion_materials, display, created)
        if not any(obj.data.polygons for obj in made):
            raise WeatherError("すべての部品が消えます。進み具合または保護を調整してください")
        remaining = {obj["rf_part"] for obj in made}
        missing = any(effect.get("placed") and effect["enabled"] and
                      not set(effect["targets"]).issubset(remaining) for effect in effects)
        if missing and display in {"FINAL", "SHAPE"}:
            raise WeatherError("前の効果で加工箇所が消えました。効果の順番を戻すか、箇所を指定し直してください")
        return made
    except Exception:
        material_names = [m.name for m in created]
        remove_objects(made)
        created = [bpy.data.materials[name] for name in material_names if name in bpy.data.materials]
        raise
    finally:
        for mat in [m for m in created if m.name in bpy.data.materials and not m.users]:
            bpy.data.materials.remove(mat)


def rebuild(context, owner):
    basis = owner.get("rf_basis")
    if basis is None:
        raise WeatherError("基準メッシュが見つかりません")
    destination = owner.get("rf_edit_collection")
    if destination is None or owner not in destination.objects[:]:
        raise WeatherError("劣化編集コレクションが見つかりません")
    old = [obj for obj in destination.objects if obj.get(ROLE) == "PREVIEW"]
    staging = bpy.data.collections.new("RuinFrom · 更新中")
    context.scene.collection.children.link(staging)
    staging.hide_render = True
    raw = owner["rf_effects"]
    try:
        made = build_parts(context, staging, basis, json.loads(raw), owner.rf_weather.display, owner)
        for obj in made:
            destination.objects.link(obj)
            staging.objects.unlink(obj)
        was_active = context.active_object in old
        remove_objects(old)
        owner["rf_current"] = raw
        owner["rf_current_display"] = owner.rf_weather.display
        errors.pop(owner.session_uid, None)
        if was_active:
            choose(context, owner)
    finally:
        remove_collection(staging)


def confirm(context, owner, same_position=False):
    basis = owner.get("rf_basis")
    if basis is None:
        raise WeatherError("基準メッシュが見つかりません")
    effects = json.loads(owner["rf_effects"])
    final = bpy.data.collections.new(owner.name.removesuffix(" · 劣化編集") + " · 確定")
    context.scene.collection.children.link(final)
    try:
        made = build_parts(context, final, basis, effects, "FINAL")
        context.view_layer.update()
        shift = Vector((0, 0, 0))
        if not same_position:
            xs = [(part_matrix(part) @ Vector(point)).x for part in parts(basis) for point in part.bound_box]
            right = max(xs)
            for existing in context.view_layer.objects:
                if existing and existing.get(ROLE) == "RESULT" and existing.get("rf_basis") == basis:
                    edge = max((existing.matrix_world @ Vector(point)).x for point in existing.bound_box)
                    right = max(right, edge)
            shift.x = right - min(xs) + 0.1 / basis["rf_meters"]
        by_part = {obj["rf_part"]: obj for obj in made}
        for obj in made:
            obj["rf_basis"] = basis
            obj["rf_recipe"] = record(owner, effects)
            obj["rf_result_collection"] = final
            obj["rf_edit_source"] = owner
            obj.name = obj["rf_label"] + " · 劣化"
            world = part_matrix(obj)
            world.translation += shift
            parent = by_part.get(obj["rf_parent_part"])
            if parent:
                obj.parent = parent
                parent_world = part_matrix(parent)
                parent_world.translation += shift
                obj.matrix_parent_inverse = parent_world.inverted()
            obj.matrix_basis = world
        for obj in owner["rf_edit_collection"].objects:
            obj.hide_set(True, view_layer=context.view_layer)
        for part in parts(basis):
            original = part.get("rf_source")
            if original and original.name in context.view_layer.objects and not same_position:
                original.hide_set(False, view_layer=context.view_layer)
        choose(context, made[0])
        return made
    except Exception:
        remove_collection(final)
        raise


def restore(context, result):
    basis = result.get("rf_basis")
    if not basis:
        raise WeatherError("基準メッシュが見つかりません")
    collection = result.get("rf_result_collection")
    owner = activate(context, basis, result["rf_label"], parse(result))
    if collection is not None:
        owner["rf_restored_collection"] = collection
    try:
        rebuild(context, owner)
    except Exception:
        remove_collection(owner.users_collection[0])
        raise
    for src in original_objects(basis):
        if src.name in context.view_layer.objects:
            src.hide_set(True, view_layer=context.view_layer)
    if collection is not None and all(obj.get(ROLE) == "RESULT" for obj in collection.objects):
        for obj in collection.objects:
            obj.hide_set(True, view_layer=context.view_layer)
    return owner


def close(context, owner):
    basis = owner.get("rf_basis")
    restored = owner.get("rf_restored_collection")
    uid = owner.session_uid
    selected = []
    if basis is not None:
        selected.extend(original_objects(basis))
    if restored is not None:
        selected.extend(restored.objects)
    previous = owner.get("rf_previous_edit")
    edited = owner.get("rf_edit_collection")
    if edited is None:
        remove_objects([owner])
    else:
        remove_objects(obj for obj in edited.objects if obj == owner or obj.get("rf_weather_owner") == owner)
        if not edited.objects:
            bpy.data.collections.remove(edited)
    pending.pop(uid, None)
    errors.pop(uid, None)
    for obj in selected:
        if obj and obj.name in context.view_layer.objects:
            obj.hide_set(False, view_layer=context.view_layer)
            obj.select_set(True)
            context.view_layer.objects.active = obj
    if previous is not None:
        reveal(context, previous)
    if basis is not None and not basis.users:
        remove_collection(basis)


def reveal(context, owner):
    basis = owner.get("rf_basis")
    edit_collection = owner.get("rf_edit_collection")
    if basis is None or edit_collection is None:
        raise WeatherError("元の編集データが見つかりません")
    for member in edit_collection.objects:
        if member == owner or member.get("rf_weather_owner") == owner:
            member.hide_set(False, view_layer=context.view_layer)
    for original in original_objects(basis):
        if original.name in context.view_layer.objects:
            original.hide_set(True, view_layer=context.view_layer)
    choose(context, owner)


def original_objects(basis):
    return list(dict.fromkeys(part["rf_source"] for part in parts(basis) if part.get("rf_source")))


def effects(owner):
    return json.loads(owner["rf_effects"])


def selected_effect(owner):
    stack = effects(owner)
    return stack[min(owner.rf_weather.index, len(stack) - 1)] if stack else None


editable_fields = ("kind", "enabled", "amount", "surface", "loss", "seed", "size", "low", "high", "feather")


def load_controls(owner):
    global busy
    cfg = owner.rf_weather
    effect = selected_effect(owner)
    if not effect:
        return
    busy = True
    try:
        for name, default in corrosion.DEFAULTS.items():
            if name == "precision" and effect.get("corrosion") not in {3, shell.VERSION}:
                default = "STANDARD"
            setattr(cfg, name, effect.get(name, default))
        cfg.blister = effect.get("blister", shell.BLISTER_DEFAULT)
        for name in editable_fields:
            setattr(cfg, name, effect[name])
    finally:
        busy = False


def schedule(owner):
    from time import monotonic

    pending[owner.session_uid] = monotonic() + 0.22


def changed(cfg, _context):
    owner = cfg.id_data
    if busy or owner.get(ROLE) != "EDIT":
        return
    stack = effects(owner)
    if not stack:
        return
    effect = stack[min(cfg.index, len(stack) - 1)]
    if cfg.kind == "RUST" and effect["kind"] != "RUST" and "corrosion" not in effect:
        effect.update(shell.upgrade(effect))
    if cfg.kind == "ROT" and effect["kind"] != "ROT":
        effect.update(rot_model=1)
    if cfg.kind == "BEND" and effect["kind"] != "BEND":
        effect.update(bend_model=1)
    for field in editable_fields:
        effect[field] = getattr(cfg, field)
    if effect.get("corrosion") in {2, 3, shell.VERSION}:
        for field in corrosion.DEFAULTS:
            effect[field] = getattr(cfg, field)
    if effect.get("corrosion") == shell.VERSION:
        effect["blister"] = cfg.blister
    if effect["kind"] == "ROT" and effect.get("rot_model"):
        effect["precision"] = cfg.precision
    store(owner, stack)
    schedule(owner)


def display_changed(cfg, _context):
    if cfg.id_data.get(ROLE) == "EDIT":
        schedule(cfg.id_data)


def tick():
    from time import monotonic

    now = monotonic()
    if not pending or bpy.context.mode != "OBJECT":
        return 0.15
    for uid, deadline in list(pending.items()):
        if now < deadline:
            continue
        owner = next((obj for obj in bpy.context.view_layer.objects if obj and obj.session_uid == uid), None)
        if owner is None:
            pending.pop(uid, None)
            continue
        pending.pop(uid, None)
        try:
            rebuild(bpy.context, owner)
        except (WeatherError, RuntimeError, ValueError) as exc:
            errors[uid] = str(exc)
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
        break
    return 0.15


@bpy.app.handlers.persistent
def reset(*_):
    pending.clear()
    errors.clear()
    view_layer = bpy.context.view_layer
    if view_layer is None:
        return
    for obj in view_layer.objects:
        if obj and obj.get(ROLE) == "EDIT" and (
                obj.get("rf_effects") != obj.get("rf_current") or
                obj.rf_weather.display != obj.get("rf_current_display")):
            schedule(obj)
