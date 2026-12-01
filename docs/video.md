# Video

`log --obs` records a video of every run with OBS Studio and writes into the
run's `.json` exactly how that video lines up with the telemetry. The point is
review: telemetry says *where* a run lost time, and the video, with the
co-driver's call on the audio, is what tells you *why*.

## Setting up OBS

Three steps by hand, then one command does the rest.

1. Install [OBS Studio](https://obsproject.com/) 28 or later. obs-websocket is
   built in.
2. In OBS, **Tools → WebSocket Server Settings**: tick *Enable WebSocket
   server* and leave the port at 4455. *Show Connect Info* gives the password.
3. Put the password in a `.env` file in the repo folder. It is gitignored, so
   it stays on this machine:

   ```
   ACR_OBS_PASSWORD=...
   ```

4. From the repo folder:

   ```bash
   uv run acr-telemetry obs-setup
   ```

   Add `--mic Insta360`, or any part of a microphone's name, to pick which mic
   it records. Without it, the mic OBS already uses is kept, and the command
   lists the others.

`obs-setup` starts OBS if it isn't running, checks each part of the setup,
fixes only what differs, and prints `ok`, `changed` or `check` for each. It's
safe to run again at any time, for example after changing OBS settings by hand.

| It makes sure of | Why |
| --- | --- |
| a Game Capture source | the picture is the game |
| Desktop Audio | the co-driver's calls are there |
| a mic, with RNNoise noise suppression | so you can talk through the notes |
| audio track 1: game and mic mixed | the review page plays only the first audio track |
| audio track 2: mic alone | so whether you spoke after a call can be measured later |
| recording writes tracks 1 and 2 | |
| an H.264 encoder and an MP4 or MKV file | so the browser can play it in `review`. It warns rather than changing these |

It ends with a 4 s test recording and reads the file back. It passes only if the
file has a video track and two audio tracks, and then it deletes the file.
`--no-test` skips this. On this machine, with OBS 33.0.3, the setup changed the
track routing and the recorded tracks, and the test file came back with
`vide, soun, soun`.

New sources go into the current scene. Game Capture keeps OBS's default of
capturing any full-screen application, which is how ACR runs. Recordings go
wherever OBS's recording path points, shown in the output. The `.json` stores
the absolute path OBS reports.

What it can't do is turn the WebSocket server on, since that's how it talks to
OBS in the first place.

Then run the logger from the repo folder:

```bash
uv run acr-telemetry log --obs
```

With `--obs`, the logger starts OBS itself if it isn't running, minimised to
the tray, as soon as it launches. It checks every 5 s that OBS is still open
and reopens it if it isn't, so OBS is ready long before a run starts, even if
you closed it in between. Measured: closed and back answering in under 5 s.
Only a run started within seconds of OBS closing waits for it. It only starts an OBS installed on this machine, found through the
installer's registry entry, and passes `--disable-shutdown-check` so a crash
last time can't leave OBS waiting on a safe-mode prompt nobody is looking at.

`log` reads `.env` from the working directory. A variable already set in the
shell takes precedence over the file, and `--obs-password` overrides both. For the
always-on startup logger, add `--obs` to the `log` line in
[`scripts/start-logger.cmd`](../scripts/start-logger.cmd). It runs from the
repo folder, so it picks up the same `.env`.

## What the logger does with OBS

| Run event | OBS |
| --- | --- |
| new run starts | `StartRecord` |
| run suspends (pause menu, or the finish) | `PauseRecord` |
| run resumes after a pause | `ResumeRecord` |
| run is saved | `StopRecord`, and the file's path is noted |

All OBS traffic runs on a background thread. The capture loop only queues
these commands, so a slow, missing or hung OBS can never delay a sample.

One run is one video. A run is only *saved* once the logger knows it will not
resume: when the next run starts, the game closes, or the logger stops. So
after the finish the recording sits paused through the results screen and the
menus, and it is not finalised until then.

If OBS is already recording when a run starts, the logger leaves it alone and
that run has no video. That avoids stopping a recording that someone else
started.

## The sync, in the `.json`

```json
"video": {
  "file": "C:/Users/you/Videos/2026-11-28 18-43-36.mp4",
  "sync": [[1.712, 0.716, 1.001], [31.713, 30.733, 31.002], [421.737, 420.749, 421.026]],
  "encoder_lag_s": 0.273,
  "error": null
}
```

Each `sync` entry is `[t_s, reported_s, live_s]`: run time, OBS's own count,
and where the video really was. A new entry is taken every 30 s.

### A run

From the 18:43 run on 28 November 2026:

```
telemetry  0.0 ──────────────────────────── 428.9
video           0.7 ──────────────────────────── 430.4   (run clock)
           |<-->|                          |<--->|
         0.7 s: data, no video          1.5 s: video, no data
```

- **Offset** = when the video started, on the run clock = `t_s - live_s`.
  It's 0.711 s here.
- **Video time of a sample** = `t_s - offset`, using the latest entry at or
  before that sample.
- The offset is measured on every run, because it depends on how fast OBS
  started recording.
- It stayed at 0.711 s for the whole run, so the two clocks don't drift.
- Checked against the game's on-screen timer at 4 points: within 2–7 ms.

### A pause

```
run clock  ──────────┤ stops              starts ├──────────
video      ───────────────┤ paused              resumed ├───
                     |<-->|                      |<---->|
            1.5 s: video, no data       0.6 s: data, no video
```

- The offset shifts across a pause, so a new entry is taken 1 s after each
  resume.
- `live_s` subtracts the time OBS was paused, taken from its PAUSED and
  RESUMED signals.
- Not yet checked against the timer on a real drive.

### The two readings

- **`live_s`**: the time since OBS signalled "started", minus paused time.
  Each signal is stamped on the logger's clock as it arrives. This is the
  one to use.
- **`reported_s`**: OBS's count of frames already encoded. It trails the
  picture by whatever is still in the encoder, which ranged from 0.27 s to
  1.04 s across runs. It's kept as a check only.
- **`encoder_lag_s`**: the median of `live_s - reported_s`.
- `live_s` is `null` if OBS didn't signal within 3 s. The logger says so at
  the time.
- Runs from `schema_version` 4 have `[t_s, reported_s]` only. `review`
  corrects them with a timer calibration. See
  [Review](review.md#calibrating-the-video).

### When it's empty

- `video` is `null` without `--obs`.
- `error` says why a run has no video, for example OBS not running.
- `file` is `null` until the recording is stopped, which happens when the
  next run starts, the game closes or the logger stops.
