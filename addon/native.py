# SPDX-License-Identifier: GPL-3.0-or-later
"""Transfer generated buffers while their Rust allocation is live."""

import ctypes as C
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np

ABI_VERSION = 1
# Published DLLs with the same corrugated-plate generator.
COMPATIBLE_PLATE_CORES = {
    "53cfa9fd81b62b2ee422b090db4d9f248dd9dc83ee532627f0ea2fbc09df050c",
    "fe88002ef071ab38b9cdea33fe28f5061c49378df42ad52beefd0b58b3b878d4",
    "bb9f6dc6e05917027e314aa1a0de5456c8a9cd26c4db5e4868c27108479ff352",
    "8e2b603953f7f670c1eb7ca34084fa9c562562d68318ab6245c622a6b8e561cc",
}
MAX_VERTICES = 84_000
MAX_TRIANGLES = 250_000
MAX_SHARP_EDGES = 168_000
MAX_GUIDES = 100


class GenerationError(Exception):
    def __init__(self, message, field=0):
        super().__init__(message)
        self.field = field


class Error(C.Structure):
    _fields_ = [("code", C.c_uint32), ("field", C.c_uint32), ("limit", C.c_double)]


class View(C.Structure):
    _fields_ = [
        *[(name, C.c_uint32) for name in ("vertices", "triangles", "edges", "guides")],
        ("positions", C.POINTER(C.c_float)),
        ("indices", C.POINTER(C.c_uint32)),
        ("uv", C.POINTER(C.c_float)),
        ("colors", C.POINTER(C.c_float)),
        ("surface", C.POINTER(C.c_int32)),
        ("sharp", C.POINTER(C.c_uint32)),
        ("lines", C.POINTER(C.c_float)),
    ]


class Cavity(C.Structure):
    _fields_ = [
        ("width", C.c_double), ("length", C.c_double), ("depth", C.c_double),
        ("depth_limit", C.c_double), ("height", C.c_double * 3), ("low", C.c_double),
        ("high", C.c_double), ("feather", C.c_double), ("roughness", C.c_double),
        ("relief", C.c_double), ("activity", C.c_double),
        ("seed", C.c_uint32),
        ("divisions", C.c_uint32),
    ]


class Core:
    def __init__(self):
        self.library = None
        self.identity = None
        self.plate_identities = set()
        self.error = ""
        path = Path(__file__).with_name("ruinfrom_core.dll")
        library = None
        try:
            library = C.CDLL(str(path))
            for name, args, result in (
                ("rf_abi_version", [], C.c_uint32),
                ("rf_abi_sizes", [], C.c_uint32),
                ("rf_generate", [C.c_char_p, C.c_uint32, C.POINTER(C.c_void_p), C.POINTER(Error)], C.c_uint32),
                ("rf_view", [C.c_void_p, C.POINTER(View)], C.c_uint32),
                ("rf_free", [C.c_void_p], None),
            ):
                entry = getattr(library, name)
                entry.argtypes = args
                entry.restype = result
            expected_sizes = (C.sizeof(Error) << 16) | C.sizeof(View)
            if library.rf_abi_version() != ABI_VERSION or library.rf_abi_sizes() != expected_sizes:
                raise OSError("ABI mismatch")
            self.identity = hashlib.sha256(path.read_bytes()).hexdigest()
            self.library = library
            self.plate_identities.add(self.identity)
            cavity = getattr(library, "rf_corrosion_cavity_v2", None)
            if cavity is not None:
                cavity.argtypes = [C.POINTER(Cavity), C.POINTER(C.c_void_p)]
                cavity.restype = C.c_uint32
                self.plate_identities.update(COMPATIBLE_PLATE_CORES)
            for name in ("rf_shell_v1", "rf_solid_v1"):
                field = getattr(library, name, None)
                if field is not None:
                    field.argtypes = [C.c_char_p, C.c_uint32, C.POINTER(C.c_void_p)]
                    field.restype = C.c_uint32
        except (OSError, AttributeError) as exc:
            if library is not None:
                self.release(library)
            self.error = "生成コアを読み込めません。Windows x64用ZIPを入れ直してください。"
            print(f"RuinFrom: {exc}")

    @staticmethod
    def release(library):
        if sys.platform == "win32":
            from _ctypes import FreeLibrary

            FreeLibrary(library._handle)

    def close(self):
        # Calls run synchronously on Blender's main thread. All result handles
        # have been freed before the extension's unregister callback can run.
        library = self.library
        self.library = None
        if library is not None:
            self.release(library)

    def generate(self, settings, consume):
        if self.library is None:
            raise GenerationError(self.error)
        try:
            payload = json.dumps(settings, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (ValueError, TypeError) as exc:
            raise GenerationError("板の設定に無効な値が含まれています。") from exc
        error, handle, view = Error(), C.c_void_p(), View()
        if self.library.rf_generate(payload, len(payload), C.byref(handle), C.byref(error)):
            raise translate(error)
        try:
            if not handle or self.library.rf_view(handle, C.byref(view)):
                raise GenerationError("生成結果を取得できませんでした。")
            if not (0 < view.vertices <= MAX_VERTICES and 0 < view.triangles <= MAX_TRIANGLES
                    and view.edges <= MAX_SHARP_EDGES and view.guides <= MAX_GUIDES):
                raise GenerationError("生成メッシュが処理上限を超えています。")
            counts = (view.vertices * 3, view.triangles * 3, view.triangles * 6,
                      view.triangles * 12, view.triangles, view.edges * 2, view.guides * 6)
            pointers = (view.positions, view.indices, view.uv, view.colors, view.surface, view.sharp, view.lines)
            if any(count and not pointer for count, pointer in zip(counts, pointers)):
                raise GenerationError("生成結果に欠けている配列があります。")
            buffers = tuple(
                np.ctypeslib.as_array(pointer, shape=(count,))
                if count else np.empty(0, dtype=np.dtype(pointer._type_))
                for pointer, count in zip(pointers, counts)
            )
            signature = hashlib.sha256()
            for values in buffers[:-1]:
                signature.update(values)
            return consume(view, buffers, signature.hexdigest())
        finally:
            self.library.rf_free(handle)

    def corrosion_cavity(self, width, length, depth, limit, height_axis, low, high, feather,
                         roughness, relief, activity, seed, divisions):
        library = self.library
        if library is None or not hasattr(library, "rf_corrosion_cavity_v2"):
            raise GenerationError("腐食演算コアを読み込めません。現行の Windows x64 用 ZIP を入れ直してください。")
        settings = Cavity(width, length, depth, limit, (C.c_double * 3)(*height_axis),
                          low, high, feather, roughness, relief, activity, seed, divisions)
        handle, view = C.c_void_p(), View()
        if library.rf_corrosion_cavity_v2(C.byref(settings), C.byref(handle)):
            raise GenerationError("腐食孔の形状を計算できません。寸法と計算精度を確認してください。")
        try:
            if not handle or library.rf_view(handle, C.byref(view)):
                raise GenerationError("腐食孔の形状を取得できませんでした。")
            if not view.triangles:
                return (), ()
            points = np.ctypeslib.as_array(view.positions, shape=(view.vertices * 3,))
            faces = np.ctypeslib.as_array(view.indices, shape=(view.triangles * 3,))
            return points.reshape(-1, 3).copy(), faces.reshape(-1, 3).copy()
        finally:
            library.rf_free(handle)

    def shell(self, settings, solid=False):
        library = self.library
        entry = getattr(library, "rf_solid_v1" if solid else "rf_shell_v1", None)
        if entry is None:
            raise GenerationError("腐食コアを読み込めません。現行の Windows x64 用 ZIP を入れ直してください。")
        payload = json.dumps(settings, allow_nan=False, separators=(",", ":")).encode("utf-8")
        handle, view = C.c_void_p(), View()
        if entry(payload, len(payload), C.byref(handle)):
            label = "中実材" if solid else "薄肉材"
            raise GenerationError(f"{label}の腐食面を構成できません。形状、影響範囲、模様の大きさを確認してください。")
        try:
            if not handle or library.rf_view(handle, C.byref(view)):
                raise GenerationError("薄肉腐食のメッシュを取得できませんでした。")
            if not view.triangles:
                return (), (), (), (), ()
            n = view.triangles
            arrays = [
                (view.positions, (view.vertices, 3)), (view.indices, (n, 3)),
                (None if solid else view.uv, (n * 3, 2)), (view.colors, (n * 3, 4)), (view.surface, (n,)),
            ]
            return tuple(np.ctypeslib.as_array(ptr, shape=(math.prod(shape),)).reshape(shape).copy()
                         if ptr is not None else None
                         for ptr, shape in arrays)
        finally:
            library.rf_free(handle)


def translate(error):
    field = error.field
    labels = {1: "幅", 2: "高さ", 3: "波ピッチ", 4: "山谷差", 5: "板厚", 7: "中心位置",
              8: "欠け幅", 9: "欠け深さ", 10: "ギザつき", 11: "錆幅", 12: "めくれ角度",
              13: "折り軸の傾き", 14: "波の潰れ量", 15: "めくる大きさ", 16: "曲げ半径"}
    if error.code == 7:
        message = f"曲げ半径を {error.limit * 1000:.3g} mm より大きくしてください。"
    elif error.code in (5, 6):
        units = " mm" if field in {1, 2, 3, 4, 5, 8, 9, 11, 15, 16} else "°" if field in {12, 13} else ""
        value = error.limit * 1000 if units == " mm" else error.limit
        if units == " mm":
            raw_steps = round(value * 100, 7)
            steps = math.ceil(raw_steps) if error.code == 5 else math.floor(raw_steps)
            value = steps / 100
        shown = f"{value:.2f}".rstrip("0").rstrip(".")
        bound = "以上" if error.code == 5 else "以下"
        message = f"{labels.get(field, '値')}を {shown}{units} {bound}にしてください。"
    elif error.code == 3:
        message = "分割数が上限を超えています。板を小さくするか、波ピッチを広げてください。"
    elif field == 15:
        message = "折り帯が角に収まりません。めくる大きさ、角度、傾き、欠けを調整してください。"
    elif field == 5:
        message = "波に対して板が厚すぎます。板厚や山谷差を減らすか、波ピッチを広げてください。"
    elif error.code == 2 and field == 16:
        message = "曲げた板の面が交差しています。曲げ半径を広げるか、板厚や波の潰れ量を減らしてください。"
    elif error.code == 2:
        message = "面がつぶれるか交差しています。折り角度や欠けを小さくしてください。"
    else:
        message = "設定からメッシュを生成できませんでした。"
    return GenerationError(message, field)
