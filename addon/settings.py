# SPDX-License-Identifier: GPL-3.0-or-later
import bpy
from bpy.props import EnumProperty, FloatProperty, IntProperty, PointerProperty

EDGES = ("下端", "右端", "上端", "左端")
CORNERS = ("左下", "右下", "右上", "左上")
KINDS = ("なし（無傷）", "端の欠け", "角のめくれ", "欠け＋めくれ")
PLACEMENT = [("SIDE", "横に並べる", "板のローカル右側へ配置"),
             ("SAME", "同じ位置", "基準の板と同じ位置へ配置")]


def options(labels):
    return [(str(i), label, label) for i, label in enumerate(labels)]


def changed(self, _context):
    from . import session

    session.queue_update(self.id_data.session_uid)


def distance(label, default, upper=6500, description=""):
    return FloatProperty(name=label, default=default, min=0, max=upper, precision=2,
                         description=description, options=set(), update=changed)


class RFNotch(bpy.types.PropertyGroup):
    edge: EnumProperty(name="辺", items=options(EDGES), default="2", options=set(), update=changed)
    axis: EnumProperty(name="隣接辺", items=[("H", "横辺", ""), ("V", "縦辺", "")], options=set(), update=changed)
    position: FloatProperty(default=0.5, min=0, max=1, options={"HIDDEN"}, update=changed)
    width: distance("欠け幅", 100, description="板の縁に沿った欠けの幅（mm）")
    depth: distance("欠け深さ", 40, description="板の内側へ入る最大の深さ（mm）")
    roughness: FloatProperty(name="ギザつき", default=0.55, min=0, max=1, options=set(), update=changed)
    seed: IntProperty(name="輪郭 Seed", default=1, min=0, max=2**31 - 1, options=set(), update=changed)
    rust_width: distance("錆幅", 12, 250, "欠けの縁から錆マスクが伸びる幅（mm）")

    def display_position(self):
        return self.position * edge_length(self)

    def set_position(self, value):
        self.position = min(1, max(0, value / edge_length(self)))

    position_mm: FloatProperty(name="中心位置", min=0, max=6500, precision=2,
                               get=display_position, set=set_position, options=set())


class RFFold(bpy.types.PropertyGroup):
    corner: EnumProperty(name="角", items=options(CORNERS), default="3", options=set(), update=changed)
    size: distance("めくる大きさ", 120, description="選んだ角から折り目までの距離（mm）")
    angle: FloatProperty(name="めくれ角度", default=45, min=0, max=125, precision=1, options=set(), update=changed)
    direction: EnumProperty(name="向き", items=[("FRONT", "手前", "板の正面側へ曲げる"),
                                               ("BACK", "奥", "板の裏側へ曲げる")],
                            options=set(), update=changed)
    tilt: FloatProperty(name="折り軸の傾き", default=0, min=-40, max=40, precision=1,
                        description="板の正面から見て反時計回りへ傾ける角度", options=set(), update=changed)
    radius: distance("曲げ半径", 25, 2000, "折り目の丸みを決める中心面の半径（mm）")
    crush: FloatProperty(name="波の潰れ量", default=0.3, min=0, max=1, options=set(), update=changed)


class RFSettings(bpy.types.PropertyGroup):
    width: distance("幅", 655, 5000)
    height: distance("高さ", 1820, 6000)
    pitch: distance("波ピッチ", 32, 1000)
    wave_height: distance("山谷差", 9, 200)
    thickness: distance("板厚", 2, 25)
    appearance_seed: IntProperty(name="外観 Seed", default=1, min=0, max=2**31 - 1,
                                 options=set(), update=changed)
    kind: EnumProperty(name="傷み方", items=options(KINDS), options=set(), update=changed)
    notch: PointerProperty(type=RFNotch)
    fold: PointerProperty(type=RFFold)
    combined_notch: PointerProperty(type=RFNotch)
    combined_fold: PointerProperty(type=RFFold)
    placement: EnumProperty(name="配置", items=PLACEMENT, options=set())


def initialize_combined(obj):
    cfg = obj.rf_settings
    cfg.combined_notch.position = 45 / 655
    cfg.combined_notch.width = 120
    cfg.combined_notch.depth = 70
    cfg.combined_fold.size = 145
    cfg.combined_fold.angle = 50


def edge_number(notch, cfg):
    if cfg.kind != "3":
        return int(notch.edge)
    corner = int(cfg.combined_fold.corner)
    if notch.axis == "H":
        return 2 if corner >= 2 else 0
    return 1 if corner in (1, 2) else 3


def edge_length(notch):
    cfg = notch.id_data.rf_settings
    return max(0.001, cfg.width if edge_number(notch, cfg) % 2 == 0 else cfg.height)


def reverse_position(edge, corner=None):
    return edge in (2, 3) if corner is None else edge != corner


def collect(obj):
    cfg = obj.rf_settings
    values = {key: getattr(cfg, key) / 1000 for key in ("width", "height", "pitch", "wave_height", "thickness")}
    values.update(samples_per_wave=8, uv_scale=1.0, appearance_seed=cfg.appearance_seed, notch=None, fold=None)
    if cfg.kind in {"2", "3"}:
        f = cfg.combined_fold if cfg.kind == "3" else cfg.fold
        values["fold"] = dict(corner=int(f.corner), size=f.size / 1000, angle=f.angle if f.direction == "FRONT" else -f.angle,
                              tilt=f.tilt, radius=f.radius / 1000, crush=f.crush)
    if cfg.kind in {"1", "3"}:
        n = cfg.combined_notch if cfg.kind == "3" else cfg.notch
        edge = edge_number(n, cfg)
        pos = n.display_position() / edge_length(n)
        corner = values["fold"]["corner"] if cfg.kind == "3" else None
        values["notch"] = dict(edge=edge, position=1 - pos if reverse_position(edge, corner) else pos,
                               width=n.width / 1000, depth=n.depth / 1000, roughness=n.roughness,
                               seed=n.seed, rust_width=n.rust_width / 1000)
    return values


def apply(obj, values):
    cfg = obj.rf_settings
    for key in ("width", "height", "pitch", "wave_height", "thickness"):
        setattr(cfg, key, values[key] * 1000)
    cfg.appearance_seed = values["appearance_seed"]
    n, f = values["notch"], values["fold"]
    cfg.kind = str(int(n is not None) + 2 * int(f is not None))
    if f:
        dest = cfg.combined_fold if n else cfg.fold
        dest.corner = str(f["corner"])
        dest.size = f["size"] * 1000
        dest.radius = f["radius"] * 1000
        dest.angle = abs(f["angle"])
        dest.direction = "BACK" if f["angle"] < 0 else "FRONT"
        dest.tilt = f["tilt"]
        dest.crush = f["crush"]
    if n:
        dest = cfg.combined_notch if f else cfg.notch
        dest.edge = str(n["edge"])
        dest.axis = "V" if n["edge"] % 2 else "H"
        dest.position = 1 - n["position"] if reverse_position(n["edge"], f["corner"] if f else None) else n["position"]
        dest.width = n["width"] * 1000
        dest.depth = n["depth"] * 1000
        dest.rust_width = n["rust_width"] * 1000
        dest.roughness = n["roughness"]
        dest.seed = n["seed"]


CLASSES = (RFNotch, RFFold, RFSettings)
