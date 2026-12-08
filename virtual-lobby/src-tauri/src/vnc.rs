// A single-use loopback adapter for local VNC servers which speak raw TCP.
use futures_util::{SinkExt, StreamExt};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    time::{timeout, Duration},
};
use tokio_tungstenite::tungstenite::{
    handshake::server::{ErrorResponse, Request, Response},
    Message,
};

#[tauri::command]
pub async fn local_vnc(port: u16) -> Result<String, String> {
    if !(5900..=5999).contains(&port) {
        return Err("Use a local VNC port from 5900 to 5999.".into());
    }
    let tcp = TcpStream::connect(("127.0.0.1", port)).await.map_err(|_| {
        "Could not reach the local VNC server. Enable screen sharing or start a VNC server."
    })?;
    let listener = TcpListener::bind(("127.0.0.1", 0))
        .await
        .map_err(|e| e.to_string())?;
    let path = format!("/{}", uuid::Uuid::new_v4());
    let url = format!(
        "ws://{}{}",
        listener.local_addr().map_err(|e| e.to_string())?,
        path
    );
    tokio::spawn(async move {
        let Ok(Ok((stream, _))) = timeout(Duration::from_secs(10), listener.accept()).await else {
            return;
        };
        let check = move |req: &Request, mut res: Response| {
            if req.uri().path() != path {
                let mut err = ErrorResponse::new(None);
                *err.status_mut() = tokio_tungstenite::tungstenite::http::StatusCode::FORBIDDEN;
                return Err(err);
            }
            if req
                .headers()
                .get("Sec-WebSocket-Protocol")
                .is_some_and(|v| v == "binary")
            {
                res.headers_mut()
                    .insert("Sec-WebSocket-Protocol", "binary".parse().unwrap());
            }
            Ok(res)
        };
        let Ok(Ok(ws)) = timeout(
            Duration::from_secs(10),
            tokio_tungstenite::accept_hdr_async(stream, check),
        )
        .await
        else {
            return;
        };
        let (mut sink, mut source) = ws.split();
        let (mut read, mut write) = tcp.into_split();
        let upload = async {
            while let Some(Ok(Message::Binary(bytes))) = source.next().await {
                if write.write_all(&bytes).await.is_err() {
                    break;
                }
            }
        };
        let download = async {
            let mut buf = [0; 32768];
            while let Ok(n) = read.read(&mut buf).await {
                if n == 0
                    || sink
                        .send(Message::Binary(buf[..n].to_vec().into()))
                        .await
                        .is_err()
                {
                    break;
                }
            }
        };
        tokio::select! {_=upload=>{},_=download=>{}}
    });
    Ok(url)
}
