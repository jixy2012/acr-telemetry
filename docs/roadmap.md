# Roadmap

- [x] MoTeC `.ld` export, ported from [`sim-to-motec`](https://github.com/GeekyDeaks/sim-to-motec),
      round-trip verified against [`gotzl/ldparser`](https://github.com/gotzl/ldparser).
- [x] Raw capture layer, verbatim shared-memory pages alongside the CSV.
- [ ] Channel ledger: scan the raw archive and report, per field, whether it
      ever varies and across how many cars, stages and game versions. Makes
      patch day a one-command diff. A field that never moves is reported as
      *not observed to vary*, never as "disabled": `turbo` reads zero on a
      naturally aspirated car and `numberOfTyresOut` reads zero if you stay on
      the road, and neither is evidence about the game.
- [ ] Export reads the ledger, so flat channels are marked rather than dropped.
- [x] Delta-over-distance between two runs on the same stage: `review`, a
      browser page with the run's video beside it. See [Review](review.md).
- [ ] Review stage 2: measured flags per loss (braking point, slowest point,
      coasting, lifts, oversteer, extra steering), notes saved per loss, and
      repeat leaks marked across all runs of a stage.
- [ ] Review stage 3: progress across sessions, leak by leak.
- [x] Logger: measure where the video is from OBS's own start and pause
      signals, so new runs need no calibration.
- [ ] Derived channels: coast time while yaw is stable, steering corrections
      with stage geometry removed, understeer/oversteer balance.
