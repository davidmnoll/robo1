use serde::Serialize;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    env, fs, io,
    net::TcpListener,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Mutex,
};
use tauri::{AppHandle, Manager, State};

const PIXI_VERSION: &str = "v0.86.0";
type Result<T> = std::result::Result<T, String>;

struct Runtime {
    child: Child,
    port: u16,
}
#[derive(Default)]
pub struct Ros(Mutex<HashMap<String, Runtime>>);

#[derive(Serialize)]
pub struct Status {
    port: Option<u16>,
    installed: bool,
}

fn directory(app: &AppHandle) -> Result<PathBuf> {
    app.path()
        .app_local_data_dir()
        .map(|dir| dir.join("native-ros"))
        .map_err(|e| e.to_string())
}

fn target() -> Result<(&'static str, &'static str, &'static str)> {
    match (env::consts::OS, env::consts::ARCH) {
        ("macos", "aarch64") => Ok((
            "osx-arm64",
            "pixi-aarch64-apple-darwin.tar.gz",
            "ea7b162dc8be92d8d7aa104cf8e4a8f53864535dc4c06f9c00d8ae302012414f",
        )),
        ("macos", "x86_64") => Ok((
            "osx-64",
            "pixi-x86_64-apple-darwin.tar.gz",
            "0783094b1e62459077cc4734f967a1e78c6a9bb9591662d92b32d66b889f1bc6",
        )),
        ("linux", "aarch64") => Ok((
            "linux-aarch64",
            "pixi-aarch64-unknown-linux-musl.tar.gz",
            "48e8d872a91128a0340cab0a3daa0318fc725196a243b1405ce1c3be77b49325",
        )),
        ("linux", "x86_64") => Ok((
            "linux-64",
            "pixi-x86_64-unknown-linux-musl.tar.gz",
            "2cc953162d7e5d2023d2063743c7c7a1a1f3230d603e25203943246309803479",
        )),
        ("windows", "x86_64") => Ok((
            "win-64",
            "pixi-x86_64-pc-windows-msvc.zip",
            "55da369cbc62518294ac73b182edf7f80ac55d9742e87a90ea6166572d61770c",
        )),
        _ => Err("Use an existing rosbridge endpoint on this platform.".into()),
    }
}
fn pixi(dir: &Path) -> PathBuf {
    dir.join(if cfg!(windows) { "pixi.exe" } else { "pixi" })
}
fn checked(cmd: &mut Command) -> Result<()> {
    let output = cmd.output().map_err(|e| e.to_string())?;
    if output.status.success() {
        return Ok(());
    }
    Err(String::from_utf8_lossy(&output.stderr)
        .chars()
        .rev()
        .take(2000)
        .collect::<String>()
        .chars()
        .rev()
        .collect())
}

fn system_ros() -> Option<Command> {
    if Command::new("ros2")
        .args(["pkg", "prefix", "rosbridge_server"])
        .output()
        .is_ok_and(|v| v.status.success())
    {
        return Some(Command::new("ros2"));
    }
    #[cfg(unix)]
    for distro in ["jazzy", "humble", "rolling"] {
        let setup = format!("/opt/ros/{distro}/setup.bash");
        if Path::new(&format!(
            "/opt/ros/{distro}/share/rosbridge_server/package.xml"
        ))
        .exists()
        {
            let mut cmd = Command::new("/bin/bash");
            cmd.args([
                "-c",
                "source \"$1\" && shift && exec ros2 \"$@\"",
                "ros",
                &setup,
            ]);
            return Some(cmd);
        }
    }
    None
}

fn install(dir: &Path) -> Result<()> {
    let (platform, asset, digest) = target()?;
    fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    if !pixi(dir).is_file() {
        let archive = dir.join(asset);
        let url =
            format!("https://github.com/prefix-dev/pixi/releases/download/{PIXI_VERSION}/{asset}");
        checked(
            Command::new("curl")
                .args([
                    "--fail",
                    "--location",
                    "--silent",
                    "--show-error",
                    "--retry",
                    "2",
                    "--proto",
                    "=https",
                    "-o",
                ])
                .arg(&archive)
                .arg(url),
        )?;
        let mut hash = Sha256::new();
        io::copy(
            &mut fs::File::open(&archive).map_err(|e| e.to_string())?,
            &mut hash,
        )
        .map_err(|e| e.to_string())?;
        if format!("{:x}", hash.finalize()) != digest {
            return Err("ROS installer checksum mismatch".into());
        }
        checked(
            Command::new("tar")
                .arg("-xf")
                .arg(&archive)
                .arg("-C")
                .arg(dir),
        )?;
        let _ = fs::remove_file(archive);
    }
    let platform_spec = if cfg!(target_os = "macos") {
        format!(r#"{{name="native",subdir="{platform}",macos="14"}}"#)
    } else {
        format!(r#""{platform}""#)
    };
    let manifest=format!("[workspace]\nname='virtual-lobby-ros'\nplatforms=[{platform_spec}]\nchannels=['https://conda.anaconda.org/robostack-jazzy','conda-forge']\n[dependencies]\nros-jazzy-rosbridge-suite='*'\nros-jazzy-ros2launch='*'\nros-jazzy-ros2cli='*'\nros-jazzy-ros2topic='*'\n");
    fs::write(dir.join("pixi.toml"), manifest).map_err(|e| e.to_string())?;
    checked(Command::new(pixi(dir)).current_dir(dir).arg("install"))?;
    fs::write(dir.join("ready-v1"), b"").map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn ros_status(
    app: AppHandle,
    window: tauri::WebviewWindow,
    state: State<'_, Ros>,
) -> Result<Status> {
    let mut guard = state.0.lock().map_err(|_| "ROS runtime unavailable")?;
    if let Some(r) = guard.get_mut(window.label()) {
        if r.child.try_wait().map_err(|e| e.to_string())?.is_some() {
            guard.remove(window.label());
        }
    }
    Ok(Status {
        port: guard.get(window.label()).map(|r| r.port),
        installed: directory(&app)?.join("ready-v1").exists(),
    })
}

#[tauri::command]
pub async fn start_ros(app: AppHandle, window: tauri::WebviewWindow, domain: u8) -> Result<u16> {
    if domain > 101 {
        return Err("Choose a ROS domain from 0 to 101.".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let state = app.state::<Ros>();
        let mut guard = state.0.lock().map_err(|_| "ROS runtime unavailable")?;
        if let Some(r) = guard.get_mut(window.label()) {
            if r.child.try_wait().map_err(|e| e.to_string())?.is_none() {
                return Ok(r.port);
            }
        }
        let dir = directory(&app)?;
        fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
        let mut cmd = if let Some(cmd) = system_ros() {
            cmd
        } else {
            if !dir.join("ready-v1").exists() {
                install(&dir)?
            }
            let mut cmd = Command::new(pixi(&dir));
            cmd.current_dir(&dir).args(["run", "--locked", "ros2"]);
            cmd
        };
        let port = TcpListener::bind(("127.0.0.1", 0))
            .and_then(|s| s.local_addr())
            .map_err(|e| e.to_string())?
            .port();
        let log = fs::File::create(dir.join(format!("rosbridge-{}.log", window.label())))
            .map_err(|e| e.to_string())?;
        cmd.args([
            "launch",
            "rosbridge_server",
            "rosbridge_websocket_launch.xml",
            "address:=127.0.0.1",
            &format!("port:={port}"),
        ])
        .env("ROS_DOMAIN_ID", domain.to_string())
        .env("ROS_LOCALHOST_ONLY", "1")
        .stdin(Stdio::null())
        .stdout(log.try_clone().map_err(|e| e.to_string())?)
        .stderr(log);
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            cmd.process_group(0);
        }
        let child = cmd.spawn().map_err(|e| e.to_string())?;
        guard.insert(window.label().into(), Runtime { child, port });
        Ok(port)
    })
    .await
    .map_err(|e| e.to_string())?
}
pub fn stop(state: &Ros, label: &str) -> Result<()> {
    if let Some(mut r) = state
        .0
        .lock()
        .map_err(|_| "ROS runtime unavailable")?
        .remove(label)
    {
        if r.child.try_wait().map_err(|e| e.to_string())?.is_none() {
            #[cfg(unix)]
            unsafe {
                libc::kill(-(r.child.id() as i32), libc::SIGINT);
            }
            #[cfg(windows)]
            {
                let _ = Command::new("taskkill")
                    .args(["/T", "/F", "/PID", &r.child.id().to_string()])
                    .status();
            }
            for _ in 0..30 {
                if r.child.try_wait().map_err(|e| e.to_string())?.is_some() {
                    return Ok(());
                }
                std::thread::sleep(std::time::Duration::from_millis(100));
            }
            #[cfg(unix)]
            unsafe {
                libc::kill(-(r.child.id() as i32), libc::SIGKILL);
            }
            let _ = r.child.wait();
        }
    }
    Ok(())
}
#[tauri::command]
pub async fn stop_ros(app: AppHandle, window: tauri::WebviewWindow) -> Result<()> {
    tauri::async_runtime::spawn_blocking(move || stop(&app.state::<Ros>(), window.label()))
        .await
        .map_err(|e| e.to_string())?
}

pub fn stop_all(state: &Ros) {
    let labels: Vec<String> = state.0.lock().unwrap().keys().cloned().collect();
    for label in labels {
        let _ = stop(state, &label);
    }
}
