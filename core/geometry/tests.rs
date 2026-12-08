// SPDX-License-Identifier: MIT
use super::{generate, ArcLength, Fold, Mesh, Notch, Settings};

fn sheet() -> Settings {
    Settings {
        width: 0.655,
        height: 1.82,
        pitch: 0.032,
        wave_height: 0.009,
        thickness: 0.002,
        samples_per_wave: 8,
        uv_scale: 1.0,
        appearance_seed: 1,
        notch: None,
        fold: None,
    }
}

fn fold(corner: u32, angle: f64, tilt: f64) -> Fold {
    Fold {
        corner,
        size: 0.12,
        angle,
        tilt,
        radius: 0.025,
        crush: 0.3,
    }
}

fn notch(edge: u32, position: f64) -> Notch {
    Notch {
        edge,
        position,
        width: 0.1,
        depth: 0.04,
        roughness: 0.55,
        seed: 1,
        rust_width: 0.012,
    }
}

fn masks(mesh: &Mesh) -> (f32, f32) {
    assert_eq!(mesh.uv.len(), mesh.indices.len() * 2);
    assert_eq!(mesh.colors.len(), mesh.indices.len() * 4);
    assert_eq!(mesh.surface.len() * 3, mesh.indices.len());
    assert!(mesh.positions.iter().all(|value| value.is_finite()));
    let mut red: f32 = 0.0;
    let mut green: f32 = 0.0;
    for &[r, g, b, alpha] in mesh.colors.as_chunks::<4>().0 {
        assert!([r, g, b].into_iter().all(|x| (0.0..=1.0).contains(&x)));
        assert_eq!(alpha, 1.0);
        red = red.max(r);
        green = green.max(g);
    }
    (red, green)
}

#[test]
fn allows_gentle_folds_at_every_corner() {
    for corner in 0..4 {
        for (angle, tilt) in [
            (0.1, -15.0),
            (-0.1, 12.0),
            (1.0, 0.0),
            (5.0, 12.0),
            (-45.0, -20.0),
            (90.0, 15.0),
        ] {
            let settings = Settings {
                fold: Some(fold(corner, angle, tilt)),
                ..sheet()
            };
            let mesh = generate(&settings).unwrap_or_else(|error| {
                panic!("corner={corner}, angle={angle}, tilt={tilt}, error={error:?}")
            });
            let (red, green) = masks(&mesh);
            assert_eq!(red, 0.0);
            assert!(green > 0.0);
            assert!(mesh
                .colors
                .as_chunks::<4>()
                .0
                .iter()
                .any(|sample| sample[1] == 0.0));
        }
    }
}

#[test]
fn a_fold_below_the_visible_angle_keeps_the_uncurled_sheet() {
    let mut settings = sheet();
    let uncurled = generate(&settings).unwrap();
    for angle in [-0.049, -0.03, 0.01, 0.049] {
        settings.fold = Some(fold(3, angle, 0.0));
        let result = generate(&settings).unwrap();
        assert_eq!(uncurled.positions, result.positions);
        assert_eq!(uncurled.colors, result.colors);
        assert!(result.guides.is_empty());
    }
    settings.fold = Some(fold(3, 0.05, 0.0));
    let result = generate(&settings).unwrap();
    assert_ne!(uncurled.positions, result.positions);
    assert!(masks(&result).1 > 0.0);

    for corner in 0..4 {
        settings.fold = Some(Fold {
            radius: 0.006,
            ..fold(corner, 0.05, 0.0)
        });
        let result = generate(&settings).unwrap();
        assert_ne!(uncurled.positions, result.positions);
        assert!(masks(&result).1 > 0.0);
    }
}

#[test]
fn an_edge_cut_keeps_original_rim_and_rust_gradient() {
    for edge in 0..4 {
        let settings = Settings {
            notch: Some(notch(edge, 0.0)),
            ..sheet()
        };
        let mesh = generate(&settings).unwrap();
        assert_eq!(masks(&mesh), (1.0, 0.0));
        assert!(mesh.surface.contains(&2));
        assert!(mesh.surface.contains(&3));
        assert!(mesh
            .colors
            .as_chunks::<4>()
            .0
            .iter()
            .any(|sample| (0.05..0.9).contains(&sample[0])));
    }
}

#[test]
fn a_disabled_notch_can_retain_dimensions_from_a_larger_sheet() {
    let mut settings = sheet();
    let uncut = generate(&settings).unwrap();
    for (width, depth) in [(0.0, 4.0), (2.0, 0.0)] {
        settings.notch = Some(Notch {
            width,
            depth,
            ..notch(2, 0.5)
        });
        let disabled = generate(&settings).unwrap();
        assert_eq!(uncut.positions, disabled.positions);
        assert_eq!(uncut.indices, disabled.indices);
        assert_eq!(uncut.colors, disabled.colors);
    }
    for (width, depth, field) in [(0.0, -1.0, 9), (f64::INFINITY, 0.0, 8)] {
        settings.notch = Some(Notch {
            width,
            depth,
            ..notch(2, 0.5)
        });
        let error = generate(&settings).err().unwrap();
        assert_eq!((error.code, error.field), (5, field));
    }
}

#[test]
fn a_zero_width_rust_mask_does_not_bleed_across_the_sheet() {
    let mut settings = Settings {
        notch: Some(notch(2, 0.5)),
        ..sheet()
    };
    for narrow in [0.0, 0.00015] {
        settings.notch.as_mut().unwrap().rust_width = narrow;
        let mesh = generate(&settings).unwrap();
        for (&surface, corners) in mesh.surface.iter().zip(mesh.colors.as_chunks::<12>().0) {
            let expected = f32::from(u8::from(surface == 3));
            assert_eq!([corners[0], corners[4], corners[8]], [expected; 3]);
        }
    }
    settings.notch.as_mut().unwrap().rust_width = 0.001;
    let fine = generate(&settings).unwrap();
    assert!(fine
        .colors
        .as_chunks::<4>()
        .0
        .iter()
        .any(|sample| (0.1..0.8).contains(&sample[0])));
}

#[test]
fn a_compound_cut_is_reproducible_and_respects_thin_metal() {
    let settings = Settings {
        thickness: 0.00027,
        notch: Some(notch(2, 1.0 - 0.03 / sheet().width)),
        fold: Some(fold(3, 45.0, 12.0)),
        ..sheet()
    };
    let first = generate(&settings).unwrap();
    let second = generate(&settings).unwrap();
    assert_eq!(first.positions, second.positions);
    assert_eq!(first.indices, second.indices);
    assert_eq!(first.surface, second.surface);
    assert_eq!(first.uv, second.uv);
    assert_eq!(first.colors, second.colors);
    assert_eq!(first.sharp, second.sharp);
    assert_eq!(first.guides, second.guides);
    let (red, green) = masks(&first);
    assert_eq!(red, 1.0);
    assert!(green > 0.0);
}

#[test]
fn formed_material_coordinate_round_trips_across_zero() {
    let arc = ArcLength::new(&sheet());
    for i in -201..201 {
        let position = f64::from(i) * 0.002;
        assert!((arc.x_at(arc.at(position)) - position).abs() < 1e-12);
    }
}

#[test]
fn reports_adjustable_size_limits_for_the_selected_fold() {
    let mut settings = Settings {
        fold: Some(fold(3, 50.0, 0.0)),
        ..sheet()
    };
    settings.fold.as_mut().unwrap().size = 0.60;
    let error = generate(&settings).err().unwrap();
    assert_eq!((error.code, error.field), (6, 15));
    assert!((0.40..0.46).contains(&error.limit));
    settings.fold.as_mut().unwrap().size = error.limit - 0.01;
    assert!(generate(&settings).is_ok());

    settings.notch = Some(notch(3, 0.0));
    settings.fold.as_mut().unwrap().size = 0.005;
    let error = generate(&settings).err().unwrap();
    assert_eq!((error.code, error.field), (5, 15));
    assert!(error.limit > 0.005);
}

#[test]
fn a_pinched_fold_identifies_the_radius_and_accepts_a_thinner_sheet() {
    let mut n = notch(0, 0.1);
    n.width = 0.18;
    n.depth = 0.08;
    n.seed = 5360;
    let mut settings = Settings {
        width: 1.41,
        height: 1.87,
        pitch: 0.062,
        wave_height: 0.0093,
        thickness: 0.005,
        notch: Some(n),
        fold: Some(Fold {
            crush: 0.9,
            radius: 0.019,
            size: 0.353,
            ..fold(0, 25.0, -21.0)
        }),
        ..sheet()
    };
    let error = generate(&settings).err().unwrap();
    assert_eq!((error.code, error.field), (2, 16));
    settings.thickness = 0.00027;
    assert!(generate(&settings).is_ok());
}
