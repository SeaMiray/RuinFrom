// SPDX-License-Identifier: MIT
//! Sparse Hermite contouring for thick steel and timber, stitched to the source.

use crate::Mesh;
use glam::{DMat3, DVec3 as V, IVec3 as G};
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

const CORNERS: [G; 8] = [
    G::ZERO, G::X, G::Y, G::new(1, 1, 0), G::Z, G::new(1, 0, 1),
    G::new(0, 1, 1), G::ONE,
];
const AXES: [G; 3] = [G::X, G::Y, G::Z];
const SIDES: [[usize; 4]; 6] = [
    [0, 1, 3, 2], [4, 5, 7, 6], [0, 1, 5, 4], [2, 3, 7, 6],
    [0, 2, 6, 4], [1, 3, 7, 5],
];

#[derive(Deserialize)]
pub struct Input {
    origin: [f64; 3],
    step: f64,
    samples: Vec<([i32; 3], f64, f64)>,
    vertices: Vec<[f64; 3]>,
    triangles: Vec<[usize; 3]>,
    low_join: Option<[f64; 2]>,
    high_join: Option<[f64; 2]>,
    low: f64,
    high: f64,
    feather: f64,
    amount: f64,
    loss: f64,
    size: f64,
    reach: f64,
    seed: u32,
    grain: Option<[f64; 3]>,
}

#[derive(Default)]
struct Surface {
    vertices: Vec<V>,
    faces: Vec<([usize; 3], i32)>,
}

fn smooth(t: f64) -> f64 { let t = t.clamp(0.0, 1.0); t * t * (3.0 - 2.0 * t) }

impl Input {
    fn grid_point(&self, p: G) -> V { V::from(self.origin) + p.as_dvec3() * self.step }

    fn band(&self, z: f64) -> f64 {
        let distance = (z - self.low).min(self.high - z);
        if self.feather > 0.0 { smooth(distance / self.feather) } else if distance > 0.0 { 1.0 } else { 0.0 }
    }

    fn erosion(&self, p: V) -> f64 {
        let p = p / self.size;
        if let Some(grain) = self.grain {
            let along = V::from(grain).normalize_or_zero();
            let slice = p.dot(along);
            let cross = p - along * slice;
            let fiber = super::shell::noise(cross * 5.1 + along * slice * 0.19, self.seed);
            let decay = super::shell::noise(cross * 1.7 + along * slice * 0.48, self.seed ^ 79);
            0.26 + 0.57 * decay + 0.65 * smooth((fiber - 0.34) / 0.43)
        } else {
            let grooves = super::shell::noise(p * V::new(2.9, 2.9, 0.65), self.seed ^ 178);
            let dense = super::shell::noise(p * V::new(1.5, 1.5, 1.1), self.seed);
            let floor = 1.0 - smooth((p.z * self.size - self.low) / (self.size * 2.0));
            0.30 + 0.66 * dense + 0.31 * grooves + 0.26 * floor
        }
    }
}

fn gradient(v: [f64; 8], p: V) -> V {
    let lerp = |a: f64, b: f64, t: f64| a * (1.0 - t) + b * t;
    let dx = |z| lerp(v[z + 1] - v[z], v[z + 3] - v[z + 2], p.y);
    let dy = |z| lerp(v[z + 2] - v[z], v[z + 3] - v[z + 1], p.x);
    let dz = |y| lerp(v[y + 4] - v[y], v[y + 5] - v[y + 1], p.x);
    V::new(lerp(dx(0), dx(4), p.z), lerp(dy(0), dy(4), p.z), lerp(dz(0), dz(2), p.y))
}

fn root(groups: &[usize; 12], mut i: usize) -> usize {
    while groups[i] != i { i = groups[i]; }
    i
}

fn merge(groups: &mut [usize; 12], a: usize, b: usize) {
    let source = root(groups, a);
    let target = root(groups, b);
    groups[source] = target;
}

fn dual(input: &Input) -> Result<Surface, ()> {
    let mut values = HashMap::with_capacity(input.samples.len());
    let mut cells = BTreeSet::new();
    for &(key, distance, exposure) in &input.samples {
        let g = G::from_array(key);
        let p = input.grid_point(g);
        let delta = input.reach * input.amount.powf(1.55) * input.loss
            * input.band(p.z) * exposure * input.erosion(p);
        let value = distance + delta;
        values.insert(g, if value.abs() < 1e-9 { 1e-9 } else { value });
        cells.insert(key);
    }
    let mut surface = Surface::default();
    let mut active = HashMap::new();
    let mut crossings = BTreeMap::new();
    for cell in cells {
        let key = G::from_array(cell);
        let corners = CORNERS.map(|corner| values.get(&(key + corner)).copied());
        if corners.iter().any(Option::is_none) { continue; }
        let scalar = corners.map(Option::unwrap);
        if scalar.iter().all(|v| *v < 0.0) || scalar.iter().all(|v| *v > 0.0) { continue; }
        let mut edges = Vec::with_capacity(12);
        let mut lookup = [[None; 8]; 8];
        for (axis, a) in AXES.into_iter().enumerate() {
            for i in 0..8 {
                if i & (1 << axis) != 0 { continue; }
                let j = i | (1 << axis);
                let s = scalar[i];
                let t = scalar[j];
                if (s < 0.0) == (t < 0.0) { continue; }
                let p = CORNERS[i].as_dvec3() + a.as_dvec3() * (s / (s - t));
                let n = gradient(scalar, p).normalize_or_zero();
                lookup[i][j] = Some(edges.len());
                lookup[j][i] = Some(edges.len());
                edges.push((p, n, key + CORNERS[i], axis));
                crossings.insert(((key + CORNERS[i]).to_array(), axis), s < 0.0);
            }
        }
        // The same face saddle decision is made on both sides of a cell face.
        // Disconnected patches in one cell receive independent QEF vertices.
        let mut groups = std::array::from_fn(|i| i);
        for ring in SIDES {
            let links = std::array::from_fn::<_, 4, _>(|i| lookup[ring[i]][ring[(i + 1) % 4]]);
            match links.iter().flatten().copied().collect::<Vec<_>>().as_slice() {
                &[a, b] => merge(&mut groups, a, b),
                &[_, _, _, _] => {
                    let center = ring.iter().map(|&i| scalar[i]).sum::<f64>() < 0.0;
                    for i in 0..4 {
                        if (scalar[ring[i]] < 0.0) != center {
                            merge(&mut groups, links[(i + 3) % 4].unwrap(), links[i].unwrap());
                        }
                    }
                }
                _ => {}
            }
        }
        let mut patches: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
        for i in 0..edges.len() { patches.entry(root(&groups, i)).or_default().push(i); }
        for patch in patches.values() {
            let mut matrix = DMat3::ZERO;
            let mut rhs = V::ZERO;
            let mut average = V::ZERO;
            for &id in patch {
                let (p, n, g, axis) = edges[id];
                matrix += DMat3::from_cols(n * n.x, n * n.y, n * n.z);
                rhs += n * n.dot(p);
                average += p;
                active.insert((key, g, axis), surface.vertices.len());
            }
            let m = matrix + DMat3::from_diagonal(V::splat(0.025));
            let local = (m.inverse() * (rhs + 0.025 * average / patch.len() as f64))
                .clamp(V::splat(0.055), V::splat(0.945));
            surface.vertices.push(input.grid_point(key) + input.step * local);
        }
    }
    for ((key, account), outward) in crossings {
        let g = G::from_array(key);
        let d = AXES[(account + 1) % 3];
        let e = AXES[(account + 2) % 3];
        let mut ids = [g - d - e, g - e, g, g - d].map(|i| active.get(&(i, g, account)).copied());
        if ids.iter().any(Option::is_none) {
            // At the ends of a patch, complete quads will be cut back to an
            // interior seam plane. Beyond that plane the source supplies faces.
            let z = input.grid_point(g).z;
            if input.low_join.is_some_and(|j| z < j[1] - input.step)
                || input.high_join.is_some_and(|j| z > j[1] + input.step)
            { continue; }
            return Err(());
        }
        if !outward { ids.swap(1, 3); }
        let [a, b, c, d] = ids.map(Option::unwrap);
        surface.faces.extend([([a, b, c], -1), ([a, c, d], -1)]);
    }
    Ok(surface)
}

fn clip(mut surface: Surface, z: f64, upward: bool) -> Surface {
    let mut crossings = HashMap::new();
    let faces = std::mem::take(&mut surface.faces);
    let sense = if upward { 1.0 } else { -1.0 };
    for (face, tag) in faces {
        let mut polygon = Vec::with_capacity(4);
        for i in 0..3 {
            let a = face[i];
            let b = face[(i + 1) % 3];
            let va = (surface.vertices[a].z - z) * sense;
            let vb = (surface.vertices[b].z - z) * sense;
            if va >= 0.0 { polygon.push(a); }
            if (va >= 0.0) != (vb >= 0.0) {
                let id = if va.abs() <= 1e-12 { a } else if vb.abs() <= 1e-12 { b } else {
                    *crossings.entry((a.min(b), a.max(b))).or_insert_with(|| {
                        let mut p = surface.vertices[a].lerp(surface.vertices[b], va / (va - vb));
                        p.z = z;
                        surface.vertices.push(p);
                        surface.vertices.len() - 1
                    })
                };
                if polygon.last() != Some(&id) { polygon.push(id); }
            }
        }
        polygon.dedup();
        if polygon.len() > 2 && polygon.first() == polygon.last() { polygon.pop(); }
        for i in 1..polygon.len().saturating_sub(1) {
            surface.faces.push(([polygon[0], polygon[i], polygon[i + 1]], tag));
        }
    }
    surface
}

fn boundary(surface: &Surface, z: f64) -> Result<Vec<Vec<usize>>, ()> {
    let mut edges = BTreeMap::new();
    for &(f, _) in &surface.faces {
        for i in 0..3 {
            let a = f[i];
            let b = f[(i + 1) % 3];
            if (surface.vertices[a].z - z).abs() > 1e-8 || (surface.vertices[b].z - z).abs() > 1e-8 { continue; }
            let key = (a.min(b), a.max(b));
            if edges.remove(&key).is_none() { edges.insert(key, (a, b)); }
        }
    }
    let mut next = BTreeMap::new();
    for (_, (a, b)) in edges {
        if next.insert(a, b).is_some() { return Err(()); }
    }
    let mut result = Vec::new();
    while let Some((&first, _)) = next.first_key_value() {
        let mut ring = vec![first];
        let mut current = next.remove(&first).ok_or(())?;
        while current != first {
            ring.push(current);
            current = next.remove(&current).ok_or(())?;
        }
        if ring.len() < 3 { return Err(()); }
        result.push(ring);
    }
    Ok(result)
}

fn join(surface: &mut Surface, mut original: Surface, seam: [f64; 2], step: f64) -> Result<(), ()> {
    let untouched = boundary(&original, seam[0])?;
    let mut replaced = boundary(surface, seam[1])?;
    if untouched.len() != replaced.len() { return Err(()); }
    let offset = surface.vertices.len();
    surface.vertices.append(&mut original.vertices);
    surface.faces.extend(original.faces.iter().map(|(f, tag)| (f.map(|i| i + offset), *tag)));
    let center = |ring: &[usize], vertices: &[V]| ring.iter().map(|&i| vertices[i]).sum::<V>() / ring.len() as f64;
    for old in untouched {
        let left: Vec<_> = old.into_iter().map(|i| i + offset).collect();
        let centroid = center(&left, &surface.vertices);
        let index = (0..replaced.len()).min_by(|&a, &b| {
            center(&replaced[a], &surface.vertices).distance_squared(centroid)
                .total_cmp(&center(&replaced[b], &surface.vertices).distance_squared(centroid))
        }).ok_or(())?;
        let mut right = replaced.swap_remove(index);
        let a = surface.vertices[left[0]];
        right.reverse();
        let start = (0..right.len()).min_by(|&i, &j| {
            surface.vertices[right[i]].distance_squared(a)
                .total_cmp(&surface.vertices[right[j]].distance_squared(a))
        }).ok_or(())?;
        right.rotate_left(start);
        let lengths = |ring: &[usize]| -> Vec<f64> {
            let mut sums = vec![0.0];
            for i in 0..ring.len() {
                sums.push(sums[i] + surface.vertices[ring[i]].distance(surface.vertices[ring[(i + 1) % ring.len()]]));
            }
            let total = sums[ring.len()];
            sums.iter_mut().for_each(|s| *s /= total);
            sums
        };
        let l = lengths(&left);
        let r = lengths(&right);
        if surface.vertices[right[0]].distance(a) > step * 8.0 { return Err(()); }
        let (mut i, mut j) = (0, 0);
        while i < left.len() || j < right.len() {
            let a = left[i % left.len()];
            let b = right[j % right.len()];
            if i < left.len() && (j == right.len() || l[i + 1] <= r[j + 1]) {
                let c = left[(i + 1) % left.len()];
                surface.faces.push(([c, a, b], -2));
                i += 1;
            } else {
                let d = right[(j + 1) % right.len()];
                surface.faces.push(([a, b, d], -2));
                j += 1;
            }
        }
    }
    Ok(())
}

pub fn build(input: Input) -> Result<Mesh, ()> {
    if input.samples.is_empty() || input.samples.len() > 600_000 || input.step <= 0.0
        || input.size <= 0.0 || input.high <= input.low
        || input.triangles.iter().flatten().any(|&i| i >= input.vertices.len()) { return Err(()); }
    let mut surface = dual(&input)?;
    let source = || Surface {
        vertices: input.vertices.iter().copied().map(V::from).collect(),
        faces: input.triangles.iter().enumerate().map(|(i, &f)| (f, i as i32)).collect(),
    };
    if let Some(j) = input.low_join { surface = clip(surface, j[1], true); }
    if let Some(j) = input.high_join { surface = clip(surface, j[1], false); }
    if let Some(j) = input.low_join { join(&mut surface, clip(source(), j[0], false), j, input.step)?; }
    if let Some(j) = input.high_join { join(&mut surface, clip(source(), j[0], true), j, input.step)?; }
    let mut mesh = Mesh::default();
    let mut ids = vec![None; surface.vertices.len()];
    let mut unique = HashSet::new();
    for (face, tag) in surface.faces {
        let mut key = face;
        key.sort_unstable();
        if key[0] == key[1] || key[1] == key[2] || !unique.insert(key) { continue; }
        for vertex in face {
            let id = *ids[vertex].get_or_insert_with(|| {
                let id = (mesh.positions.len() / 3) as u32;
                mesh.positions.extend(surface.vertices[vertex].to_array().map(|x| x as f32));
                id
            });
            let p = surface.vertices[vertex];
            let attack = (input.amount * input.loss * input.band(p.z) * input.erosion(p)).clamp(0.0, 1.0);
            mesh.indices.push(id);
            mesh.colors.extend([attack as f32, 0.0, (input.band(p.z) * input.amount) as f32,
                                if input.grain.is_some() { attack.powi(2) as f32 } else { 0.0 }]);
        }
        mesh.surface.push(tag);
    }
    Ok(mesh)
}
