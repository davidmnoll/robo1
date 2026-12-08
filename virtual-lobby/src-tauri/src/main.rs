// Prevents additional console window on Windows in release, DO NOT REMOVE!!
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod hosts;
mod ros;
mod vnc;
use tauri::Manager;

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .manage(ros::Ros::default())
        .manage(hosts::Hosts::default())
        .on_window_event(|window, event| {
            if matches!(event, tauri::WindowEvent::Destroyed) {
                if window.label() == "main" {
                    hosts::close_all(window.app_handle());
                } else {
                    hosts::forget(window.app_handle(), window.label());
                    let app = window.app_handle().clone();
                    let label = window.label().to_owned();
                    tauri::async_runtime::spawn_blocking(move || {
                        ros::stop(&app.state::<ros::Ros>(), &label)
                    });
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            hosts::open_host,
            hosts::host_session,
            hosts::host_stations,
            hosts::close_hosts,
            hosts::close_host,
            ros::ros_status,
            ros::start_ros,
            ros::stop_ros,
            vnc::local_vnc
        ])
        .build(tauri::generate_context!())
        .expect("error while building Virtual Lobby")
        .run(|app, event| {
            if let tauri::RunEvent::Exit = event {
                ros::stop_all(&app.state::<ros::Ros>());
            }
        });
}
