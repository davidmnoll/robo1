use clap::{Args, Parser, Subcommand};
use futures_util::{SinkExt, StreamExt};
use ros2_client::{
    Context, ContextOptions, MessageTypeName, Name, NodeName, NodeOptions, DEFAULT_PUBLISHER_QOS,
};
use serde_json::{json, Value};
use std::{collections::HashSet, error::Error, time::Duration};
use tokio_tungstenite::{
    connect_async,
    tungstenite::{client::IntoClientRequest, Message},
};
use tokio_util::codec::{FramedRead, LinesCodec};
type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Parser)]
#[command(about = "Connect device readings to a ROS 2 domain or a Robo1 station")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}
#[derive(Subcommand)]
enum Command {
    /// Publish each stdin line as std_msgs/msg/String.
    Publish(Domain),
    /// Print messages received from the local domain.
    Listen(Domain),
    /// Host a remote station displaying the latest stdin reading to its riders.
    Host {
        #[arg(long)]
        server: String,
        #[arg(long, default_value = "Device")]
        name: String,
    },
}
#[derive(Args)]
struct Domain {
    #[arg(long,env="ROS_DOMAIN_ID",default_value_t=0,value_parser=clap::value_parser!(u16).range(0..=101))]
    domain: u16,
    #[arg(long, default_value = "/robo1/device")]
    topic: String,
}
fn input() -> FramedRead<tokio::io::Stdin, LinesCodec> {
    FramedRead::new(tokio::io::stdin(), LinesCodec::new_with_max_length(8192))
}

async fn domain(options: Domain, listen: bool) -> Result<()> {
    if !options.topic.starts_with('/') {
        return Err("Use an absolute ROS topic.".into());
    }
    let (ns, base) = options.topic.rsplit_once('/').unwrap();
    let topic_name = Name::new(if ns.is_empty() { "/" } else { ns }, base)?;
    let context = Context::with_options(ContextOptions::new().domain_id(options.domain))?;
    let mut node = context.new_node(
        NodeName::new(
            "/robo1",
            &format!("device_{}", uuid::Uuid::new_v4().simple()),
        )?,
        NodeOptions::new(),
    )?;
    let topic = node.create_topic(
        &topic_name,
        MessageTypeName::new("std_msgs", "String"),
        &DEFAULT_PUBLISHER_QOS,
    )?;
    let spinner = node.spinner()?;
    let task = tokio::spawn(spinner.spin());
    if listen {
        let reader = node.create_subscription::<String>(&topic, None)?;
        let stream = reader.async_stream();
        futures_util::pin_mut!(stream);
        while let Some(value) = stream.next().await {
            println!("{}", value?.0);
        }
    } else {
        let writer = node.create_publisher::<String>(&topic, None)?;
        tokio::time::timeout(Duration::from_secs(30), writer.wait_for_subscription(&node))
            .await
            .map_err(|_| "No ROS subscriber discovered within 30 seconds.")?;
        let mut lines = input();
        while let Some(line) = lines.next().await {
            writer
                .async_publish(line?)
                .await
                .map_err(|e| format!("{e:?}"))?;
        }
        // Allow the reliable writer to flush before destroying its participant.
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
    task.abort();
    Ok(())
}

async fn host(server: &str, name: &str) -> Result<()> {
    let mut url = url::Url::parse(server)?;
    let scheme = match url.scheme() {
        "https" | "wss" => "wss",
        "http" | "ws" if matches!(url.host_str(), Some("127.0.0.1" | "localhost" | "[::1]")) => {
            "ws"
        }
        _ => return Err("Use HTTPS, or HTTP on loopback.".into()),
    };
    if !url.username().is_empty() || url.password().is_some() {
        return Err("Provide a gateway origin without credentials.".into());
    }
    url.set_scheme(scheme).map_err(|_| "Invalid gateway URL")?;
    url.set_path("/api/internal/ws/lobbies");
    url.set_query(None);
    url.set_fragment(None);
    let mut request = url.as_str().into_client_request()?;
    request.headers_mut().insert(
        "x-api-key",
        std::env::var("ROBO1_STATION_KEY")
            .map_err(|_| "Set ROBO1_STATION_KEY for this station.")?
            .parse()?,
    );
    let (mut socket, _) = connect_async(request).await?;
    socket
        .send(Message::text(
            json!({"type":"register_studio","presentation":"board"}).to_string(),
        ))
        .await?;
    let mut lines = input();
    let mut eof = false;
    let mut ready = false;
    let mut peers = HashSet::<String>::new();
    let mut latest = String::new();
    let mut revision = 0u64;
    loop {
        let recipients: Vec<String> = tokio::select! {
            message=socket.next()=>{match message{
                Some(Ok(Message::Text(text)))=>{
                    let data:Value=serde_json::from_str(&text)?;
                    match data["type"].as_str(){
                        Some("studio_ready")=>{eprintln!("Hosting station {}",data["lobby_id"]);ready=true;continue},
                        Some("studio_error")=>return Err(data["detail"].as_str().unwrap_or("Station refused hosting").to_owned().into()),
                        Some("table_event")=>{
                            let Some(id)=data["peer"].as_str()else{continue};
                            match data["event"].as_str(){Some("sync")=>{peers.insert(id.into());vec![id.into()]},Some("leave")=>{peers.remove(id);continue},_=>continue}
                        },
                        _=>continue
                    }
                },
                Some(Ok(Message::Close(_)))|None=>return Err("Gateway disconnected.".into()),
                Some(Err(e))=>return Err(e.into()),_=>continue
            }},
            line=lines.next(),if ready && !eof=>match line{Some(value)=>{latest=value?;revision+=1;peers.iter().cloned().collect()},None=>{eof=true;continue}}
        };
        for peer in recipients {
            let frame = json!({"type":"snapshot","revision":revision,"nodes":[{"id":"topic","kind":"heading","group":"header","text":name},{"id":"sample","kind":"text","group":"scores","text":latest}]});
            socket
                .send(Message::text(
                    json!({"type":"table_update","peer":peer,"frame":frame}).to_string(),
                ))
                .await?;
        }
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let command = Cli::parse().command;
    tokio::select! {result=async{match command{
        Command::Host{server,name}=>host(&server,&name).await,
        Command::Publish(args)=>domain(args,false).await,
        Command::Listen(args)=>domain(args,true).await,
    }}=>result, _=tokio::signal::ctrl_c()=>Ok(())}
}

#[cfg(test)]
mod tests {
    #[test]
    fn secure_gateway_has_a_tls_provider() {
        // The WebSocket connector calls this on its first wss connection.
        let _ = rustls::ClientConfig::builder();
    }
}
