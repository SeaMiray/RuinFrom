# SPDX-License-Identifier: GPL-3.0-or-later
import bpy
import numpy as np

from .native import GenerationError


def default_material(index):
    role, name, color, metallic, roughness = (
        ("paint", "RuinFrom · 塗装板", (0.38, 0.42, 0.40, 1.0), 0.25, 0.58),
        ("cut", "RuinFrom · 露出断面", (0.26, 0.12, 0.065, 1.0), 0.55, 0.72),
    )[index]
    for mat in bpy.data.materials:
        if mat.get("rf_role") == role:
            return mat
    mat = bpy.data.materials.new(name)
    mat["rf_role"] = role
    mat.diffuse_color = color
    mat.metallic = metallic
    mat.roughness = roughness
    if mat.node_tree:
        shader = next((node for node in mat.node_tree.nodes if node.type == "BSDF_PRINCIPLED"), None)
        if shader:
            shader.inputs["Base Color"].default_value = color
            shader.inputs["Metallic"].default_value = metallic
            shader.inputs["Roughness"].default_value = roughness
    return mat


def build(core, values, meters, name, source=None):
    def consume(view, buffers, fingerprint):
        positions, indices, uv, color, surfaces, sharp, guides = buffers
        if indices.max() >= view.vertices or (len(sharp) and sharp.max() >= view.vertices):
            raise GenerationError("生成メッシュの頂点番号が無効です。")
        if not all(np.isfinite(values).all() for values in (positions, uv, color, guides)):
            raise GenerationError("生成結果に有限でない頂点または属性の値が含まれています。")
        if surfaces.min() < 0 or surfaces.max() > 3 or color.min() < 0.0 or color.max() > 1.0:
            raise GenerationError("生成結果に許容範囲外の面種別またはマスク値が含まれています。")
        with np.errstate(over="ignore", invalid="ignore"):
            scaled = (positions / meters).astype(np.float32, copy=False)
        if not np.isfinite(scaled).all():
            raise GenerationError("シーンの単位換算で板の寸法が範囲外になりました。")
        mesh = bpy.data.meshes.new(name)
        try:
            mesh.vertices.add(view.vertices)
            mesh.vertices.foreach_set("co", scaled)
            mesh.loops.add(view.triangles * 3)
            mesh.loops.foreach_set("vertex_index", indices.view(np.int32))
            mesh.polygons.add(view.triangles)
            mesh.polygons.foreach_set("loop_start", np.arange(view.triangles, dtype=np.int32) * 3)
            mesh.update(calc_edges=True)
            if mesh.validate(clean_customdata=False):
                raise GenerationError("生成メッシュの接続が無効です。")

            for i in range(2):
                material = source.material_slots[i].material if source and i < len(source.material_slots) else default_material(i)
                mesh.materials.append(material)
            mesh.polygons.foreach_set("material_index", (surfaces == 3).astype(np.int32))
            mesh.polygons.foreach_set("use_smooth", surfaces < 2)
            mesh.attributes.new("rf_surface", "INT", "FACE").data.foreach_set("value", surfaces)
            mesh.uv_layers.new(name="RuinFrom UV", do_init=False).uv.foreach_set("vector", uv)
            attributes = mesh.color_attributes
            masks = attributes.new(name="rf_damage", type="FLOAT_COLOR", domain="CORNER")
            masks.data.foreach_set("color", color)
            attributes.active_color = masks
            edge_ids = np.empty(len(mesh.edges) * 2, dtype=np.int32)
            mesh.edges.foreach_get("vertices", edge_ids)
            pairs = edge_ids.reshape(-1, 2)
            expected = sharp.reshape(-1, 2)
            def keys(rows):
                return rows.min(axis=1).astype(np.int64) * view.vertices + rows.max(axis=1)

            flags = np.isin(keys(pairs), keys(expected))
            if np.count_nonzero(flags) != len(expected):
                raise GenerationError("シャープにする辺が生成メッシュと一致しません。")
            mesh.attributes.new("sharp_edge", "BOOLEAN", "EDGE").data.foreach_set("value", flags)
            mesh["rf_fingerprint"] = fingerprint
            mesh.update()
            return mesh, guides.tolist()
        except Exception:
            bpy.data.meshes.remove(mesh)
            raise
    return core.generate(values, consume)
