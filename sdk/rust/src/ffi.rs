//! C ABI. Caller owns pointer lifetime and must not free handles during a call.
use crate::{Client, Error};
use serde_json::{json, Value};
use std::ffi::{c_char, CStr, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::ptr;

unsafe fn string<'a>(value: *const c_char) -> Result<&'a str, Error> {
    if value.is_null() {
        return Err(Error::new("INVALID_ARGUMENT", "null string"));
    }
    CStr::from_ptr(value).to_str().map_err(|_| Error::new("INVALID_ARGUMENT", "UTF-8 required"))
}

/// # Safety
/// Arguments must be valid NUL-terminated UTF-8 strings for the call duration.
#[no_mangle]
pub unsafe extern "C" fn aios_client_new(endpoint: *const c_char, token: *const c_char) -> *mut Client {
    catch_unwind(AssertUnwindSafe(|| {
        let client = Client::new(string(endpoint)?, string(token)?)?;
        Ok::<_, Error>(Box::into_raw(Box::new(client)))
    })).ok().and_then(Result::ok).unwrap_or(ptr::null_mut())
}

/// # Safety
/// handle must be null or an owned handle returned by aios_client_new, freed exactly once.
#[no_mangle]
pub unsafe extern "C" fn aios_client_free(handle: *mut Client) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}

/// Returns 0 for success, 1 for a structured SDK/platform error, -1 for invalid output/panic.
/// # Safety
/// handle must be live; strings must be NUL-terminated; out_json must point to writable storage.
/// Free the returned string with aios_string_free, including on return code 1.
#[no_mangle]
pub unsafe extern "C" fn aios_rpc(
    handle: *const Client, method: *const c_char, params_json: *const c_char,
    out_json: *mut *mut c_char,
) -> i32 {
    if out_json.is_null() {
        return -1;
    }
    *out_json = ptr::null_mut();
    catch_unwind(AssertUnwindSafe(|| {
        let result = (|| {
            let client = handle.as_ref().ok_or_else(|| Error::new("INVALID_ARGUMENT", "null client"))?;
            let params: Value = serde_json::from_str(string(params_json)?)
                .map_err(|_| Error::new("INVALID_ARGUMENT", "invalid params JSON"))?;
            client.call(string(method)?, params)
        })();
        let (status, envelope) = match result {
            Ok(value) => (0, json!({"api_version": "1", "result": value})),
            Err(error) => (1, json!({"api_version": "1", "error": error})),
        };
        // JSON encoding escapes interior NUL characters.
        match CString::new(envelope.to_string()) {
            Ok(value) => { *out_json = value.into_raw(); status },
            Err(_) => -1,
        }
    })).unwrap_or(-1)
}

/// # Safety
/// value must be null or an unfreed string returned by aios_rpc.
#[no_mangle]
pub unsafe extern "C" fn aios_string_free(value: *mut c_char) {
    if !value.is_null() {
        drop(CString::from_raw(value));
    }
}

#[no_mangle]
pub extern "C" fn aios_abi_version() -> u32 { 1 }
