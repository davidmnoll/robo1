# Mobile ROS station hosts

Sign in, edit a remote station you own or can edit, and choose **Start hosting**. The mobile app opens one foreground ROS host. Keep the host view open while riders visit. **End hosting** returns to the dashboard. Dev builds include the environment picker. Hosting and rider access use the same station permissions as the desktop client.

## Guided camera

Open a remote station you can edit in the phone browser or updated mobile app. Choose **Host guided camera** and allow camera access. The live preview is shared through the station feed with authorized viewers. A private station limits who can see it. Keep the phone view open.

On the computer, enter that station through your car and open its room. On the phone, choose the signed-in rider under **Receive cues from**. Hold W/S to suggest walking forward or back, A/D to suggest turning, or I/J/K/L to aim the camera. The room also supports buttons and a standard gamepad. The phone holder decides whether to follow each cue. Select **Nobody** to clear cues while continuing video, or **Stop sharing** to end both. The phone stops sharing when its page goes into the background.

This mode uses foreground camera permission. Video travels through the station's on-demand WebRTC relay. Location and notifications are unnecessary for manual cues. For automatic floor mapping, allow device orientation access and point the rear camera straight down over a textured floor. The selected rider can click the video to place a waypoint once the minimap appears.

## Connect a device

- **Shared Wi-Fi or hotspot** — Join the phone and device to the same network, or turn on Personal Hotspot / Mobile Hotspot in phone settings and join it from the device. Choose the same ROS domain and topic on both endpoints. Tap **Start device node**. The embedded ROS 2 participant publishes and subscribes to `std_msgs/msg/String`. The default is domain 0 and topic `/robo1/device`. Discovery requires network interfaces that pass DDS multicast and allow peer traffic. Internet access is separately required for hosting on the gateway.
- **Bluetooth LE** — Start the device node, open **Bluetooth sensor**, scan, select a peripheral, and connect. Pick a notification or indication characteristic and tap **Read notifications**. The node publishes each GATT payload as a JSON string with its characteristic UUID and byte array. Device-specific units and decoding belong to the sensor integration. The desktop host supports this same flow.
- **Existing ROS systems** — Use the rosbridge URL in the editor to discover other message types, subscribe, and inspect a sample. Full desktop ROS launch remains available on desktop. Local HTTP and WebSocket support from a WebView varies with platform transport policy. A TLS-enabled rosbridge endpoint avoids this constraint.
- **Share with riders** — Select **Share selected topic with station**. Riders see the latest sample through the existing station connection. Device-node data stays on the ROS domain until sharing is enabled. The domain itself is accessible to its network peers.

## Headless devices

Download a binary from the **Device CLI** workflow artifacts or run `cargo install --locked --path device-cli`. The binary includes its ROS 2 client. On the same LAN as the phone, with the device node already listening:

```sh
printf '%s\n' '{"temperature_c":22.4}' | robo1-device publish --domain 0
robo1-device listen --domain 0 --topic /robo1/device
```

To host a station directly, supply the remote station key in the `ROBO1_STATION_KEY` environment variable. Pipe newline-delimited readings into the command. Each rider gets the last reading on arrival and subsequent updates. End-of-input preserves the last sample until you stop the host with Ctrl-C. A second host attempting to use an occupied station receives an error.

```sh
your-sensor-command | robo1-device host --server https://dev.robo1.app --name Temperature
```

The input limit is 8192 bytes per line. Each station has one active host. To forward an existing string topic from a headless machine, pipe `robo1-device listen` into `robo1-device host`.

## Build and install

The project follows fos-mono's Tauri mobile pattern and generates platform projects before building. From `virtual-lobby`, run `npm ci`, then `python3 scripts/mobile-init.py android` or `python3 scripts/mobile-init.py ios`. Use the Tauri Android SDK/NDK toolchain or Xcode with CocoaPods. [Reference project](https://github.com/fosforescent/fos-mono/tree/eee153e/desktop)

- **Android** — `npm run tauri -- android build --debug --target aarch64 --apk --config src-tauri/tauri.mobile-dev.conf.json`. Install the debug APK on an ARM64 phone. The generated app requests the nearby-device permissions used by the BLE adapter and holds a Wi-Fi multicast lock while in the foreground.
- **iOS simulator** — The **Mobile station hosts** workflow builds an unsigned arm64 simulator app. Unzip it and install it with `xcrun simctl install booted "Robo1.app"`.
- **iPhone** — Configure your Apple development team, a signing certificate, and a provisioning profile for the app identifier. Set STATION_IOS_MULTICAST=1 during project generation to request the multicast entitlement for ROS discovery. Apple must authorize that entitlement for physical devices. Run the generated project on the phone from Xcode after provisioning. [Apple multicast entitlement](https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.developer.networking.multicast)

## Store beta builds

Both store identifiers are `app.robo1.app`. The **Store beta bundles** workflow builds an ARM64 Android release bundle and a physical iPhone archive against the dev gateway. Its initial iOS beta omits multicast and the embedded DDS node. Connecting to a rosbridge URL remains available. Set `STATION_IOS_MULTICAST=1` when generating an entitled iOS project after Apple approval.

For Play upload signing, configure repository secrets `ANDROID_KEYSTORE_BASE64` (base64 of the upload keystore), `ANDROID_KEY_ALIAS`, and `ANDROID_KEY_PASSWORD` (same password for key and store). Back up the keystore and password in your credential manager. Upload the signed AAB in Play Console under Internal testing. Without signing the artifact is explicitly named `Robo1-unsigned.aab`.

For Apple cloud signing, configure `APPLE_TEAM_ID`, `APPLE_API_ISSUER`, `APPLE_API_KEY_ID`, and `APPLE_API_KEY_BASE64` (base64 of the App Store Connect .p8). The team must authorize the key to sign and distribute this app. With the secrets configured, CI exports an IPA. Manual dispatch with `upload_testflight` uploads it. Without credentials CI exports an unsigned device archive.

For indoor walking tasks using printed markers, see [Walking to a station landmark](waypoint-goals.md).
