// Prevents additional console window on Windows in release, DO NOT REMOVE!!
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod ros;
mod vnc;
use tauri::Manager;

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_shell::init())
        .manage(ros::Ros::default())
        .invoke_handler(tauri::generate_handler![
            ros::ros_status,
            ros::start_ros,
            ros::stop_ros,
            vnc::local_vnc
        ])
        .build(tauri::generate_context!())
        .expect("error while building Virtual Lobby")
        .run(|app, event| {
            if let tauri::RunEvent::Exit = event {
                let _ = ros::stop(&app.state::<ros::Ros>());
            }
        });
}
