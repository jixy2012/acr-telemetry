"""Record a video of every run with OBS, synced to the run's own clock.

OBS Studio 28+ ships obs-websocket v5, a JSON-over-WebSocket remote control on
localhost:4455 (Tools -> WebSocket Server Settings). The logger already knows
exactly when a run starts, pauses and ends, so it drives the recording and
writes down where in the video each moment of the run landed.

Two design rules carry over from the recorder:

- **Video never costs a sample.** Every failure here -- OBS not running, a bad
  password, OBS closing mid-stage -- is reported once and switches video off
  until the next run. Nothing in this module may raise into the capture loop.
- **Measure the sync, never assume it.** OBS takes a variable moment to start
  encoding, and the run's clock stops while the game is paused while the video
  does not stop instantly. So the offset is sampled, not assumed: a run gets a
  pair after every start and resume, and one every `SYNC_EVERY_S` while
  driving, so a reader can see any drift rather than inherit it.

Each pair holds two independent readings of where the video is:

- **reported**: OBS's own ``outputDuration``. It counts only frames already
  encoded and written, so it trails the picture by however many frames are in
  the encoder. Read against the game's stage timer in the frame, that was a
  steady 1.006-1.037 s on one run.
- **live**: the time since OBS signalled that recording started, minus the time
  it signalled it was paused. OBS stamps those signals itself, the logger reads
  them the moment they arrive, and the encoder's backlog does not enter into
  it.

Their difference is the encoder lag on that run, measured rather than assumed,
so if it ever changes between runs or within one, the data shows it.

Stdlib only, like the rest of the capture path: a dependency that fails to
import must not be able to stop the logger.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

# The first pair is taken shortly after start/resume rather than at once: until
# the encoder has produced a frame, OBS reports a duration of 0 and the pair
# would be meaningless.
FIRST_SYNC_AFTER_S = 1.0
SYNC_EVERY_S = 30.0
# How long to wait for OBS to signal that a start, pause or resume took effect.
# It normally arrives within a frame or two of the request.
SIGNAL_TIMEOUT_S = 3.0
# obs-websocket's Outputs event category, which carries RecordStateChanged.
_OUTPUT_EVENTS = 1 << 6
# Generous, because nothing waits on it but the worker thread: StopRecord does
# not answer until OBS has finalised the file, which can take seconds.
IO_TIMEOUT_S = 10.0


class ObsError(Exception):
    pass


# How long OBS gets to come up after the logger starts it. A cold start with a
# game capture source takes a few seconds; the wait ends as soon as the
# WebSocket port answers.
OBS_START_WAIT_S = 30.0
_LOCAL = ("localhost", "127.0.0.1", "::1")
_launch_lock = threading.Lock()


def _obs_exe():
    """obs64.exe from the installer's registry key, else the default path."""
    from pathlib import Path

    roots = []
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio") as key:
                roots.append(Path(winreg.QueryValue(key, None)))
        except OSError:
            pass
        roots.append(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "obs-studio")
    for root in roots:
        exe = root / "bin" / "64bit" / "obs64.exe"
        if exe.is_file():
            return exe
    return None


def _port_open(host: str, port: int) -> bool:
    try:
        socket.create_connection((host, port), timeout=0.5).close()
        return True
    except OSError:
        return False


def _ready(settings: "ObsSettings") -> bool:
    """True once OBS answers requests. Its WebSocket port opens a few seconds
    before it has finished loading, and until then every request is refused
    with "not ready"."""
    if not _port_open(settings.host, settings.port):
        return False
    client = ObsClient(**vars(settings), timeout=2.0)
    try:
        client.connect()
        client.request("GetVersion")
        return True
    except ObsError:
        return False
    finally:
        client.close()


def ensure_obs(settings: "ObsSettings", say: Callable[[str], None] = print) -> bool:
    """Start OBS if it is installed here and not running. True once its
    WebSocket server answers.

    Only for an OBS on this machine: a remote host is someone else's to start.
    Started minimised to the tray, and with the shutdown check off so a crash
    last time cannot leave it waiting on a "start in safe mode?" dialog that
    nobody is looking at. Safe to call from several threads; one launch wins.
    """
    if settings.host not in _LOCAL:
        return _port_open(settings.host, settings.port)
    with _launch_lock:
        if _port_open(settings.host, settings.port):
            return True
        exe = _obs_exe()
        if exe is None:
            return False
        say("starting OBS…")
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            # OBS looks for its data relative to the working directory, so it
            # must start in its own bin folder.
            subprocess.Popen(
                [str(exe), "--minimize-to-tray", "--disable-shutdown-check"],
                cwd=exe.parent, creationflags=flags, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            say(f"WARNING — could not start OBS: {exc}")
            return False
        deadline = time.perf_counter() + OBS_START_WAIT_S
        while time.perf_counter() < deadline:
            if _ready(settings):
                say("OBS is up")
                return True
            time.sleep(0.5)
        say(f"WARNING — started OBS, but its WebSocket server did not answer within "
            f"{OBS_START_WAIT_S:.0f} s. Is it enabled under Tools -> WebSocket Server Settings?")
        return False


# How often the logger checks OBS is still open. A local port probe, so cheap.
OBS_WATCH_S = 5.0


def keep_obs_up(settings: "ObsSettings", say: Callable[[str], None] = print,
                every: float = OBS_WATCH_S) -> None:
    """For the life of the logger, start OBS whenever it isn't running.

    Started at launch and checked every few seconds, so a closed OBS is back
    long before the next run and a run never waits for it to boot. After a
    launch that failed, it waits a minute before trying again, so a broken
    install isn't relaunched every five seconds.
    """
    while True:
        ok = ensure_obs(settings, say)
        time.sleep(every if ok else 60.0)


class ObsClient:
    """The smallest obs-websocket v5 client that does the job.

    Subscribes to output events only, for RecordStateChanged. Events are kept
    with the moment they were read, and :meth:`wait_event` is called straight
    after the request that causes one, while the client is actively reading,
    so that moment is when it arrived. Each request blocks for one round trip
    on localhost, typically a millisecond or two.
    """

    def __init__(self, host: str, port: int, password: str | None,
                 timeout: float = IO_TIMEOUT_S):
        self.host, self.port, self.password = host, port, password
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._next_id = 0
        # (perf_counter when read, eventType, eventData)
        self.events: list[tuple[float, str, dict]] = []

    # ---- connection ---------------------------------------------------------
    def connect(self) -> None:
        try:
            self._sock = socket.create_connection(
                (self.host, self.port), timeout=self.timeout
            )
        except OSError as exc:
            raise ObsError(
                f"cannot reach OBS at {self.host}:{self.port} ({exc.strerror or exc}) "
                "-- is OBS running with its WebSocket server enabled?"
            ) from None
        self._sock.settimeout(self.timeout)
        self._handshake()

        hello = self._recv_json()
        if hello.get("op") != 0:
            raise ObsError(f"expected Hello from OBS, got op {hello.get('op')}")
        identify = {"rpcVersion": 1, "eventSubscriptions": _OUTPUT_EVENTS}
        auth = hello["d"].get("authentication")
        if auth:
            if not self.password:
                raise ObsError(
                    "OBS asks for a password: pass --obs-password or set "
                    "ACR_OBS_PASSWORD (Tools -> WebSocket Server Settings -> "
                    "Show Connect Info)"
                )
            secret = base64.b64encode(
                hashlib.sha256((self.password + auth["salt"]).encode()).digest()
            )
            identify["authentication"] = base64.b64encode(
                hashlib.sha256(secret + auth["challenge"].encode()).digest()
            ).decode()
        self._send_json({"op": 1, "d": identify})
        try:
            reply = self._recv_json()
        except ObsError:
            # OBS answers a wrong password by closing the socket.
            raise ObsError("OBS rejected the connection -- wrong password?") from None
        if reply.get("op") != 2:
            raise ObsError(f"OBS did not identify us (op {reply.get('op')})")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except ObsError:
                pass
            self._sock.close()
            self._sock = None

    def request(self, kind: str, data: dict | None = None) -> tuple[dict, float]:
        """Send one request. Returns (responseData, perf_counter at midpoint).

        The midpoint of the round trip is the best estimate of when OBS read
        its own state, which is what a sync pair needs.
        """
        self._next_id += 1
        rid = str(self._next_id)
        msg = {"op": 6, "d": {"requestType": kind, "requestId": rid}}
        if data:
            msg["d"]["requestData"] = data
        sent = time.perf_counter()
        self._send_json(msg)
        while True:
            reply = self._recv_json()
            if reply.get("op") == 7 and reply["d"].get("requestId") == rid:
                break
            self._keep_event(reply)
        done = time.perf_counter()
        status = reply["d"]["requestStatus"]
        if not status.get("result"):
            raise ObsError(
                f"{kind} failed: {status.get('comment') or 'code ' + str(status.get('code'))}"
            )
        return reply["d"].get("responseData") or {}, (sent + done) / 2

    def _keep_event(self, message: dict) -> None:
        if message.get("op") == 5:
            d = message["d"]
            self.events.append((time.perf_counter(), d.get("eventType"), d.get("eventData") or {}))

    def wait_record_state(self, state: str, timeout: float) -> float | None:
        """perf_counter at which OBS's RecordStateChanged to ``state`` arrived,
        or None if it did not within ``timeout``.

        ``state`` is the suffix of obs-websocket's outputState, e.g. "STARTED".
        """
        want = f"OBS_WEBSOCKET_OUTPUT_{state}"

        def found() -> float | None:
            for i, (at, kind, data) in enumerate(self.events):
                if kind == "RecordStateChanged" and data.get("outputState") == want:
                    del self.events[: i + 1]
                    return at
            return None

        deadline = time.perf_counter() + timeout
        hit = found()
        while hit is None:
            left = deadline - time.perf_counter()
            if left <= 0:
                return None
            # Wait for data with select rather than a socket timeout, so a
            # timeout can never land halfway through reading a frame.
            if not self._buf:
                readable, _, _ = select.select([self._sock], [], [], left)
                if not readable:
                    return None
            self._keep_event(self._recv_json())
            hit = found()
        return hit

    # ---- WebSocket framing (RFC 6455, client side) --------------------------
    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        self._sock.sendall(
            (
                f"GET / HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Protocol: obswebsocket.json\r\n\r\n"
            ).encode()
        )
        while b"\r\n\r\n" not in self._buf:
            self._fill()
        head, self._buf = self._buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status + b" ":
            raise ObsError(f"not an obs-websocket server ({status.decode(errors='replace')})")

    def _fill(self) -> None:
        try:
            chunk = self._sock.recv(65536)
        except OSError as exc:
            raise ObsError(f"lost connection to OBS ({exc})") from None
        if not chunk:
            raise ObsError("OBS closed the connection")
        self._buf += chunk

    def _take(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 1 << 16:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        # Clients must mask every frame; servers drop unmasked ones.
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self._sock.sendall(head + mask + body)
        except OSError as exc:
            raise ObsError(f"lost connection to OBS ({exc})") from None

    def _send_json(self, obj: dict) -> None:
        self._send_frame(0x1, json.dumps(obj).encode())

    def _recv_json(self) -> dict:
        message = b""
        while True:
            b0, b1 = self._take(2)
            opcode, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                (n,) = struct.unpack("!H", self._take(2))
            elif n == 127:
                (n,) = struct.unpack("!Q", self._take(8))
            mask = self._take(4) if b1 & 0x80 else None
            payload = self._take(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ObsError("OBS closed the connection")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            message += payload
            if b0 & 0x80:
                return json.loads(message)


@dataclass
class ObsSettings:
    host: str = "localhost"
    port: int = 4455
    password: str | None = None


class RunVideo:
    """One run's recording, driven by the recorder's run lifecycle.

    The capture loop only ever drops a command on a queue or stores two
    floats; a worker thread does all the talking to OBS. A refused connection
    on Windows takes about a second to fail, and StopRecord waits for OBS to
    finalise the file, so doing either inline would stall the loop and lose
    samples to a shared-memory page that is overwritten 330 times a second.

    Every public method is safe to call in any state and never raises. On the
    first failure the reason is kept (it ends up in the run's metadata, so a
    run without video says why) and the rest of the run goes without.
    """

    def __init__(self, settings: ObsSettings, say: Callable[[str], None] = print,
                 on_saved: Callable[[dict], None] | None = None,
                 after: list[RunVideo] = ()):
        self.settings = settings
        self.say = say
        # Recordings still stopping. A restart stops one run and starts the
        # next in the same tick, and if this one asked OBS before the last
        # StopRecord landed it would find OBS busy and record nothing.
        self.after = list(after)
        # Called from the worker once the recording is stopped and OBS has
        # said where the file is, which is after the recorder has written the
        # run's metadata for the last time.
        self.on_saved = on_saved
        self._q: queue.Queue[str] = queue.Queue()
        self._thread = threading.Thread(target=self._work, name="obs", daemon=True)
        self._client: ObsClient | None = None
        self._file: str | None = None
        self._sync: list[list[float]] = []
        self._error: str | None = None
        self._due: float | None = None
        self._active = False
        # perf_counter of OBS's "recording started" signal, the running total
        # of time it signalled paused, and when the current pause began. None
        # for _started means the live reading is unavailable for this run.
        self._started: float | None = None
        self._paused_total = 0.0
        self._paused_at: float | None = None
        # (t_s, perf_counter) from the capture loop's latest live tick, or
        # None while the run clock is stopped. Replaced whole, never mutated,
        # so the worker always reads a consistent pair.
        self._anchor: tuple[float, float] | None = None

    # ---- called from the capture loop: none of these block -----------------
    def start(self) -> None:
        self._thread.start()
        self._q.put("start")

    def pause(self) -> None:
        self._anchor = None
        self._q.put("pause")

    def resume(self) -> None:
        self._q.put("resume")

    def stop(self) -> None:
        self._anchor = None
        self._q.put("stop")

    def tick(self, t_s: float, at: float) -> None:
        """The run clock read `t_s` at perf_counter `at`. Call every live tick."""
        self._anchor = (t_s, at)

    def join(self, timeout: float) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout)

    @property
    def busy(self) -> bool:
        return self._thread.is_alive()

    def meta(self) -> dict:
        return {
            # Absolute path as OBS reported it. None until the recording is
            # stopped, which is when OBS finalises the file.
            "file": self._file,
            # [run t_s, reported video s, live video s] triples, live being
            # None when OBS did not signal a start or pause in time. Between
            # two pairs, video time is t_s - (pair t_s - pair video_s) of the
            # latest pair at or before t_s; a new pair is taken after every
            # resume, the only moment the two clocks step relative to each
            # other. docs/video.md says which reading to use and why.
            "sync": list(self._sync),
            # How far the reported reading trails the live one: the encoder's
            # backlog on this run. Median over the pairs; the pairs have the
            # rest.
            "encoder_lag_s": self._lag(),
            "error": self._error,
        }

    def _lag(self) -> float | None:
        gaps = sorted(p[2] - p[1] for p in self._sync if len(p) > 2 and p[2] is not None)
        return round(gaps[len(gaps) // 2], 3) if gaps else None

    # ---- worker -------------------------------------------------------------
    def _work(self) -> None:
        while True:
            wait = None if self._due is None else max(0.0, self._due - time.perf_counter())
            try:
                cmd = self._q.get(timeout=wait)
            except queue.Empty:
                self._take_sync()
                continue
            if cmd == "start":
                for previous in self.after:
                    previous.join(timeout=10.0)
                self.after = []
                self._start()
            elif cmd == "pause":
                if self._call("PauseRecord"):
                    self._due = None
                    self._paused_at = self._signal("PAUSED")
            elif cmd == "resume":
                if self._call("ResumeRecord"):
                    self._due = time.perf_counter() + FIRST_SYNC_AFTER_S
                    resumed = self._signal("RESUMED")
                    if resumed is not None and self._paused_at is not None:
                        self._paused_total += resumed - self._paused_at
                    self._paused_at = None
            elif cmd == "stop":
                self._stop()
                if self.on_saved is not None:
                    try:
                        self.on_saved(self.meta())
                    except Exception as exc:  # never let a sidecar write kill the thread silently
                        self.say(f"WARNING — could not record the video in the run's .json: {exc}")
                return

    def _start(self) -> None:
        # Normally already running: the logger starts it at launch. This
        # covers OBS being closed between runs.
        ensure_obs(self.settings, self.say)
        try:
            client = ObsClient(**vars(self.settings))
            client.connect()
            status, _ = client.request("GetRecordStatus")
            if status.get("outputActive"):
                # Someone else's recording. Stopping it would be rude, and
                # pairing this run against it would be wrong the moment they
                # stop it themselves.
                client.close()
                self._fail("OBS was already recording, so it was left alone")
                return
            client.request("StartRecord")
            started = client.wait_record_state("STARTED", SIGNAL_TIMEOUT_S)
        except ObsError as exc:
            self._fail(str(exc))
            return
        self._client, self._active = client, True
        self._started = started
        self._due = time.perf_counter() + FIRST_SYNC_AFTER_S
        self.say("● OBS recording")
        if started is None:
            self.say("WARNING — OBS did not signal the recording start; this run "
                     "only gets OBS's reported times, which trail the picture")

    def _take_sync(self) -> None:
        if not self._active:
            self._due = None
            return
        try:
            status, at = self._client.request("GetRecordStatus")
        except ObsError as exc:
            self._fail(str(exc))
            return
        anchor = self._anchor
        duration_ms = status.get("outputDuration") or 0
        # The anchor must be from a tick close to the measurement; a stale one
        # means the run clock stopped (a pause) after it was taken.
        if (
            anchor is not None
            and abs(at - anchor[1]) < 0.25
            and status.get("outputActive")
            and not status.get("outputPaused")
            and duration_ms > 0
        ):
            run_t = anchor[0] + (at - anchor[1])
            live = None
            if self._started is not None:
                live = round(at - self._started - self._paused_total, 3)
            self._sync.append([round(run_t, 3), round(duration_ms / 1000.0, 3), live])
            self._due = time.perf_counter() + SYNC_EVERY_S
        else:
            self._due = time.perf_counter() + FIRST_SYNC_AFTER_S

    def _stop(self) -> None:
        if not self._active:
            return
        try:
            data, _ = self._client.request("StopRecord")
            self._file = data.get("outputPath")
            # StopRecord answers at once, but OBS reports the recording active
            # for about another second, past even its own STOPPED signal. Wait
            # until it isn't: a restart starts the next run immediately, and
            # that run would take this recording for someone else's.
            deadline = time.perf_counter() + IO_TIMEOUT_S
            while time.perf_counter() < deadline:
                status, _ = self._client.request("GetRecordStatus")
                if not status.get("outputActive"):
                    break
                time.sleep(0.05)
        except ObsError as exc:
            self._fail(str(exc))
            return
        self._client.close()
        self._client, self._active, self._due = None, False, None
        lag = self._lag()
        note = f"  (encoder lag {lag:.2f} s, measured)" if lag is not None else ""
        self.say(f"■ OBS saved  {self._file}{note}")

    def _signal(self, state: str) -> float | None:
        """When OBS signalled a pause or resume. A missed one ends the live
        reading for the rest of the run, since every later live value depends
        on the paused total being right."""
        try:
            at = self._client.wait_record_state(state, SIGNAL_TIMEOUT_S)
        except ObsError as exc:
            self._fail(str(exc))
            return None
        if at is None and self._started is not None:
            self._started = None
            self.say(f"WARNING — OBS did not signal {state.lower()}; the rest of "
                     "this run only gets OBS's reported times")
        return at

    def _call(self, kind: str) -> bool:
        if not self._active:
            return False
        try:
            self._client.request(kind)
            return True
        except ObsError as exc:
            self._fail(str(exc))
            return False

    def _fail(self, reason: str) -> None:
        if self._error is None:
            self._error = reason
            self.say(f"WARNING — no video for this run: {reason}")
        if self._client is not None:
            self._client.close()
        self._client, self._active, self._due = None, False, None
