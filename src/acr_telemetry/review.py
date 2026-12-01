"""Review one run against your others, with its video, in the browser.

Downstream of the recorder like the export, and like the export it never
modifies a run. Everything the page shows is computed here, on request, from
the CSVs and the ``video`` block in each run's ``.json``.

The comparison is by **distance**, never by time. "Braked 18 m earlier" only
means something if both runs are being read at the same piece of road, so every
run is put on one shared grid of metres from the start line, and time becomes a
channel on that grid: when did this run reach this metre.

What counts as a measurement here, and what it is checked against:

* **Distance** is the game's own ``dist_m``. The start line is the earliest
  start among the runs of the stage, exactly as the export defines it.
* **Time at a distance** is the drive clock ``t_s``, zeroed at the instant the
  game's stage clock started. ``t_s`` is smooth where ``stage_clock_s`` is a
  sampled string that repeats values, and zeroing it on the stage clock keeps a
  slow reaction at the start counted as the loss it is. Checked: the time this
  gives at the finish is printed beside the game's official stage time.
* **Video time** comes only from the measured sync pairs the logger wrote. See
  docs/video.md.

Nothing here is a judgement about driving. It says where time went and lets
the page put the video there. Why it went is for the person watching.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .export import (
    Run,
    agreed_finish,
    classify,
    load_run,
    wraps_distance,
)

# Spacing of the shared distance grid. Fine enough that a braking point lands
# within a car's length, coarse enough that a 12 km stage stays a few thousand
# points per channel.
GRID_M = 2.0
# Length of the blocks time loss is measured over: the same 200 m used in the
# segment study that showed losses cluster at the same places run after run.
SEGMENT_M = 200.0
# Load rate. The page draws at the grid, not at the sample rate, so there is no
# point resampling to the export's 100 Hz.
LOAD_HZ = 50

# Channels carried onto the grid for the page, and how many decimals survive
# the trip into JSON.
_CHANNELS = {
    "speed_kmh": 1,
    "gas": 3,
    "brake": 3,
    "steer": 3,
    "car_x": 1,
    "car_z": 1,
}

# Statuses a run can be compared *against*. A reset or aborted run is a fine
# thing to review, and a useless yardstick.
_REFERENCE_OK = {"clean"}


@dataclass
class Candidate:
    """One recorded run of the stage, loaded and labelled."""

    path: Path
    run: Run
    status: str

    @property
    def name(self) -> str:
        return self.path.stem


def find_run(runs_dir: Path, query: str | None) -> Path:
    """Resolve what the user typed to one run's CSV.

    Accepts a path to any of the run's files, a timestamp prefix such as
    ``2026-11-26T20-45`` (or with spaces and colons, as the .json writes it),
    or nothing, which means the newest run that has a video.
    """
    if query:
        direct = Path(query)
        if direct.exists():
            return direct.with_suffix(".csv")
        key = re.sub(r"[ :]", lambda m: "T" if m.group() == " " else "-", query)
        matches = sorted(p for p in runs_dir.glob("*.csv") if p.name.startswith(key))
        if not matches:
            raise LookupError(f"no run in {runs_dir} starts with {query!r}")
        if len(matches) > 1:
            names = ", ".join(p.name[:19] for p in matches[:5])
            raise LookupError(f"{query!r} matches {len(matches)} runs ({names}); be more specific")
        return matches[0]

    for csv_path in sorted(runs_dir.glob("*.csv"), reverse=True):
        meta_path = csv_path.with_suffix(".json")
        if not meta_path.exists():
            continue
        video = json.loads(meta_path.read_text()).get("video") or {}
        if video.get("file"):
            return csv_path
    raise LookupError(f"no run in {runs_dir} has a video yet; record with `log --obs`")


def load_stage(
    target: Path, runs_dir: Path
) -> tuple[Candidate, list[Candidate], float, float | None]:
    """Load the target and every other run of the same stage and car.

    Returns the target, all runs (target included), the start-line distance and
    the finish distance, both in the game's own metres. The finish is None when
    no clean run of the stage carries the per-frame stage clock, since that is
    the only thing that says where the timing stopped.
    """
    meta = json.loads(target.with_suffix(".json").read_text())
    stage, car = meta.get("stage"), meta.get("car")

    paths = []
    for csv_path in sorted(runs_dir.glob("*.csv")):
        meta_path = csv_path.with_suffix(".json")
        if not meta_path.exists():
            continue
        other = json.loads(meta_path.read_text())
        if other.get("stage") == stage and other.get("car") == car:
            paths.append(csv_path)

    loaded: list[tuple[Path, Run]] = []
    for path in paths:
        try:
            loaded.append((path, load_run(path, LOAD_HZ)))
        except (ValueError, KeyError):
            if path.resolve() == target.resolve():
                raise
    runs = [run for _, run in loaded]
    reference_m = max(run.distance_m for run in runs)
    start_m = min(run.start_distance_m for run in runs)
    spline = meta.get("stage_length_m", 0.0)
    if wraps_distance(runs, spline):
        raise ValueError(f"{stage} is a circuit; review works on point-to-point stages")

    candidates = [
        Candidate(path, run, classify(run, reference_m, start_m)) for path, run in loaded
    ]
    finish_m, _ = agreed_finish([c.run for c in candidates if c.status in _REFERENCE_OK])

    (chosen,) = [c for c in candidates if c.path.resolve() == target.resolve()]
    return chosen, candidates, start_m, finish_m


def clock_zero(run: Run) -> float | None:
    """The ``t_s`` at which the game's stage clock started, or None.

    Taken from the first sample where the clock reads a few tenths, so a repeat
    of the formatted string at the very start cannot shift it. Checked on every
    run with a clock: the time this gives at the finish matches the game's
    final clock reading to within 0.02 s.
    """
    clock = run.samples.get("stage_clock_s")
    if not clock:
        return None
    for t, c in zip(run.samples["t_s"], clock):
        if c > 0.3:
            return t - c
    return None


def first_reach(run: Run, distance_m: float) -> float | None:
    """The ``t_s`` at which the run first reached a distance, or None."""
    d, t = run.samples["dist_m"], run.samples["t_s"]
    for i in range(1, len(d)):
        if d[i] >= distance_m:
            span = d[i] - d[i - 1]
            f = (distance_m - d[i - 1]) / span if span > 0 else 1.0
            return t[i - 1] + min(max(f, 0.0), 1.0) * (t[i] - t[i - 1])
    return None


def timing_zero(run: Run, finish_m: float | None) -> tuple[float, str]:
    """Where this run's stage time starts on its ``t_s`` axis, and how that
    was decided.

    ``clock``: the game's per-frame stage clock, on every run since
    10 September 2026.

    ``official``: older runs have no per-frame clock, but they do have the
    game's final stage time in the .json, and the finish distance is known
    from the clocked runs. The zero is whatever makes the time at the finish
    equal the official time, so the whole run is on the game's own timing.

    ``approx``: neither, so time runs from the first sample, half a second
    before the car moved. A slow start is not counted, and the page says so.
    """
    zero = clock_zero(run)
    if zero is not None:
        return zero, "clock"
    official = stage_time_s(run.meta)
    reached = first_reach(run, finish_m) if finish_m is not None else None
    if official and reached is not None and run.finished is not False:
        return reached - official, "official"
    return run.samples["t_s"][0], "approx"


def on_grid(run: Run, zero: float, start_m: float, end_m: float) -> dict[str, list]:
    """Put a run on the shared distance grid.

    Each grid point takes the moment the car *first* reached that metre. Using
    the running maximum of distance means a spin, a stop or a stretch driven
    backwards does not fold the axis over itself: the time simply jumps at the
    point where the car finally got past.

    Points the run never reached are ``None``.
    """
    d = run.samples["dist_m"]
    t = run.samples["t_s"]
    count = int((end_m - start_m) / GRID_M) + 1
    out: dict[str, list] = {"t": [None] * count, "ts": [None] * count}
    for key in _CHANNELS:
        out[key] = [None] * count

    reach = -1e18
    g = 0
    for i in range(1, len(d)):
        if d[i] <= reach:
            continue
        lo = max(d[i - 1], reach)
        reach = d[i]
        while g < count and start_m + g * GRID_M <= reach:
            x = start_m + g * GRID_M
            if x >= lo:
                span = d[i] - d[i - 1]
                f = (x - d[i - 1]) / span if span > 0 else 1.0
                f = min(max(f, 0.0), 1.0)
                ts = t[i - 1] + f * (t[i] - t[i - 1])
                out["ts"][g] = round(ts, 3)
                out["t"][g] = round(ts - zero, 3)
                for key, places in _CHANNELS.items():
                    a, b = run.samples[key][i - 1], run.samples[key][i]
                    out[key][g] = round(a + f * (b - a), places)
            g += 1
    return out


def stage_time_s(meta: dict) -> float | None:
    """The game's official stage time from the .json, as seconds."""
    text = meta.get("stage_time")
    if not text:
        return None
    minutes, seconds = text.split(":")
    return int(minutes) * 60 + float(seconds)


# The review's own notes about a run live beside it in this file, never in the
# run's .json, which belongs to the logger.
REVIEW_SUFFIX = ".review.json"


def sidecar(csv_path: Path) -> Path:
    return csv_path.with_name(csv_path.stem + REVIEW_SUFFIX)


def video_lag(target_csv: Path, runs_dir: Path) -> dict:
    """How far the frame on screen trails the logger's sync pairs, in seconds.

    The pairs are measured with OBS's ``outputDuration``, which counts frames
    already encoded and written. Frames still in the encoder are not counted, so
    the frame being captured at that instant lands later in the file than the
    pair says. Read against the game's own stage timer, which is burned into
    every frame, the gap was 1.006-1.037 s at four points across one run: no
    drift, one constant lag for an encoder setup.

    Runs logged since the logger reads OBS's own start and pause signals carry
    a live reading beside the reported one, and need nothing from here. For
    older runs the lag is calibrated, not assumed. The page lets you read the timer off
    any paused frame, and the result is saved in this run's sidecar. A run with
    no calibration of its own borrows the most recent one, and says so, since
    the lag belongs to the OBS settings rather than to a run.
    """
    meta = json.loads(target_csv.with_suffix(".json").read_text())
    sync = (meta.get("video") or {}).get("sync") or []
    if sync and all(len(p) > 2 and p[2] is not None for p in sync):
        # Logged since the logger started reading OBS's own start and pause
        # signals: the live reading needs no correction, and the reported one
        # is only kept to show what the lag was.
        return {"lag_s": 0.0, "source": "logger", "column": 2,
                "encoder_lag_s": (meta.get("video") or {}).get("encoder_lag_s")}
    own = sidecar(target_csv)
    if own.exists():
        lag = json.loads(own.read_text()).get("video_lag_s")
        if lag is not None:
            return {"lag_s": lag, "source": "this run", "column": 1}
    others = sorted(runs_dir.glob("*" + REVIEW_SUFFIX), key=lambda p: p.stat().st_mtime)
    for path in reversed(others):
        lag = json.loads(path.read_text()).get("video_lag_s")
        if lag is not None:
            return {"lag_s": lag, "source": path.name[:16].replace("T", " "), "column": 1}
    return {"lag_s": 0.0, "source": None, "column": 1}


def save_lag(target_csv: Path, lag_s: float, hud_s: float, video_s: float) -> None:
    """Store a calibration, keeping whatever else the sidecar holds."""
    path = sidecar(target_csv)
    data = json.loads(path.read_text()) if path.exists() else {}
    data["video_lag_s"] = round(lag_s, 3)
    data["video_lag_from"] = {"stage_timer_s": hud_s, "video_s": round(video_s, 3)}
    path.write_text(json.dumps(data, indent=2))


def load_calls(target_csv: Path) -> list[dict]:
    """The pace-note calls marked on this run from the page, oldest first.

    Each is ``{"ts": drive-clock seconds, "video_s": where the video was}``.
    The game doesn't expose its pace notes, so the only record of when a call
    came is the person pressing a key as they hear it on the video.
    """
    path = sidecar(target_csv)
    if not path.exists():
        return []
    return json.loads(path.read_text()).get("calls") or []


def save_calls(target_csv: Path, calls: list[dict]) -> None:
    """Replace the marked calls, keeping whatever else the sidecar holds."""
    path = sidecar(target_csv)
    data = json.loads(path.read_text()) if path.exists() else {}
    data["calls"] = sorted(
        ({"ts": round(float(c["ts"]), 3), "video_s": round(float(c["video_s"]), 3)} for c in calls),
        key=lambda c: c["ts"],
    )
    path.write_text(json.dumps(data, indent=2))


def build(target_csv: Path, runs_dir: Path) -> dict:
    """Everything the page needs, as one JSON-able dict."""
    chosen, candidates, start_m, finish_m = load_stage(target_csv, runs_dir)
    end_m = max(c.run.end_distance_m for c in candidates)

    runs = []
    for c in candidates:
        zero, timing = timing_zero(c.run, finish_m)
        grid = on_grid(c.run, zero, start_m, end_m)
        reached = first_reach(c.run, finish_m) if finish_m is not None else None
        finish_t = round(reached - zero, 3) if reached is not None else None
        runs.append(
            {
                "id": c.name,
                "label": c.name[:16].replace("T", " "),
                "status": c.status,
                "finish_t": finish_t,
                "official_t": stage_time_s(c.run.meta) if c.status == "clean" else None,
                "timing": timing,
                "is_target": c is chosen,
                "grid": grid,
            }
        )

    video = chosen.run.meta.get("video") or {}
    return {
        "stage": chosen.run.meta.get("stage"),
        "car": chosen.run.meta.get("car"),
        "started_at": chosen.run.meta.get("started_at"),
        "grid_m": GRID_M,
        "segment_m": SEGMENT_M,
        "start_m": round(start_m, 2),
        "finish_at": round(finish_m - start_m, 1) if finish_m is not None else None,
        "video": {
            "available": bool(video.get("file")) and Path(video["file"]).exists(),
            "file": video.get("file"),
            "sync": video.get("sync") or [],
            "error": video.get("error"),
            **video_lag(target_csv, runs_dir),
        },
        "runs": runs,
        "calls": load_calls(target_csv),
    }


# --- the local server ------------------------------------------------------
#
# A server rather than a file:// page for one reason: the browser can only seek
# inside a 1 GB recording if it may ask for byte ranges, and file:// gives no
# control over that. It binds to 127.0.0.1 and serves exactly three things --
# the page, this run's data, and this run's video -- so nothing else on disk
# is reachable through it.

_VIDEO_TYPES = {".mp4": "video/mp4", ".mkv": "video/x-matroska", ".mov": "video/quicktime"}
_CHUNK = 1 << 20


def serve(data: dict, target_csv: Path, port: int = 0, open_browser: bool = True) -> None:
    """Serve the review page until Ctrl+C."""
    import webbrowser
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from importlib.resources import files

    page = files(__package__).joinpath("review.html").read_bytes()
    video = Path(data["video"]["file"]) if data["video"]["available"] else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # the browser asks for ranges constantly
            pass

        def _send(self, status: int, ctype: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            route = self.path.split("?", 1)[0]
            try:
                if route == "/":
                    self._send(200, "text/html; charset=utf-8", page)
                elif route == "/ping":
                    self._send(200, "text/plain", b"ok")
                elif route == "/data.json":
                    # Read the lag fresh, so a calibration saved from the page
                    # survives a reload.
                    data["video"].update(video_lag(target_csv, target_csv.parent))
                    data["calls"] = load_calls(target_csv)
                    body = json.dumps(data, separators=(",", ":")).encode()
                    self._send(200, "application/json", body)
                elif route == "/video" and video is not None:
                    self._video()
                else:
                    self._send(404, "text/plain", b"not found")
            except (ConnectionError, OSError):
                pass  # a seek abandons the previous request mid-stream

        def do_POST(self) -> None:
            if self.path == "/calls":
                self._calls()
                return
            if self.path != "/calibration":
                self._send(404, "text/plain", b"not found")
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                got = json.loads(self.rfile.read(length))
                lag, hud, at = float(got["lag_s"]), float(got["hud_s"]), float(got["video_s"])
            except (ValueError, KeyError, TypeError):
                self._send(400, "text/plain", b"bad calibration")
                return
            save_lag(target_csv, lag, hud, at)
            self._send(200, "application/json", b'{"ok":true}')

        def _calls(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                calls = json.loads(self.rfile.read(length))["calls"]
                save_calls(target_csv, calls)
            except (ValueError, KeyError, TypeError):
                self._send(400, "text/plain", b"bad calls")
                return
            self._send(200, "application/json", b'{"ok":true}')

        def _video(self) -> None:
            size = video.stat().st_size
            start, end = 0, size - 1
            ranged = self.headers.get("Range", "")
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", ranged.strip())
            if match and (match.group(1) or match.group(2)):
                if match.group(1):
                    start = int(match.group(1))
                    if match.group(2):
                        end = min(int(match.group(2)), size - 1)
                else:  # suffix range: the last N bytes
                    start = max(0, size - int(match.group(2)))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", _VIDEO_TYPES.get(video.suffix.lower(), "video/mp4"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            with video.open("rb") as handle:
                handle.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = handle.read(min(_CHUNK, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"review page at {url}  (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()
