use super::{Output, PAINT};
use crate::Mesh;
use glam::DVec3 as V;
use std::collections::HashMap;

#[derive(Clone, Copy)]
struct Loop {
    id: u32,
    uv: [f32; 2],
    mask: [f32; 4],
}

impl Loop {
    fn interpolate(self, b: Self, id: u32, t: f32) -> Self {
        Self {
            id,
            uv: std::array::from_fn(|i| self.uv[i] + t * (b.uv[i] - self.uv[i])),
            mask: std::array::from_fn(|i| self.mask[i] + t * (b.mask[i] - self.mask[i])),
        }
    }
}

fn point(mesh: &Mesh, id: u32) -> V {
    let i = id as usize * 3;
    V::new(
        mesh.positions[i].into(),
        mesh.positions[i + 1].into(),
        mesh.positions[i + 2].into(),
    )
}

fn emit(mesh: &mut Mesh, corners: [Loop; 3], material: i32) {
    let [a, b, c] = corners.map(|p| p.id);
    if a == b || b == c || c == a {
        return;
    }
    mesh.surface.push(material);
    for p in corners {
        mesh.indices.push(p.id);
        mesh.uv.extend(p.uv);
        mesh.colors.extend(p.mask);
    }
}

impl Output {
    // Split the closed steel mesh, including its factory rim. The two
    // sides share their cut vertex on dry surfaces where the lift is zero.
    pub(super) fn paint(&mut self) -> Result<(), ()> {
        let source = std::mem::take(&mut self.mesh);
        self.mesh.positions = source.positions.clone();
        // The peeling lip curls towards bare steel. An in-plane component also
        // gives the step a real cross-section where it crosses a factory cap.
        let mut gradient = vec![V::ZERO; self.offsets.len()];
        for (i, ids) in source.indices.chunks_exact(3).enumerate() {
            if source.surface[i] < 0 {
                continue;
            }
            let e = point(&source, ids[1]) - point(&source, ids[0]);
            let f = point(&source, ids[2]) - point(&source, ids[0]);
            let n = e.cross(f).normalize_or_zero();
            let a = source.colors[i * 12];
            let grad = f.cross(n) * f64::from(source.colors[i * 12 + 4] - a)
                + n.cross(e) * f64::from(source.colors[i * 12 + 8] - a);
            for &id in ids {
                gradient[id as usize] += grad;
            }
        }
        for (dir, grad) in self.offsets.iter_mut().zip(gradient) {
            let axis = dir.normalize_or_zero();
            let tangent = grad - axis * grad.dot(axis);
            *dir += tangent.normalize_or_zero() * (dir.length() * 0.22);
        }
        let mut crossings = HashMap::new();
        let mut painted = HashMap::new();
        for (face, ids) in source.indices.chunks_exact(3).enumerate() {
            let corners: [Loop; 3] = std::array::from_fn(|j| {
                let k = 3 * face + j;
                Loop {
                    id: ids[j],
                    uv: [source.uv[2 * k], source.uv[2 * k + 1]],
                    mask: std::array::from_fn(|c| source.colors[4 * k + c]),
                }
            });
            let mut bare = Vec::with_capacity(4);
            let mut film = Vec::with_capacity(4);
            let mut seam = Vec::with_capacity(2);
            for j in 0..3 {
                let a = corners[j];
                let b = corners[(j + 1) % 3];
                let inside = a.mask[0] < PAINT;
                if inside {
                    film.push(a);
                } else {
                    bare.push(a);
                }
                if inside == (b.mask[0] < PAINT) {
                    continue;
                }
                let t = ((PAINT - a.mask[0]) / (b.mask[0] - a.mask[0])).clamp(0.0001, 0.9999);
                let key = (a.id.min(b.id), a.id.max(b.id));
                let id = *crossings.entry(key).or_insert_with(|| {
                    let p = point(&source, a.id).lerp(point(&source, b.id), t.into());
                    let id = self.vertex(p);
                    self.offsets.push(
                        self.offsets[a.id as usize].lerp(self.offsets[b.id as usize], t.into()),
                    );
                    self.protected.insert(id);
                    id
                });
                let mut hit = a.interpolate(b, id, t);
                hit.mask[0] = PAINT;
                bare.push(hit);
                film.push(hit);
                seam.push((hit, inside));
            }
            for c in &mut film {
                let id = c.id;
                let lift =
                    self.offsets[id as usize] * (0.00060 * (c.mask[0] / PAINT).powi(4) as f64);
                if lift.length_squared() < 1e-18 {
                    continue;
                }
                c.id = *painted.entry(id).or_insert_with(|| {
                    let q = self.vertex(point(&self.mesh, id) + lift);
                    // Crossing nodes and displaced nodes use the same index space.
                    self.offsets.push(V::ZERO);
                    if self.protected.contains(&id) {
                        self.protected.insert(q);
                    }
                    q
                });
            }
            for poly in [&film, &bare] {
                for j in 1..poly.len().saturating_sub(1) {
                    emit(
                        &mut self.mesh,
                        [poly[0], poly[j], poly[j + 1]],
                        source.surface[face],
                    );
                }
            }
            if seam.len() == 2 {
                let (start, end) = if seam[0].1 {
                    (seam[0].0, seam[1].0)
                } else {
                    (seam[1].0, seam[0].0)
                };
                let raised = |p: Loop| Loop {
                    id: *painted.get(&p.id).unwrap_or(&p.id),
                    ..p
                };
                emit(&mut self.mesh, [raised(end), raised(start), start], -4);
                emit(&mut self.mesh, [raised(end), start, end], -4);
            }
        }
        Ok(())
    }
}

pub(super) fn protect_creases(mesh: &Mesh, protected: &mut std::collections::BTreeSet<u32>) {
    let mut normals = HashMap::new();
    let limit = 35_f64.to_radians().cos();
    for tri in mesh.indices.chunks_exact(3) {
        let a = point(mesh, tri[0]);
        let normal = (point(mesh, tri[1]) - a)
            .cross(point(mesh, tri[2]) - a)
            .normalize_or_zero();
        for i in 0..3 {
            let (a, b) = (tri[i], tri[(i + 1) % 3]);
            let key = (a.min(b), a.max(b));
            if let Some(other) = normals.remove(&key) {
                if normal.dot(other) < limit {
                    protected.extend([a, b]);
                }
            } else {
                normals.insert(key, normal);
            }
        }
    }
}

pub(super) fn validate(mesh: &Mesh) -> Result<(), ()> {
    if !mesh
        .positions
        .iter()
        .chain(&mesh.uv)
        .chain(&mesh.colors)
        .all(|v| v.is_finite())
    {
        return Err(());
    }
    // A consistently wound but inside-out component also has two opposite
    // half-edges everywhere. Check its signed enclosed volume independently.
    let mut parent: Vec<usize> = (0..mesh.positions.len() / 3).collect();
    fn root(parent: &mut [usize], mut i: usize) -> usize {
        while i != parent[i] {
            parent[i] = parent[parent[i]];
            i = parent[i];
        }
        i
    }
    let mut incidence = HashMap::new();
    for tri in mesh.indices.chunks_exact(3) {
        let a = point(mesh, tri[0]);
        let b = point(mesh, tri[1]);
        let c = point(mesh, tri[2]);
        if (b - a).cross(c - a).length_squared() == 0.0 {
            eprintln!("shell: degenerate triangle {tri:?} {a:?} {b:?} {c:?}");
            return Err(());
        }
        for j in 0..3 {
            let (i, k) = (tri[j], tri[(j + 1) % 3]);
            let p = root(&mut parent, i as usize);
            let q = root(&mut parent, k as usize);
            parent[q] = p;
            let entry = incidence.entry((i.min(k), i.max(k))).or_insert((0, 0));
            entry.0 += 1;
            entry.1 += if i < k { 1 } else { -1 };
        }
    }
    if let Some(bad) = incidence.iter().find(|(_, n)| **n != (2, 0)) {
        eprintln!("shell: inconsistent edge {bad:?}");
        return Err(());
    }
    let mut volume = HashMap::new();
    for tri in mesh.indices.chunks_exact(3) {
        let component = root(&mut parent, tri[0] as usize) as u32;
        let origin = point(mesh, component);
        let [a, b, c] = [tri[0], tri[1], tri[2]].map(|i| point(mesh, i) - origin);
        *volume.entry(component).or_insert(0.0) += a.dot(b.cross(c));
    }
    if volume.values().any(|&v| v <= 0.0) {
        return Err(());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn closed_components_need_positive_volume_and_opposite_half_edges() {
        let mut m = Mesh {
            positions: vec![0., 0., 0., 1., 0., 0., 0., 1., 0., 0., 0., 1.],
            indices: vec![0, 2, 1, 0, 1, 3, 0, 3, 2, 1, 2, 3],
            ..Mesh::default()
        };
        assert!(validate(&m).is_ok());
        for tri in m.indices.chunks_exact_mut(3) {
            tri.swap(1, 2);
        }
        assert!(validate(&m).is_err());
        m.indices.truncate(9);
        assert!(validate(&m).is_err());
        m.positions[0] = f32::NAN;
        assert!(validate(&m).is_err());
    }
}
