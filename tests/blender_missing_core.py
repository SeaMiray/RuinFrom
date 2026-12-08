# SPDX-License-Identifier: GPL-3.0-or-later
"""Check that a saved asset remains editable if the add-on DLL is absent."""
from importlib import import_module
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import addon


def test():
    addon.register()
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    bpy.context.active_object.rf_settings.placement = "SAME"
    assert bpy.ops.ruinfrom.bake() == {"FINISHED"}
    baked = bpy.context.active_object
    original = baked["rf_record"]
    mesh = baked.data
    addon.unregister()

    with TemporaryDirectory() as directory:
        without_core = Path(directory) / "ruinfrom_missing_dll"
        without_core.mkdir()
        for source in (ROOT / "addon").glob("*.py"):
            shutil.copy2(source, without_core / source.name)
        sys.path.insert(0, directory)
        inactive = import_module("ruinfrom_missing_dll")
        inactive.register()
        assert inactive.session.core.library is None and inactive.session.core.error
        assert bpy.context.active_object == baked and baked.data == mesh
        assert not bpy.ops.ruinfrom.create.poll()
        assert not bpy.ops.ruinfrom.restore.poll()
        assert bpy.ops.object.mode_set(mode="EDIT") == {"FINISHED"}
        assert baked.mode == "EDIT"
        assert bpy.ops.object.mode_set(mode="OBJECT") == {"FINISHED"}
        assert baked["rf_record"] == original
        inactive.unregister()
    print("RuinFrom missing DLL test passed")


if __name__ == "__main__":
    test()
