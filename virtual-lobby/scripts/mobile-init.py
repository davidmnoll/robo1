"""Generate the Tauri mobile project and apply reproducible platform settings."""
import os
import plistlib
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
platform = sys.argv[1]
if platform not in ("ios", "android"):
    sys.exit("Use ios or android.")
subprocess.run(["npm","run","tauri","--",platform,"init","--ci"],cwd=root,check=True)
gen = root / "src-tauri/gen"
if platform == "ios":
    project = gen/"apple/project.yml"
    source = project.read_text()
    if "sdk: CoreBluetooth.framework" not in source:
        anchor = "      - sdk: UIKit.framework"
        if anchor not in source:
            sys.exit("Generated Xcode project is missing its SDK dependencies.")
        project.write_text(source.replace(anchor, anchor+"\n      - sdk: CoreBluetooth.framework",1))
        subprocess.run(["xcodegen","generate"],cwd=project.parent,check=True)
    info, = (gen/"apple").glob("*_iOS/Info.plist")
    props = plistlib.loads(info.read_bytes())
    props.update(plistlib.loads((root/"src-tauri/Info.ios.plist").read_bytes()))
    info.write_bytes(plistlib.dumps(props))
    path, = (gen/"apple").glob("*/*.entitlements")
    with path.open("rb") as f:
        props = plistlib.load(f)
    if os.environ.get("STATION_IOS_MULTICAST", "0") == "1":
        props["com.apple.developer.networking.multicast"] = True
    else:
        props.pop("com.apple.developer.networking.multicast", None)
    path.write_bytes(plistlib.dumps(props))
else:
    src = gen/"android/app/src/main"
    path = src/"AndroidManifest.xml"
    manifest = path.read_text()
    permission = '<uses-permission android:name="android.permission.CHANGE_WIFI_MULTICAST_STATE" />'
    if permission not in manifest:
        path.write_text(manifest.replace("<application",permission+"\n    <application",1))
    path, = src.rglob("MainActivity.kt")
    source = path.read_text()
    if "stationMulticast" not in source:
        start = source.index("TauriActivity()") + len("TauriActivity()")
        body = source[start:].strip()
        extra = """
    private var stationMulticast: android.net.wifi.WifiManager.MulticastLock? = null
    override fun onResume() {
        super.onResume()
        val wifi = applicationContext.getSystemService(WIFI_SERVICE) as? android.net.wifi.WifiManager
        stationMulticast = wifi?.createMulticastLock("robo1-station")?.apply { acquire() }
    }
    override fun onPause() {
        stationMulticast?.release()
        stationMulticast = null
        super.onPause()
    }
"""
        path.write_text(source[:start]+" {\n"+extra+(body[1:] if body.startswith("{") else "}\n"))
