# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise generated Blender data, units, placement, and material controls."""
from pathlib import Path
import sys

import bpy
from mathutils import Euler, Vector
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import addon


def xyz(mesh):
    points = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", points)
    return points.reshape(-1, 3)


def check_surface_and_uv(obj):
    mesh = obj.data
    uv = mesh.uv_layers["RuinFrom UV"].uv
    tags = mesh.attributes["rf_surface"].data
    surface_uv = [{}, {}]
    seam_count = 0
    slots = len(mesh.vertices) // 2
    for poly, tag in zip(mesh.polygons, tags):
        if tag.value < 2:
            assert poly.use_smooth
            for index in poly.loop_indices:
                vertex = mesh.loops[index].vertex_index % slots
                coord = tuple(uv[index].vector)
                assert surface_uv[tag.value].setdefault(vertex, coord) == coord
        else:
            assert not poly.use_smooth
            for index in poly.loop_indices:
                if 0 < uv[index].vector.y <= obj.rf_settings.thickness / 1000 + 1e-8:
                    seam_count += 1
        assert poly.material_index == int(tag.value == 3)
    assert surface_uv[0] == surface_uv[1]
    assert seam_count
    assert any(edge.value for edge in mesh.attributes["sharp_edge"].data)


def bounds_in_local(obj, reference):
    convert = reference.matrix_world.inverted() @ obj.matrix_world
    return [float((convert @ Vector(p)).x) for p in obj.bound_box]


def check_front_view(obj):
    area = next(area for area in bpy.context.screen.areas if area.type == "VIEW_3D")
    region = next(region for region in area.regions if region.type == "WINDOW")
    with bpy.context.temp_override(area=area, region=region):
        assert bpy.ops.ruinfrom.view_front() == {"FINISHED"}
    view = area.spaces.active.region_3d
    proper_normal = obj.matrix_world.to_3x3().inverted().transposed() @ Vector((0, -1, 0))
    assert view.view_perspective == "ORTHO"
    assert (view.view_rotation @ Vector((0, 0, 1))).dot(proper_normal.normalized()) > 0.999


def test():
    addon.register()
    assert addon.session.core.library
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.scale_length = 1.0
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    reference = bpy.context.active_object
    ordinary = xyz(reference.data)
    check_surface_and_uv(reference)
    scene.unit_settings.scale_length = 0.01
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    board = bpy.context.active_object
    np.testing.assert_allclose(xyz(board.data) * 0.01, ordinary, atol=1e-6)
    scene.unit_settings.scale_length = 0.1
    assert addon.session.refresh(board, regenerate=True)
    np.testing.assert_allclose(xyz(board.data) * 0.01, ordinary, atol=1e-6)

    settings = board.rf_settings
    settings.kind = "3"
    settings.combined_fold.corner = "2"
    settings.combined_notch.position_mm = 25
    assert bpy.ops.ruinfrom.choose_place(value="V") == {"FINISHED"}
    assert abs(settings.combined_notch.position_mm - 25) < 1e-4
    assert bpy.ops.ruinfrom.choose_place(value="H") == {"FINISHED"}
    assert abs(settings.combined_notch.position_mm - 25) < 1e-4
    settings.kind = "1"
    assert bpy.ops.ruinfrom.choose_place(value="2") == {"CANCELLED"}
    settings.notch.position_mm = 100
    settings.width = 1310
    assert abs(settings.notch.position_mm - 200) < 1e-3
    settings.width = 655
    settings.kind = "2"
    settings.fold.corner = "2"
    assert addon.session.refresh(board)
    front = xyz(board.data)
    settings.fold.direction = "BACK"
    assert addon.session.refresh(board)
    back = xyz(board.data)
    assert front[:, 1].min() < -4
    assert back[:, 1].max() > 4

    board.data.materials[0] = bpy.data.materials.new("Custom paint")
    board.data.materials[1] = None
    settings.kind = "3"
    assert addon.session.refresh(board)
    check_surface_and_uv(board)
    assert board.data.materials[0].name == "Custom paint"
    assert board.data.materials[1] is None
    board.rotation_euler = Euler((0.19, 0.4, 0.7))
    board.scale = (0.7, 1.3, 0.5)
    bpy.context.view_layer.update()
    check_front_view(board)
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    first = next(obj for obj in scene.objects if obj.get("rf_role") == "baked")
    assert abs(min(bounds_in_local(first, board)) - max(bounds_in_local(board, board)) - 5) < 1e-3
    settings.combined_fold.tilt = 10
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    second = next(obj for obj in scene.objects if obj.get("rf_role") == "baked" and obj != first)
    assert abs(min(bounds_in_local(second, board)) - max(bounds_in_local(first, board)) - 5) < 1e-3
    assert bpy.context.active_object == board
    assert board.hide_render and not first.hide_render and not second.hide_render
    print("RuinFrom asset, scale, and placement tests passed")
    addon.unregister()


if __name__ == "__main__":
    test()
