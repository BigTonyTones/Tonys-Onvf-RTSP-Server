#!/usr/bin/env python3
"""
GPU-decode safety net (issue #73).

MediaMTX starts this small launcher instead of FFmpeg when "Also decode camera
streams on the GPU" is on. It runs the GPU-decoding FFmpeg command and watches
its error output. If the GPU decoder fails (for example an HEVC stream the VA
driver cannot decode), it switches that one stream to the same command with CPU
decoding, so the stream keeps working. GPU encoding stays on either way.

Usage: hw_decode_guard.py <commands.json> <key>
Linux / macOS only. Standalone on purpose: no imports from the app package.
"""
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# Messages FFmpeg prints when a hardware decoder (VAAPI / NVDEC / QSV) breaks.
HW_FAIL_MARKERS = (
    b'hardware accelerator failed to decode picture',
    b'Failed to end picture decode',
    b'Failed to transfer data to output frame',
    b'Failed to sync surface',
    b'hwaccel initialisation returned error',
    b'Failed setup for format vaapi',
    b'Failed setup for format cuda',
    b'Failed setup for format qsv',
    b'No decoder surfaces left',
)
FAILS_BEFORE_FALLBACK = 2
RESTART_DELAY = 2.0

# Upstream MediaMTX path watchdog (issue #81).
# When GridFusion (or a guarded FFmpeg worker) loses an upstream RTSP input to
# EOF or a silent TCP stall, FFmpeg with `eof_action=pass` on a synthetic
# canvas never exits and drops its reader, causing MediaMTX to tear down the
# upstream path while FFmpeg keeps encoding a frozen frame forever.
WATCHDOG_GRACE = 30.0          # Seconds after FFmpeg start before checking upstream paths
WATCHDOG_INTERVAL = 10.0       # Poll interval (seconds)
WATCHDOG_STALL_SECONDS = 30.0  # Unhealthy duration before recycling FFmpeg
WATCHDOG_HTTP_TIMEOUT = 3.0    # Per-request timeout against local MediaMTX API

_child = None
_stopping = False


def _log(msg):
    sys.stderr.write(f'[hw-decode-guard] {msg}\n')
    sys.stderr.flush()


def _stop(signum, _frame):
    global _stopping
    _stopping = True
    if _child and _child.poll() is None:
        try:
            _child.send_signal(signal.SIGINT)
        except Exception:
            pass


def _die_with_parent():
    """Linux: have the kernel kill FFmpeg if this launcher is killed outright."""
    try:
        import ctypes
        ctypes.CDLL('libc.so.6', use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def _fetch_mediamtx_path(api_url, path_name):
    """Query MediaMTX Control API for a single path. Returns dict or None on API error."""
    encoded = urllib.parse.quote(path_name, safe='')
    url = f'{api_url.rstrip("/")}/v3/paths/get/{encoded}'
    try:
        with urllib.request.urlopen(url, timeout=WATCHDOG_HTTP_TIMEOUT) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode('utf-8', errors='replace'))
    except urllib.error.HTTPError as e:
        # 404 means the path doesn't exist in MediaMTX yet (treat as not ready)
        if e.code == 404:
            return {'ready': False, 'readers': [], 'bytesReceived': 0}
        return None
    except Exception:
        # MediaMTX API unreachable / shutting down — don't false-trigger a restart
        return None


def _terminate_child(proc):
    """Gracefully stop FFmpeg (SIGINT -> SIGTERM -> SIGKILL)."""
    if not proc or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)
    except Exception:
        pass
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)
    try:
        proc.terminate()
    except Exception:
        pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)
    try:
        proc.kill()
    except Exception:
        pass


def _run(cmd, name='', watch_paths=None, api_url=''):
    """Run one FFmpeg command, pass its output through. Returns (exit code, hw_failed, watchdog_recycled)."""
    global _child
    hw_failed = False
    watchdog_recycled = False
    stop_watch = threading.Event()

    _child = subprocess.Popen(shlex.split(cmd), stdin=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, preexec_fn=_die_with_parent)
    proc = _child

    watch_thread = None
    if watch_paths and api_url:
        def _watchdog():
            nonlocal watchdog_recycled
            if stop_watch.wait(WATCHDOG_GRACE):
                return
            unhealthy_since = {}
            last_bytes = {}
            last_bytes_ts = {}
            while not _stopping and not stop_watch.is_set() and proc.poll() is None:
                now = time.monotonic()
                for p in watch_paths:
                    if _stopping or stop_watch.is_set() or proc.poll() is not None:
                        return
                    info = _fetch_mediamtx_path(api_url, p)
                    if info is None:
                        continue  # API temporarily unavailable; skip this sample
                    ready = bool(info.get('ready', False))
                    readers = info.get('readers')
                    n_readers = len(readers) if isinstance(readers, list) else -1
                    rx_bytes = info.get('bytesReceived')
                    if rx_bytes is None:
                        rx_bytes = info.get('inboundBytes')

                    bytes_stalled = False
                    if isinstance(rx_bytes, (int, float)):
                        prev = last_bytes.get(p)
                        if prev is None or rx_bytes != prev:
                            last_bytes[p] = rx_bytes
                            last_bytes_ts[p] = now
                        elif (now - last_bytes_ts.get(p, now)) >= WATCHDOG_STALL_SECONDS:
                            bytes_stalled = True

                    unhealthy = (not ready) or (n_readers == 0) or bytes_stalled
                    if unhealthy:
                        if p not in unhealthy_since:
                            unhealthy_since[p] = now
                        elapsed = now - unhealthy_since[p]
                        if elapsed >= WATCHDOG_STALL_SECONDS:
                            reason = []
                            if not ready:
                                reason.append('ready=false')
                            if n_readers == 0:
                                reason.append('readers=0')
                            if bytes_stalled:
                                reason.append(f'bytesReceived stalled at {rx_bytes}')
                            _log(f'{name}: upstream path "{p}" unhealthy ({", ".join(reason)}) '
                                 f'for {int(elapsed)}s — recycling FFmpeg to reconnect.')
                            watchdog_recycled = True
                            _terminate_child(proc)
                            return
                    else:
                        unhealthy_since.pop(p, None)
                if stop_watch.wait(WATCHDOG_INTERVAL):
                    return

        watch_thread = threading.Thread(target=_watchdog, daemon=True)
        watch_thread.start()

    out = getattr(sys.stderr, 'buffer', None)
    tail = b''
    fd = proc.stderr.fileno()
    try:
        while True:
            try:
                chunk = os.read(fd, 8192)
            except InterruptedError:
                continue
            except OSError:
                break
            if not chunk:
                break
            if out:
                try:
                    out.write(chunk)
                    out.flush()
                except Exception:
                    pass
            if not hw_failed:
                window = tail + chunk
                if any(m in window for m in HW_FAIL_MARKERS):
                    hw_failed = True
                tail = window[-200:]
    finally:
        stop_watch.set()
        if watch_thread is not None:
            watch_thread.join(timeout=1.0)
    code = proc.wait()
    return code, hw_failed, watchdog_recycled


def main():
    if len(sys.argv) != 3:
        _log('usage: hw_decode_guard.py <commands.json> <key>')
        return 2
    try:
        with open(sys.argv[1], 'r', encoding='utf-8') as f:
            entry = json.load(f)[sys.argv[2]]
        primary, fallback = entry['primary'], entry['fallback']
        name = entry.get('name') or sys.argv[2]
        watch_paths = entry.get('watch_paths') or []
        api_url = entry.get('api_url') or ''
    except Exception as e:
        _log(f'cannot load command for {sys.argv[2]}: {e}')
        return 2

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    use_fallback = False
    hw_fails = 0
    while not _stopping:
        try:
            code, hw_failed, watchdog_recycled = _run(
                fallback if use_fallback else primary,
                name=name,
                watch_paths=watch_paths,
                api_url=api_url,
            )
        except Exception as e:
            _log(f'{name}: could not start FFmpeg: {e}')
            return 1
        if _stopping:
            break
        if not use_fallback and hw_failed and not watchdog_recycled and primary != fallback:
            hw_fails += 1
            if hw_fails >= FAILS_BEFORE_FALLBACK:
                use_fallback = True
                _log(f'{name}: GPU decoding failed {hw_fails} times. Switching this stream to '
                     f'CPU decoding (GPU encoding stays on) until the server restarts.')
            else:
                _log(f'{name}: GPU decoding failed, retrying once before falling back to CPU decoding.')
        time.sleep(RESTART_DELAY)

    if _child and _child.poll() is None:
        try:
            _child.wait(timeout=3)
        except Exception:
            try:
                _child.kill()
            except Exception:
                pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
