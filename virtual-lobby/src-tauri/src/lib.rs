mod device;
#[cfg(desktop)]
mod hosts;
#[cfg(desktop)]
mod ros;
#[cfg(desktop)]
mod vnc;
use tauri::Manager;

#[tauri::command]
fn mobile_host() -> bool {
    cfg!(mobile)
}

#[derive(Default)]
struct Bluetooth(std::sync::Mutex<bool>);

#[tauri::command]
async fn enable_ble(app: tauri::AppHandle) -> Result<(), String> {
    // Android's JNI bridge needs the application Ready event. Other platforms
    // open the adapter on demand so Bluetooth availability never blocks launch.
    if cfg!(target_os = "android") {
        return Ok(());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let state = app.state::<Bluetooth>();
        let mut initialized = state.0.lock().map_err(|_| "Bluetooth is unavailable")?;
        if !*initialized {
            let plugin = tauri_plugin_blec::try_init().map_err(|e| e.to_string())?;
            app.plugin(plugin).map_err(|e| e.to_string())?;
            *initialized = true;
        }
        Ok(())
    })
    .await
    .map_err(|e| e.to_string())?
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let builder = tauri::Builder::default()
        .manage(Bluetooth::default())
        .manage(device::Devices::default())
        .plugin(tauri_plugin_shell::init());
    #[cfg(target_os = "android")]
    let builder = builder.plugin(tauri_plugin_blec::init());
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
            enable_ble,
            device::device_start,
            device::device_sample,
            device::device_publish,
            device::device_stop,
            vnc::local_vnc
        ]);
    #[cfg(mobile)]
    let builder = builder.invoke_handler(tauri::generate_handler![
        mobile_host,
        enable_ble,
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
