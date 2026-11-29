# Video

`log --obs` records a video of every run with OBS Studio and writes into the
run's `.json` exactly how that video lines up with the telemetry. The point is
review: telemetry says *where* a run lost time, and the video, with the
co-driver's call on the audio, is what tells you *why*.

## Setting up OBS

1. Install [OBS Studio](https://obsproject.com/) 28 or later. obs-websocket is
   built in.
2. **Tools → WebSocket Server Settings**: tick *Enable WebSocket server*. Leave
   the port at 4455. *Show Connect Info* gives the password.
3. Add a *Game Capture* source for ACR, and make sure *Desktop Audio* is
   captured, since that is where the pace notes are. A mic track is worth having
   too, so you can talk through a section while it happens.
4. Pick where recordings go under **Settings → Output → Recording Path**. The
   `.json` stores the absolute path OBS reports.

Put the password in a `.env` file in the repo folder. It is gitignored, so it
stays on this machine:

```
ACR_OBS_PASSWORD=...
```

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

Checked on real OBS: the live reading at the moment the recording stopped was
11.946 s and the file was 11.95 s long, across a 3 s pause. The reported
reading was 0.28 s behind on that clip with no game running, against about a
second while driving, which is why the lag is measured on every run instead of
assumed.


```json
"video": {
  "file": "C:/Users/you/Videos/2026-11-24 20-31-07.mp4",
  "sync": [[2.649, 0.833, 1.871], [7.899, 6.883, 7.902], [37.901, 36.866, 37.904]],
  "encoder_lag_s": 1.019,
  "error": null
}
```

`sync` is a list of `[t_s, reported_s, live_s]`: at run time `t_s`, two
independent readings of where the video was. To find the video time of any
sample, take the latest pair whose `t_s` is at or before it:

```
video_s = sample_t_s - (pair_t_s - pair_live_s)
```

The two readings:

- **`live_s`** is the time since OBS signalled that recording started, minus
  the time it signalled it was paused. The logger subscribes to OBS's
  `RecordStateChanged` events and stamps each one the moment it arrives. This
  is the one to use.
- **`reported_s`** is OBS's own `outputDuration`. It counts only frames OBS has
  already encoded and written, so it trails the picture by whatever is still
  in the encoder. Checked against the game's stage timer, which is in every
  frame, that was 1.006, 1.019, 1.022 and 1.037 s at four points over one run.

Their difference is `encoder_lag_s`, measured on every run rather than assumed
to stay the same. If it changes between runs, or between pairs of one run, the
data shows it.

`live_s` is `null` when OBS didn't signal a start or a pause within 3 s. The
logger says so at the time, and the rest of that run has only the reported
reading.

Runs logged before `live_s` existed (`schema_version` 4) have `[t_s,
reported_s]` pairs. `review` corrects those with a lag calibrated once against
the on-screen timer. See [Review](review.md#calibrating-the-video).

The pairs are measured, not computed from timestamps. Each notes the run clock
at the midpoint of a `GetRecordStatus` round trip. The first is taken a second
after the recording starts, then one every 30 s while driving, so any drift
between the two clocks is visible in the data instead of silently built in.

A pause is the one moment the two clocks step relative to each other: the run
clock stops the instant physics goes dark, but the video keeps running until
the run suspends 1.5 s later, and the run clock restarts 0.6 s before the video
resumes. So a fresh pair is taken a second after every resume. The second or
so straight after an unpause uses the pair from before the pause, and is off
by that step.

`video` is `null` when `--obs` was not given. With `--obs`, it is always
present. `error` explains a run with no video or a partial one, for example
OBS not running or the connection dropping mid-stage. `file` is `null` until
the recording has been stopped.
