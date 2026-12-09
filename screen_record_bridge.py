import json
import os
import signal
import subprocess
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("screen-record-bridge")

LOG_PATH = Path(__file__).parent / "screen_record_log.jsonl"
STATE_PATH = Path(__file__).parent / "screen_record_state.json"
DEFAULT_OUTPUT_DIR = Path.home() / "Movies" / "screen-recordings"
DEFAULT_FRAMERATE = 12

# Holds the live Popen handle while this server process is up, so
# stop_recording can wait() on it and let the OS actually reap it instead of
# just signal-probing a pid, which can't tell a zombie from a running
# process. STATE_PATH backs this up to disk for recording_status and for
# recovery if this server process restarts mid-recording.
_active_proc: subprocess.Popen | None = None


def _log(entry: dict) -> None:
    entry["timestamp"] = time.time()
    with LOG_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def _load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def _save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2))


def _clear_state() -> None:
    if STATE_PATH.exists():
        STATE_PATH.unlink()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _find_screen_device_index() -> str | None:
    # ffmpeg lists avfoundation devices to stderr and exits nonzero when no
    # real input is given - that's expected, we only read the device list.
    result = subprocess.run(
        ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True, text=True, timeout=10,
    )
    for line in result.stderr.splitlines():
        if "Capture screen" not in line:
            continue
        start = line.find("[", line.find("]") + 1)
        end = line.find("]", start)
        if start != -1 and end != -1:
            return line[start + 1:end]
    return None


def _ffprobe_duration(path: str) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, timeout=15,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return -1.0


@mcp.tool()
def start_recording(output_path: str = "", framerate: int = DEFAULT_FRAMERATE) -> str:
    """Start capturing the whole screen to a video file via ffmpeg
    (avfoundation), running in the background. Video only, no audio.

    Captures the entire screen, not one window, so anything else visible
    on screen for the duration (other windows, notifications) ends up in
    the recording too - close or hide anything that shouldn't be on camera
    before calling this.

    Only one recording can run at a time. Always call stop_recording when
    the demo is done to finalize the file: killing or losing the process
    any other way leaves a corrupt, unplayable file, since ffmpeg only
    writes the video's index/trailer on a clean exit.

    Requires the screen recording system permission already granted to
    whichever app is running this shell (Terminal, iTerm, VS Code, etc.)
    via System Settings > Privacy & Security > Screen Recording - this
    tool can't grant that itself.
    """
    state = _load_state()
    if state.get("pid") and _pid_alive(state["pid"]):
        return (f"Error: a recording is already running (pid {state['pid']}, "
                 f"{state.get('output_path')}). Call stop_recording first.")

    device = _find_screen_device_index()
    if device is None:
        return ('Error: no avfoundation screen capture device found. Run '
                '`ffmpeg -f avfoundation -list_devices true -i ""` to check.')

    if output_path:
        out = Path(output_path)
    else:
        DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out = DEFAULT_OUTPUT_DIR / f"recording_{time.strftime('%Y%m%d_%H%M%S')}.mov"
    out.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "avfoundation", "-framerate", str(framerate), "-i", device,
        # -vf format=yuv420p forces the conversion via swscale downstream of
        # capture; passing -pix_fmt yuv420p directly makes ffmpeg demand it
        # from the avfoundation input itself, which this device doesn't
        # support (only uyvy422/yuyv422/nv12/0rgb/bgr0) and fails instantly.
        "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        str(out),
    ]
    log_path = out.with_suffix(out.suffix + ".ffmpeg.log")
    log_file = log_path.open("w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT)

    time.sleep(1.0)
    if proc.poll() is not None:
        log_file.close()
        err = log_path.read_text()[-2000:] if log_path.exists() else "(no log)"
        return f"Error: ffmpeg exited immediately (code {proc.returncode}). Log:\n{err}"

    global _active_proc
    _active_proc = proc
    state = {"pid": proc.pid, "output_path": str(out), "started_at": time.time(), "log_path": str(log_path)}
    _save_state(state)
    _log({"tool": "start_recording", "output_path": str(out), "pid": proc.pid, "device": device, "framerate": framerate})
    return f"Recording started: {out}\nRun the demo now, then call stop_recording when done."


@mcp.tool()
def stop_recording() -> str:
    """Stop the in-progress screen recording started by start_recording and
    finalize the video file. Sends SIGINT (ffmpeg's clean-quit signal) and
    waits for it to exit so the file's trailer is written properly before
    handing the path back.
    """
    global _active_proc
    state = _load_state()
    pid = state.get("pid")
    output_path = state.get("output_path")
    if not pid or not output_path:
        return "Error: no recording is currently running (nothing in state)."

    if _active_proc is not None and _active_proc.pid == pid:
        # Normal path: we hold the real Popen handle, so wait() properly
        # reaps the child instead of just signal-probing a pid, which
        # can't tell a zombie (already exited, not yet reaped) from a
        # process that's genuinely still running.
        _active_proc.send_signal(signal.SIGINT)
        try:
            _active_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _active_proc.kill()
            _active_proc.wait(timeout=5)
            _active_proc = None
            _clear_state()
            return f"Warning: ffmpeg did not exit cleanly within 10s and was force-killed. {output_path} may be corrupt, check it before using."
        _active_proc = None
    else:
        # This server process restarted since start_recording ran, so there's
        # no live Popen handle to wait() on - fall back to signaling the pid
        # directly. A dead-but-unreaped child elsewhere looks "alive" to
        # os.kill(pid, 0), so this path can't fully rule out a zombie; if the
        # file comes out corrupt, that's why.
        if not _pid_alive(pid):
            _clear_state()
            return f"Recording process (pid {pid}) was already gone. Check {output_path} manually, it may be corrupt."
        os.kill(pid, signal.SIGINT)
        for _ in range(100):  # up to ~10s
            if not _pid_alive(pid):
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
            _clear_state()
            return f"Warning: ffmpeg did not exit cleanly within 10s and was force-killed. {output_path} may be corrupt, check it before using."

    _clear_state()
    duration = _ffprobe_duration(output_path)
    out_path = Path(output_path)
    size_mb = out_path.stat().st_size / (1024 * 1024) if out_path.exists() else 0
    _log({"tool": "stop_recording", "output_path": output_path, "duration_s": duration, "size_mb": round(size_mb, 1)})
    return (f"Recording saved: {output_path}\nDuration: {duration:.1f}s, size: {size_mb:.1f}MB\n"
            f"Feed it to transcribe_video + cut_video next if it needs trimming.")


@mcp.tool()
def recording_status() -> str:
    """Check whether a screen recording is currently running, and if so,
    how long it's been going and which file it's writing to."""
    state = _load_state()
    pid = state.get("pid")
    if not pid or not _pid_alive(pid):
        if pid:
            _clear_state()
        return "No recording is currently running."
    elapsed = time.time() - state.get("started_at", time.time())
    return f"Recording in progress: {state.get('output_path')} (pid {pid}, {elapsed:.0f}s elapsed)"


if __name__ == "__main__":
    mcp.run()
