# SPDX-License-Identifier: GPL-3.0-or-later
"""Measure Rust generation, buffer transfer, and Blender mesh publication separately."""
import ctypes as C
import json
from pathlib import Path
import sys
from time import perf_counter

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import addon
from addon.native import Error


def native_ms(core, values):
    payload = json.dumps(values, separators=(",", ":")).encode()
    handle = C.c_void_p()
    error = Error()
    start = perf_counter()
    result = core.library.rf_generate(payload, len(payload), C.byref(handle), C.byref(error))
    elapsed = (perf_counter() - start) * 1000
    if handle:
        core.library.rf_free(handle)
    assert result == 0, (result, error.code, error.field)
    return elapsed


def measure(obj, samples, refresh):
    session = addon.session
    core = session.core
    original = core.generate
    stages = []

    def staged(values, consume):
        start = perf_counter()

        def receive(*args):
            copied = perf_counter()
            result = consume(*args)
            stages.append([(copied - start) * 1000, (perf_counter() - copied) * 1000])
            return result

        return original(values, receive)

    core.generate = staged
    combined, rust = [], []
    try:
        for seed in range(samples):
            obj.rf_settings.combined_notch.seed = 200 + seed
            start = perf_counter()
            assert refresh(obj), session.preview_error(obj)
            combined.append((perf_counter() - start) * 1000)
            rust.append(native_ms(core, addon.settings.collect(obj)))
    finally:
        core.generate = original
    p95 = lambda values: round(float(np.percentile(values, 95)), 1)
    return dict(triangles=len(obj.data.polygons), samples=samples, rust_p95_ms=p95(rust),
                rust_and_transfer_p95_ms=p95([s[0] for s in stages]), blender_mesh_p95_ms=p95([s[1] for s in stages]),
                generation_and_publication_p95_ms=p95(combined))


def test():
    addon.register()
    assert bpy.ops.ruinfrom.create() == {"FINISHED"}
    board = bpy.context.active_object
    board.rf_settings.kind = "3"
    board.rf_settings.combined_fold.tilt = 12
    assert addon.session.refresh(board)
    print("Standard:", json.dumps(measure(board, 30, addon.session.refresh)))
    board.rf_settings.width = 2000
    board.rf_settings.height = 6000
    board.rf_settings.combined_notch.position_mm = 45
    print("Dense:", json.dumps(measure(board, 5, addon.session.refresh)))
    prior = board.data
    board.rf_settings.width = 5000
    board.rf_settings.height = 6000
    board.rf_settings.pitch = 2
    start = perf_counter()
    assert not addon.session.refresh(board)
    assert board.data == prior and addon.session.preview_error(board)
    print(f"Rejected geometry in {(perf_counter() - start) * 1000:.1f} ms")
    addon.unregister()


if __name__ == "__main__":
    test()
