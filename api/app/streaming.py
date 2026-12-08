"""Subscription-gated live streaming integrations for bot viewpoints.

Supports:
- Universal RTMP / RTMPS outbound relays (Twitch, YouTube Live, Kick, Custom RTMP)
  tapping a bot's SFU/virtual video track (via ffmpeg when installed, or simulated
  frame-counting relay in dev/dry-run mode).
- Optional Twitch OAuth 2.0 account linking (`channel:read:stream_key`,
  `channel:manage:broadcast`) so subscribers can auto-import their stream key and
  update stream titles without manual copy-paste.
- Discord Go-Live Webhook embeds with bot viewpoint watch & shareable reserve links.
- Authenticated Fernet encryption at rest for all stored stream keys, OAuth tokens,
  and Discord webhook URLs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("gateway.streaming")

STREAMING_PLATFORMS: Dict[str, dict[str, Any]] = {
    "twitch": {
        "id": "twitch",
        "name": "Twitch",
        "kind": "rtmp",
        "default_ingest_url": "rtmps://live.twitch.tv/app",
        "supports_oauth": True,
        "supports_stream_key": True,
        "description": "Stream a bot viewpoint live to Twitch via OAuth 2.0 or your Twitch Stream Key.",
    },
    "youtube": {
        "id": "youtube",
        "name": "YouTube Live",
        "kind": "rtmp",
        "default_ingest_url": "rtmps://a.rtmp.youtube.com/live2",
        "supports_oauth": False,
        "supports_stream_key": True,
        "description": "Push bot viewpoint video to YouTube Live via RTMPS Stream Key.",
    },
    "kick": {
        "id": "kick",
        "name": "Kick",
        "kind": "rtmp",
        "default_ingest_url": "rtmps://fa723fc1b171.global-contribute.live-video.net/app",
        "supports_oauth": False,
        "supports_stream_key": True,
        "description": "Push bot viewpoint video to Kick via RTMPS Stream Key.",
    },
    "custom_rtmp": {
        "id": "custom_rtmp",
        "name": "Custom RTMP / RTMPS",
        "kind": "rtmp",
        "default_ingest_url": "",
        "supports_oauth": False,
        "supports_stream_key": True,
        "description": "Push to any RTMP/RTMPS ingest endpoint (Facebook Live, Owncast, Livepeer, Restream, etc.).",
    },
    "discord_webhook": {
        "id": "discord_webhook",
        "name": "Discord Channel Webhook",
        "kind": "discord",
        "default_ingest_url": "",
        "supports_oauth": False,
        "supports_stream_key": False,
        "description": "Post rich Go-Live embeds with live viewpoint & reserve links into a Discord server channel.",
    },
}


class SecretVault:
    """Fernet (AES-128-CBC + HMAC-SHA256) vault for stream keys, OAuth tokens & webhook URLs."""

    def __init__(self, master_secret: str) -> None:
        digest = hashlib.sha256((master_secret or "dev-fallback-secret").encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Unable to decrypt stored streaming credential") from exc


def mask_secret(secret: str, platform: str = "") -> str:
    """Return a safe non-sensitive preview of a stream key or webhook URL."""
    s = (secret or "").strip()
    if not s:
        return ""
    if platform == "discord_webhook":
        parsed = urllib.parse.urlparse(s)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 4:
            # /api/webhooks/<id>/<token>
            return f"discord://webhooks/{parts[2]}/****{parts[3][-4:]}"
        return f"discord://****{s[-4:]}"
    if len(s) <= 8:
        return "****" + s[-2:]
    prefix = s[:5] if "_" in s[:6] else ""
    return f"{prefix}****{s[-4:]}"


def validate_destination_input(
    platform: str,
    ingest_url: str,
    secret: str,
) -> tuple[str, str]:
    """Validate and normalize (ingest_url, secret) with strict scheme & SSRF guards."""
    plat = (platform or "").strip().lower()
    if plat not in STREAMING_PLATFORMS:
        raise ValueError(f"Unsupported platform '{platform}'. Valid: {', '.join(STREAMING_PLATFORMS.keys())}")
    spec = STREAMING_PLATFORMS[plat]
    sec = (secret or "").strip()
    url = (ingest_url or "").strip()

    if spec["kind"] == "discord":
        target = sec or url
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme != "https" or parsed.hostname not in (
            "discord.com",
            "discordapp.com",
            "ptb.discord.com",
            "canary.discord.com",
        ):
            raise ValueError("Discord webhook URL must be an https://discord.com/api/webhooks/... URL")
        if not parsed.path.startswith("/api/webhooks/"):
            raise ValueError("Discord webhook URL must start with /api/webhooks/")
        return ("", target)

    # RTMP / RTMPS destination
    if not url:
        url = spec["default_ingest_url"]
    if not url:
        raise ValueError("ingest_url is required for custom_rtmp destinations (must start with rtmp:// or rtmps://)")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("rtmp", "rtmps"):
        raise ValueError("Ingest URL must use rtmp:// or rtmps:// scheme")
    if not parsed.hostname:
        raise ValueError("Ingest URL must include a valid hostname")
    if not sec:
        raise ValueError("Stream key is required for RTMP/RTMPS destinations")
    if any(ch in sec for ch in ("\r", "\n", " ", "\t")):
        raise ValueError("Stream key contains invalid whitespace characters")
    return (url.rstrip("/"), sec)


class TwitchOAuthClient:
    """Twitch OAuth 2.0 helper for linking broadcaster accounts & pulling stream keys."""

    AUTHORIZE_URL = "https://id.twitch.tv/oauth2/authorize"
    TOKEN_URL = "https://id.twitch.tv/oauth2/token"
    HELIX_USERS_URL = "https://api.twitch.tv/helix/users"
    HELIX_STREAM_KEY_URL = "https://api.twitch.tv/helix/streams/key"
    HELIX_CHANNELS_URL = "https://api.twitch.tv/helix/channels"

    def __init__(
        self,
        *,
        client_id: str = "",
        client_secret: str = "",
        redirect_uri: str = "",
        state_secret: str = "",
    ) -> None:
        self.client_id = (client_id or "").strip()
        self.client_secret = (client_secret or "").strip()
        self.redirect_uri = (redirect_uri or "").strip()
        self._state_secret = (state_secret or "dev-twitch-state").encode("utf-8")

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)

    def create_signed_state(self, user_id: int) -> str:
        payload = f"{int(user_id)}:{int(time.time())}"
        sig = hmac.new(self._state_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        raw = f"{payload}:{sig}".encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def verify_signed_state(self, state: str, max_age_seconds: int = 900) -> int:
        try:
            clean = urllib.parse.unquote(state).strip()
            pad = "=" * (-len(clean) % 4)
            decoded = base64.urlsafe_b64decode((clean + pad).encode("ascii")).decode("utf-8")
            uid_s, ts_s, sig = decoded.split(":", 2)
            payload = f"{uid_s}:{ts_s}"
            expected = hmac.new(self._state_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
            if not hmac.compare_digest(sig, expected):
                raise ValueError("Invalid OAuth state signature")
            ts = int(ts_s)
            if abs(int(time.time()) - ts) > max_age_seconds:
                raise ValueError("OAuth state expired")
            return int(uid_s)
        except Exception as exc:
            raise ValueError(f"Invalid Twitch OAuth state: {exc}") from exc

    def build_authorize_url(self, user_id: int) -> tuple[str, str]:
        state = self.create_signed_state(user_id)
        qs = urllib.parse.urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "channel:read:stream_key channel:manage:broadcast",
            "state": state,
        })
        return f"{self.AUTHORIZE_URL}?{qs}", state

    async def exchange_code(self, code: str) -> dict[str, Any]:
        def _call() -> dict[str, Any]:
            body = urllib.parse.urlencode({
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": self.redirect_uri,
            }).encode("utf-8")
            req = urllib.request.Request(
                self.TOKEN_URL,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))

        return await asyncio.to_thread(_call)

    async def fetch_broadcaster_and_stream_key(self, access_token: str) -> dict[str, str]:
        def _call() -> dict[str, str]:
            hdrs = {
                "Authorization": f"Bearer {access_token}",
                "Client-Id": self.client_id,
                "Accept": "application/json",
            }
            req_u = urllib.request.Request(self.HELIX_USERS_URL, headers=hdrs, method="GET")
            with urllib.request.urlopen(req_u, timeout=15) as resp:
                users = json.loads(resp.read().decode("utf-8")).get("data") or []
            if not users:
                raise RuntimeError("Twitch Helix /users returned no broadcaster profile")
            u = users[0]
            broadcaster_id = str(u["id"])
            login = str(u.get("login") or "")
            display_name = str(u.get("display_name") or login)

            key_url = f"{self.HELIX_STREAM_KEY_URL}?broadcaster_id={urllib.parse.quote(broadcaster_id)}"
            req_k = urllib.request.Request(key_url, headers=hdrs, method="GET")
            with urllib.request.urlopen(req_k, timeout=15) as resp:
                keys = json.loads(resp.read().decode("utf-8")).get("data") or []
            stream_key = str(keys[0].get("stream_key") or "") if keys else ""
            if not stream_key:
                raise RuntimeError("Twitch Helix /streams/key did not return a stream key")
            return {
                "broadcaster_id": broadcaster_id,
                "login": login,
                "display_name": display_name,
                "stream_key": stream_key,
            }

        return await asyncio.to_thread(_call)

    async def update_channel_title(self, access_token: str, broadcaster_id: str, title: str) -> bool:
        if not (self.client_id and access_token and broadcaster_id and title):
            return False

        def _call() -> bool:
            url = f"{self.HELIX_CHANNELS_URL}?broadcaster_id={urllib.parse.quote(broadcaster_id)}"
            data = json.dumps({"title": title[:140]}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Client-Id": self.client_id,
                    "Content-Type": "application/json",
                },
                method="PATCH",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300

        try:
            return await asyncio.to_thread(_call)
        except Exception as exc:
            logger.warning("Twitch title update failed: %s", exc)
            return False


async def post_discord_go_live(
    webhook_url: str,
    *,
    lobby_name: str,
    bot_name: str,
    bot_namespace: str,
    watch_url: str,
    reserve_url: str,
    title: str = "",
    broadcaster_email: str = "",
    twitch_url: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send a rich Go-Live embed to a validated Discord channel webhook."""
    _, validated_url = validate_destination_input("discord_webhook", "", webhook_url)
    fields = [
        {"name": "Bot Viewpoint", "value": f"{bot_name} (`{bot_namespace}`)", "inline": True},
        {"name": "Lobby", "value": lobby_name, "inline": True},
    ]
    if broadcaster_email:
        fields.append({"name": "Broadcaster", "value": broadcaster_email, "inline": True})
    links = [f"[Watch Live Viewpoint]({watch_url})", f"[Reserve This Bot]({reserve_url})"]
    if twitch_url:
        links.insert(0, f"[Watch on Twitch]({twitch_url})")
    fields.append({"name": "Links", "value": " • ".join(links), "inline": False})

    embed_payload = {
        "username": "Robot Arena Live",
        "embeds": [
            {
                "title": title or f"🔴 LIVE: {bot_name} in {lobby_name}",
                "description": f"Live robot viewpoint broadcast is active in **{lobby_name}**.",
                "color": 0x9146FF if twitch_url else 0x3B82F6,
                "fields": fields,
                "timestamp": datetime.utcnow().isoformat() + "Z",
            }
        ],
    }

    if dry_run:
        return {"delivered": True, "mode": "dry_run", "payload": embed_payload}

    def _call() -> dict[str, Any]:
        req = urllib.request.Request(
            validated_url,
            data=json.dumps(embed_payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "RobotArenaBot/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            return {"delivered": 200 <= resp.status < 300, "status": resp.status, "mode": "live"}

    return await asyncio.to_thread(_call)


@dataclass
class ActiveRelayHandle:
    relay_id: int
    user_id: int
    lobby_id: int
    bot_namespace: str
    destination_id: int
    platform: str
    title: str
    mode: str  # "ffmpeg" | "simulated"
    started_at: float = field(default_factory=time.time)
    frames_pushed: int = 0
    bytes_pushed: int = 0
    status: str = "live"
    error_message: str = ""
    task: Optional[asyncio.Task] = None
    proc: Optional[asyncio.subprocess.Process] = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def fps(self) -> float:
        elapsed = max(0.5, time.time() - self.started_at)
        return round(self.frames_pushed / elapsed, 1)


class StreamRelayManager:
    """Manages active outbound RTMP/RTMPS relay tasks with per-user concurrency limits."""

    def __init__(self, *, max_per_user: int = 1, dry_run: bool = False) -> None:
        self.max_per_user = max(1, int(max_per_user))
        self.dry_run = bool(dry_run)
        self._relays: Dict[int, ActiveRelayHandle] = {}

    def active_for_user(self, user_id: int) -> list[ActiveRelayHandle]:
        return [r for r in self._relays.values() if r.user_id == user_id and r.status == "live"]

    def get(self, relay_id: int) -> Optional[ActiveRelayHandle]:
        return self._relays.get(relay_id)

    async def start_relay(
        self,
        *,
        relay_id: int,
        user_id: int,
        lobby_id: int,
        bot_namespace: str,
        destination_id: int,
        platform: str,
        ingest_url: str,
        stream_key: str,
        title: str,
        video_track: Any = None,
        on_ended: Optional[Callable[[ActiveRelayHandle], Any]] = None,
    ) -> ActiveRelayHandle:
        if len(self.active_for_user(user_id)) >= self.max_per_user:
            raise RuntimeError(
                f"Concurrent broadcast limit reached ({self.max_per_user} active stream(s) per subscriber). "
                "Stop your current broadcast first."
            )

        ffmpeg_bin = shutil.which("ffmpeg")
        use_ffmpeg = bool(ffmpeg_bin and not self.dry_run and video_track is not None)
        mode = "ffmpeg" if use_ffmpeg else "simulated"
        handle = ActiveRelayHandle(
            relay_id=relay_id,
            user_id=user_id,
            lobby_id=lobby_id,
            bot_namespace=bot_namespace,
            destination_id=destination_id,
            platform=platform,
            title=title,
            mode=mode,
        )
        self._relays[relay_id] = handle

        full_target = f"{ingest_url.rstrip('/')}/{stream_key}"

        async def _runner() -> None:
            proc: Optional[asyncio.subprocess.Process] = None
            try:
                if use_ffmpeg and video_track is not None:
                    # Wait for first frame to detect exact WxH dimensions before launching ffmpeg
                    first_frame = await asyncio.wait_for(video_track.recv(), timeout=15.0)
                    img = first_frame.to_ndarray(format="bgr24")
                    h, w = img.shape[:2]
                    cmd = [
                        ffmpeg_bin,
                        "-loglevel", "error",
                        "-f", "rawvideo",
                        "-pix_fmt", "bgr24",
                        "-s", f"{w}x{h}",
                        "-r", "20",
                        "-i", "pipe:0",
                        "-c:v", "libx264",
                        "-preset", "veryfast",
                        "-tune", "zerolatency",
                        "-pix_fmt", "yuv420p",
                        "-b:v", "2500k",
                        "-maxrate", "2500k",
                        "-bufsize", "5000k",
                        "-g", "40",
                        "-f", "flv",
                        full_target,
                    ]
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    handle.proc = proc
                    raw = img.tobytes()
                    assert proc.stdin is not None
                    proc.stdin.write(raw)
                    await proc.stdin.drain()
                    handle.frames_pushed += 1
                    handle.bytes_pushed += len(raw)

                    while not handle.stop_event.is_set():
                        if proc.returncode is not None:
                            err_out = (await proc.stderr.read()).decode("utf-8", "ignore") if proc.stderr else ""
                            raise RuntimeError(f"ffmpeg exited ({proc.returncode}): {err_out.strip()[:240]}")
                        try:
                            frame = await asyncio.wait_for(video_track.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        raw = frame.to_ndarray(format="bgr24").tobytes()
                        proc.stdin.write(raw)
                        await proc.stdin.drain()
                        handle.frames_pushed += 1
                        handle.bytes_pushed += len(raw)
                else:
                    # Simulated / dry-run frame pump (taps real track if provided, else ticks at ~15 fps)
                    while not handle.stop_event.is_set():
                        if video_track is not None:
                            try:
                                frame = await asyncio.wait_for(video_track.recv(), timeout=1.0)
                                arr = frame.to_ndarray(format="bgr24")
                                handle.frames_pushed += 1
                                handle.bytes_pushed += arr.nbytes
                            except asyncio.TimeoutError:
                                continue
                            except Exception:
                                await asyncio.sleep(0.066)
                                handle.frames_pushed += 1
                        else:
                            await asyncio.sleep(0.066)
                            handle.frames_pushed += 1
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                handle.status = "error"
                handle.error_message = str(exc)[:300]
                logger.warning("Stream relay %s error: %s", relay_id, exc)
            finally:
                if proc is not None:
                    try:
                        if proc.stdin:
                            proc.stdin.close()
                    except Exception:
                        pass
                    if proc.returncode is None:
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=3.0)
                        except asyncio.TimeoutError:
                            proc.kill()
                if handle.status == "live":
                    handle.status = "stopped"
                self._relays.pop(relay_id, None)
                if on_ended is not None:
                    try:
                        res = on_ended(handle)
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception as exc:
                        logger.debug("on_ended callback failed for relay %s: %s", relay_id, exc)

        handle.task = asyncio.create_task(_runner())
        return handle

    async def stop_relay(self, relay_id: int) -> Optional[ActiveRelayHandle]:
        handle = self._relays.get(relay_id)
        if not handle:
            return None
        handle.stop_event.set()
        if handle.task and not handle.task.done():
            handle.task.cancel()
            try:
                await handle.task
            except Exception:
                pass
        handle.status = "stopped"
        self._relays.pop(relay_id, None)
        return handle

    async def stop_relays_for_bot(self, bot_namespace: str) -> int:
        targets = [rid for rid, h in list(self._relays.items()) if h.bot_namespace == bot_namespace]
        for rid in targets:
            await self.stop_relay(rid)
        return len(targets)

    async def stop_all(self) -> None:
        for rid in list(self._relays.keys()):
            await self.stop_relay(rid)
