use super::return_at_drop;
use std::cell::Cell;
use tauri::{PhysicalPosition, WebviewWindow};
use windows::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, POINT, RECT, TRUE, WPARAM},
    Graphics::Dwm::{DwmSetWindowAttribute, DWMWA_TRANSITIONS_FORCEDISABLED},
    UI::{
        Shell::{DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass},
        WindowsAndMessaging::{
            GetCursorPos, GetWindowRect, SetWindowPos, HWND_TOPMOST, SWP_NOACTIVATE, SWP_NOMOVE,
            SWP_NOSIZE, WM_EXITSIZEMOVE, WM_MOVING, WM_NCDESTROY,
        },
    },
};

pub(super) async fn on_window_thread<T: Send + 'static>(
    window: &WebviewWindow,
    task: impl FnOnce() -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    let (send, receive) = tokio::sync::oneshot::channel();
    window
        .run_on_main_thread(move || {
            let _ = send.send(task());
        })
        .map_err(|error| error.to_string())?;
    receive.await.map_err(|error| error.to_string())?
}

struct MoveTracking {
    window: WebviewWindow,
    start: Cell<Option<PhysicalPosition<i32>>>,
}

pub(super) fn configure(window: WebviewWindow) -> Result<(), String> {
    let handle = window.hwnd().map_err(|error| error.to_string())?;
    let disabled = TRUE;
    let tracking = Box::into_raw(Box::new(MoveTracking {
        window,
        start: Cell::new(None),
    }));
    // This runs on the window thread. The subclass owns `tracking` until WM_NCDESTROY.
    unsafe {
        let _ = DwmSetWindowAttribute(
            handle,
            DWMWA_TRANSITIONS_FORCEDISABLED,
            (&raw const disabled).cast(),
            std::mem::size_of_val(&disabled) as u32,
        );
        if !SetWindowSubclass(handle, Some(track_move), 1, tracking as usize).as_bool() {
            drop(Box::from_raw(tracking));
            return Err("Failed to track native dragging for the task float".into());
        }
    }
    Ok(())
}

pub(super) fn raise(window: &WebviewWindow) -> Result<(), String> {
    let handle = window.hwnd().map_err(|error| error.to_string())?;
    // Raise the visible window without taking focus from the client during the handoff.
    unsafe {
        SetWindowPos(
            handle,
            Some(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE,
        )
    }
    .map_err(|error| error.to_string())
}

unsafe extern "system" fn track_move(
    handle: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
    subclass: usize,
    data: usize,
) -> LRESULT {
    let tracking = data as *mut MoveTracking;
    // The callback and destruction are serialized on the window thread.
    unsafe {
        match message {
            WM_MOVING if (*tracking).start.get().is_none() => {
                let mut bounds = RECT::default();
                if GetWindowRect(handle, &mut bounds).is_ok() {
                    (*tracking)
                        .start
                        .set(Some(PhysicalPosition::new(bounds.left, bounds.top)));
                }
            }
            WM_EXITSIZEMOVE => {
                if let Some(start) = (*tracking).start.take() {
                    let mut cursor = POINT::default();
                    if GetCursorPos(&mut cursor).is_ok() {
                        let window = (*tracking).window.clone();
                        let cursor =
                            PhysicalPosition::new(f64::from(cursor.x), f64::from(cursor.y));
                        // Get the final bounds after the move loop, and skip cancelled moves and resizes.
                        tauri::async_runtime::spawn(async move {
                            if window
                                .outer_position()
                                .is_ok_and(|position| position != start)
                            {
                                if let Ok(position) = window.inner_position() {
                                    let _ = return_at_drop(&window, cursor, position.cast());
                                }
                            }
                        });
                    }
                }
            }
            WM_NCDESTROY => {
                let _ = RemoveWindowSubclass(handle, Some(track_move), subclass);
                drop(Box::from_raw(tracking));
            }
            _ => {}
        }
        DefSubclassProc(handle, message, wparam, lparam)
    }
}
