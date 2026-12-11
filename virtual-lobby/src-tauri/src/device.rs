// One real DDS participant per host window, independent of desktop ROS installations.
use ros2_client::{
    Context, ContextOptions, MessageTypeName, Name, NodeName, NodeOptions, DEFAULT_PUBLISHER_QOS,
    DEFAULT_SUBSCRIPTION_QOS,
};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
};
use tauri::{State, WebviewWindow};
use tokio::sync::mpsc;

struct Device {
    publisher: mpsc::Sender<String>,
    sample: Arc<Mutex<Option<String>>>,
    worker: tauri::async_runtime::JoinHandle<()>,
}
impl Drop for Device {
    fn drop(&mut self) {
        self.worker.abort();
    }
}
#[derive(Default)]
pub struct Devices(Mutex<HashMap<String, Device>>);

pub fn stop(devices: &Devices, label: &str) {
    devices.0.lock().unwrap().remove(label);
}

#[tauri::command]
pub fn device_stop(window: WebviewWindow, devices: State<Devices>) {
    stop(&devices, window.label());
}

#[tauri::command]
pub fn device_sample(window: WebviewWindow, devices: State<Devices>) -> Option<String> {
    devices
        .0
        .lock()
        .unwrap()
        .get(window.label())
        .and_then(|d| d.sample.lock().unwrap().take())
}

#[tauri::command]
pub fn device_publish(
    window: WebviewWindow,
    devices: State<Devices>,
    data: String,
) -> Result<(), String> {
    if data.len() > 8192 {
        return Err("Reading exceeds 8192 bytes.".into());
    }
    let devices = devices.0.lock().unwrap();
    devices
        .get(window.label())
        .ok_or("Start the device node first.")?
        .publisher
        .try_send(data)
        .map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn device_start(
    window: WebviewWindow,
    devices: State<'_, Devices>,
    domain: u16,
    topic: String,
) -> Result<(), String> {
    let device = tauri::async_runtime::spawn_blocking(move || open(domain, &topic))
        .await
        .map_err(|e| e.to_string())??;
    devices
        .0
        .lock()
        .unwrap()
        .insert(window.label().into(), device);
    Ok(())
}

fn open(domain: u16, topic: &str) -> Result<Device, String> {
    if domain > 101 || !topic.starts_with('/') || topic.len() > 200 {
        return Err("Choose a domain from 0–101 and an absolute ROS topic.".into());
    }
    let (ns, base) = topic.rsplit_once('/').unwrap();
    let name =
        Name::new(if ns.is_empty() { "/" } else { ns }, base).map_err(|e| format!("{e:?}"))?;
    let context = Context::with_options(ContextOptions::new().domain_id(domain))
        .map_err(|e| e.to_string())?;
    let node_name = format!("station_{}", uuid::Uuid::new_v4().simple());
    let mut node = context
        .new_node(
            NodeName::new("/robo1", &node_name).unwrap(),
            NodeOptions::new(),
        )
        .map_err(|e| e.to_string())?;
    let topic = node
        .create_topic(
            &name,
            MessageTypeName::new("std_msgs", "String"),
            &DEFAULT_PUBLISHER_QOS,
        )
        .map_err(|e| e.to_string())?;
    let publisher = node
        .create_publisher::<String>(&topic, None)
        .map_err(|e| e.to_string())?;
    let subscription = node
        .create_subscription::<String>(&topic, Some(DEFAULT_SUBSCRIPTION_QOS.clone()))
        .map_err(|e| e.to_string())?;
    let spinner = node.spinner().map_err(|e| e.to_string())?;
    let (tx, mut rx) = mpsc::channel::<String>(16);
    let sample = Arc::new(Mutex::new(None));
    let latest = sample.clone();
    let worker = tauri::async_runtime::spawn(async move {
        use futures_util::{pin_mut, StreamExt};
        let incoming = subscription.async_stream();
        let spinning = spinner.spin();
        pin_mut!(incoming, spinning);
        loop {
            tokio::select! {
                _ = &mut spinning => break,
                value = rx.recv() => match value {Some(s)=>{if publisher.publish(s).is_err(){break}},None=>break},
                value = incoming.next() => match value {
                    Some(Ok((s,_))) if s.len()<=8192 => *latest.lock().unwrap()=Some(s),
                    Some(Ok(_))=>(), _=>break,
                }
            }
        }
        drop(node);
    });
    Ok(Device {
        publisher: tx,
        sample,
        worker,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn device_nodes_exchange_notifications_over_dds() {
        let sender = open(75, "/robo1/fixture").unwrap();
        let receiver = open(75, "/robo1/fixture").unwrap();
        tokio::time::timeout(std::time::Duration::from_secs(25), async {
            loop {
                sender
                    .publisher
                    .send("sensor reading".into())
                    .await
                    .unwrap();
                tokio::time::sleep(std::time::Duration::from_millis(250)).await;
                if receiver.sample.lock().unwrap().as_deref() == Some("sensor reading") {
                    break;
                }
            }
        })
        .await
        .unwrap();
    }
}
