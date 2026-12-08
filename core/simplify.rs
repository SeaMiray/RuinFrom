// SPDX-License-Identifier: MIT
//! Edge-constrained quadric mesh simplification with topology and seam checks.

use crate::Mesh;
use glam::{DMat4, DVec3 as V};
use std::collections::{BTreeMap, BTreeSet};

const MAX_ERROR_SQUARED: f64 = 0.0008 * 0.0008;

#[derive(Clone, Copy)]
struct Face {
    corners: [usize; 3],
    uv: [[f32; 2]; 3],
    colors: [[f32; 4]; 3],
    material: i32,
}

struct Vertex {
    borders: BTreeSet<usize>,
    faces: Vec<usize>,
    first: Option<(i32, [f32; 2], [f32; 4])>,
    quadric: DMat4,
    constrained: bool,
}

impl Default for Vertex {
    fn default() -> Self {
        Self {
            borders: BTreeSet::new(), faces: Vec::new(), first: None,
            quadric: DMat4::ZERO, constrained: false,
        }
    }
}

fn plane(face: &Face, positions: &[V]) -> DMat4 {
    let [a, b, c] = face.corners.map(|i| positions[i]);
    let raw = (b - a).cross(c - a);
    let normal = raw.normalize_or_zero();
    let p = normal.extend(-normal.dot(a));
    DMat4::from_cols(p * p.x, p * p.y, p * p.z, p * p.w)
}

fn acceptable(face: &Face, a: usize, b: usize, replacement: V, positions: &[V]) -> bool {
    let old = face.corners.map(|v| positions[v]);
    let new = face.corners.map(|v| if v == a || v == b { replacement } else { positions[v] });
    let old_normal = (old[1] - old[0]).cross(old[2] - old[0]);
    let new_normal = (new[1] - new[0]).cross(new[2] - new[0]);
    new_normal.dot(old_normal) > 0.08 * old_normal.length_squared()
}

fn reduce(
    faces: &mut Vec<Face>, positions: &mut [V], protected: &BTreeSet<u32>, budget: usize,
) -> usize {
    let mut vertices: Vec<_> = (0..positions.len()).map(|_| Vertex::default()).collect();
    let mut edges: BTreeMap<(usize, usize), u8> = BTreeMap::new();
    for (index, face) in faces.iter().enumerate() {
        let q = plane(face, positions);
        for i in 0..3 {
            let a = face.corners[i];
            let b = face.corners[(i + 1) % 3];
            let c = face.corners[(i + 2) % 3];
            let vertex = &mut vertices[a];
            vertex.faces.push(index);
            vertex.borders.extend([b, c]);
            vertex.quadric += q;
            if let Some((material, uv, _)) = vertex.first {
                vertex.constrained |= material != face.material || (0..2).any(|j| (uv[j] - face.uv[i][j]).abs() > 2e-5);
            } else {
                vertex.first = Some((face.material, face.uv[i], face.colors[i]));
            }
            let count = edges.entry((a.min(b), a.max(b))).or_default();
            *count = count.saturating_add(1);
        }
    }
    let mut candidates = Vec::new();
    for ((a, b), count) in edges {
        let va = &vertices[a];
        let vb = &vertices[b];
        if va.constrained || vb.constrained || protected.contains(&(a as u32)) || protected.contains(&(b as u32))
            || count != 2 || va.borders.intersection(&vb.borders).count() != 2
        {
            continue;
        }
        let p = positions[a].extend(1.0);
        let direction = positions[b].extend(1.0) - p;
        let q = va.quadric + vb.quadric;
        let curvature = direction.dot(q * direction);
        let fraction = if curvature > 1e-14 { (-direction.dot(q * p) / curvature).clamp(0.12, 0.88) } else { 0.5 };
        let target = p + fraction * direction;
        let cost = target.dot(q * target).max(0.0);
        let length = direction.length_squared();
        if cost > MAX_ERROR_SQUARED || length > 0.024 * 0.024 {
            continue;
        }
        // Prefer shorter edges when two regions have the same planar quadric.
        candidates.push((cost + length * 0.00002, a, b, target.truncate(), fraction as f32));
    }
    candidates.sort_by(|x, y| x.0.total_cmp(&y.0).then(x.1.cmp(&y.1)).then(x.2.cmp(&y.2)));
    let mut occupied = vec![false; vertices.len()];
    let mut moved = vec![None; vertices.len()];
    let mut removed = 0;
    for (_, a, b, target, mix) in candidates {
        if faces.len() - removed <= budget { break; }
        let va = &vertices[a];
        let vb = &vertices[b];
        if occupied[a] || occupied[b]
            || va.borders.iter().chain(&vb.borders).any(|&v| occupied[v])
            || va.faces.iter().chain(&vb.faces).map(|&i| &faces[i]).any(|f| {
                !(f.corners.contains(&a) && f.corners.contains(&b)) && !acceptable(f, a, b, target, positions)
            })
        {
            continue;
        }
        let (_, left_uv, left_color) = va.first.unwrap();
        let (_, right_uv, right_color) = vb.first.unwrap();
        let uv = std::array::from_fn(|i| left_uv[i] * (1.0 - mix) + right_uv[i] * mix);
        let color = std::array::from_fn(|i| left_color[i] * (1.0 - mix) + right_color[i] * mix);
        moved[a] = Some((a, uv, color));
        moved[b] = Some((a, uv, color));
        positions[a] = target;
        occupied[a] = true;
        occupied[b] = true;
        removed += 2;
    }
    faces.retain_mut(|face| {
        for i in 0..3 {
            if let Some((target, uv, color)) = moved[face.corners[i]] {
                face.corners[i] = target;
                face.uv[i] = uv;
                face.colors[i] = color;
            }
        }
        let [a, b, c] = face.corners;
        a != b && a != c && b != c
    });
    removed
}

pub fn to_budget(mesh: Mesh, protected: BTreeSet<u32>, budget: usize) -> Mesh {
    if mesh.surface.len() <= budget {
        return mesh;
    }
    let mut positions: Vec<_> = mesh.positions.chunks_exact(3)
        .map(|p| V::new(p[0].into(), p[1].into(), p[2].into())).collect();
    let mut faces: Vec<_> = (0..mesh.surface.len()).map(|i| Face {
        corners: std::array::from_fn(|j| mesh.indices[i * 3 + j] as usize),
        uv: std::array::from_fn(|j| [mesh.uv[i * 6 + j * 2], mesh.uv[i * 6 + j * 2 + 1]]),
        colors: std::array::from_fn(|j| std::array::from_fn(|k| mesh.colors[i * 12 + j * 4 + k])),
        material: mesh.surface[i],
    }).collect();
    for _ in 0..64 {
        if faces.len() <= budget || reduce(&mut faces, &mut positions, &protected, budget) == 0 {
            break;
        }
    }
    let mut result = Mesh::default();
    let mut indices = vec![None; positions.len()];
    for face in faces {
        result.surface.push(face.material);
        for i in 0..3 {
            let vertex = face.corners[i];
            let index = *indices[vertex].get_or_insert_with(|| {
                let index = (result.positions.len() / 3) as u32;
                result.positions.extend(positions[vertex].to_array().map(|v| v as f32));
                index
            });
            result.indices.push(index);
            result.uv.extend(face.uv[i]);
            result.colors.extend(face.colors[i]);
        }
    }
    result
}
