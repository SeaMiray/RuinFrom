# SPDX-License-Identifier: GPL-3.0-or-later
"""Open an existing 0.1.0 fixture in a fresh profile with the current ZIP."""
from importlib import import_module
from pathlib import Path
import sys

import bpy


def test(package, old_scene):
    repo = next(repo for repo in bpy.context.preferences.extensions.repos if not repo.use_remote_url)
    assert bpy.ops.extensions.package_install_files(filepath=str(Path(package).resolve()), repo=repo.module,
                                                    enable_on_install=True) == {"FINISHED"}
    addon = import_module(f"bl_ext.{repo.module}.ruinfrom")
    session = addon.session
    bpy.ops.wm.open_mainfile(filepath=str(Path(old_scene).resolve()))
    preview = bpy.data.objects["Legacy preview"]
    baked = bpy.data.objects["Legacy baked"]
    original_object = baked.data
    edited_vertex = tuple(baked.data.vertices[0].co)
    original_recipe = baked["rf_record"]
    original_preview = preview.data
    draft_radius = preview.rf_settings.combined_fold.radius
    assert session.needs_migration(preview) and session.needs_migration(baked)
    assert not session.refresh(preview)
    assert preview.data == original_preview and not preview.hide_render
    assert bpy.ops.ruinfrom.migrate() == {"FINISHED"}
    assert not session.needs_migration(preview)
    assert preview.rf_settings.combined_fold.radius == draft_radius
    assert session.input_token(preview) != preview["rf_display_input"]
    assert preview.hide_render and session.refresh(preview)
    assert session.input_token(preview) == preview["rf_display_input"]

    session.activate(bpy.context, baked)
    assert bpy.ops.ruinfrom.restore(upgrade=False) == {"CANCELLED"}
    assert bpy.ops.ruinfrom.restore(upgrade=True) == {"FINISHED"}
    restored = bpy.context.active_object
    assert restored.get("rf_role") == "preview" and not session.needs_migration(restored)
    assert baked.data == original_object
    assert baked["rf_record"] == original_recipe and tuple(baked.data.vertices[0].co) == edited_vertex
    print("RuinFrom 0.1.0 -> current migration passed")
    assert bpy.ops.preferences.addon_disable(module=addon.__name__) == {"FINISHED"}


if __name__ == "__main__":
    test(*sys.argv[sys.argv.index("--") + 1:])
