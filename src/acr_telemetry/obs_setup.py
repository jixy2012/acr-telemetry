"""Put OBS into the setup the logger and the review page expect.

Everything here goes through obs-websocket, so it is the same on every machine
and safe to run again: each step checks first and only changes what differs.
What it can't do is turn the WebSocket server on, since that is how it talks
to OBS in the first place. That one step stays manual. See docs/video.md.

The setup:

* a Game Capture source, so the picture is the game;
* Desktop Audio, which is where the co-driver's calls are;
* a mic with noise suppression, so you can talk through the notes;
* audio track 1 = game and mic mixed, which is the one the review page plays,
  and track 2 = the mic alone, so whether you spoke can be measured later;
* a recording encoder and format a browser can play.

It ends with a 4 s test recording and reads the file back, because a setting
OBS accepted is not proof of what lands in the file.
"""

from __future__ import annotations

import struct
import time
from pathlib import Path
from typing import Callable

from .obs import ObsClient, ObsError, ObsSettings, ensure_obs

# Mixed on 1, voice alone on 2. The review page plays the first audio track.
GAME_TRACKS = {1}
MIC_TRACKS = {1, 2}
# Bitmask of the tracks a recording writes: tracks 1 and 2.
REC_TRACKS = "3"
TEST_RECORD_S = 4.0

_DESKTOP = "wasapi_output_capture"
_MIC = "wasapi_input_capture"
_GAME = "game_capture"
_NOISE = "noise_suppress_filter_v2"
_PLAYABLE_FORMATS = {"mp4", "hybrid_mp4", "fragmented_mp4", "mkv", "mov", "fragmented_mov", "hybrid_mov"}


class Setup:
    def __init__(self, client: ObsClient, say: Callable[[str], None]):
        self.c, self.say = client, say
        self.warnings: list[str] = []

    def r(self, kind: str, data: dict | None = None) -> dict:
        return self.c.request(kind, data)[0]

    def ok(self, text: str) -> None:
        self.say(f"  ok       {text}")

    def changed(self, text: str) -> None:
        self.say(f"  changed  {text}")

    def warn(self, text: str) -> None:
        self.say(f"  check    {text}")
        self.warnings.append(text)

    # ---- sources ----------------------------------------------------------------
    def inputs(self, kind: str) -> list[str]:
        return [i["inputName"] for i in self.r("GetInputList")["inputs"]
                if i["unversionedInputKind"] == kind]

    def ensure_input(self, kind: str, name: str, settings: dict, what: str) -> list[str]:
        found = self.inputs(kind)
        if found:
            self.ok(f"{what}: {', '.join(found)}")
            return found
        scene = self.r("GetCurrentProgramScene")["currentProgramSceneName"]
        self.r("CreateInput", {"sceneName": scene, "inputName": name, "inputKind": kind,
                               "inputSettings": settings, "sceneItemEnabled": True})
        self.changed(f"{what}: added '{name}' to scene '{scene}'")
        return [name]

    def mic_device(self, name: str, want: str | None) -> None:
        items = self.r("GetInputPropertiesListPropertyItems",
                       {"inputName": name, "propertyName": "device_id"})["propertyItems"]
        devices = {i["itemValue"]: i["itemName"] for i in items}
        current = self.r("GetInputSettings", {"inputName": name})["inputSettings"].get("device_id", "default")
        if want:
            hits = [v for v, n in devices.items() if want.lower() in n.lower()]
            if len(hits) != 1:
                raise ObsError(f"--mic {want!r} matches {len(hits)} of: {', '.join(devices.values())}")
            if hits[0] != current:
                self.r("SetInputSettings", {"inputName": name, "inputSettings": {"device_id": hits[0]}})
                self.changed(f"mic device: {devices[hits[0]]}")
                return
        self.ok(f"mic device: {devices.get(current, current)}")
        others = [n for v, n in devices.items() if v not in (current, "default")]
        if not want and others:
            self.say(f"           (others: {'; '.join(others)}. Pick one with --mic)")

    def noise_filter(self, name: str) -> None:
        filters = self.r("GetSourceFilterList", {"sourceName": name})["filters"]
        if any(f["filterKind"] == _NOISE for f in filters):
            self.ok(f"noise suppression on {name}")
            return
        self.r("CreateSourceFilter", {"sourceName": name, "filterName": "Noise Suppression",
                                      "filterKind": _NOISE, "filterSettings": {"method": "rnnoise"}})
        self.changed(f"noise suppression on {name}: added (RNNoise)")

    def tracks(self, name: str, want: set[int], what: str) -> None:
        try:
            have = self.r("GetInputAudioTracks", {"inputName": name})["inputAudioTracks"]
        except ObsError:
            return  # a source with no audio, such as a display capture
        target = {str(i): i in want for i in range(1, 7)}
        label = "+".join(map(str, sorted(want)))
        if have == target:
            self.ok(f"{name} on track {label} ({what})")
            return
        self.r("SetInputAudioTracks", {"inputName": name, "inputAudioTracks": target})
        self.changed(f"{name} on track {label} ({what})")

    # ---- the recording output -----------------------------------------------------
    def param(self, cat: str, name: str) -> str | None:
        return self.r("GetProfileParameter", {"parameterCategory": cat, "parameterName": name})["parameterValue"]

    def recording(self) -> None:
        mode = self.param("Output", "Mode") or "Simple"
        cat = "AdvOut" if mode == "Advanced" else "SimpleOutput"
        if self.param(cat, "RecTracks") == REC_TRACKS:
            self.ok(f"recording writes tracks 1 and 2 ({mode} output mode)")
        else:
            self.r("SetProfileParameter", {"parameterCategory": cat, "parameterName": "RecTracks",
                                           "parameterValue": REC_TRACKS})
            self.changed(f"recording writes tracks 1 and 2 ({mode} output mode)")

        encoder = self.param(cat, "RecEncoder") or ""
        if mode == "Advanced" and encoder in ("", "none"):
            encoder = self.param("AdvOut", "Encoder") or ""
        if any(x in encoder.lower() for x in ("hevc", "av1", "265")):
            self.warn(f"recording encoder is {encoder}; browsers can't play it in review. "
                      "Pick an H.264 encoder under Settings -> Output")
        else:
            self.ok(f"recording encoder {encoder or 'default'} (H.264)")
        fmt = self.param(cat, "RecFormat2") or ""
        if fmt in _PLAYABLE_FORMATS:
            self.ok(f"recording format {fmt}")
        else:
            self.warn(f"recording format is {fmt}; use MP4 under Settings -> Output")
        path = self.param(cat, "RecFilePath" if cat == "AdvOut" else "FilePath")
        self.ok(f"recordings go to {path}")

    # ---- proof -------------------------------------------------------------------
    def test_recording(self) -> None:
        if self.r("GetRecordStatus")["outputActive"]:
            self.warn("OBS is already recording, so the test recording was skipped")
            return
        self.r("StartRecord")
        time.sleep(TEST_RECORD_S)
        path = Path(self.r("StopRecord")["outputPath"])
        kinds = None
        for _ in range(20):  # StopRecord can answer before the file is final
            try:
                kinds = track_kinds(path.read_bytes())
                break
            except (OSError, ValueError):
                time.sleep(0.25)
        audio = (kinds or []).count("soun")
        if kinds is None:
            self.warn(f"couldn't read the test recording at {path}")
            return
        if "vide" in kinds and audio >= 2:
            self.ok(f"test recording: video and {audio} audio tracks")
            try:
                path.unlink()
            except OSError:
                self.say(f"           (couldn't delete the test file {path})")
        else:
            self.warn(f"test recording has {audio} audio track(s), not 2: {path}. In Simple "
                      "output mode, a recording quality of 'Same as stream' may write only "
                      "track 1. Pick another under Settings -> Output -> Recording")


def track_kinds(data: bytes) -> list[str]:
    """Handler types of an MP4's tracks, such as ['vide', 'soun', 'soun']."""

    def boxes(lo: int, hi: int):
        i = lo
        while i + 8 <= hi:
            size, kind = struct.unpack(">I4s", data[i:i + 8])
            head = 8
            if size == 1:
                size, head = struct.unpack(">Q", data[i + 8:i + 16])[0], 16
            elif size == 0:
                size = hi - i
            if size < head:
                raise ValueError("bad box")
            yield kind, i + head, i + size
            i += size

    def find(lo: int, hi: int, path: list[bytes]):
        if not path:
            yield lo, hi
            return
        for kind, s, e in boxes(lo, hi):
            if kind == path[0]:
                yield from find(s, e, path[1:])

    out = [data[s + 8:s + 12].decode("latin1")
           for s, _ in find(0, len(data), [b"moov", b"trak", b"mdia", b"hdlr"])]
    if not out:
        raise ValueError("no tracks yet")
    return out


def run(settings: ObsSettings, mic: str | None = None, test: bool = True,
        say: Callable[[str], None] = print) -> int:
    if not ensure_obs(settings, say):
        say(f"error: can't reach OBS at {settings.host}:{settings.port}. Is it installed, with "
            "Tools -> WebSocket Server Settings -> Enable WebSocket server ticked?")
        return 2
    client = ObsClient(**vars(settings))
    try:
        client.connect()
    except ObsError as exc:
        say(f"error: {exc}")
        return 2
    s = Setup(client, say)
    try:
        say(f"OBS {s.r('GetVersion')['obsVersion']}")
        s.ensure_input(_GAME, "Game Capture", {}, "game capture")
        desktops = s.ensure_input(_DESKTOP, "Desktop Audio", {"device_id": "default"}, "desktop audio")
        mics = s.ensure_input(_MIC, "Mic/Aux", {"device_id": "default"}, "mic")
        s.mic_device(mics[0], mic)
        s.noise_filter(mics[0])
        for name in desktops:
            s.tracks(name, GAME_TRACKS, "game audio")
        for name in s.inputs(_GAME):
            s.tracks(name, GAME_TRACKS, "game audio")
        for name in mics:
            s.tracks(name, MIC_TRACKS, "mixed, and alone")
        s.recording()
        if test:
            s.test_recording()
    except ObsError as exc:
        say(f"error: {exc}")
        return 2
    finally:
        client.close()
    say("done." if not s.warnings else f"done, with {len(s.warnings)} thing(s) to check above.")
    return 0 if not s.warnings else 1
