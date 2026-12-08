use serde::Serialize;
use std::{collections::HashMap, sync::Mutex};
use tauri::{AppHandle, Manager, State, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

#[derive(Serialize, Clone)]
pub struct Session {
    token: String,
    station: u32,
    activity: String,
}

#[derive(Default)]
pub struct Hosts(Mutex<HashMap<String, Session>>);

fn main_only(window: &WebviewWindow) -> Result<(), String> {
    if window.label() == "main" {
        Ok(())
    } else {
        Err("Use the station editor.".into())
    }
}

#[tauri::command]
pub async fn open_host(
    app: AppHandle,
    window: WebviewWindow,
    state: State<'_, Hosts>,
    station: u32,
    name: String,
    activity: String,
    token: String,
) -> Result<(), String> {
    main_only(&window)?;
    if station == 0
        || token.is_empty()
        || !matches!(activity.as_str(), "raycast" | "dom" | "ros" | "screen")
    {
        return Err("Invalid station or activity.".into());
    }
    let label = format!("host-{station}");
    if let Some(existing) = app.get_webview_window(&label) {
        let _ = existing.unminimize();
        return existing.set_focus().map_err(|e| e.to_string());
    }
    {
        let mut sessions = state.0.lock().unwrap();
        if sessions.contains_key(&label) {
            return Err("This host window is opening.".into());
        }
        sessions.insert(
            label.clone(),
            Session {
                token,
                station,
                activity,
            },
        );
    }
    let result = WebviewWindowBuilder::new(&app, &label, WebviewUrl::App("host/index.html".into()))
        .title(format!("{name} — Station host"))
        .inner_size(1120., 760.)
        .build();
    if let Err(e) = result {
        state.0.lock().unwrap().remove(&label);
        return Err(e.to_string());
    }
    Ok(())
}

#[tauri::command]
pub fn host_session(window: WebviewWindow, state: State<'_, Hosts>) -> Result<Session, String> {
    state
        .0
        .lock()
        .unwrap()
        .get(window.label())
        .cloned()
        .ok_or("Host session ended.".into())
}

#[tauri::command]
pub fn host_stations(window: WebviewWindow, state: State<'_, Hosts>) -> Result<Vec<u32>, String> {
    main_only(&window)?;
    Ok(state
        .0
        .lock()
        .unwrap()
        .values()
        .map(|s| s.station)
        .collect())
}

pub fn close_all(app: &AppHandle) {
    for (label, window) in app.webview_windows() {
        if label.starts_with("host-") {
            let _ = window.destroy();
        }
    }
}

#[tauri::command]
pub async fn close_hosts(app: AppHandle, window: WebviewWindow) -> Result<(), String> {
    main_only(&window)?;
    close_all(&app);
    Ok(())
}

#[tauri::command]
pub async fn close_host(window: WebviewWindow) -> Result<(), String> {
    if !window.label().starts_with("host-") {
        return Err("Open a host window.".into());
    }
    window.destroy().map_err(|e| e.to_string())
}

pub fn forget(app: &AppHandle, label: &str) {
    app.state::<Hosts>().0.lock().unwrap().remove(label);
}
