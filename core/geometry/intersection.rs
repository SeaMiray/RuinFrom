// SPDX-License-Identifier: MIT
use crate::{Error, Mesh};
use glam::DVec3 as V;

struct Face {
    ids: [u32; 3],
    points: [V; 3],
    bounds: Bounds,
    edges: [V; 3],
    normal: V,
}

#[derive(Clone, Copy)]
struct Bounds {
    min: V,
    max: V,
}

impl Bounds {
    fn union(self, other: Self) -> Self {
        Self {
            min: self.min.min(other.min),
            max: self.max.max(other.max),
        }
    }

    fn overlaps(self, other: Self) -> bool {
        self.min.cmple(other.max).all() && other.min.cmple(self.max).all()
    }

    fn center(self, axis: usize) -> f64 {
        self.min[axis] + self.max[axis]
    }

    fn longest_axis(self) -> usize {
        let extent = self.max - self.min;
        if extent.x >= extent.y && extent.x >= extent.z {
            0
        } else if extent.y >= extent.z {
            1
        } else {
            2
        }
    }
}

struct Node<'a> {
    bounds: Bounds,
    len: usize,
    contents: Contents<'a>,
}

enum Contents<'a> {
    Leaf(&'a [Face]),
    Branch(Box<Node<'a>>, Box<Node<'a>>),
}

impl<'a> Node<'a> {
    fn new(faces: &'a mut [Face]) -> Self {
        let bounds = faces
            .iter()
            .map(|face| face.bounds)
            .reduce(Bounds::union)
            .unwrap();
        let len = faces.len();
        let contents = if len <= 8 {
            Contents::Leaf(faces)
        } else {
            let axis = bounds.longest_axis();
            let mid = len / 2;
            faces.select_nth_unstable_by(mid, |a, b| {
                a.bounds.center(axis).total_cmp(&b.bounds.center(axis))
            });
            let (left, right) = faces.split_at_mut(mid);
            Contents::Branch(Box::new(Self::new(left)), Box::new(Self::new(right)))
        };
        Self {
            bounds,
            len,
            contents,
        }
    }

    fn overlaps_inside(&self) -> bool {
        match &self.contents {
            Contents::Leaf(faces) => faces
                .iter()
                .enumerate()
                .any(|(i, a)| faces[i + 1..].iter().any(|b| intersects(a, b))),
            Contents::Branch(a, b) => a.overlaps_inside() || b.overlaps_inside() || a.overlaps(b),
        }
    }

    fn overlaps(&self, other: &Self) -> bool {
        if !self.bounds.overlaps(other.bounds) {
            return false;
        }
        match (&self.contents, &other.contents) {
            (Contents::Leaf(a), Contents::Leaf(b)) => {
                a.iter().any(|a| b.iter().any(|b| intersects(a, b)))
            }
            (Contents::Branch(a, b), Contents::Leaf(_)) => a.overlaps(other) || b.overlaps(other),
            (Contents::Branch(a, b), _) if self.len >= other.len => {
                a.overlaps(other) || b.overlaps(other)
            }
            (_, Contents::Branch(a, b)) => self.overlaps(a) || self.overlaps(b),
        }
    }
}

fn separated(axis: V, a: &Face, b: &Face) -> bool {
    if axis.length_squared() < 1e-30 {
        return false;
    }
    let origin = a.points[0];
    let limits = |face: &Face| {
        let values = face.points.map(|p| (p - origin).dot(axis));
        (
            values.into_iter().fold(f64::INFINITY, f64::min),
            values.into_iter().fold(f64::NEG_INFINITY, f64::max),
        )
    };
    let (lo, hi) = limits(a);
    let (other_lo, other_hi) = limits(b);
    hi < other_lo || other_hi < lo
}

fn intersects(a: &Face, b: &Face) -> bool {
    if !a.bounds.overlaps(b.bounds) {
        return false;
    }
    let mut shared = [0; 3];
    let mut count = 0;
    for (i, id) in a.ids.iter().enumerate() {
        if b.ids.contains(id) {
            shared[count] = i;
            count += 1;
        }
    }
    if count > 0 {
        return intersects_away_from_shared(a, b, &shared[..count]);
    }
    if separated(a.normal, a, b) || separated(b.normal, a, b) {
        return false;
    }
    for ea in a.edges {
        if separated(a.normal.cross(ea), a, b) {
            return false;
        }
        for eb in b.edges {
            if separated(ea.cross(eb), a, b) {
                return false;
            }
        }
    }
    !b.edges
        .iter()
        .any(|eb| separated(b.normal.cross(*eb), a, b))
}

fn intersects_away_from_shared(a: &Face, b: &Face, shared: &[usize]) -> bool {
    let direction = a.normal.normalize().cross(b.normal.normalize());
    let coplanar = direction.length_squared() <= 1e-28;
    let origin = a.points[shared[0]];
    if shared.len() == 2 {
        // Adjacent triangles can overlap only if they lie on the same side of
        // their common edge and are coplanar.
        if !coplanar {
            return false;
        }
        let other_id = a.ids[shared[1]];
        let edge = a.points[shared[1]] - origin;
        let a_third = a.points[3 - shared[0] - shared[1]] - origin;
        let b_third = (0..3)
            .find(|&i| b.ids[i] != a.ids[shared[0]] && b.ids[i] != other_id)
            .unwrap();
        return edge
            .cross(a_third)
            .dot(edge.cross(b.points[b_third] - origin))
            > 0.0;
    }
    if shared.len() == 3 {
        return true;
    }

    // At a common vertex, each triangle contains a wedge of directions.
    // Their intersection has positive length iff a ray belongs to both wedges.
    let rays = |face: &Face, id: u32| {
        let i = face.ids.iter().position(|&v| v == id).unwrap();
        [
            face.points[(i + 1) % 3] - origin,
            face.points[(i + 2) % 3] - origin,
        ]
    };
    let a_rays = rays(a, a.ids[shared[0]]);
    let b_rays = rays(b, a.ids[shared[0]]);
    let contains = |rays: [V; 2], ray: V| {
        let normal = rays[0].cross(rays[1]);
        normal.dot(rays[0].cross(ray)) >= 0.0 && normal.dot(ray.cross(rays[1])) >= 0.0
    };
    if coplanar {
        a_rays.iter().any(|&r| contains(b_rays, r)) || b_rays.iter().any(|&r| contains(a_rays, r))
    } else {
        (contains(a_rays, direction) && contains(b_rays, direction))
            || (contains(a_rays, -direction) && contains(b_rays, -direction))
    }
}

pub(super) fn check(mesh: &Mesh) -> Result<(), Error> {
    let point = |id| {
        let i = id as usize * 3;
        V::new(
            mesh.positions[i] as f64,
            mesh.positions[i + 1] as f64,
            mesh.positions[i + 2] as f64,
        )
    };
    let mut faces = Vec::with_capacity(mesh.surface.len());
    for &ids in mesh.indices.as_chunks::<3>().0 {
        let [a, b, c] = ids.map(point);
        let normal = (b - a).cross(c - a);
        if !normal.is_finite() || normal.length_squared() < 1e-28 {
            return Err(Error::new(2, 0, 0.0));
        }
        faces.push(Face {
            ids,
            points: [a, b, c],
            bounds: Bounds {
                min: a.min(b).min(c),
                max: a.max(b).max(c),
            },
            edges: [b - a, c - b, a - c],
            normal,
        });
    }
    if !faces.is_empty() && Node::new(&mut faces).overlaps_inside() {
        return Err(Error::new(2, 0, 0.0));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::check;
    use crate::Mesh;

    fn pair(points: &[[f32; 3]], triangles: [u32; 6]) -> Mesh {
        Mesh {
            positions: points.iter().flatten().copied().collect(),
            indices: triangles.to_vec(),
            surface: vec![0, 0],
            ..Mesh::default()
        }
    }

    #[test]
    fn contact_at_a_shared_vertex_is_permitted_but_a_crossing_is_rejected() {
        let points = [
            [0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.25, 0.25, 1.0],
            [0.25, 0.25, -1.0],
            [-0.25, -0.25, 1.0],
            [-0.25, -0.25, -1.0],
        ];
        assert!(check(&pair(&points, [0, 1, 2, 0, 3, 4])).is_err());
        assert!(check(&pair(&points, [0, 1, 2, 0, 5, 6])).is_ok());
    }

    #[test]
    fn coplanar_faces_on_the_same_side_of_a_common_edge_overlap() {
        let points = [
            [0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.25, 0.25, 0.0],
            [0.25, -0.25, 0.0],
        ];
        assert!(check(&pair(&points, [0, 1, 2, 1, 0, 3])).is_err());
        assert!(check(&pair(&points, [0, 1, 2, 1, 0, 4])).is_ok());
    }
}
