mod device;
#[cfg(desktop)]
mod hosts;
#[cfg(desktop)]
mod ros;
#[cfg(desktop)]
mod vnc;
#[cfg(desktop)]
use tauri::Manager;

#[tauri::command]
fn mobile_host() -> bool {
    cfg!(mobile)
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let builder = tauri::Builder::default()
        .plugin(tauri_plugin_blec::init())
        .manage(device::Devices::default())
        .plugin(tauri_plugin_shell::init());
    #[cfg(desktop)]
    let builder = builder
        .manage(ros::Ros::default())
        .manage(hosts::Hosts::default())
        .on_window_event(|window, event| {
            if matches!(event, tauri::WindowEvent::Destroyed) {
                if window.label() == "main" {
                    hosts::close_all(window.app_handle());
                } else {
                    device::stop(&window.state::<device::Devices>(), window.label());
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
            mobile_host,
            device::device_start,
            device::device_sample,
            device::device_publish,
            device::device_stop,
            vnc::local_vnc
        ]);
    #[cfg(mobile)]
    let builder = builder.invoke_handler(tauri::generate_handler![
        mobile_host,
        device::device_start,
        device::device_sample,
        device::device_publish,
        device::device_stop
    ]);
    builder
        .build(tauri::generate_context!())
        .expect("error while building Virtual Lobby")
        .run(|_app, _event| {
            #[cfg(desktop)]
            if let tauri::RunEvent::Exit = _event {
                ros::stop_all(&_app.state::<ros::Ros>());
            }
        });
}
