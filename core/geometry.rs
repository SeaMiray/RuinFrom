// SPDX-License-Identifier: MIT
mod intersection;
#[cfg(test)]
mod tests;

use super::{Error, Fold, Mesh, Notch, Settings};
use glam::{DVec2 as P, DVec3 as V};
use spade::{ConstrainedDelaunayTriangulation, Point2, Triangulation};
use std::collections::BTreeMap;
use std::f64::consts::{PI, TAU};

const EPS: f64 = 1e-8;
const MAX_POINTS: usize = 42_000;
const MIN_FOLD_SIZE: f64 = 0.003;
const MIN_FOLD_ANGLE: f64 = 0.05;

fn sample_clearance(s: &Settings) -> f64 {
    let spacing = s.pitch / f64::from(s.samples_per_wave);
    (spacing * 0.06).min(0.0003)
}

fn rust_resolution(s: &Settings) -> f64 {
    // A fade needs room for both half-width and end samples on the skin.
    let precision = 32.0 * f64::from(f32::EPSILON) * s.width.max(s.height);
    (2.5 * sample_clearance(s)).max(precision)
}

fn range(value: f64, min: f64, max: f64, field: u32) -> Result<(), Error> {
    if !value.is_finite() || value < min {
        return Err(Error::new(5, field, min));
    }
    if value > max {
        return Err(Error::new(6, field, max));
    }
    Ok(())
}

fn random(seed: u32) -> f64 {
    let mut x = seed.wrapping_add(0x9e3779b9);
    x = (x ^ (x >> 16)).wrapping_mul(0x85ebca6b);
    x = (x ^ (x >> 13)).wrapping_mul(0xc2b2ae35);
    f64::from(x ^ (x >> 16)) / f64::from(u32::MAX)
}

fn corners(s: &Settings) -> [P; 4] {
    let x = s.width * 0.5;
    [
        P::new(-x, 0.0),
        P::new(x, 0.0),
        P::new(x, s.height),
        P::new(-x, s.height),
    ]
}

fn boundary(s: &Settings, notch: Option<&Notch>) -> Result<(Vec<P>, Vec<bool>), Error> {
    let rect = corners(s);
    let Some(n) = notch else {
        return Ok((rect.to_vec(), vec![false; 4]));
    };
    let edge = n.edge as usize;
    let start = rect[edge];
    let end = rect[(edge + 1) % 4];
    let length = start.distance(end);
    let available_depth = rect[(edge + 2) % 4].distance(end);
    range(n.position, 0.0, 1.0, 7)?;
    range(n.width, 0.0, f64::MAX, 8)?;
    range(n.depth, 0.0, f64::MAX, 9)?;
    range(n.roughness, 0.0, 1.0, 10)?;
    range(n.rust_width, 0.0, 0.25, 11)?;
    if n.width == 0.0 || n.depth == 0.0 {
        return Ok((rect.to_vec(), vec![false; 4]));
    }
    range(n.width, 0.002, length, 8)?;
    range(n.depth, 0.0005, available_depth - 0.001, 9)?;
    let direction = (end - start) / length;
    let inward = direction.perp();
    let left = n.position * length - 0.5 * n.width;
    let mut shape = Vec::new();
    for i in 0..=12 {
        let t = i as f64 / 12.0;
        // Keep the peak at the selected center and the ends on the original edge.
        let profile = (PI * t).sin().max(0.0);
        let variation = if i == 6 {
            1.0
        } else {
            1.0 - 0.65 * n.roughness * random(n.seed.wrapping_add(i))
        };
        shape.push(P::new(
            left + t * n.width,
            if i == 12 {
                0.0
            } else {
                n.depth * profile * variation
            },
        ));
    }
    let mut clipped = Vec::new();
    for pair in shape.windows(2) {
        let [a, b] = [pair[0], pair[1]];
        if b.x <= 0.0 || a.x >= length {
            continue;
        }
        let lo = a.x.max(0.0);
        let hi = b.x.min(length);
        if clipped.is_empty() {
            clipped.push(a.lerp(b, (lo - a.x) / (b.x - a.x)));
        }
        clipped.push(a.lerp(b, (hi - a.x) / (b.x - a.x)));
    }
    let mut points = Vec::new();
    let mut kinds = Vec::new();
    let mut add = |point: P, incoming: bool| {
        if points.last().is_none_or(|p: &P| p.distance(point) > EPS) {
            points.push(point);
            kinds.push(incoming);
        }
    };
    if left > EPS {
        add(start, false);
    }
    for (i, p) in clipped.into_iter().enumerate() {
        add(start + direction * p.x + inward * p.y, i != 0);
    }
    if left + n.width < length - EPS {
        add(end, false);
    }
    add(rect[(edge + 2) % 4], false);
    add(rect[(edge + 3) % 4], false);
    kinds.rotate_left(1);
    Ok((points, kinds))
}

struct Bend {
    corner: P,
    toward: P,
    entry: f64,
    width: f64,
    angle: f64,
    radius: f64,
    crush: f64,
}

impl Bend {
    fn new(s: &Settings, f: &Fold, ring: &[P]) -> Result<Option<Self>, Error> {
        range(f.angle, -125.0, 125.0, 12)?;
        if f.angle.abs() < MIN_FOLD_ANGLE {
            return Ok(None);
        }
        range(f.tilt, -40.0, 40.0, 13)?;
        range(f.crush, 0.0, 1.0, 14)?;
        range(f.size, MIN_FOLD_SIZE, s.width.max(s.height), 15)?;
        let min_radius = 0.5 * (s.thickness + s.wave_height);
        if f.radius <= min_radius {
            return Err(Error::new(7, 16, min_radius));
        }
        range(f.radius, 0.0005, 2.0, 16)?;
        let rect = corners(s);
        let i = f.corner as usize;
        let corner = rect[i];
        let inward = (-P::new(corner.x.signum(), if i >= 2 { 1.0 } else { -1.0 })).normalize();
        let toward = -P::from_angle(f.tilt.to_radians()).rotate(inward);
        let angle = f.angle.to_radians();
        // Keep the total turn when one of the four arc segments would become
        // too narrow to offset at the mesh's f32 scale.
        let resolution = f64::from(f32::EPSILON) * s.width.max(s.height);
        let radius = f.radius.max(128.0 * resolution.max(EPS) / angle.abs());
        let width = radius * angle.abs();
        let half_width = width * 0.5;
        let max_size = [rect[(i + 1) % 4], rect[(i + 3) % 4]]
            .iter()
            .map(|p| (corner - *p).dot(toward))
            .fold(f64::INFINITY, f64::min)
            - half_width;
        let flap_end = ring
            .iter()
            .map(|p| (*p - corner).dot(toward))
            .fold(f64::NEG_INFINITY, f64::max);
        let min_size = (half_width - flap_end + EPS).max(MIN_FOLD_SIZE);
        if min_size >= max_size {
            return Err(Error::new(2, 15, 0.0));
        }
        // Report feasible values at the same scale the editor can enter.
        let suggested_min = (min_size * 10_000.0).ceil() / 10_000.0;
        let suggested_max = ((max_size - EPS) * 10_000.0).floor() / 10_000.0;
        if suggested_min > suggested_max {
            return Err(Error::new(2, 15, 0.0));
        }
        if f.size >= max_size {
            return Err(Error::new(6, 15, suggested_max));
        }
        if f.size < min_size {
            return Err(Error::new(5, 15, suggested_min));
        }
        let activation = (f.angle.abs() / 30.0).min(1.0);
        let bend = Self {
            corner,
            toward,
            entry: f.size + half_width,
            width,
            angle,
            radius,
            // At low angles the strip shrinks proportionally to angle. A cubic
            // onset keeps the crushing curvature finite as the strip vanishes.
            crush: f.crush * activation.powi(3) * (4.0 - 3.0 * activation),
        };
        Ok(Some(bend))
    }

    fn t(&self, p: P) -> f64 {
        (p - self.corner).dot(self.toward) + self.entry
    }

    fn intensity(&self, t: f64) -> f64 {
        if t <= 0.0 || t >= self.width {
            return 0.0;
        }
        (PI * t / self.width).sin().powi(2)
    }
}

fn inside(p: P, ring: &[P]) -> bool {
    let mut result = false;
    for (&a, &b) in ring.iter().zip(ring.iter().cycle().skip(1)) {
        if (a.y > p.y) != (b.y > p.y) && p.x < a.x + (b.x - a.x) * (p.y - a.y) / (b.y - a.y) {
            result = !result;
        }
    }
    result
}

fn distance_squared(p: P, a: P, b: P) -> f64 {
    let d = b - a;
    (p - a.lerp(b, ((p - a).dot(d) / d.length_squared()).clamp(0.0, 1.0))).length_squared()
}

fn interpolate(a: P, b: P, t: f64) -> P {
    // Preserve the exact fixed coordinate on horizontal and vertical boundaries.
    a + (b - a) * t
}

struct Planar {
    points: Vec<P>,
    triangles: Vec<[usize; 3]>,
    rim: Vec<(usize, usize, bool)>,
}

fn triangulate(
    s: &Settings,
    ring: &[P],
    kinds: &[bool],
    bend: Option<&Bend>,
    notch: Option<&Notch>,
    arc: &ArcLength,
) -> Result<Planar, Error> {
    let dx = s.pitch / f64::from(s.samples_per_wave);
    let nx = (s.width / dx).ceil() as usize;
    // The corrugation varies in X only. Intermediate rows keep the straight
    // parts editable without spending the same resolution as the fold strip.
    let nz = (s.height / 0.30).ceil() as usize;
    if nx.saturating_mul(nz) > MAX_POINTS / 2 {
        return Err(Error::new(3, 3, 0.0));
    }
    let mut points = Vec::new();
    let mut rim = Vec::new();
    let mut fold_nodes = vec![Vec::new(); if bend.is_some() { 5 } else { 0 }];

    for (i, (&a, &b)) in ring.iter().zip(ring.iter().cycle().skip(1)).enumerate() {
        let mut splits = vec![(0.0, None)];
        if let Some(f) = bend {
            let ta = f.t(a);
            let tb = f.t(b);
            for k in 0..5 {
                let level = f.width * k as f64 / 4.0;
                if (ta - level).abs() < EPS {
                    splits[0].1 = Some(k);
                } else if (ta - level) * (tb - level) < 0.0 && (tb - level).abs() >= EPS {
                    splits.push(((level - ta) / (tb - ta), Some(k)));
                }
            }
        }
        // Insert exact wave sample columns along edges, including all peaks and troughs.
        if (a.x - b.x).abs() > EPS {
            let low = (a.x.min(b.x) / dx).ceil() as i32;
            let high = (a.x.max(b.x) / dx).floor() as i32;
            for column in low..=high {
                let t = (f64::from(column) * dx - a.x) / (b.x - a.x);
                if t > EPS && t < 1.0 - EPS && splits.iter().all(|(u, _)| (t - u).abs() > EPS) {
                    splits.push((t, None));
                }
            }
        }
        splits.sort_by(|x, y| x.0.total_cmp(&y.0));
        for (t, level) in splits {
            let index = points.len();
            points.push(interpolate(a, b, t));
            rim.push((index, index + 1, kinds[i]));
            if let Some(k) = level {
                fold_nodes[k].push(index);
            }
        }
    }
    rim.last_mut().ok_or(Error::new(2, 9, 0.0))?.1 = 0;
    let mut constraints: Vec<[usize; 2]> = rim.iter().map(|&(a, b, _)| [a, b]).collect();
    let mut fold_segments = Vec::new();
    for mut nodes in fold_nodes {
        let tangent = bend.expect("fold nodes require a bend").toward.perp();
        nodes.sort_by(|&a, &b| points[a].dot(tangent).total_cmp(&points[b].dot(tangent)));
        for pair in nodes.windows(2) {
            let (a, b) = (points[pair[0]], points[pair[1]]);
            if !inside(a.lerp(b, 0.5), ring) || a.distance(b) < EPS {
                continue;
            }
            if rim
                .iter()
                .any(|&(x, y, _)| [x, y] == [pair[0], pair[1]] || [y, x] == [pair[0], pair[1]])
            {
                continue;
            }
            fold_segments.push((a, b));
            let count = (a.distance(b) / dx).ceil() as usize;
            let mut splits: Vec<_> = (1..count).map(|j| j as f64 / count as f64).collect();
            if (a.x - b.x).abs() > EPS {
                let low = (a.x.min(b.x) / dx).ceil() as i32;
                let high = (a.x.max(b.x) / dx).floor() as i32;
                for column in low..=high {
                    let t = (f64::from(column) * dx - a.x) / (b.x - a.x);
                    if t > EPS && t < 1.0 - EPS {
                        splits.retain(|u| (t - u).abs() * a.distance(b) > 0.00015);
                        splits.push(t);
                    }
                }
            }
            splits.sort_by(f64::total_cmp);
            let mut previous = pair[0];
            for t in splits {
                let index = points.len();
                points.push(interpolate(a, b, t));
                constraints.push([previous, index]);
                previous = index;
            }
            constraints.push([previous, pair[1]]);
        }
    }
    if bend.is_some() && fold_segments.is_empty() {
        return Err(Error::new(2, 15, 0.0));
    }
    let ring_edges: Vec<_> = ring
        .iter()
        .copied()
        .zip(ring.iter().copied().cycle().skip(1))
        .collect();
    let clearance = sample_clearance(s);
    let valid = |p: P| {
        inside(p, ring)
            && ring_edges
                .iter()
                .chain(&fold_segments)
                .all(|&(a, b)| distance_squared(p, a, b) > clearance * clearance)
    };
    for column in -(nx as i32 / 2)..=(nx as i32 / 2) {
        for row in 1..nz {
            let p = P::new(f64::from(column) * dx, row as f64 * s.height / nz as f64);
            if valid(p) {
                points.push(p);
            }
        }
    }
    // A triangle can span the full board height, but it must stay between
    // consecutive wave samples so both thickness offsets follow the same wave.
    let mut columns = BTreeMap::<i32, Vec<usize>>::new();
    for (i, p) in points.iter_mut().enumerate() {
        let column = (p.x / dx).round() as i32;
        let x = f64::from(column) * dx;
        if (p.x - x).abs() < EPS && x.abs() < s.width * 0.5 - EPS {
            p.x = x;
            columns.entry(column).or_default().push(i);
        }
    }
    for mut nodes in columns.into_values() {
        nodes.sort_by(|&a, &b| points[a].y.total_cmp(&points[b].y));
        for pair in nodes.windows(2) {
            let (a, b) = (points[pair[0]], points[pair[1]]);
            let mid = a.lerp(b, 0.5);
            if inside(mid, ring)
                && ring_edges
                    .iter()
                    .chain(&fold_segments)
                    .all(|&(p, q)| distance_squared(mid, p, q) > EPS * EPS)
            {
                constraints.push([pair[0], pair[1]]);
            }
        }
    }
    if let Some(n) = notch.filter(|n| n.rust_width > rust_resolution(s)) {
        let mut samples = Vec::new();
        for &(a, b, cut) in &rim {
            if !cut {
                continue;
            }
            let p = points[a];
            let q = points[b];
            let a = arc.material(p);
            let b = arc.material(q);
            let outward = (b - a).perp().normalize();
            for portion in [0.5, 1.0] {
                let sample = (a + b) * 0.5 + outward * n.rust_width * portion;
                let candidate = P::new(arc.x_at(sample.x), sample.y);
                if valid(candidate)
                    && (candidate.x - (candidate.x / dx).round() * dx).abs() > clearance
                    && samples
                        .iter()
                        .all(|&p| candidate.distance_squared(p) > clearance * clearance)
                {
                    samples.push(candidate);
                }
            }
        }
        points.extend(samples);
    }
    if points.len() > MAX_POINTS {
        return Err(Error::new(3, 3, 0.0));
    }
    let mut conflict = false;
    let cdt = ConstrainedDelaunayTriangulation::<Point2<f64>>::try_bulk_load_cdt(
        points.iter().map(|p| Point2::new(p.x, p.y)).collect(),
        constraints,
        |_| conflict = true,
    )
    .map_err(|_| Error::new(2, 0, 0.0))?;
    if conflict || cdt.num_vertices() != points.len() {
        return Err(Error::new(2, 0, 0.0));
    }
    let mut triangles = Vec::new();
    for face in cdt.inner_faces() {
        let mut triangle = face.vertices().map(|v| v.index());
        let [a, b, c] = triangle.map(|i| points[i]);
        if (b - a).perp_dot(c - a) > 1e-15 && inside((a + b + c) / 3.0, ring) {
            let smallest = triangle
                .iter()
                .enumerate()
                .min_by_key(|&(_, x)| x)
                .unwrap()
                .0;
            triangle.rotate_left(smallest);
            triangles.push(triangle);
        }
    }
    triangles.sort_unstable();
    Ok(Planar {
        points,
        triangles,
        rim,
    })
}

fn shaped(s: &Settings, bend: Option<&Bend>, p: P) -> V {
    let mut wave = s.wave_height * 0.5 * (p.x * TAU / s.pitch).cos();
    let mut pos = V::new(p.x, 0.0, p.y);
    let front = -V::Y;
    let Some(f) = bend else {
        return pos + front * wave;
    };
    let t = f.t(p);
    if t <= 0.0 {
        return pos + front * wave;
    }
    let run = t.min(f.width);
    let extra = t - run;
    let angle = run * f.angle.signum() / f.radius;
    let (sin, cos) = angle.sin_cos();
    let across = V::new(f.toward.x, 0.0, f.toward.y);
    pos += across * (f.radius * sin.abs() + extra * cos - t);
    pos += front * (f.radius * f.angle.signum() * (1.0 - cos) + extra * sin);
    wave *= 1.0 - f.crush * f.intensity(t);
    pos + (front * cos - across * sin) * wave
}

fn sheet_normal(s: &Settings, bend: Option<&Bend>, p: P) -> V {
    let delta = 1e-6;
    let frequency = TAU / s.pitch;
    let slope = -0.5 * s.wave_height * frequency * (p.x * frequency).sin();
    let flat = V::new(-slope, -1.0, 0.0).normalize();
    let Some(f) = bend else { return flat };
    let t = f.t(p);
    if t < -2.0 * delta {
        return flat;
    }

    let front = -V::Y;
    let across = V::new(f.toward.x, 0.0, f.toward.y);
    let (sin, cos) = (t.clamp(0.0, f.width) * f.angle.signum() / f.radius).sin_cos();
    let normal = flat
        + across * (flat.dot(across) * (cos - 1.0) - flat.dot(front) * sin)
        + front * (flat.dot(across) * sin + flat.dot(front) * (cos - 1.0));
    if t > f.width + 2.0 * delta {
        return normal;
    }

    let x = shaped(s, bend, p + P::X * delta) - shaped(s, bend, p - P::X * delta);
    let z = shaped(s, bend, p + P::Y * delta) - shaped(s, bend, p - P::Y * delta);
    let surface = x.cross(z).normalize_or_zero();
    // In a strip narrower than the plate thickness, carry the wave normal
    // through the bend until the change in offset becomes resolvable.
    let blend = (f.width / (2.0 * s.thickness)).min(1.0).powi(2);
    normal.lerp(surface, blend).normalize_or_zero()
}

struct ArcLength {
    values: [f64; 129],
    pitch: f64,
}

impl ArcLength {
    fn at(&self, x: f64) -> f64 {
        let periods = (x / self.pitch).floor();
        let sample = ((x / self.pitch - periods) * 128.0).clamp(0.0, 128.0);
        let i = (sample as usize).min(127);
        periods * self.values[128]
            + self.values[i]
            + (sample - i as f64) * (self.values[i + 1] - self.values[i])
    }

    fn new(s: &Settings) -> Self {
        let mut values = [0.0; 129];
        let slope = s.wave_height * PI / s.pitch;
        for i in 1..=128 {
            let sample = (i as f64 - 0.5) * TAU / 128.0;
            values[i] = values[i - 1] + (slope * sample.sin()).hypot(1.0) * s.pitch / 128.0;
        }
        Self {
            values,
            pitch: s.pitch,
        }
    }

    fn material(&self, p: P) -> P {
        P::new(self.at(p.x), p.y)
    }

    fn x_at(&self, length: f64) -> f64 {
        let period = self.values[128];
        let cycles = (length / period).floor();
        let sample = length - cycles * period;
        let i = self
            .values
            .partition_point(|&value| value <= sample)
            .saturating_sub(1)
            .min(127);
        let fraction = (sample - self.values[i]) / (self.values[i + 1] - self.values[i]);
        (cycles + (i as f64 + fraction) / 128.0) * self.pitch
    }
}

fn append(mesh: &mut Mesh, face: [usize; 3], uv: [[f64; 2]; 3], colors: &[[f32; 4]], tag: i32) {
    mesh.indices.extend(face.map(|i| i as u32));
    mesh.uv.extend(uv.into_iter().flatten().map(|x| x as f32));
    for index in face {
        let mut color = colors[index % colors.len()];
        if tag == 3 {
            color[0] = 1.0;
        }
        mesh.colors.extend(color);
    }
    mesh.surface.push(tag);
}

pub(super) fn generate(s: &Settings) -> Result<Mesh, Error> {
    range(s.width, 0.02, 5.0, 1)?;
    range(s.height, 0.02, 6.0, 2)?;
    range(s.pitch, 0.002, 1.0, 3)?;
    range(s.wave_height, 0.0, 0.2, 4)?;
    range(s.thickness, 0.0001, 0.025, 5)?;
    range(f64::from(s.samples_per_wave), 8.0, 32.0, 3)?;
    range(s.uv_scale, 0.001, 100.0, 0)?;
    if s.thickness * s.wave_height * (PI / s.pitch).powi(2) >= 0.97 {
        return Err(Error::new(2, 5, 0.0));
    }
    let notch = s.notch.as_ref();
    if notch.is_some_and(|n| n.edge > 3) || s.fold.as_ref().is_some_and(|f| f.corner > 3) {
        return Err(Error::new(1, 0, 0.0));
    }
    let (ring, kinds) = boundary(s, notch)?;
    let bend = s
        .fold
        .as_ref()
        .map(|f| Bend::new(s, f, &ring))
        .transpose()?
        .flatten();
    let bend = bend.as_ref();
    let arc = ArcLength::new(s);
    let flat = triangulate(s, &ring, &kinds, bend, notch, &arc)?;
    let mut mesh = Mesh::default();
    let count = flat.points.len();
    let u_origin = arc.at(-s.width * 0.5);
    let uv: Vec<_> = flat
        .points
        .iter()
        .map(|p| [(arc.at(p.x) - u_origin) * s.uv_scale, p.y * s.uv_scale])
        .collect();
    let cuts: Vec<_> = flat
        .rim
        .iter()
        .filter(|&&(_, _, cut)| cut)
        .map(|&(a, b, _)| (arc.material(flat.points[a]), arc.material(flat.points[b])))
        .collect();
    let appearance = random(s.appearance_seed) as f32;
    // Use the cut-face attribute alone for fades below the mesh resolution.
    let rust = notch.filter(|n| n.rust_width > rust_resolution(s));
    let colors: Vec<_> = flat
        .points
        .iter()
        .map(|&p| {
            let red = rust.map_or(0.0, |n| {
                let material = arc.material(p);
                let distance = cuts
                    .iter()
                    .map(|&(a, b)| distance_squared(material, a, b))
                    .fold(f64::INFINITY, f64::min)
                    .sqrt();
                (1.0 - distance / n.rust_width).clamp(0.0, 1.0)
            });
            let green = bend.map_or(0.0, |f| {
                f.intensity(f.t(p)) * (f.angle.abs() / 2.0 + f.crush * 0.5).min(1.0)
            });
            [red as f32, green as f32, appearance, 1.0]
        })
        .collect();
    let mut backside = Vec::with_capacity(count);
    for &p in &flat.points {
        let n = sheet_normal(s, bend, p) * (0.5 * s.thickness);
        let middle = shaped(s, bend, p);
        mesh.positions
            .extend((middle + n).to_array().map(|v| v as f32));
        backside.push(middle - n);
    }
    mesh.positions.extend(
        backside
            .into_iter()
            .flat_map(|v| v.to_array())
            .map(|v| v as f32),
    );
    for [a, b, c] in flat.triangles {
        append(&mut mesh, [a, b, c], [uv[a], uv[b], uv[c]], &colors, 0);
        append(
            &mut mesh,
            [a + count, c + count, b + count],
            [uv[a], uv[c], uv[b]],
            &colors,
            1,
        );
    }
    let mut run = 0.0;
    let thickness = s.thickness * s.uv_scale;
    for (a, b, cut) in flat.rim {
        let p = flat.points[a];
        let q = flat.points[b];
        let next = run + (arc.at(q.x) - arc.at(p.x)).hypot(q.y - p.y) * s.uv_scale;
        let tag = if cut { 3 } else { 2 };
        append(
            &mut mesh,
            [b, a, a + count],
            [[next, 0.0], [run, 0.0], [run, thickness]],
            &colors,
            tag,
        );
        append(
            &mut mesh,
            [b, a + count, b + count],
            [[next, 0.0], [run, thickness], [next, thickness]],
            &colors,
            tag,
        );
        mesh.sharp
            .extend([a, b, a + count, b + count].map(|i| i as u32));
        run = next;
    }
    if let Some(f) = bend {
        let mut line = Vec::new();
        for (&a, &b) in ring.iter().zip(ring.iter().cycle().skip(1)) {
            let (ta, tb) = (f.t(a) - f.width * 0.5, f.t(b) - f.width * 0.5);
            if (ta <= 0.0) != (tb <= 0.0) {
                line.push(a.lerp(b, ta / (ta - tb)));
            }
        }
        line.sort_by(|a, b| a.dot(f.toward.perp()).total_cmp(&b.dot(f.toward.perp())));
        for pair in line.as_chunks::<2>().0 {
            mesh.guides
                .extend(pair.iter().flat_map(|p| [p.x as f32, 0.0, p.y as f32]));
        }
    }
    check_topology(&mesh, count * 2)?;
    intersection::check(&mesh).map_err(|error| {
        if bend.is_some() {
            // For a folded shell, tightening the bend, crush, or thickness
            // can all pinch the offset surfaces at the fold.
            Error::new(error.code, 16, error.limit)
        } else {
            error
        }
    })?;
    Ok(mesh)
}

fn check_topology(mesh: &Mesh, count: usize) -> Result<(), Error> {
    let mut edges = Vec::with_capacity(mesh.indices.len());
    let mut used = vec![false; count];
    for face in mesh.indices.as_chunks::<3>().0 {
        for i in 0..3 {
            let (a, b) = (face[i], face[(i + 1) % 3]);
            used[a as usize] = true;
            edges.push((a.min(b), a.max(b), a < b));
        }
    }
    edges.sort_unstable();
    let (pairs, remainder) = edges.as_chunks::<2>();
    let euler = count as i64 - pairs.len() as i64 + mesh.surface.len() as i64;
    if !remainder.is_empty()
        || euler != 2
        || used.contains(&false)
        || pairs
            .iter()
            .any(|&[(a, b, forward), (other_a, other_b, other_forward)]| {
                (a, b) != (other_a, other_b) || forward || !other_forward
            })
    {
        return Err(Error::new(2, 0, 0.0));
    }
    Ok(())
}
