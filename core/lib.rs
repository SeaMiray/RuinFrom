// SPDX-License-Identifier: MIT
mod corrosion;
mod geometry;
mod shell;
mod simplify;
mod solid;

use serde::{Deserialize, Serialize};
use std::ffi::c_void;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::{ptr, slice};

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    pub width: f64,
    pub height: f64,
    pub pitch: f64,
    pub wave_height: f64,
    pub thickness: f64,
    pub samples_per_wave: u32,
    pub uv_scale: f64,
    pub appearance_seed: u32,
    pub notch: Option<Notch>,
    pub fold: Option<Fold>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Notch {
    pub edge: u32,
    pub position: f64,
    pub width: f64,
    pub depth: f64,
    pub roughness: f64,
    pub seed: u32,
    pub rust_width: f64,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Fold {
    pub corner: u32,
    pub size: f64,
    pub angle: f64,
    pub tilt: f64,
    pub radius: f64,
    pub crush: f64,
}

// Field numbers are part of ABI 1. Zero means there is no specific field.
#[repr(C)]
#[derive(Clone, Copy, Debug, Default)]
pub struct Error {
    pub code: u32,
    pub field: u32,
    pub limit: f64,
}

impl Error {
    fn new(code: u32, field: u32, limit: f64) -> Self {
        Self { code, field, limit }
    }
}

#[derive(Default)]
pub struct Mesh {
    pub positions: Vec<f32>,
    pub indices: Vec<u32>,
    pub uv: Vec<f32>,
    pub colors: Vec<f32>,
    pub surface: Vec<i32>,
    pub sharp: Vec<u32>,
    pub guides: Vec<f32>,
}

pub fn generate(settings: &Settings) -> Result<Mesh, Error> {
    geometry::generate(settings)
}

#[repr(C)]
pub struct View {
    pub vertex_count: u32,
    pub triangle_count: u32,
    pub sharp_count: u32,
    pub guide_count: u32,
    pub positions: *const f32,
    pub indices: *const u32,
    pub uv: *const f32,
    pub colors: *const f32,
    pub surface: *const i32,
    pub sharp: *const u32,
    pub guides: *const f32,
}

#[no_mangle]
pub extern "C" fn rf_abi_version() -> u32 {
    1
}

#[no_mangle]
pub extern "C" fn rf_abi_sizes() -> u32 {
    ((std::mem::size_of::<Error>() as u32) << 16) | std::mem::size_of::<View>() as u32
}

/// # Safety
/// The caller supplies a readable input span and separate writable handle and error slots.
#[no_mangle]
pub unsafe extern "C" fn rf_generate(
    json: *const u8,
    len: u32,
    handle: *mut *mut c_void,
    error: *mut Error,
) -> u32 {
    if handle.is_null() || error.is_null() {
        return 1;
    }
    ptr::write(handle, ptr::null_mut());
    ptr::write(error, Error::default());
    let generated = catch_unwind(AssertUnwindSafe(|| {
        if json.is_null() || len == 0 || len > 16_384 {
            return Err(Error::new(1, 0, 0.0));
        }
        let bytes = slice::from_raw_parts(json, len as usize);
        let settings: Settings =
            serde_json::from_slice(bytes).map_err(|_| Error::new(1, 0, 0.0))?;
        generate(&settings)
    }));
    match generated {
        Ok(Ok(mesh)) => {
            ptr::write(handle, Box::into_raw(Box::new(mesh)).cast());
            0
        }
        outcome => {
            let failure = match outcome {
                Ok(Err(err)) => err,
                _ => Error::new(4, 0, 0.0),
            };
            ptr::write(error, failure);
            failure.code
        }
    }
}

/// # Safety
/// The caller supplies a readable input span and a separate writable handle slot.
#[no_mangle]
pub unsafe extern "C" fn rf_corrosion_cavity_v2(
    input: *const corrosion::Cavity,
    handle: *mut *mut c_void,
) -> u32 {
    if input.is_null() || handle.is_null() {
        return 1;
    }
    ptr::write(handle, ptr::null_mut());
    match catch_unwind(AssertUnwindSafe(|| corrosion::extract(&*input))) {
        Ok(Ok(mesh)) => {
            ptr::write(handle, Box::into_raw(Box::new(mesh)).cast());
            0
        }
        Ok(Err(())) => 1,
        Err(_) => 4,
    }
}

/// # Safety
/// Input and output are non-overlapping, valid spans owned by the caller.
#[no_mangle]
pub unsafe extern "C" fn rf_shell_v1(input: *const u8, length: u32, out: *mut *mut c_void) -> u32 {
    if input.is_null() || out.is_null() || length == 0 || length > 32 * 1024 * 1024 {
        return 1;
    }
    ptr::write(out, ptr::null_mut());
    let result = catch_unwind(AssertUnwindSafe(|| {
        let input = serde_json::from_slice(slice::from_raw_parts(input, length as usize)).map_err(|_| ())?;
        shell::build(input)
    }));
    match result {
        Ok(Ok(mesh)) => {
            ptr::write(out, Box::into_raw(Box::new(mesh)).cast());
            0
        }
        Ok(Err(())) => 1,
        Err(_) => 4,
    }
}

/// # Safety
/// Input and output are non-overlapping, valid spans owned by the caller.
#[no_mangle]
pub unsafe extern "C" fn rf_solid_v1(input: *const u8, length: u32, out: *mut *mut c_void) -> u32 {
    if input.is_null() || out.is_null() || length == 0 || length > 64 * 1024 * 1024 {
        return 1;
    }
    ptr::write(out, ptr::null_mut());
    match catch_unwind(AssertUnwindSafe(|| {
        let input = serde_json::from_slice(slice::from_raw_parts(input, length as usize)).map_err(|_| ())?;
        solid::build(input)
    })) {
        Ok(Ok(mesh)) => { ptr::write(out, Box::into_raw(Box::new(mesh)).cast()); 0 }
        Ok(Err(())) => 1,
        Err(_) => 4,
    }
}

/// # Safety
/// The handle is live and was created by this library. The caller owns the writable view.
#[no_mangle]
pub unsafe extern "C" fn rf_view(handle: *const c_void, out: *mut View) -> u32 {
    if handle.is_null() || out.is_null() {
        return 1;
    }
    let mesh = &*handle.cast::<Mesh>();
    ptr::write(
        out,
        View {
            vertex_count: (mesh.positions.len() / 3) as u32,
            triangle_count: (mesh.indices.len() / 3) as u32,
            sharp_count: (mesh.sharp.len() / 2) as u32,
            guide_count: (mesh.guides.len() / 6) as u32,
            positions: mesh.positions.as_ptr(),
            indices: mesh.indices.as_ptr(),
            uv: mesh.uv.as_ptr(),
            colors: mesh.colors.as_ptr(),
            surface: mesh.surface.as_ptr(),
            sharp: mesh.sharp.as_ptr(),
            guides: mesh.guides.as_ptr(),
        },
    );
    0
}

/// # Safety
/// A non-null handle was created by this library and has not already been freed.
#[no_mangle]
pub unsafe extern "C" fn rf_free(handle: *mut c_void) {
    if !handle.is_null() {
        drop(Box::from_raw(handle.cast::<Mesh>()));
    }
}
