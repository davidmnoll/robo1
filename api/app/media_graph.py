"""Composable Media Graph & Broker-Initialized Video Pipes.

Allows a capability node (`pipe:<id>/video/produce`) to declare one or more upstream
bot/stream video inputs (including cross-lobby inputs authorized via negotiable offers),
compose them in real time (`passthrough`, `side_by_side`, `pip`, `grid_2x2`), and expose
the composed `MediaStreamTrack` back into the SFU for WebRTC viewers, Twitch/RTMP relays,
or downstream recursive pipes.
"""

from __future__ import annotations

import asyncio
import collections
import fractions
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import numpy as np
from aiortc import MediaStreamTrack
from av import AudioFrame, VideoFrame

logger = logging.getLogger("gateway.media_graph")

VALID_PIPE_LAYOUTS = ("passthrough", "side_by_side", "pip", "grid_2x2")


def _resize_nn(img: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Fast pure-numpy nearest-neighbor resize (no OpenCV/PIL dependency required)."""
    src_h, src_w = img.shape[:2]
    if src_h == target_h and src_w == target_w:
        return img
    ys = np.linspace(0, src_h - 1, target_h).astype(np.int32)
    xs = np.linspace(0, src_w - 1, target_w).astype(np.int32)
    return img[np.ix_(ys, xs)]


class CompositeVideoTrack(MediaStreamTrack):
    """Real-time multi-input video compositor producing an aiortc MediaStreamTrack.

    Subscribes to 1..4 upstream `MediaStreamTrack`s in background reader tasks so a slow
    or briefly stalled upstream source never blocks the composite frame clock (~15-20 fps).
    """

    kind = "video"

    def __init__(
        self,
        pipe_id: int,
        inputs: List[tuple[str, Optional[MediaStreamTrack]]],
        *,
        layout: str = "side_by_side",
        width: int = 640,
        height: int = 360,
        fps: float = 15.0,
    ) -> None:
        super().__init__()
        self.pipe_id = pipe_id
        self.layout = layout if layout in VALID_PIPE_LAYOUTS else "side_by_side"
        self.width = int(width)
        self.height = int(height)
        self.fps = max(1.0, float(fps))
        self._input_keys: List[str] = [k for k, _ in inputs]
        self._latest_frames: Dict[str, np.ndarray] = {}
        self._reader_tasks: List[asyncio.Task] = []
        self._stopped = False
        self._pts = 0
        self._last_emit = 0.0
        self.frames_emitted = 0

        for key, track in inputs:
            if track is not None:
                self._reader_tasks.append(asyncio.create_task(self._read_loop(key, track)))

    async def _read_loop(self, key: str, track: MediaStreamTrack) -> None:
        try:
            while not self._stopped:
                frame = await track.recv()
                arr = frame.to_ndarray(format="bgr24")
                self._latest_frames[key] = arr
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("CompositeVideoTrack pipe:%s reader %s ended: %s", self.pipe_id, key, exc)

    def _placeholder_tile(self, w: int, h: int, idx: int) -> np.ndarray:
        """Dark slate placeholder tile while waiting for an upstream keyframe."""
        tile = np.zeros((h, w, 3), dtype=np.uint8)
        tile[:, :, 0] = 35 + (idx * 12) % 40
        tile[:, :, 1] = 26 + (idx * 8) % 30
        tile[:, :, 2] = 20
        return tile

    def _compose_frame(self) -> np.ndarray:
        canvas = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        n = len(self._input_keys)
        if n == 0:
            return self._placeholder_tile(self.width, self.height, 0)

        def _get(idx: int, w: int, h: int) -> np.ndarray:
            if idx < n:
                arr = self._latest_frames.get(self._input_keys[idx])
                if arr is not None:
                    return _resize_nn(arr, w, h)
            return self._placeholder_tile(w, h, idx)

        if self.layout == "passthrough" or n == 1:
            return _get(0, self.width, self.height)

        if self.layout == "side_by_side":
            half_w = self.width // 2
            canvas[:, :half_w] = _get(0, half_w, self.height)
            canvas[:, half_w : half_w * 2] = _get(1, half_w, self.height)
            return canvas

        if self.layout == "pip":
            canvas[:, :] = _get(0, self.width, self.height)
            pip_w = max(80, self.width // 3)
            pip_h = max(45, self.height // 3)
            margin = 10
            y1 = max(0, self.height - pip_h - margin)
            x1 = max(0, self.width - pip_w - margin)
            # Thin border around PIP inset
            by0 = max(0, y1 - 2)
            bx0 = max(0, x1 - 2)
            by1 = min(self.height, y1 + pip_h + 2)
            bx1 = min(self.width, x1 + pip_w + 2)
            canvas[by0:by1, bx0:bx1] = (220, 220, 220)
            canvas[y1 : y1 + pip_h, x1 : x1 + pip_w] = _get(1, pip_w, pip_h)
            return canvas

        # grid_2x2
        half_w = self.width // 2
        half_h = self.height // 2
        canvas[:half_h, :half_w] = _get(0, half_w, half_h)
        canvas[:half_h, half_w : half_w * 2] = _get(1, half_w, half_h)
        canvas[half_h : half_h * 2, :half_w] = _get(2, half_w, half_h)
        canvas[half_h : half_h * 2, half_w : half_w * 2] = _get(3, half_w, half_h)
        return canvas

    async def recv(self) -> VideoFrame:
        interval = 1.0 / self.fps
        now = time.monotonic()
        if self._last_emit > 0:
            wait = interval - (now - self._last_emit)
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_emit = time.monotonic()

        bgr = self._compose_frame()
        vf = VideoFrame.from_ndarray(bgr, format="bgr24")
        self._pts += int(90000 / self.fps)
        vf.pts = self._pts
        vf.time_base = fractions.Fraction(1, 90000)
        self.frames_emitted += 1
        return vf

    def stop(self) -> None:
        self._stopped = True
        for t in self._reader_tasks:
            if not t.done():
                t.cancel()
        self._reader_tasks.clear()
        super().stop()


class AudioMixerTrack(MediaStreamTrack):
    """Real-time multi-input audio mixer/selector producing an aiortc MediaStreamTrack.

    Combines 1..8 enumerable upstream audio `MediaStreamTrack`s in mono 48kHz 20ms PCM frames
    (`mode="mix"`) or passes through a selected input (`mode="select"`).
    """

    kind = "audio"

    def __init__(
        self,
        mixer_id: str,
        inputs: List[tuple[str, Optional[MediaStreamTrack]]],
        *,
        mode: str = "mix",
        selected_input: Optional[str] = None,
        sample_rate: int = 48000,
        samples_per_frame: int = 960,
    ) -> None:
        super().__init__()
        self.mixer_id = mixer_id
        self.mode = mode if mode in ("mix", "select") else "mix"
        self.selected_input = selected_input or ""
        self.sample_rate = int(sample_rate)
        self.samples_per_frame = int(samples_per_frame)
        self._input_keys: List[str] = [k for k, _ in inputs]
        self._queues: Dict[str, collections.deque] = {k: collections.deque(maxlen=4) for k, _ in inputs}
        self._reader_tasks: List[asyncio.Task] = []
        self._stopped = False
        self._pts = 0
        self._last_emit = 0.0
        self.frames_emitted = 0

        for key, track in inputs:
            if track is not None:
                self._reader_tasks.append(asyncio.create_task(self._read_loop(key, track)))

    def _frame_to_mono_f32(self, frame: AudioFrame) -> np.ndarray:
        arr = frame.to_ndarray()
        if arr.dtype == np.int16:
            f = arr.astype(np.float32) / 32768.0
        elif arr.dtype == np.int32:
            f = arr.astype(np.float32) / 2147483648.0
        else:
            f = arr.astype(np.float32)

        n_ch = max(1, len(frame.layout.channels)) if getattr(frame, "layout", None) else 1
        if f.ndim == 2:
            if f.shape[0] == n_ch and f.shape[1] == frame.samples:
                mono = f.mean(axis=0)
            elif f.shape[0] == 1 and n_ch > 1 and f.shape[1] == frame.samples * n_ch:
                mono = f.reshape(frame.samples, n_ch).mean(axis=1)
            else:
                mono = f.mean(axis=0)
        else:
            if n_ch > 1 and f.size == frame.samples * n_ch:
                mono = f.reshape(frame.samples, n_ch).mean(axis=1)
            else:
                mono = f.reshape(-1)

        if mono.size == self.samples_per_frame:
            return mono
        if mono.size > self.samples_per_frame:
            return mono[: self.samples_per_frame]
        out = np.zeros(self.samples_per_frame, dtype=np.float32)
        out[: mono.size] = mono
        return out

    async def _read_loop(self, key: str, track: MediaStreamTrack) -> None:
        try:
            while not self._stopped:
                frame = await track.recv()
                chunk = self._frame_to_mono_f32(frame)
                self._queues[key].append(chunk)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("AudioMixerTrack %s reader %s ended: %s", self.mixer_id, key, exc)

    def _mix_chunk(self) -> np.ndarray:
        if not self._input_keys:
            return np.zeros(self.samples_per_frame, dtype=np.float32)

        if self.mode == "select":
            ordered = [self.selected_input] if self.selected_input in self._queues else []
            ordered.extend(k for k in self._input_keys if k not in ordered)
            for k in ordered:
                q = self._queues.get(k)
                if q:
                    return q.popleft()
            return np.zeros(self.samples_per_frame, dtype=np.float32)

        acc = np.zeros(self.samples_per_frame, dtype=np.float32)
        active = 0
        for k in self._input_keys:
            q = self._queues.get(k)
            if q:
                acc += q.popleft()
                active += 1
        if active > 1:
            acc = np.clip(acc / math.sqrt(float(active)), -1.0, 1.0)
        elif active == 1:
            acc = np.clip(acc, -1.0, 1.0)
        return acc

    async def recv(self) -> AudioFrame:
        interval = float(self.samples_per_frame) / float(self.sample_rate)
        now = time.monotonic()
        if self._last_emit > 0:
            wait = interval - (now - self._last_emit)
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_emit = time.monotonic()

        mixed = self._mix_chunk()
        pcm16 = np.clip(mixed * 32767.0, -32768.0, 32767.0).astype(np.int16).reshape(1, -1)
        af = AudioFrame.from_ndarray(pcm16, format="s16", layout="mono")
        af.sample_rate = self.sample_rate
        af.pts = self._pts
        af.time_base = fractions.Fraction(1, self.sample_rate)
        self._pts += self.samples_per_frame
        self.frames_emitted += 1
        return af

    def stop(self) -> None:
        self._stopped = True
        for t in self._reader_tasks:
            if not t.done():
                t.cancel()
        self._reader_tasks.clear()
        super().stop()


@dataclass
class ActiveAudioMixerInstance:
    output_namespace: str  # e.g. "lobby:4:amix:amix_1"
    mode: str
    input_namespaces: List[str]
    track: AudioMixerTrack
    started_at: float = field(default_factory=time.time)


@dataclass
class ActivePipeInstance:
    pipe_id: int
    output_namespace: str  # e.g. "pipe:12"
    layout: str
    input_namespaces: List[str]
    track: CompositeVideoTrack
    started_at: float = field(default_factory=time.time)


class MediaGraphManager:
    """Broker-driven media pipe orchestrator.

    Bridges CapabilityBroker readiness & authorized pipe offers to live SFU tracks:
    - `activate_pipe(...)` subscribes to each upstream input via `track_resolver`, starts a
      `CompositeVideoTrack`, and registers `output_namespace` (`pipe:<id>`) into the SFU!
    - `deactivate_pipe(...)` stops readers cleanly and removes the output track from the SFU.
    """

    def __init__(self) -> None:
        self._pipes: Dict[int, ActivePipeInstance] = {}
        self._local_compositors: Dict[str, ActivePipeInstance] = {}
        self._local_audio_mixers: Dict[str, ActiveAudioMixerInstance] = {}

    def get(self, pipe_id: int) -> Optional[ActivePipeInstance]:
        return self._pipes.get(pipe_id)

    def get_by_namespace(self, namespace: str) -> Optional[ActivePipeInstance]:
        for inst in self._pipes.values():
            if inst.output_namespace == namespace:
                return inst
        return None

    async def activate_pipe(
        self,
        *,
        pipe_id: int,
        layout: str,
        input_namespaces: List[str],
        resolve_track: Callable[[str], Any],
        register_output_track: Callable[[str, MediaStreamTrack], None],
    ) -> ActivePipeInstance:
        # Tear down any prior instance for this pipe_id cleanly
        if pipe_id in self._pipes:
            self.deactivate_pipe(pipe_id, unregister_output_track=None)

        resolved_inputs: List[tuple[str, Optional[MediaStreamTrack]]] = []
        for ns in input_namespaces:
            track = resolve_track(ns)
            if asyncio.iscoroutine(track):
                track = await track
            resolved_inputs.append((ns, track))

        output_ns = f"pipe:{pipe_id}"
        comp_track = CompositeVideoTrack(
            pipe_id=pipe_id,
            inputs=resolved_inputs,
            layout=layout,
        )
        inst = ActivePipeInstance(
            pipe_id=pipe_id,
            output_namespace=output_ns,
            layout=layout,
            input_namespaces=list(input_namespaces),
            track=comp_track,
        )
        self._pipes[pipe_id] = inst
        register_output_track(output_ns, comp_track)
        logger.info("MediaGraph: activated %s (layout=%s, inputs=%s)", output_ns, layout, input_namespaces)
        return inst

    def deactivate_pipe(
        self,
        pipe_id: int,
        *,
        unregister_output_track: Optional[Callable[[str], None]] = None,
    ) -> Optional[ActivePipeInstance]:
        inst = self._pipes.pop(pipe_id, None)
        if not inst:
            return None
        try:
            inst.track.stop()
        except Exception:
            pass
        if unregister_output_track is not None:
            try:
                unregister_output_track(inst.output_namespace)
            except Exception:
                pass
        logger.info("MediaGraph: deactivated %s (frames=%d)", inst.output_namespace, inst.track.frames_emitted)
        return inst

    def stop_all(
        self,
        *,
        unregister_output_track: Optional[Callable[[str], None]] = None,
        unregister_audio_track: Optional[Callable[[str], None]] = None,
    ) -> None:
        for pid in list(self._pipes.keys()):
            self.deactivate_pipe(pid, unregister_output_track=unregister_output_track)
        for key in list(self._ensure_local_map().keys()):
            self.deactivate_local_compositor(key, unregister_output_track=unregister_output_track)
        for key in list(self._ensure_local_audio_map().keys()):
            self.deactivate_local_audio_mixer(key, unregister_output_track=unregister_audio_track)

    # ── Lobby-Private (Unpublished) Compositors ──────────────────────
    # Local compositors are scoped strictly to a single lobby (`lobby:<id>:comp:<node_id>`)
    # and are NEVER published to the global cross-lobby Capability Broker.

    def _ensure_local_map(self) -> Dict[str, ActivePipeInstance]:
        if not hasattr(self, "_local_compositors"):
            self._local_compositors: Dict[str, ActivePipeInstance] = {}
        return self._local_compositors

    def get_local_compositor(self, output_namespace: str) -> Optional[ActivePipeInstance]:
        return self._ensure_local_map().get(output_namespace)

    async def activate_local_compositor(
        self,
        *,
        lobby_id: int,
        node_id: str,
        layout: str,
        input_specs: List[tuple[str, str]],  # [(bot_namespace, port_id), ...]
        resolve_track: Callable[[str, str], Any],
        register_output_track: Callable[[str, MediaStreamTrack], None],
    ) -> ActivePipeInstance:
        local_map = self._ensure_local_map()
        out_ns = f"lobby:{lobby_id}:comp:{node_id}"
        if out_ns in local_map:
            self.deactivate_local_compositor(out_ns, unregister_output_track=None)

        resolved_inputs: List[tuple[str, Optional[MediaStreamTrack]]] = []
        for bot_ns, port_id in input_specs:
            trk = resolve_track(bot_ns, port_id)
            if asyncio.iscoroutine(trk):
                trk = await trk
            resolved_inputs.append((f"{bot_ns}:{port_id}", trk))

        comp_track = CompositeVideoTrack(
            pipe_id=-abs(hash(out_ns)) % 100000,
            inputs=resolved_inputs,
            layout=layout,
        )
        inst = ActivePipeInstance(
            pipe_id=-abs(hash(out_ns)) % 100000,
            output_namespace=out_ns,
            layout=layout,
            input_namespaces=[f"{b}:{p}" for b, p in input_specs],
            track=comp_track,
        )
        local_map[out_ns] = inst
        register_output_track(out_ns, comp_track)
        logger.info("MediaGraph (lobby-private): activated %s (layout=%s, inputs=%s)", out_ns, layout, input_specs)
        return inst

    def deactivate_local_compositor(
        self,
        output_namespace: str,
        *,
        unregister_output_track: Optional[Callable[[str], None]] = None,
    ) -> None:
        inst = self._ensure_local_map().pop(output_namespace, None)
        if not inst:
            return
        try:
            inst.track.stop()
        except Exception:
            pass
        if unregister_output_track is not None:
            try:
                unregister_output_track(output_namespace)
            except Exception:
                pass

    def deactivate_lobby_compositors(
        self,
        lobby_id: int,
        *,
        unregister_output_track: Optional[Callable[[str], None]] = None,
    ) -> None:
        prefix = f"lobby:{lobby_id}:comp:"
        for key in [k for k in list(self._ensure_local_map().keys()) if k.startswith(prefix)]:
            self.deactivate_local_compositor(key, unregister_output_track=unregister_output_track)

    # ── Lobby-Private (Unpublished) Audio Mixers ─────────────────────
    # Scoped strictly to a single lobby (`lobby:<id>:amix:<node_id>`) and NEVER published globally.

    def _ensure_local_audio_map(self) -> Dict[str, ActiveAudioMixerInstance]:
        if not hasattr(self, "_local_audio_mixers"):
            self._local_audio_mixers: Dict[str, ActiveAudioMixerInstance] = {}
        return self._local_audio_mixers

    def get_local_audio_mixer(self, output_namespace: str) -> Optional[ActiveAudioMixerInstance]:
        return self._ensure_local_audio_map().get(output_namespace)

    async def activate_local_audio_mixer(
        self,
        *,
        lobby_id: int,
        node_id: str,
        mode: str,
        selected_input: Optional[str],
        input_specs: List[tuple[str, str]],
        resolve_track: Callable[[str, str], Any],
        register_output_track: Callable[[str, MediaStreamTrack], None],
    ) -> ActiveAudioMixerInstance:
        amap = self._ensure_local_audio_map()
        out_ns = f"lobby:{lobby_id}:amix:{node_id}"
        if out_ns in amap:
            self.deactivate_local_audio_mixer(out_ns, unregister_output_track=None)

        resolved_inputs: List[tuple[str, Optional[MediaStreamTrack]]] = []
        for bot_ns, port_id in input_specs:
            trk = resolve_track(bot_ns, port_id)
            if asyncio.iscoroutine(trk):
                trk = await trk
            resolved_inputs.append((f"{bot_ns}:{port_id}", trk))

        mixer_track = AudioMixerTrack(
            mixer_id=out_ns,
            inputs=resolved_inputs,
            mode=mode,
            selected_input=selected_input,
        )
        inst = ActiveAudioMixerInstance(
            output_namespace=out_ns,
            mode=mixer_track.mode,
            input_namespaces=[f"{b}:{p}" for b, p in input_specs],
            track=mixer_track,
        )
        amap[out_ns] = inst
        register_output_track(out_ns, mixer_track)
        logger.info("MediaGraph (lobby-private): activated audio mixer %s (mode=%s, inputs=%s)", out_ns, mode, input_specs)
        return inst

    def deactivate_local_audio_mixer(
        self,
        output_namespace: str,
        *,
        unregister_output_track: Optional[Callable[[str], None]] = None,
    ) -> None:
        inst = self._ensure_local_audio_map().pop(output_namespace, None)
        if not inst:
            return
        try:
            inst.track.stop()
        except Exception:
            pass
        if unregister_output_track is not None:
            try:
                unregister_output_track(output_namespace)
            except Exception:
                pass

    def deactivate_lobby_audio_mixers(
        self,
        lobby_id: int,
        *,
        unregister_output_track: Optional[Callable[[str], None]] = None,
    ) -> None:
        prefix = f"lobby:{lobby_id}:amix:"
        for key in [k for k in list(self._ensure_local_audio_map().keys()) if k.startswith(prefix)]:
            self.deactivate_local_audio_mixer(key, unregister_output_track=unregister_output_track)


# ── Lobby-Private Visual Patchbay Graph Validation & Route Resolution ──

VALID_PORT_KINDS = ("video", "audio", "data")
VALID_NODE_TYPES = ("bot", "compositor", "audio_mixer", "audio_selector", "ui_control", "user_sink")
VALID_UI_WIDGETS = ("button", "toggle", "slider", "dpad")
VALID_AUDIO_MIX_MODES = ("mix", "select")


def _normalize_port_spec(p: dict[str, Any], *, is_input: bool) -> dict[str, Any]:
    pid = str(p.get("id") or "").strip()
    pkind = str(p.get("kind") or "video").strip().lower()
    if not pid or pkind not in VALID_PORT_KINDS:
        raise ValueError(f"Invalid port spec: {p}")
    required = bool(p.get("required", False))
    cardinality = str(p.get("cardinality") or "single").strip().lower()
    if cardinality not in ("single", "enumerable"):
        cardinality = "single"
    default_min = 1 if required else 0
    default_max = 1 if cardinality == "single" else 8
    spec: dict[str, Any] = {
        "id": pid,
        "label": str(p.get("label") or pid),
        "kind": pkind,
        "required": required,
        "cardinality": cardinality,
    }
    if is_input:
        spec["min_inputs"] = int(p.get("min_inputs", default_min))
        spec["max_inputs"] = int(p.get("max_inputs", default_max))
    if p.get("cap_path"):
        spec["cap_path"] = str(p["cap_path"])
    if p.get("value_type"):
        spec["value_type"] = str(p["value_type"])
    return spec


def build_default_lobby_graph(
    lobby_id: int,
    bots: List[dict[str, Any]],
) -> dict[str, Any]:
    """Build the default teleop stream template for a lobby's bots + User Teleop UI sink.

    Surfaces all available media ports and declared capability manifest topic inputs/outputs
    with required/optional & single/enumerable port metadata.
    """
    nodes: List[dict[str, Any]] = []
    edges: List[dict[str, Any]] = []

    for idx, b in enumerate(bots):
        ns = str(b["namespace"])
        name = str(b.get("name") or ns)
        extra_v = list(b.get("video_ports") or ["video/main"])
        extra_a = list(b.get("audio_ports") or ["audio/mic_1"])

        outputs: List[dict[str, Any]] = (
            [
                {"id": vp, "label": vp.split("/")[-1], "kind": "video", "required": False, "cardinality": "single"}
                for vp in extra_v
            ]
            + [
                {"id": ap, "label": ap.split("/")[-1], "kind": "audio", "required": False, "cardinality": "single"}
                for ap in extra_a
            ]
            + [
                {"id": "data/telemetry", "label": "telemetry", "kind": "data", "required": False, "cardinality": "single"}
            ]
        )
        seen_out = {p["id"] for p in outputs}
        for mp in (b.get("manifest_out_ports") or []):
            if mp.get("id") and mp["id"] not in seen_out:
                seen_out.add(mp["id"])
                outputs.append(_normalize_port_spec(mp, is_input=False))

        inputs: List[dict[str, Any]] = [
            {
                "id": "audio/speaker",
                "label": "speaker",
                "kind": "audio",
                "required": False,
                "cardinality": "enumerable",
                "min_inputs": 0,
                "max_inputs": 4,
            },
            {
                "id": "data/control",
                "label": "control",
                "kind": "data",
                "required": False,
                "cardinality": "enumerable",
                "min_inputs": 0,
                "max_inputs": 8,
            },
        ]
        seen_in = {p["id"] for p in inputs}
        for mp in (b.get("manifest_in_ports") or []):
            if mp.get("id") and mp["id"] not in seen_in:
                seen_in.add(mp["id"])
                inputs.append(_normalize_port_spec(mp, is_input=True))

        nodes.append({
            "id": f"bot_{ns}",
            "type": "bot",
            "label": name,
            "bot_namespace": ns,
            "x": 270,
            "y": 36 + idx * 210,
            "inputs": inputs,
            "outputs": outputs,
            "config": {},
        })

    sink_node = {
        "id": "user_sink",
        "type": "user_sink",
        "label": "User Teleop UI",
        "x": 620,
        "y": 54,
        "inputs": [
            {"id": "video/main", "label": "Main Video", "kind": "video", "required": True, "cardinality": "single", "min_inputs": 1, "max_inputs": 1},
            {"id": "audio/main", "label": "Main Audio", "kind": "audio", "required": False, "cardinality": "enumerable", "min_inputs": 0, "max_inputs": 4},
            {"id": "data/telemetry", "label": "HUD Telemetry", "kind": "data", "required": False, "cardinality": "enumerable", "min_inputs": 0, "max_inputs": 8},
        ],
        "outputs": [
            {"id": "audio/mic", "label": "User Mic", "kind": "audio", "required": False, "cardinality": "single"},
            {"id": "data/control", "label": "Default Move/Look", "kind": "data", "required": False, "cardinality": "single"},
        ],
        "config": {},
    }
    nodes.append(sink_node)

    # Default template matches the current standard teleop stream
    if bots:
        first_ns = str(bots[0]["namespace"])
        first_v = (bots[0].get("video_ports") or ["video/main"])[0]
        first_a = (bots[0].get("audio_ports") or ["audio/mic_1"])[0]
        edges.extend([
            {
                "id": "e_default_v",
                "from_node": f"bot_{first_ns}",
                "from_port": first_v,
                "to_node": "user_sink",
                "to_port": "video/main",
                "kind": "video",
            },
            {
                "id": "e_default_a",
                "from_node": f"bot_{first_ns}",
                "from_port": first_a,
                "to_node": "user_sink",
                "to_port": "audio/main",
                "kind": "audio",
            },
            {
                "id": "e_default_t",
                "from_node": f"bot_{first_ns}",
                "from_port": "data/telemetry",
                "to_node": "user_sink",
                "to_port": "data/telemetry",
                "kind": "data",
            },
            {
                "id": "e_default_mic",
                "from_node": "user_sink",
                "from_port": "audio/mic",
                "to_node": f"bot_{first_ns}",
                "to_port": "audio/speaker",
                "kind": "audio",
            },
            {
                "id": "e_default_ctrl",
                "from_node": "user_sink",
                "from_port": "data/control",
                "to_node": f"bot_{first_ns}",
                "to_port": "data/control",
                "kind": "data",
            },
        ])

    return {
        "lobby_id": lobby_id,
        "scope": "lobby_private",
        "publish_to_broker": False,
        "is_default_template": True,
        "nodes": nodes,
        "edges": edges,
    }


def validate_and_resolve_lobby_graph(
    lobby_id: int,
    raw_graph: dict[str, Any],
    allowed_bot_namespaces: set[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate a lobby-private patchbay graph (node types, port kinds, required/enumerable
    cardinality, signal acyclicity) and compute executable SFU routes & custom UI controls."""
    raw_nodes = raw_graph.get("nodes")
    raw_edges = raw_graph.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise ValueError("Graph must include 'nodes' and 'edges' lists")

    nodes_by_id: Dict[str, dict[str, Any]] = {}
    norm_nodes: List[dict[str, Any]] = []
    out_ports: Dict[tuple[str, str], dict[str, Any]] = {}
    in_ports: Dict[tuple[str, str], dict[str, Any]] = {}

    for idx, n in enumerate(raw_nodes):
        if not isinstance(n, dict):
            raise ValueError(f"Node {idx} must be an object")
        nid = str(n.get("id") or "").strip()
        ntype = str(n.get("type") or "").strip().lower()
        if not nid:
            raise ValueError(f"Node {idx} missing 'id'")
        if nid in nodes_by_id:
            raise ValueError(f"Duplicate node id '{nid}'")
        if ntype not in VALID_NODE_TYPES:
            raise ValueError(f"Unsupported node type '{ntype}'. Valid: {', '.join(VALID_NODE_TYPES)}")

        bot_ns = str(n.get("bot_namespace") or "").strip()
        if ntype == "bot":
            if not bot_ns or (allowed_bot_namespaces and bot_ns not in allowed_bot_namespaces):
                raise ValueError(f"Bot node '{nid}' references unknown bot '{bot_ns}' in lobby {lobby_id}")

        norm_in: List[dict[str, Any]] = []
        for p in (n.get("inputs") or []):
            try:
                spec = _normalize_port_spec(p, is_input=True)
            except ValueError as exc:
                raise ValueError(f"Invalid input port on node '{nid}': {p}") from exc
            norm_in.append(spec)
            in_ports[(nid, spec["id"])] = spec

        norm_out: List[dict[str, Any]] = []
        for p in (n.get("outputs") or []):
            try:
                spec = _normalize_port_spec(p, is_input=False)
            except ValueError as exc:
                raise ValueError(f"Invalid output port on node '{nid}': {p}") from exc
            norm_out.append(spec)
            out_ports[(nid, spec["id"])] = spec

        cfg = dict(n.get("config") or {})
        if ntype == "compositor":
            layout = str(cfg.get("layout") or "side_by_side").strip().lower()
            if layout not in VALID_PIPE_LAYOUTS:
                raise ValueError(f"Invalid compositor layout '{layout}' on node '{nid}'")
            cfg["layout"] = layout
        elif ntype == "audio_mixer":
            mode = str(cfg.get("mode") or "mix").strip().lower()
            if mode not in VALID_AUDIO_MIX_MODES:
                raise ValueError(f"Invalid audio_mixer mode '{mode}' on node '{nid}'. Valid: mix, select")
            cfg["mode"] = mode
        elif ntype == "ui_control":
            widget = str(cfg.get("widget") or "button").strip().lower()
            if widget not in VALID_UI_WIDGETS:
                raise ValueError(f"Invalid ui_control widget '{widget}' on node '{nid}'. Valid: {', '.join(VALID_UI_WIDGETS)}")
            cfg["widget"] = widget
            cfg["icon"] = str(cfg.get("icon") or "⚡")[:8]
            cfg["min"] = float(cfg.get("min", 0.0))
            cfg["max"] = float(cfg.get("max", 1.0))
            cfg["step"] = float(cfg.get("step", 0.1))

        node_obj = {
            "id": nid,
            "type": ntype,
            "label": str(n.get("label") or nid),
            "bot_namespace": bot_ns,
            "x": float(n.get("x") or 0),
            "y": float(n.get("y") or 0),
            "inputs": norm_in,
            "outputs": norm_out,
            "config": cfg,
        }
        nodes_by_id[nid] = node_obj
        norm_nodes.append(node_obj)

    # Validate edges (port existence, matching kind, no self-loop) & build signal DAG for cycle detection.
    # Terminal nodes (`bot`, `user_sink`, `ui_control`) have independent input sinks & output sources,
    # so `bot -> user_sink` + `user_sink -> bot` is valid bidirectional teleop, while cycles through
    # pass-through processors (`compositor`, `audio_mixer`, `audio_selector`) are rejected.
    norm_edges: List[dict[str, str]] = []
    signal_adj: Dict[str, List[str]] = {}
    incoming_by_port: Dict[tuple[str, str], List[dict[str, str]]] = {}
    outgoing_by_node: Dict[str, List[dict[str, str]]] = {}

    def _sig_src(nid: str) -> str:
        t = nodes_by_id[nid]["type"]
        return f"{nid}:out" if t in ("bot", "user_sink", "ui_control") else nid

    def _sig_dst(nid: str) -> str:
        t = nodes_by_id[nid]["type"]
        return f"{nid}:in" if t in ("bot", "user_sink", "ui_control") else nid

    for idx, e in enumerate(raw_edges):
        if not isinstance(e, dict):
            raise ValueError(f"Edge {idx} must be an object")
        eid = str(e.get("id") or f"e_{idx}")
        fn = str(e.get("from_node") or "").strip()
        fp = str(e.get("from_port") or "").strip()
        tn = str(e.get("to_node") or "").strip()
        tp = str(e.get("to_port") or "").strip()
        if (fn, fp) not in out_ports:
            raise ValueError(f"Edge '{eid}' references unknown output port '{fn}.{fp}'")
        if (tn, tp) not in in_ports:
            raise ValueError(f"Edge '{eid}' references unknown input port '{tn}.{tp}'")
        if fn == tn:
            raise ValueError(f"Edge '{eid}' cannot connect node '{fn}' to itself")
        src_kind = out_ports[(fn, fp)]["kind"]
        dst_kind = in_ports[(tn, tp)]["kind"]
        if src_kind != dst_kind:
            raise ValueError(
                f"Port type mismatch on edge '{eid}': cannot connect {src_kind} ('{fn}.{fp}') to {dst_kind} ('{tn}.{tp}')"
            )
        edge_obj = {
            "id": eid,
            "from_node": fn,
            "from_port": fp,
            "to_node": tn,
            "to_port": tp,
            "kind": src_kind,
        }
        norm_edges.append(edge_obj)
        s_u = _sig_src(fn)
        s_v = _sig_dst(tn)
        signal_adj.setdefault(s_u, []).append(s_v)
        signal_adj.setdefault(s_v, [])
        incoming_by_port.setdefault((tn, tp), []).append(edge_obj)
        outgoing_by_node.setdefault(fn, []).append(edge_obj)

    # Enforce port cardinality (single vs enumerable max_inputs) and gather required-port warnings
    warnings: List[str] = []
    for (nid, pid), spec in in_ports.items():
        inc = incoming_by_port.get((nid, pid), [])
        card = spec.get("cardinality", "single")
        max_in = int(spec.get("max_inputs", 1 if card == "single" else 8))
        if card == "single" and len(inc) > 1:
            raise ValueError(
                f"Input port '{nid}.{pid}' has cardinality 'single' (max 1 connection), got {len(inc)}"
            )
        if card == "enumerable" and len(inc) > max_in:
            raise ValueError(
                f"Input port '{nid}.{pid}' allows at most {max_in} enumerable connections, got {len(inc)}"
            )
        if spec.get("required") and len(inc) < max(1, int(spec.get("min_inputs", 1))):
            warnings.append(f"Required input '{nid}.{pid}' is not connected")

    # Cycle detection (3-color DFS on signal DAG)
    color: Dict[str, int] = {k: 0 for k in signal_adj}

    def _dfs(u: str) -> None:
        color[u] = 1
        for v in signal_adj.get(u, []):
            if color.get(v, 0) == 1:
                raise ValueError(f"Cycle detected in media graph involving '{u}' -> '{v}'")
            if color.get(v, 0) == 0:
                _dfs(v)
        color[u] = 2

    for k in list(signal_adj.keys()):
        if color.get(k, 0) == 0:
            _dfs(k)

    # Resolve internal lobby-private video compositors
    compositors: List[dict[str, Any]] = []
    for n in norm_nodes:
        if n["type"] != "compositor":
            continue
        inp_specs: List[tuple[str, str]] = []
        for p in n["inputs"]:
            if p["kind"] != "video":
                continue
            for edge in incoming_by_port.get((n["id"], p["id"]), []):
                src_node = nodes_by_id[edge["from_node"]]
                if src_node["type"] == "bot":
                    inp_specs.append((src_node["bot_namespace"], edge["from_port"]))
                elif src_node["type"] == "compositor":
                    inp_specs.append((f"lobby:{lobby_id}:comp:{src_node['id']}", "video/out"))
        compositors.append({
            "node_id": n["id"],
            "label": n["label"],
            "layout": n["config"].get("layout") or "side_by_side",
            "output_namespace": f"lobby:{lobby_id}:comp:{n['id']}",
            "inputs": inp_specs,
        })

    # Resolve internal lobby-private audio mixers (enumerable multi-audio fan-in!)
    audio_mixers: List[dict[str, Any]] = []
    for n in norm_nodes:
        if n["type"] != "audio_mixer":
            continue
        a_specs: List[tuple[str, str]] = []
        for p in n["inputs"]:
            if p["kind"] != "audio":
                continue
            for edge in incoming_by_port.get((n["id"], p["id"]), []):
                src_node = nodes_by_id[edge["from_node"]]
                if src_node["type"] == "bot":
                    a_specs.append((src_node["bot_namespace"], edge["from_port"]))
                elif src_node["type"] == "audio_mixer":
                    a_specs.append((f"lobby:{lobby_id}:amix:{src_node['id']}", "audio/out"))
        audio_mixers.append({
            "node_id": n["id"],
            "label": n["label"],
            "mode": n["config"].get("mode") or "mix",
            "selected_input": str(n["config"].get("selected_input") or ""),
            "output_namespace": f"lobby:{lobby_id}:amix:{n['id']}",
            "inputs": a_specs,
        })

    # Resolve custom UI controls (icon buttons, toggles, sliders, d-pads wired to bot topic inputs)
    ui_controls: List[dict[str, Any]] = []
    for n in norm_nodes:
        if n["type"] != "ui_control":
            continue
        targets: List[dict[str, Any]] = []
        for edge in outgoing_by_node.get(n["id"], []):
            dst_node = nodes_by_id[edge["to_node"]]
            dst_port_spec = in_ports.get((edge["to_node"], edge["to_port"]), {})
            cap_p = dst_port_spec.get("cap_path") or (
                edge["to_port"][4:] if edge["to_port"].startswith("cap:") else ""
            )
            targets.append({
                "node_id": dst_node["id"],
                "bot_namespace": dst_node.get("bot_namespace") or "",
                "port": edge["to_port"],
                "cap_path": cap_p,
                "value_type": dst_port_spec.get("value_type") or "BOOL",
            })
        ui_controls.append({
            "id": n["id"],
            "label": n["label"],
            "widget": n["config"].get("widget") or "button",
            "icon": n["config"].get("icon") or "⚡",
            "min": float(n["config"].get("min", 0.0)),
            "max": float(n["config"].get("max", 1.0)),
            "step": float(n["config"].get("step", 0.1)),
            "default_value": n["config"].get("default_value"),
            "targets": targets,
        })

    # Trace user_sink main video & main audio inputs (supporting direct bot, compositor, audio_mixer, audio_selector)
    user_video_route: Optional[dict[str, Any]] = None
    user_audio_route: Optional[dict[str, Any]] = None
    bot_audio_overrides: Dict[str, str] = {}
    bot_video_overrides: Dict[str, str] = {}

    def _resolve_audio_edge(edge: dict[str, str]) -> Optional[dict[str, Any]]:
        sn = nodes_by_id[edge["from_node"]]
        if sn["type"] == "bot":
            return {"type": "bot", "bot_namespace": sn["bot_namespace"], "port": edge["from_port"]}
        if sn["type"] == "audio_mixer":
            mode = sn["config"].get("mode") or "mix"
            out_ns = f"lobby:{lobby_id}:amix:{sn['id']}"
            if mode == "select":
                sel = str(sn["config"].get("selected_input") or "")
                # If selected_input matches `bot_ns:port`, resolve directly if possible
                for p in sn["inputs"]:
                    for sub_e in incoming_by_port.get((sn["id"], p["id"]), []):
                        sub_sn = nodes_by_id[sub_e["from_node"]]
                        key = f"{sub_sn.get('bot_namespace', sub_sn['id'])}:{sub_e['from_port']}"
                        if sel and (sel == key or sel == sub_e["from_port"] or sel == p["id"]):
                            return _resolve_audio_edge(sub_e)
            return {
                "type": "audio_mixer",
                "node_id": sn["id"],
                "mode": mode,
                "output_namespace": out_ns,
            }
        if sn["type"] == "audio_selector":
            sel_port = str(sn["config"].get("selected_input") or "")
            candidate_ports = [sel_port] + [p["id"] for p in sn["inputs"] if p["id"] != sel_port]
            for cp in candidate_ports:
                for sub_e in incoming_by_port.get((sn["id"], cp), []):
                    res = _resolve_audio_edge(sub_e)
                    if res:
                        return res
        return None

    for n in norm_nodes:
        if n["type"] != "user_sink":
            continue
        # Main Video
        v_edges = incoming_by_port.get((n["id"], "video/main"), [])
        if v_edges:
            e = v_edges[-1]
            sn = nodes_by_id[e["from_node"]]
            if sn["type"] == "compositor":
                user_video_route = {
                    "type": "compositor",
                    "node_id": sn["id"],
                    "output_namespace": f"lobby:{lobby_id}:comp:{sn['id']}",
                }
            elif sn["type"] == "bot":
                user_video_route = {
                    "type": "bot",
                    "bot_namespace": sn["bot_namespace"],
                    "port": e["from_port"],
                }
                bot_video_overrides[sn["bot_namespace"]] = e["from_port"]

        # Main Audio (supports single bot port, audio_mixer, audio_selector, OR multiple enumerable audio wires!)
        a_edges = incoming_by_port.get((n["id"], "audio/main"), [])
        if len(a_edges) > 1:
            # Implicitly combine multiple audio streams fanned directly into user_sink.audio/main!
            direct_specs: List[tuple[str, str]] = []
            for ae in a_edges:
                sn = nodes_by_id[ae["from_node"]]
                if sn["type"] == "bot":
                    direct_specs.append((sn["bot_namespace"], ae["from_port"]))
                elif sn["type"] == "audio_mixer":
                    direct_specs.append((f"lobby:{lobby_id}:amix:{sn['id']}", "audio/out"))
            if direct_specs:
                auto_ns = f"lobby:{lobby_id}:amix:__user_audio_mix__"
                audio_mixers.append({
                    "node_id": "__user_audio_mix__",
                    "label": "Main Audio Auto-Mix",
                    "mode": "mix",
                    "selected_input": "",
                    "output_namespace": auto_ns,
                    "inputs": direct_specs,
                })
                user_audio_route = {
                    "type": "audio_mixer",
                    "node_id": "__user_audio_mix__",
                    "mode": "mix",
                    "output_namespace": auto_ns,
                }
        elif len(a_edges) == 1:
            resolved_a = _resolve_audio_edge(a_edges[0])
            if resolved_a:
                user_audio_route = resolved_a
                if resolved_a.get("type") == "bot" and resolved_a.get("bot_namespace"):
                    bot_audio_overrides[resolved_a["bot_namespace"]] = resolved_a["port"]

    normalized_graph = {
        "lobby_id": lobby_id,
        "scope": "lobby_private",
        "publish_to_broker": False,
        "nodes": norm_nodes,
        "edges": norm_edges,
    }
    resolved_routes = {
        "compositors": compositors,
        "audio_mixers": audio_mixers,
        "ui_controls": ui_controls,
        "user_video_route": user_video_route,
        "user_audio_route": user_audio_route,
        "bot_audio_overrides": bot_audio_overrides,
        "bot_video_overrides": bot_video_overrides,
        "warnings": warnings,
    }
    return normalized_graph, resolved_routes
