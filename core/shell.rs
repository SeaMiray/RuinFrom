// SPDX-License-Identifier: MIT
//! Direct contouring of paired steel surfaces and independent oxide layers.

#[path = "shell_paint.rs"]
mod paint;

use crate::Mesh;
use glam::DVec3 as V;
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet, HashMap};

#[derive(Clone, Copy, Deserialize)]
struct Column {
    front: [f64; 3],
    back: [f64; 3],
    // Concavity/nearby seams measured on the original surface.
    environment: [f64; 3],
}

impl Column {
    fn mix(self, other: Self, t: f64) -> Self {
        Self {
            front: V::from(self.front).lerp(other.front.into(), t).to_array(),
            back: V::from(self.back).lerp(other.back.into(), t).to_array(),
            environment: std::array::from_fn(|i| self.environment[i] * (1.0 - t) + other.environment[i] * t),
        }
    }

    fn middle(self) -> V {
        V::from(self.front).midpoint(self.back.into())
    }
}

#[derive(Clone, Copy, Deserialize)]
struct Corner {
    node: usize,
    uv: [[f64; 2]; 2],
}

impl Corner {
    fn mix(self, other: Self, t: f64, node: usize) -> Self {
        Self {
            node,
            uv: std::array::from_fn(|i| std::array::from_fn(|j| {
                self.uv[i][j] * (1.0 - t) + other.uv[i][j] * t
            })),
        }
    }
}

#[derive(Clone, Copy, Deserialize)]
struct Triangle {
    corners: [Corner; 3],
    materials: [i32; 2],
}

#[derive(Deserialize)]
pub struct Input {
    nodes: Vec<Column>,
    triangles: Vec<Triangle>,
    #[serde(flatten)]
    field: Field,
    #[serde(default)]
    additional: Vec<Field>,
    step: f64,
    #[serde(skip)]
    rim: Vec<(V, V)>,
    #[serde(default)]
    contacts: Vec<[f64; 4]>,
    #[serde(default)]
    contact_radius: f64,
    #[serde(skip)]
    contact_grid: HashMap<[i64; 3], Vec<(V, f64)>>,
}

#[derive(Deserialize)]
struct Field {
    low: f64,
    high: f64,
    feather: f64,
    size: f64,
    amount: f64,
    loss: f64,
    blister: f64,
    relief: f64,
    seed: u32,
    exposure: u8,
    wet: Vec<[[f64; 3]; 2]>,
    origins: Vec<[[f64; 3]; 2]>,
    folds: Vec<Fold>,
}

#[derive(Deserialize)]
struct Fold {
    origin: [f64; 3],
    axis: [f64; 3],
    radius: f64,
    severity: f64,
}

#[derive(Clone, Copy)]
struct State {
    raw: f64,
    wet: [f64; 2],
    front: V,
    back: V,
    normal: V,
    oxide: f64,
    flake: f64,
    lift: f64,
    reverse: [f64; 3],
    colors: [f32; 4],
}

fn smooth(t: f64) -> f64 {
    let t = t.clamp(0.0, 1.0);
    t * t * (3.0 - 2.0 * t)
}

const FLAKE_CONTOUR: f64 = 0.52;
const FLAKE_STEEL_LIMIT: f64 = 0.00036 / 8.0;

// Heights above the corroded steel, in metres. Use the same two fields
// that clip the flake so its lip tapers at both cracks and perforations.
fn flake_section(state: &State) -> (f64, f64) {
    let crack_margin = (state.flake - FLAKE_CONTOUR) / 0.18;
    let steel_margin = (state.raw - FLAKE_STEEL_LIMIT) / 0.00030;
    let lip = 1.0 - smooth(crack_margin.min(steel_margin));
    let lift = state.lift * (1.0 + lip * 0.85);
    let bottom = state.oxide + lift - (0.025 * state.oxide).min(0.00006);
    let thickness = (state.oxide * 0.19 * (1.0 - 0.72 * lip)).max(0.000018);
    (bottom + thickness, bottom)
}

fn flake_margin(state: &State) -> f64 {
    (state.flake - FLAKE_CONTOUR).min(state.raw * 8.0 - 0.00036)
}

#[cfg(test)]
#[test]
fn flake_lip_tapers_at_cracks_and_perforations_but_only_curls_where_lifted() {
    let mut state = State {
        raw: 0.001, flake: 0.8, oxide: 0.001, lift: 0.0005,
        wet: [1.0, 0.0], front: V::ZERO, back: -V::Z, normal: V::Z,
        reverse: [0.0; 3], colors: [0.0; 4],
    };
    let (top, base) = flake_section(&state);
    state.flake = FLAKE_CONTOUR;
    let (tip, underside) = flake_section(&state);
    assert!(underside > base && tip - underside < (top - base) / 2.0);
    state.flake = 0.8;
    state.raw = FLAKE_STEEL_LIMIT;
    assert_eq!(flake_section(&state), (tip, underside));
    state.lift = 0.0;
    let attached = flake_section(&state).1;
    state.raw = 0.001;
    assert_eq!(flake_section(&state).1, attached);
}

fn hash(x: i64, y: i64, z: i64, seed: u32) -> f64 {
    let mut n = (x as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15)
        ^ (y as u64).wrapping_mul(0xBF58_476D_1CE4_E5B9)
        ^ (z as u64).wrapping_mul(0x94D0_49BB_1331_11EB) ^ u64::from(seed);
    n = (n ^ (n >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    n = (n ^ (n >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    ((n ^ (n >> 31)) >> 40) as f64 / 16_777_215.0
}

pub(crate) fn noise(p: V, seed: u32) -> f64 {
    let cell = p.floor();
    let [x, y, z] = cell.to_array().map(|v| v as i64);
    let [u, v, w] = (p - cell).to_array().map(smooth);
    let mix = |a, b, t| a * (1.0 - t) + b * t;
    let layer = |k| mix(
        mix(hash(x, y, z + k, seed), hash(x + 1, y, z + k, seed), u),
        mix(hash(x, y + 1, z + k, seed), hash(x + 1, y + 1, z + k, seed), u), v);
    mix(layer(0), layer(1), w)
}

impl Field {
    fn exposed(&self, p: V, n: V, thickness: f64, inside: bool) -> f64 {
        match self.exposure {
            0 => if inside { 0.0 } else { 1.0 },
            2 => 1.0,
            _ => self.wet.iter().map(|&[point, direction]| {
                let direction = V::from(direction);
                let distance = (p - V::from(point)).dot(direction).abs();
                let width = (thickness * 0.45).max(0.001);
                smooth(1.0 - distance / width) * smooth((n.dot(direction) - 0.05) / 0.72)
            }).fold(0.0, f64::max),
        }
    }

    fn sample(&self, node: Column, rim_distance: f64) -> State {
        let front = V::from(node.front);
        let back = V::from(node.back);
        let mid = node.middle();
        let thickness = (front - back).length();
        let normal = (front - back).normalize_or_zero();
        let front_wet = self.exposed(front, normal, thickness, false);
        let back_wet = self.exposed(back, -normal, thickness, true);
        let p = mid / self.size.max(0.015);
        let macro_p = p * V::new(0.39, 0.39, 0.16);
        let warp = noise(macro_p, self.seed ^ 731);
        let bend = noise(macro_p * 2.3 + V::splat(warp), self.seed ^ 41);
        let trail = p * V::new(1.4, 1.4, 0.34) + V::new(warp, bend, warp) * 1.7;
        let flow = 1.0 - (2.0 * noise(trail, self.seed ^ 82) - 1.0).abs();
        let coarse = noise(macro_p + V::splat(bend * 0.8), self.seed);
        let detail = noise(p * V::new(2.95, 2.95, 1.91), self.seed ^ 123);
        let shift = self.size * (1.85 * (warp - 0.5) + 0.8 * (bend - 0.5));
        let width = self.feather.max(self.size * 0.38);
        let band = smooth((mid.z - self.low + width + shift * 0.45) / width)
            * smooth((self.high - mid.z + shift) / width);
        let floor = 1.0 - smooth((mid.z - self.low - shift) / (self.size * 2.8));
        let edge = 1.0 - smooth(rim_distance / (self.size * (0.28 + 0.95 * coarse + self.amount * floor * 1.1)));
        let [concave, seam, drainage] = node.environment;
        let anchor = self.origins.iter().map(|&[point, n]| {
            let normal_weight = normal.dot(n.into()).abs();
            smooth(1.0 - (mid - V::from(point)).length() / (self.size * 1.4)) * normal_weight
        }).fold(0.0, f64::max);
        let stress = self.folds.iter().map(|fold| {
            let offset = mid - V::from(fold.origin);
            let axial = V::from(fold.axis).normalize_or_zero();
            let radial = (offset - axial * offset.dot(axial)).length();
            fold.severity * smooth(1.0 - radial / (fold.radius * 0.28))
                * smooth(1.0 - offset.length() / fold.radius)
        }).fold(0.0, f64::max);
        let field = 0.06 + 0.85 * coarse + 0.26 * flow + 0.13 * floor
            + 0.32 * concave + 0.31 * seam + 0.35 * drainage + 1.18 * anchor + 0.86 * stress;
        // Advance an irregular front from the foot before nucleating interior holes.
        let channel = smooth((flow - 0.44) / 0.46);
        let flood_front = (0.35 + 0.90 * warp) * (0.45 + 0.55 * channel) * floor;
        let interior = self.amount.powf(1.45) * (1.37 * field + 0.94 * flood_front);
        let undercut = self.amount.sqrt() * edge * (0.30 + floor * 1.35)
            * (0.18 + 1.65 * warp + 0.65 * flow);
        let margin = smooth((interior + undercut - 0.63) / 0.34);
        let attack = (band * self.loss * (interior + undercut
            + margin * (detail - 0.43) * 0.42 * self.relief)).clamp(0.0, 1.5);
        let a = front_wet * (1.0 + 0.14 * normal.z);
        let b = back_wet * 0.87;
        let removed = thickness * attack;
        let scale = if a + b > 0.0 { (a + b).max(1.0) } else { 1.0 };
        let front_depth = removed * a / scale;
        let back_depth = removed * b / scale;
        let raw = thickness - front_depth - back_depth;
        let lost = (1.0 - raw / thickness.max(1e-10)).clamp(0.0, 1.0);
        // Distances to the two nearest jittered cell nuclei give planar fracture ridges.
        let q = trail * 1.6 + V::splat(bend);
        let cell = q.floor();
        let mut nearest = [f64::INFINITY; 2];
        for x in -1..=1 { for y in -1..=1 { for z in -1..=1 {
            let c = cell + V::new(x as f64, y as f64, z as f64);
            let [i,j,k] = c.to_array().map(|v| v as i64);
            let site = c + V::from_array([17, 29, 67].map(|salt|
                0.2 + 0.6 * hash(i,j,k,self.seed ^ salt)));
            let d = q.distance_squared(site);
            if d < nearest[0] { nearest = [d, nearest[0]]; }
            else if d < nearest[1] { nearest[1] = d; }
        }}}
        let crack = ((nearest[1] - nearest[0]) * 2.8).min(1.0);
        let raised = coarse * 0.27 + detail * 0.28 + crack * 0.45;
        let bulge = smooth((lost - 0.24) / 0.42) * smooth((raised - 0.39) / 0.40);
        let oxide = self.blister * thickness * bulge;

        let flake = smooth((lost - 0.42) / 0.32) * (0.30 + 0.70 * raised)
            * smooth((crack - 0.035) / 0.24);
        let lift_line = noise(p * V::new(2.4, 2.4, 3.7) + V::splat(0.57), self.seed ^ 720);
        let curl = smooth((lift_line - 0.30) / 0.58);
        let lift = oxide * 1.12 * curl;
        let sag = V::NEG_Z * thickness * 0.15 * lost.powi(3) * detail;
        State {
            raw, wet: [front_wet, back_wet],
            front: front - normal * front_depth + sag,
            back: back + normal * back_depth + sag,
            normal,
            oxide: oxide * front_wet,
            flake: flake * front_wet,
            lift: lift * front_wet,
            reverse: [oxide * back_wet, flake * back_wet, lift * back_wet],
            colors: [lost as f32, bulge as f32,
                     (band * (flow * 0.60 + drainage * 0.40) * self.amount * front_wet.max(back_wet)) as f32,
                     stress.max(lost.powi(3) * detail * 0.18) as f32],
        }
    }
}

impl Input {
    fn sample(&self, mut node: Column) -> State {
        if !self.contact_grid.is_empty() {
            for p in [V::from(node.front), V::from(node.back)] {
                let [i,j,k] = (p / self.contact_radius).floor().to_array().map(|v| v as i64);
                for x in -1..=1 { for y in -1..=1 { for z in -1..=1 {
                    if let Some(bucket) = self.contact_grid.get(&[i+x,j+y,k+z]) {
                        for &(q, strength) in bucket {
                            let w = smooth(1.0 - p.distance(q) / self.contact_radius);
                            node.environment[1] = node.environment[1].max(w * strength);
                        }
                    }
                }}}
            }
        }
        let p = node.middle();
        let rim = self.rim.iter().map(|&(a, v)| {
            let t = ((p - a).dot(v) / v.length_squared()).clamp(0.0, 1.0);
            p.distance_squared(a + t * v)
        }).fold(f64::INFINITY, f64::min).sqrt();
        let mut primary = self.field.sample(node, rim);
        let front = V::from(node.front);
        let back = V::from(node.back);
        let thickness = front.distance(back);
        for field in &self.additional {
            let other = field.sample(node, rim);
            for i in 0..2 { primary.wet[i] = primary.wet[i].max(other.wet[i]); }
            primary.raw -= thickness - other.raw;
            primary.front += other.front - front;
            primary.back += other.back - back;
            primary.oxide = primary.oxide.max(other.oxide);
            primary.flake = primary.flake.max(other.flake);
            primary.lift = primary.lift.max(other.lift);
            for i in 0..3 { primary.reverse[i] = primary.reverse[i].max(other.reverse[i]); }
            for i in 1..4 { primary.colors[i] = primary.colors[i].max(other.colors[i]); }
        }
        primary.colors[0] = (1.0 - primary.raw / thickness.max(1e-10)).clamp(0.0, 1.0) as f32;
        primary
    }

    fn reaches(&self, z: [f64; 3]) -> bool {
        std::iter::once(&self.field).chain(&self.additional).any(|field| {
            field.amount > 0.0 && !z.iter().all(|z| *z <= field.low - field.feather - field.size * 1.5) && !z.iter().all(|z| *z >= field.high + field.size * 1.5)
        })
    }
}

fn edge(a: usize, b: usize) -> (usize, usize) {
    (a.min(b), a.max(b))
}

fn split(
    input: &Input,
    nodes: &mut Vec<Column>,
    mut triangles: Vec<Triangle>,
) -> Result<Vec<Triangle>, ()> {
    let progress = std::iter::once(&input.field).chain(&input.additional)
        .map(|f| f.amount).fold(0.0, f64::max);
    for _ in 0..13 {
        let samples: Vec<_> = nodes.iter().map(|&p| input.sample(p)).collect();
        let mut wanted = BTreeSet::new();
        for tri in &triangles {
            let ids = tri.corners.map(|c| c.node);
            let p = ids.map(|i| nodes[i].middle());
            let z = p.map(|v| v.z);
            if !input.reaches(z) {
                continue;
            }
            // A band may cross a coarse triangle without touching its vertices.
            let mid = nodes[ids[0]].mix(nodes[ids[1]], 0.5).mix(nodes[ids[2]], 1.0 / 3.0);
            let center = input.sample(mid);
            let s = ids.map(|i| samples[i]);
            let enrich = s.iter().chain([&center]).any(|a| a.colors[0] > 0.016);
            let across = s.iter().any(|a| a.raw < 0.0) && s.iter().any(|a| a.raw > 0.0);
            let paint = s.iter().any(|v| v.colors[0] < PAINT) && s.iter().any(|v| v.colors[0] >= PAINT);
            let threshold = if across || paint { input.step * (0.51 + 0.34 * progress) }
                else if enrich { input.step * (0.92 + 0.40 * progress) }
                else { input.step * 3.0 };
            // Mark the longest edge of a triangle. Adjacent triangles split that
            // same edge even when their own field is flat.
            let (a, b, distance) = [(0, 1), (1, 2), (2, 0)].into_iter()
                .map(|(a, b)| (a, b, p[a].distance(p[b])))
                .max_by(|a, b| a.2.total_cmp(&b.2)).ok_or(())?;
            if distance > threshold {
                wanted.insert(edge(ids[a], ids[b]));
            }
        }
        if wanted.is_empty() {
            break;
        }
        if nodes.len() + wanted.len() > 100_000 {
            return Err(());
        }
        let midpoints: BTreeMap<_, _> = wanted.into_iter().map(|(a, b)| {
            let index = nodes.len();
            let ratio = 0.42 + 0.16 * hash(a as i64, b as i64, 0, input.field.seed);
            nodes.push(nodes[a].mix(nodes[b], ratio));
            ((a, b), (index, ratio))
        }).collect();
        let mut refined = Vec::with_capacity(triangles.len() * 2);
        for tri in triangles {
            let corners = tri.corners;
            let mut work = vec![corners];
            for i in 0..3 {
                let a = corners[i];
                let b = corners[(i + 1) % 3];
                if let Some(&(node, ratio)) = midpoints.get(&edge(a.node, b.node)) {
                    let midpoint = a.mix(b, if a.node < b.node { ratio } else { 1.0 - ratio }, node);
                    let (at, local) = work.iter().enumerate().find_map(|(at, t)| {
                        (0..3).find(|&j| t[j].node == a.node && t[(j + 1) % 3].node == b.node)
                            .map(|j| (at, j))
                    }).ok_or(())?;
                    let c = work[at][(local + 2) % 3];
                    work[at] = [a, midpoint, c];
                    work.push([midpoint, b, c]);
                }
            }
            refined.extend(work.into_iter().map(|corners| Triangle { corners, ..tri }));
        }
        triangles = refined;
    }
    Ok(triangles)
}

fn blend(a: State, b: State, t: f64) -> State {
    State {
        wet: std::array::from_fn(|i| a.wet[i] * (1.0-t) + b.wet[i]*t),
        raw: a.raw * (1.0 - t) + b.raw * t,
        front: a.front.lerp(b.front, t),
        back: a.back.lerp(b.back, t),
        normal: a.normal.lerp(b.normal, t).normalize_or_zero(),
        oxide: a.oxide * (1.0 - t) + b.oxide * t,
        flake: a.flake * (1.0 - t) + b.flake * t,
        lift: a.lift * (1.0 - t) + b.lift * t,
        reverse: [0.0; 3],
        colors: std::array::from_fn(|i| a.colors[i] * (1.0 - t as f32) + b.colors[i] * t as f32),
    }
}

#[derive(Clone, Copy)]
struct Pair {
    front: u32,
    back: u32,
}

struct Output {
    mesh: Mesh,
    pairs: HashMap<usize, Pair>,
    boundary: BTreeMap<(usize, usize), (Corner, Corner)>,
    crossings: HashMap<(usize, usize), usize>,
    protected: BTreeSet<u32>,
    offsets: Vec<V>,
}

impl Output {
    fn new() -> Self {
        Self { mesh: Mesh::default(), pairs: HashMap::new(), boundary: BTreeMap::new(),
               offsets: Vec::new(), crossings: HashMap::new(), protected: BTreeSet::new() }
    }

    fn vertex(&mut self, p: V) -> u32 {
        let id = (self.mesh.positions.len() / 3) as u32;
        self.mesh.positions.extend(p.to_array().map(|v| v as f32));
        id
    }

    fn pair(&mut self, i: usize, data: &[State], layer: usize) -> Pair {
        if let Some(&pair) = self.pairs.get(&i) {
            return pair;
        }
        let state = data[i];
        let (top, bottom) = match layer {
            0 => {
                let mid = state.front.midpoint(state.back);
                let gauge = state.front.distance(state.back).max(0.00030);
                (mid + state.normal * gauge * 0.5, mid - state.normal * gauge * 0.5)
            }
            1 => {
                let h = state.oxide.max(0.000025);
                (state.front + state.normal * h, state.front + state.normal * (h * 0.012))
            }
            _ => {
                let (top, bottom) = flake_section(&state);
                (state.front + state.normal * top, state.front + state.normal * bottom)
            }
        };
        let pair = Pair { front: self.vertex(top), back: self.vertex(bottom) };
        if layer == 0 {
            self.offsets.extend([state.normal * state.wet[0], -state.normal * state.wet[1]]);
        }
        if layer == 2 { self.protected.extend([pair.front, pair.back]); }
        self.pairs.insert(i, pair);
        pair
    }

    fn face(&mut self, idx: [u32; 3], corners: [Corner; 3], side: usize, mat: i32, data: &[State]) {
        if idx[0] == idx[1] || idx[1] == idx[2] || idx[0] == idx[2] {
            return;
        }
        self.mesh.indices.extend(idx);
        self.mesh.surface.push(mat);
        for c in corners {
            self.mesh.uv.extend(c.uv[side].map(|v| v as f32));
            let state = data[c.node];
            let mut mask = state.colors;
            // Thinning describes the whole wall; moisture and oxide belong
            // to the exposed side. Independent layers use their outer side.
            let wet = state.wet[if mat == -2 || mat == -3 { 0 } else { side }] as f32;
            mask[1] *= wet;
            mask[2] *= wet;
            self.mesh.colors.extend(mask);
        }
    }

    fn contour(
        &mut self, tris: &[Triangle], samples: &mut Vec<State>, layer: usize, base: usize,
    ) {
        let scalar = |state: State| match layer {
            0 => state.raw,
            1 => (state.oxide - 0.00028).min(state.raw * 0.42 - 0.000035),
            _ => flake_margin(&state),
        };
        for tri in tris {
            let mut polygon = Vec::with_capacity(4);
            for i in 0..3 {
                let a = tri.corners[i];
                let b = tri.corners[(i + 1) % 3];
                let va = scalar(samples[a.node]);
                let vb = scalar(samples[b.node]);
                if va > 0.0 {
                    polygon.push(a);
                }
                if (va > 0.0) != (vb > 0.0) {
                    let t = (va / (va - vb)).clamp(0.0001, 0.9999);
                    let index = *self.crossings.entry(edge(a.node, b.node)).or_insert_with(|| {
                        let mut state = blend(samples[a.node], samples[b.node], t);
                        if layer == 0 {
                            state.raw = 0.0;
                            state.colors[0] = 1.0;
                        }
                        let index = samples.len();
                        samples.push(state);
                        index
                    });
                    polygon.push(a.mix(b, t, index));
                }
            }
            let material = if layer == 0 { tri.materials } else { [-(layer as i32) - 1; 2] };
            for i in 1..polygon.len().saturating_sub(1) {
                let [a, b, c] = [polygon[0], polygon[i], polygon[i + 1]];
                let [p, q, r] = [a, b, c].map(|c| self.pair(c.node, samples, layer));
                self.face([p.front, q.front, r.front], [a, b, c], 0, material[0], samples);
                self.face([p.back, r.back, q.back], [a, c, b], 1, material[1], samples);
            }
            if polygon.len() >= 3 {
                for i in 0..polygon.len() {
                    let a = polygon[i];
                    let b = polygon[(i + 1) % polygon.len()];
                    let key = edge(a.node, b.node);
                    if self.boundary.remove(&key).is_none() {
                        self.boundary.insert(key, (a, b));
                    }
                }
            }
        }
        let boundary = std::mem::take(&mut self.boundary);
        for (_, (a, b)) in boundary {
            let p = self.pairs[&a.node];
            let q = self.pairs[&b.node];
            self.protected.extend([p.front, p.back, q.front, q.back]);
            let tag = -(layer as i32) - 1;
            self.face([q.front, p.front, p.back], [b, a, a], 0, tag, samples);
            self.face([q.front, p.back, q.back], [b, a, b], 1, tag, samples);
        }
        self.crossings.clear();
        self.pairs.clear();
        samples.truncate(base);
    }
}

const PAINT: f32 = 0.42;

pub fn build(mut input: Input) -> Result<Mesh, ()> {
    if input.nodes.is_empty() || input.nodes.len() > 100_000 || input.triangles.len() > 200_000
        || input.step <= 0.0 || std::iter::once(&input.field).chain(&input.additional)
            .any(|field| field.low >= field.high || field.size <= 0.0)
        || input.triangles.iter().any(|t| t.corners.iter().any(|c| c.node >= input.nodes.len()))
        || input.nodes.iter().any(|v| !V::from(v.front).is_finite() || !V::from(v.back).is_finite()
            || V::from(v.front).distance(v.back.into()) < 1e-8)
    {
        return Err(());
    }
    if !input.contacts.is_empty() && input.contact_radius <= 0.0 { return Err(()); }
    for [x,y,z,strength] in std::mem::take(&mut input.contacts) {
        let p = V::new(x,y,z);
        let key = (p / input.contact_radius).floor().to_array().map(|v| v as i64);
        input.contact_grid.entry(key).or_default().push((p, strength));
    }
    let mut open = BTreeSet::new();
    for tri in &input.triangles {
        for i in 0..3 {
            let key = edge(tri.corners[i].node, tri.corners[(i+1)%3].node);
            if !open.insert(key) { open.remove(&key); }
        }
    }
    input.rim = open.into_iter().filter_map(|(a,b)| {
        let start = input.nodes[a].middle();
        let v = input.nodes[b].middle() - start;
        (v.length_squared() > 0.0).then_some((start, v))
    }).collect();
    let mut nodes = input.nodes.clone();
    let tris = split(&input, &mut nodes, input.triangles.clone())?;
    let mut data: Vec<_> = nodes.into_iter().map(|n| input.sample(n)).collect();
    let base = data.len();
    let mut output = Output::new();
    output.contour(&tris, &mut data, 0, base);
    output.paint()?;
    if std::iter::once(&input.field).chain(&input.additional).any(|field| field.blister > 0.0) {
        output.contour(&tris, &mut data, 1, base);
        output.contour(&tris, &mut data, 2, base);
        if data.iter().any(|state| state.reverse[0] > 0.00018) {
            for state in &mut data {
                std::mem::swap(&mut state.front, &mut state.back);
                state.normal = -state.normal;
                state.wet.swap(0, 1);
                [state.oxide, state.flake, state.lift] = state.reverse;
            }
            let reversed: Vec<_> = tris.iter().copied().map(|mut tri| {
                tri.corners.swap(1, 2);
                for corner in &mut tri.corners {
                    corner.uv.swap(0, 1);
                }
                tri
            }).collect();
            output.contour(&reversed, &mut data, 1, base);
            output.contour(&reversed, &mut data, 2, base);
        }
    }
    paint::protect_creases(&output.mesh, &mut output.protected);
    let mut mesh = crate::simplify::to_budget(output.mesh, output.protected, 25_000);
    // Paint-step splitting can replace every reference to an original steel vertex.
    let old = std::mem::take(&mut mesh.positions);
    let mut remap = vec![None; old.len()/3];
    for i in &mut mesh.indices {
        let j = *i as usize;
        *i = *remap[j].get_or_insert_with(|| {
            let index = (mesh.positions.len()/3) as u32;
            mesh.positions.extend(&old[j*3..j*3+3]);
            index
        });
    }
    paint::validate(&mesh)?;
    Ok(mesh)
}
