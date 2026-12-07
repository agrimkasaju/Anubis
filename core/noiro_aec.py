"""PipeWire WebRTC Acoustic Echo Cancellation (AEC) helper for Desktop Anubis."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass

AEC_SINK_NAME = "anubis_aec_sink"
AEC_SOURCE_NAME = "anubis_aec_source"
AEC_ARGS = "analog_gain_control=0 digital_gain_control=0 noise_suppression=0 high_pass_filter=1"


@dataclass(frozen=True)
class AecDevices:
    """Resolved PortAudio device indices and PulseAudio/PipeWire AEC node names."""

    active: bool
    input_device: int | None
    output_device: int | None
    sink_name: str | None
    source_name: str | None
    reason: str


def _pactl_run(args: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
    """Runs a `pactl` command safely and returns None on missing binary, timeout, or OS error."""
    try:
        return subprocess.run(
            ["pactl", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def _get_default_pulse_devices() -> tuple[str | None, str | None]:
    """Parses `Default Sink:` and `Default Source:` from `pactl info`."""
    res = _pactl_run(["info"])
    if res is None or res.returncode != 0:
        return None, None
    default_sink: str | None = None
    default_source: str | None = None
    for line in res.stdout.splitlines():
        if line.startswith("Default Sink:"):
            val = line.split(":", 1)[1].strip()
            if val:
                default_sink = val
        elif line.startswith("Default Source:"):
            val = line.split(":", 1)[1].strip()
            if val:
                default_source = val
    return default_sink, default_source


def _pulse_node_exists(kind: str, name: str) -> bool:
    """Checks `pactl list short <kind>` for an exact column-2 node name match."""
    res = _pactl_run(["list", "short", kind])
    if res is None or res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        cols = line.split()
        if len(cols) >= 2 and cols[1] == name:
            return True
    return False


def _find_anubis_aec_module() -> tuple[str | None, str]:
    """Finds a loaded `module-echo-cancel` owning `anubis_aec_sink` and returns `(id, args_line)`."""
    res = _pactl_run(["list", "short", "modules"])
    if res is None or res.returncode != 0:
        return None, ""
    sink_token = f"sink_name={AEC_SINK_NAME}"
    for line in res.stdout.splitlines():
        cols = line.split()
        if len(cols) >= 2 and cols[1] == "module-echo-cancel" and sink_token in line:
            return cols[0], line
    return None, ""


def _find_portaudio_device(name: str, is_input: bool) -> int | None:
    """Finds a matching PortAudio device index for the given virtual sink or source name."""
    try:
        import sounddevice as sd
    except ImportError:
        return None

    try:
        devices = sd.query_devices()
    except Exception:
        return None

    cap_key = "max_input_channels" if is_input else "max_output_channels"
    partial_match: int | None = None
    for idx, dev in enumerate(devices):
        try:
            dev_name = str(dev.get("name", ""))
            channels = int(dev.get(cap_key, 0) or 0)
        except Exception:
            continue
        if channels <= 0:
            continue
        if dev_name == name:
            return idx
        if partial_match is None and name in dev_name:
            partial_match = idx
    return partial_match


def _restore_defaults_if_changed(orig_sink: str | None, orig_source: str | None) -> None:
    """Restores pre-existing system default sink/source if loading AEC hijacked them."""
    cur_sink, cur_source = _get_default_pulse_devices()
    if orig_sink and cur_sink and cur_sink.startswith("anubis_aec_"):
        _pactl_run(["set-default-sink", orig_sink])
    if orig_source and cur_source and cur_source.startswith("anubis_aec_"):
        _pactl_run(["set-default-source", orig_source])


def ensure_anubis_aec_nodes(
    enable: bool | None = None,
    *,
    pactl_wait_sec: float = 0.0,
) -> tuple[bool, str]:
    """Ensures PipeWire WebRTC echo-cancel nodes exist before PortAudio initializes."""
    enabled = (
        os.getenv("ANUBIS_PIPEWIRE_AEC", "1").strip().lower()
        not in ("0", "false", "no", "off")
        if enable is None
        else bool(enable)
    )
    if not enabled:
        return False, "disabled via ANUBIS_PIPEWIRE_AEC"

    if sys.platform != "linux":
        return False, f"unsupported platform: {sys.platform}"

    deadline = time.monotonic() + max(0.0, float(pactl_wait_sec))
    info_probe = _pactl_run(["info"])
    while (info_probe is None or info_probe.returncode != 0) and time.monotonic() < deadline:
        time.sleep(0.25)
        info_probe = _pactl_run(["info"])

    if info_probe is None or info_probe.returncode != 0:
        return False, "pactl unavailable or audio daemon unreachable"

    orig_sink, orig_source = _get_default_pulse_devices()

    if _pulse_node_exists("sinks", AEC_SINK_NAME) and _pulse_node_exists("sources", AEC_SOURCE_NAME):
        mod_id, mod_args = _find_anubis_aec_module()
        if mod_id is not None and AEC_ARGS not in mod_args:
            _pactl_run(["unload-module", mod_id])
            time.sleep(0.15)

    if not (_pulse_node_exists("sinks", AEC_SINK_NAME) and _pulse_node_exists("sources", AEC_SOURCE_NAME)):
        base_args = [
            "load-module",
            "module-echo-cancel",
            f"sink_name={AEC_SINK_NAME}",
            f"source_name={AEC_SOURCE_NAME}",
            "rate=48000",
            "channels=1",
            "aec_method=webrtc",
            f"aec_args={AEC_ARGS}",
        ]
        res = _pactl_run([
            *base_args,
            "sink_properties=device.description=Anubis_AEC_Sink priority.session=0",
            "source_properties=device.description=Anubis_AEC_Source priority.session=0",
        ])
        if res is None or res.returncode != 0:
            res = _pactl_run([
                *base_args,
                "sink_properties=device.description=Anubis_AEC_Sink",
                "source_properties=device.description=Anubis_AEC_Source",
            ])
        if res is None or res.returncode != 0:
            err_detail = (res.stderr or res.stdout or "").strip() if res is not None else "pactl failed"
            return False, f"module-echo-cancel load failed: {err_detail or 'unknown error'}"

        _restore_defaults_if_changed(orig_sink, orig_source)

        for _ in range(15):
            if _pulse_node_exists("sinks", AEC_SINK_NAME) and _pulse_node_exists("sources", AEC_SOURCE_NAME):
                break
            time.sleep(0.1)
        _restore_defaults_if_changed(orig_sink, orig_source)

    if not (_pulse_node_exists("sinks", AEC_SINK_NAME) and _pulse_node_exists("sources", AEC_SOURCE_NAME)):
        return False, "AEC sink/source nodes did not appear in PipeWire"

    return True, "ok"


def ensure_anubis_aec(
    enable: bool | None = None,
    *,
    allow_reinit: bool = True,
    portaudio_retries: int = 6,
    retry_delay: float = 0.25,
) -> AecDevices:
    """Ensures PipeWire WebRTC echo-cancel nodes exist and resolves PortAudio indices."""
    enabled = (
        os.getenv("ANUBIS_PIPEWIRE_AEC", "1").strip().lower()
        not in ("0", "false", "no", "off")
        if enable is None
        else bool(enable)
    )
    if not enabled:
        return AecDevices(
            active=False,
            input_device=None,
            output_device=None,
            sink_name=None,
            source_name=None,
            reason="disabled via ANUBIS_PIPEWIRE_AEC",
        )

    if sys.platform != "linux":
        return AecDevices(
            active=False,
            input_device=None,
            output_device=None,
            sink_name=None,
            source_name=None,
            reason=f"unsupported platform: {sys.platform}",
        )

    try:
        import sounddevice as sd
    except ImportError:
        return AecDevices(
            active=False,
            input_device=None,
            output_device=None,
            sink_name=None,
            source_name=None,
            reason="sounddevice unavailable",
        )

    nodes_ok, reason = ensure_anubis_aec_nodes(enable=enable)
    if not nodes_ok:
        return AecDevices(
            active=False,
            input_device=None,
            output_device=None,
            sink_name=None,
            source_name=None,
            reason=reason,
        )

    in_idx = _find_portaudio_device(AEC_SOURCE_NAME, is_input=True)
    out_idx = _find_portaudio_device(AEC_SINK_NAME, is_input=False)
    if (in_idx is None or out_idx is None) and allow_reinit:
        attempts = max(1, int(portaudio_retries))
        for attempt in range(attempts):
            # Refresh PortAudio so newly loaded Pulse/PipeWire virtual nodes become visible.
            try:
                terminate = getattr(sd, "_terminate", None)
                initialize = getattr(sd, "_initialize", None)
                if callable(terminate) and callable(initialize):
                    terminate()
                    initialize()
            except Exception:
                pass
            in_idx = _find_portaudio_device(AEC_SOURCE_NAME, is_input=True)
            out_idx = _find_portaudio_device(AEC_SINK_NAME, is_input=False)
            if in_idx is not None and out_idx is not None:
                break
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)

    if in_idx is None or out_idx is None:
        return AecDevices(
            active=False,
            input_device=None,
            output_device=None,
            sink_name=None,
            source_name=None,
            reason=f"PortAudio device missing (in={in_idx}, out={out_idx})",
        )

    return AecDevices(
        active=True,
        input_device=in_idx,
        output_device=out_idx,
        sink_name=AEC_SINK_NAME,
        source_name=AEC_SOURCE_NAME,
        reason="ok",
    )
