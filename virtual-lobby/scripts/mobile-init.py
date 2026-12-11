"""Generate the Tauri mobile project and apply reproducible platform settings."""
import json
import os
import shutil
import tempfile
import xml.etree.ElementTree as ET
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
name = json.loads((root / "src-tauri/tauri.conf.json").read_text())["productName"]
with tempfile.TemporaryDirectory() as icons:
    subprocess.run(["npm", "run", "tauri", "--", "icon", "../web/public/robo1.svg",
                    "--ios-color", "#9ce8cc", "--output", icons], cwd=root, check=True)
    target = (gen / "apple/Assets.xcassets/AppIcon.appiconset" if platform == "ios"
              else gen / "android/app/src/main/res")
    shutil.copytree(Path(icons) / platform, target, dirs_exist_ok=True)
    if platform == "ios":
        catalog = json.loads((target / "Contents.json").read_text())
        files = sorted({target / item["filename"] for item in catalog["images"] if "filename" in item})
        subprocess.run(["node", root / "scripts/opaque-ios-icons.cjs", *files], check=True)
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
    props["CFBundleDisplayName"] = name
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
    labels = src / "res/values/strings.xml"
    strings = ET.parse(labels)
    for key in ("app_name", "main_activity_title"):
        strings.find(f"./string[@name='{key}']").text = name
    strings.write(labels, encoding="utf-8")
    path = src/"AndroidManifest.xml"
    manifest = path.read_text()
    permission = '<uses-permission android:name="android.permission.CHANGE_WIFI_MULTICAST_STATE" />'
    if 'android.permission.CAMERA' not in manifest:
        manifest = manifest.replace("<application", '<uses-permission android:name="android.permission.CAMERA" />\n    <uses-feature android:name="android.hardware.camera" android:required="false" />\n    <application',1)
        path.write_text(manifest)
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
