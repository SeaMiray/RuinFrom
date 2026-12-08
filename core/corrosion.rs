// SPDX-License-Identifier: MIT
//! Local three-dimensional removal field in a surface frame, in metres.

use crate::Mesh;
use glam::DVec3 as V;
use std::collections::HashMap;

#[repr(C)]
pub struct Cavity {
    pub width: f64,
    pub length: f64,
    pub depth: f64,
    pub depth_limit: f64,
    pub height: [f64; 3],
    pub low: f64,
    pub high: f64,
    pub feather: f64,
    pub roughness: f64,
    pub relief: f64,
    pub activity: f64,
    pub seed: u32,
    pub divisions: u32,
}

const MOUTH: f64 = 0.22;
const CUBE: [[usize; 3]; 8] = [
    [0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0],
    [0, 0, 1], [1, 0, 1], [0, 1, 1], [1, 1, 1],
];
// The same face diagonal is used by adjoining cells.
const TETS: [[usize; 4]; 6] = [
    [0, 1, 3, 7], [0, 3, 2, 7], [0, 2, 6, 7],
    [0, 6, 4, 7], [0, 4, 5, 7], [0, 5, 1, 7],
];

impl Cavity {
    fn contour(&self, angle: f64, depth: f64) -> f64 {
        let phase = f64::from(self.seed) * 0.618_033_988_75;
        let outline = 1.0 + self.roughness * (
            0.65 * (3.0 * angle + phase).cos() + 0.35 * (7.0 * angle - phase).cos()
        );
        if self.relief == 0.0 {
            return outline;
        }
        // Evaluate the texture at a fixed material depth as the cavity grows.
        let depth = depth * self.activity;
        let phase = f64::from(self.seed % 65_521) * 0.618_033_988_75;
        // Broad scallops, slanted flutes and smaller asperities. The profiles vary
        // down the wall, so each cross-section has its own outline.
        let scallops = 0.074 * (5.0 * angle + phase + 1.5 * depth).cos()
            + 0.051 * (8.0 * angle - 2.0 * phase - 2.3 * depth).cos();
        let flutes = 0.061 * (13.0 * angle + 3.0 * phase + 2.0 * depth).cos()
            + 0.045 * (17.0 * angle - phase + 3.5 * depth).cos();
        let grain = 0.025 * (23.0 * angle + phase + 7.0 * depth).cos()
            + 0.018 * (31.0 * angle - 2.0 * phase - 5.0 * depth).cos();
        let ledges = 0.038 * (12.0 * depth + 1.3 * (angle + phase).sin()).sin()
            + 0.019 * (23.0 * depth + 2.0 * angle - phase).sin();
        outline + self.relief * (scallops + flutes + grain + ledges)
    }

    fn field(&self, x: f64, y: f64, z: f64) -> f64 {
        let contour = self.contour(y.atan2(x), z);
        let radius_squared = (x * x + y * y) / (contour * contour);
        let height = V::from_array(self.height).dot(V::new(
            self.width * x, self.length * y, self.depth * z,
        ));
        let fade = if self.feather > 0.0 {
            let t = ((height - self.low).min(self.high - height) / self.feather).clamp(0.0, 1.0);
            t * t * (3.0 - 2.0 * t)
        } else {
            1.0
        };
        let profile_squared = (fade - z) * (MOUTH * fade + z);
        let height_scale = self.width.max(self.length).max(self.depth);
        (radius_squared - profile_squared)
            .max(z - self.depth_limit / self.depth)
            .max((self.low - height) / height_scale)
            .max((height - self.high) / height_scale)
    }

    fn max_radius(&self) -> f64 {
        (1.0 + MOUTH) * 0.5 * (1.0 + self.roughness + 0.34 * self.relief)
    }

    fn crosses_band(&self) -> bool {
        let span = ((self.height[0] * self.width).hypot(self.height[1] * self.length))
            * self.max_radius();
        let dz = self.height[2] * self.depth;
        let end_a = -MOUTH * dz;
        let end_b = dz * (self.depth_limit / self.depth).min(1.0);
        self.low + self.feather > end_a.min(end_b) - span
            || self.high - self.feather < end_a.max(end_b) + span
    }
}

// Sample the same zero surface directly where a height plane cannot intersect it.
// End caps share ring indices with the side, including a flat cap at a dry wall.
fn rings(input: &Cavity) -> Mesh {
    let mut mesh = Mesh::default();
    let n = input.divisions;
    let sectors = 2 * n;
    let middle = (1.0 - MOUTH) * 0.5;
    let half = (1.0 + MOUTH) * 0.5;
    let end = (input.depth_limit / input.depth).min(1.0);
    let end_angle = ((middle - end) / half).clamp(-1.0, 1.0).acos();
    let end_is_tip = end == 1.0;
    let rings = if end_is_tip { n - 1 } else { n };
    mesh.positions.extend([0.0, 0.0, (-MOUTH * input.depth) as f32]);
    for k in 1..=rings {
        let z = middle - half * (end_angle * f64::from(k) / f64::from(n)).cos();
        let section = ((1.0 - z) * (MOUTH + z)).max(0.0).sqrt();
        for j in 0..sectors {
            let angle = std::f64::consts::TAU * f64::from(j) / f64::from(sectors);
            let radius = section * input.contour(angle, z);
            mesh.positions.extend([
                (radius * angle.cos() * input.width) as f32,
                (radius * angle.sin() * input.length) as f32,
                (z * input.depth) as f32,
            ]);
        }
    }
    let cap = (mesh.positions.len() / 3) as u32;
    mesh.positions.extend([0.0, 0.0, (end * input.depth) as f32]);
    for j in 0..sectors {
        let next = (j + 1) % sectors;
        mesh.indices.extend([0, 1 + next, 1 + j]);
        for k in 0..rings - 1 {
            let a = 1 + k * sectors;
            let b = a + sectors;
            mesh.indices.extend([a + j, a + next, b + next, a + j, b + next, b + j]);
        }
        let last = cap - sectors;
        mesh.indices.extend([cap, last + j, last + next]);
    }
    mesh
}

struct Surface<'a> {
    mesh: Mesh,
    edge_vertices: HashMap<(usize, usize), u32>,
    input: &'a Cavity,
}

impl Surface<'_> {
    fn crossing(&mut self, a: usize, b: usize, nodes: &[(V, f64)]) -> u32 {
        let key = (a.min(b), a.max(b));
        *self.edge_vertices.entry(key).or_insert_with(|| {
            let (mut pa, fa) = nodes[a];
            let (mut pb, _) = nodes[b];
            let inside = fa < 0.0;
            for _ in 0..13 {
                let mid = pa.midpoint(pb);
                let value = self.input.field(
                    mid.x / self.input.width, mid.y / self.input.length, mid.z / self.input.depth);
                if (value < -1e-7) == inside {
                    pa = mid;
                } else {
                    pb = mid;
                }
            }
            let p = pa.midpoint(pb);
            let index = (self.mesh.positions.len() / 3) as u32;
            self.mesh.positions.extend([p.x as f32, p.y as f32, p.z as f32]);
            index
        })
    }

    fn triangle(&mut self, mut face: [u32; 3], outward: V) {
        let [a, b, c] = face.map(|i| {
            let i = i as usize * 3;
            V::new(
                self.mesh.positions[i].into(),
                self.mesh.positions[i + 1].into(),
                self.mesh.positions[i + 2].into(),
            )
        });
        if (b - a).cross(c - a).dot(outward) < 0.0 {
            face.swap(1, 2);
        }
        self.mesh.indices.extend(face);
    }

    fn tet(&mut self, tet: [usize; 4], nodes: &[(V, f64)]) {
        let mut inside = [0; 4];
        let mut outside = [0; 4];
        let mut count = 0;
        let mut other = 0;
        for index in tet {
            if nodes[index].1 < 0.0 {
                inside[count] = index;
                count += 1;
            } else {
                outside[other] = index;
                other += 1;
            }
        }
        if count == 0 || count == 4 {
            return;
        }
        let outward = nodes[outside[0]].0 - nodes[inside[0]].0;
        if count == 2 {
            let a = self.crossing(inside[0], outside[0], nodes);
            let b = self.crossing(inside[0], outside[1], nodes);
            let c = self.crossing(inside[1], outside[0], nodes);
            let d = self.crossing(inside[1], outside[1], nodes);
            self.triangle([a, b, c], outward);
            self.triangle([b, d, c], outward);
        } else {
            let face = if count == 1 {
                [outside[0], outside[1], outside[2]].map(|b| self.crossing(inside[0], b, nodes))
            } else {
                [inside[0], inside[1], inside[2]].map(|a| self.crossing(a, outside[0], nodes))
            };
            self.triangle(face, outward);
        }
    }
}

pub(crate) fn extract(input: &Cavity) -> Result<Mesh, ()> {
    let numbers = [
        input.width, input.length, input.depth, input.depth_limit, input.low, input.high,
        input.height[0], input.height[1], input.height[2], input.roughness, input.feather,
        input.relief, input.activity,
    ];
    if numbers.iter().any(|n| !n.is_finite())
        || numbers[..4].iter().any(|n| *n <= 0.0)
        || input.low >= input.high
        || input.feather < 0.0
        || !(0.0..=0.30).contains(&input.roughness)
        || !(0.0..=1.0).contains(&input.relief)
        || !(0.0..=1.0).contains(&input.activity)
        || !(6..=96).contains(&input.divisions)
    {
        return Err(());
    }
    if !input.crosses_band() {
        return Ok(rings(input));
    }
    let n = input.divisions as usize + 1;
    let index = |x, y, z| (z * n + y) * n + x;
    let mut nodes = Vec::with_capacity(n * n * n);
    let extent = 0.89_f64.max(input.max_radius() + 0.025);
    for k in 0..n {
        let z = -0.30 + 1.38 * k as f64 / input.divisions as f64;
        for j in 0..n {
            let y = -extent + 2.0 * extent * j as f64 / input.divisions as f64;
            for i in 0..n {
                let x = -extent + 2.0 * extent * i as f64 / input.divisions as f64;
                let value = input.field(x, y, z);
                // A consistent symbolic sign prevents multiple edges landing on one lattice node.
                let signed = if value.abs() < 1e-7 { 1e-7 } else { value };
                nodes.push((V::new(x * input.width, y * input.length, z * input.depth), signed));
            }
        }
    }
    let mut surface = Surface { mesh: Mesh::default(), edge_vertices: HashMap::new(), input };
    for z in 0..n - 1 {
        for y in 0..n - 1 {
            for x in 0..n - 1 {
                let cube = CUBE.map(|[i, j, k]| index(x + i, y + j, z + k));
                let negative = cube.iter().filter(|&&i| nodes[i].1 < 0.0).count();
                if negative == 0 || negative == 8 {
                    continue;
                }
                for tet in TETS {
                    surface.tet(tet.map(|i| cube[i]), &nodes);
                }
            }
        }
    }
    Ok(surface.mesh)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f64::consts::PI;

    fn fixture(divisions: u32) -> Cavity {
        Cavity {
            width: 0.017,
            length: 0.011,
            depth: 0.010,
            depth_limit: 0.012,
            height: [0.0, 0.0, 1.0],
            low: -1.0,
            high: 1.0,
            feather: 0.0,
            roughness: 0.0,
            relief: 0.0,
            activity: 1.0,
            seed: 5,
            divisions,
        }
    }

    fn volume(mesh: &Mesh) -> f64 {
        let mut edges = HashMap::<(u32, u32), (u32, i32)>::new();
        let mut volume = 0.0;
        for face in mesh.indices.chunks_exact(3) {
            let [a, b, c] = [face[0], face[1], face[2]].map(|i| {
                let i = i as usize * 3;
                V::new(mesh.positions[i].into(), mesh.positions[i + 1].into(), mesh.positions[i + 2].into())
            });
            assert!((b - a).cross(c - a).length_squared() > 0.0);
            volume += a.dot(b.cross(c)) / 6.0;
            for (i, j) in [(face[0], face[1]), (face[1], face[2]), (face[2], face[0])] {
                let edge = edges.entry((i.min(j), i.max(j))).or_default();
                edge.0 += 1;
                edge.1 += if i < j { 1 } else { -1 };
            }
        }
        assert!(edges.values().all(|&edge| edge == (2, 0)));
        volume
    }

    fn analytic_volume(cavity: &Cavity, a: f64, b: f64) -> f64 {
        let integral = |z: f64| MOUTH * z + (1.0 - MOUTH) * z * z / 2.0 - z.powi(3) / 3.0;
        PI * cavity.width * cavity.length * cavity.depth * (integral(b) - integral(a))
    }

    #[test]
    fn closed_surface_converges_for_plain_and_clipped_cavities() {
        for clipped in [false, true] {
            let mut cavity = fixture(10);
            if clipped {
                cavity.high = 0.0067;
                cavity.low = 0.0009;
            }
            let truth = analytic_volume(&cavity, if clipped { 0.09 } else { -MOUTH },
                                        if clipped { 0.67 } else { 1.0 });
            let mut measurements = Vec::new();
            for n in [10, 20, 40] {
                cavity.divisions = n;
                measurements.push(volume(&extract(&cavity).unwrap()));
            }
            println!("clipped={clipped} volume target={truth:.10} results={measurements:?}");
            let error = |actual: f64| (truth - actual).abs() / truth;
            assert!(measurements[2] > 0.0 && error(measurements[2]) < 0.01,
                    "{clipped}: {truth} {measurements:?}");
            assert!((measurements[2] - measurements[1]).abs() / truth < 0.01);
            assert!(error(measurements[2]) < error(measurements[0]));
        }
    }

    #[test]
    fn center_recession_and_second_wall_guard_match_the_known_depths() {
        let mut cavity = fixture(20);
        let steel = 0.006;
        for depth in [0.002, 0.004, 0.008] {
            cavity.depth = depth;
            assert!(cavity.field(0.0, 0.0, (depth - 1e-7) / depth) < 0.0);
            assert!(cavity.field(0.0, 0.0, (depth + 1e-7) / depth) > 0.0);
            assert_eq!(cavity.field(0.0, 0.0, steel / depth) < 0.0, depth > steel);
        }
        // Sum of the two separately wetted interfaces in the central normal column.
        for (a, b) in [(0.001, 0.002), (0.0035, 0.0045)] {
            let first = (steel - b) / a;
            let second = (steel - a) / b;
            assert_eq!(a + b >= steel, first <= 1.0 && second <= 1.0);
        }
        cavity.depth = 0.023;
        cavity.depth_limit = 0.011;
        assert!(cavity.field(0.0, 0.0, steel / cavity.depth) < 0.0);
        assert!(cavity.field(0.0, 0.0, 0.012 / cavity.depth) > 0.0);
        assert!((volume(&extract(&cavity).unwrap()) - analytic_volume(
            &cavity, -MOUTH, cavity.depth_limit / cavity.depth
        )).abs() / analytic_volume(&cavity, -MOUTH, cavity.depth_limit / cavity.depth) < 0.02);
    }

    #[test]
    fn nested_pits_join_when_their_opening_radii_reach() {
        let mut cavity = fixture(20);
        cavity.length = cavity.width;
        let opening_depth = 0.004;
        let spacing = 0.012;
        for depth in [0.0044, 0.0075] {
            cavity.depth = depth;
            let z = opening_depth / depth;
            let r = cavity.width * ((1.0 - z) * (MOUTH + z)).sqrt();
            let ratio: f64 = spacing / (2.0 * r);
            let midpoint_inside = cavity.field(ratio * r / cavity.width, 0.0, z) < 0.0;
            assert_eq!(midpoint_inside, ratio < 1.0);
            let overlap = if ratio >= 1.0 { 0.0 } else {
                2.0 * r * r * (ratio.acos() - ratio * (1.0 - ratio * ratio).sqrt())
            };
            let area = 2.0 * PI * r * r - overlap;
            let step = 0.0001;
            let mut occupied = 0;
            for j in -128..128 {
                let y = (f64::from(j) + 0.5) * step / cavity.length;
                for i in -200..200 {
                    let x = (f64::from(i) + 0.5) * step;
                    if [-spacing / 2.0, spacing / 2.0].iter()
                        .any(|&site| cavity.field((x - site) / cavity.width, y, z) < 0.0)
                    {
                        occupied += 1;
                    }
                }
            }
            assert!((occupied as f64 * step * step - area).abs() / area < 0.01);
        }
    }

    #[test]
    fn detail_moves_down_the_wall_and_stays_fixed_in_material_coordinates() {
        let mut cavity = fixture(50);
        let angle = 0.51;
        assert_eq!(cavity.contour(angle, 0.2), cavity.contour(angle, 0.6));
        cavity.relief = 0.9;
        let first = cavity.contour(angle, 0.24);
        assert!((first - cavity.contour(angle, 0.62)).abs() > 0.005);
        cavity.activity = 0.5;
        assert_eq!(first, cavity.contour(angle, 0.48));
        let mesh = extract(&cavity).unwrap();
        assert!(mesh.indices.len() / 3 > 9000);
        assert!(volume(&mesh) > 0.0);
    }
}
