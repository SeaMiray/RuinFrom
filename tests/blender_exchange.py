# SPDX-License-Identifier: GPL-3.0-or-later
"""Check a baked RuinFrom mesh through Blender's FBX and glTF importers."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import addon


def linear_colors(attribute):
    rgba = np.empty(len(attribute.data) * 4, dtype=np.float32)
    attribute.data.foreach_get("color", rgba)
    return rgba.reshape(-1, 4)


def read_one(importer, path, **kwargs):
    previously = set(bpy.context.scene.objects)
    assert importer(filepath=str(path), **kwargs) == {"FINISHED"}
    imported = [o for o in bpy.context.scene.objects if o.type == "MESH" and o not in previously]
    assert len(imported) == 1
    return imported[0]


def check_masks(baked, imported, source, tolerance):
    assert len(imported.data.polygons) == len(baked.data.polygons)
    assert len(imported.data.materials) == 2 and imported.data.uv_layers
    assert imported.data.color_attributes
    exported = linear_colors(imported.data.color_attributes[0])
    assert np.isfinite(exported).all()
    for mask in (source, exported):
        assert np.allclose(mask[:, 3], 1)
        assert mask[:, 0].max() > 0.99 and mask[:, 1].max() > 0.05
        assert mask[:, 0].min() == 0 and mask[:, 1].min() == 0
        assert np.allclose(mask[:, 2], source[0, 2], atol=tolerance)
    np.testing.assert_allclose(source.max(axis=0), exported.max(axis=0), atol=tolerance)
    print(f"{imported.name}: {imported.data.color_attributes[0].name}, max RGBA {exported.max(axis=0)}")


def test():
    addon.register()
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    preview = bpy.context.active_object
    preview.rf_settings.kind = "3"
    preview.rf_settings.placement = "SAME"
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    baked = bpy.context.active_object
    source = linear_colors(baked.data.color_attributes["rf_damage"])
    with TemporaryDirectory() as directory:
        fbx = Path(directory) / "ruinfrom.fbx"
        glb = Path(directory) / "ruinfrom.glb"
        assert bpy.ops.export_scene.fbx(filepath=str(fbx), use_selection=True,
                                       colors_type="LINEAR", prioritize_active_color=True,
                                       mesh_smooth_type="EDGE") == {"FINISHED"}
        assert bpy.ops.export_scene.gltf(filepath=str(glb), use_selection=True, export_format="GLB",
                                        export_vertex_color="ACTIVE") == {"FINISHED"}
        check_masks(baked, read_one(bpy.ops.import_scene.fbx, fbx, colors_type="LINEAR"), source, 0.004)
        check_masks(baked, read_one(bpy.ops.import_scene.gltf, glb), source, 0.004)
    print("RuinFrom exchange tests passed")
    addon.unregister()


if __name__ == "__main__":
    test()
