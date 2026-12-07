# COLO validation run 20261207-041139

Started 04:11:53, ended 08:11:47 (4.00 h). Guest `192.168.35.110`, hosts `192.168.35.104` / `192.168.35.105`.

> **3 unplanned pair-loss event(s)** happened outside the failover cycles - see "Unplanned pair-loss events" below. Phase numbers exclude them (and 15 s after), so they do not pollute the steady-state columns.

## Steady-state numbers per phase

Samples inside a failover cycle or an unplanned pair loss (+15 s) are left out; the `excluded` count in the first column says how many seconds of the phase that is.

| phase | min (excluded s) | ICMP rtt p50 / p95 / p99 / max (ms) | ICMP loss | MC status p50 / p95 / max (ms) | MC status fail | repl link MB/s (max of tx/rx, mean / p95 / max, both hosts) | host cpu % mean | qemu cpu % mean | dirty MB/s mean / max |
|---|---|---|---|---|---|---|---|---|---|
| baseline | 15.0 (0) | 2.09 / 75.19 / 107.00 / 189.0 | 0.04% | 346 / 1219 / 2077 | 0.0% | 12.0 / 13.4 / 14.3 | 6.4 | 16.9 | 1.1 / 2.0 |
| io-io1 | 2.2 (0) | 2.12 / 535.00 / 1335.60 / 1729.0 | 8.32% | 921 / 1786 / 3064 | 0.0% | 24.0 / 32.3 / 35.9 | 19.2 | 63.7 | - |
| load | 41.4 (0) | 2.23 / 169.00 / 224.00 / 915.0 | 0.41% | 351 / 1619 / 3729 | 0.0% | 38.9 / 48.5 / 76.6 | 12.5 | 37.7 | 3.9 / 18.0 |
| failover | 118.0 (2054) | 11.90 / 199.00 / 246.03 / 572.0 | 1.07% | 416 / 1757 / 4658 | 0.1% | 46.2 / 55.9 / 66.1 | 12.7 | 37.6 | 2.8 / 6.0 |
| io-io2 | 2.2 (38) | 38.30 / 264.40 / 354.10 / 536.0 | 7.46% | 484 / 1330 / 2039 | 0.0% | 57.2 / 62.6 / 63.9 | 17.4 | 54.7 | - |
| soak | 61.1 (71) | 2.37 / 177.00 / 220.00 / 510.0 | 0.60% | 400 / 1611 / 3447 | 0.1% | 39.4 / 47.5 / 58.5 | 12.4 | 37.7 | 3.3 / 6.0 |

## Guest disk benchmarks (under COLO)

Reference from 2026-12-01 (SSD swap): fsync mean 4.7–6.2 ms, p99 8.7–12.4 ms, 110–160 IOPS, dd 54.4 MB/s.

| block | test | run | IOPS | fsync mean ms | fsync p95 ms | fsync p99 ms | fsync max ms | dd MB/s | note |
|---|---|---|---|---|---|---|---|---|---|
| io1 | T1_fsync4k | 1 | 34.5 | 19.59 | 29.54 | 39.21 | 57.2 | - | python-fallback, n=1036 |
| io1 | T1_fsync4k | 2 | 51.9 | 17.46 | 28.70 | 36.29 | 153.2 | - | python-fallback, n=1557 |
| io1 | T1_fsync4k | 3 | 57.8 | 17.22 | 26.18 | 34.90 | 111.0 | - | python-fallback, n=1734 |
| io1 | T2_dd | 1 | - | - | - | - | - | 57.6 |  |
| io1 | T2_dd | 2 | - | - | - | - | - | 61.0 |  |
| io2 | T1_fsync4k | 1 | 63.6 | 15.63 | 27.36 | 35.59 | 132.7 | - | python-fallback, n=1907 |
| io2 | T1_fsync4k | 2 | 1.1 | 14.25 | 29.81 | 32.28 | 32.3 | - | python-fallback, n=33 (p99 rests on <10 samples) |
| io2 | T1_fsync4k | 3 | - | - | - | - | - | - | **FAILED** bash: line 1: fio: command not found
 |
| io2 | T2_dd | 1 | - | - | - | - | - | 77.3 |  |
| io2 | T2_dd | 2 | - | - | - | - | - | 69.1 |  |

## Failover cycles

| # | trigger | target | pair lost after (s) | pair restored after (s) | guest ICMP gap at failure (s) | guest ICMP gap during re-form (s) | gaps >1 s | MC status max gap (s) | bots survived / total | guest rebooted | ledger seq before→after | verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | kill-qemu-secondary | 192.168.35.104 | 1.2 | 72.2 | 2.14 | 8.05 | 2 | 8.2 | 4/4 | no | 4029→4186 | PASS |
| 2 | kill-qemu-primary | 192.168.35.105 | 0.7 | 80.7 | 1.87 | 8.08 | 2 | 8.2 | 4/4 | no | 4595→4766 | PASS |
| 3 | sysrq-primary | 192.168.35.104 | 8.0 | 162.0 | 1.31 | 8.31 | 2 | 8.2 | 4/4 | no | 5163→5482 | PASS |
| 4 | sysrq-secondary | 192.168.35.105 | 8.0 | 162.0 | 0.97 | 7.88 | 1 | 8.2 | 4/4 | no | 5927→6248 | PASS |
| 5 | reboot-primary | 192.168.35.104 | 0.6 | 163.7 | 2.48 | 7.86 | 2 | 8.2 | 4/4 | no | 6640→6961 | PASS |
| 6 | reboot-secondary | 192.168.35.104 | 0.9 | 160.9 | 2.21 | 7.90 | 2 | 8.2 | 4/4 | no | 7335→7660 | PASS |
| 7 | kill-qemu-secondary | 192.168.35.104 | 0.9 | 84.9 | 1.88 | 7.87 | 2 | 5.1 | 4/4 | no | 8031→8200 | PASS |
| 8 | kill-qemu-primary | 192.168.35.105 | 1.4 | 81.4 | 2.15 | 7.93 | 2 | 8.2 | 4/4 | no | 8577→8741 | PASS |
| 9 | sysrq-primary | 192.168.35.104 | 8.0 | 162.0 | 1.10 | 7.87 | 2 | 8.2 | 4/4 | no | 9113→9435 | PASS |
| 10 | sysrq-secondary | 192.168.35.104 | 8.0 | 165.0 | 1.30 | 7.94 | 2 | 8.2 | 4/4 | no | 9808→10131 | PASS |
| 11 | reboot-primary | 192.168.35.104 | 1.4 | 163.4 | 2.04 | 7.98 | 2 | 8.2 | 4/4 | no | 10587→10914 | PASS |
| 12 | reboot-secondary | 192.168.35.104 | 0.9 | 161.9 | 1.86 | 8.04 | 2 | 8.2 | 4/4 | no | 11284→11609 | PASS |

Hard triggers (kill-qemu, sysrq) are expected to keep the guest reachable within a couple of seconds *at the moment of failure*; the re-form (rejoin of the second node) is judged separately on 15 s. Clean `reboot` triggers were measured at 60–80 s of guest unreachability on 2026-11-20 and are judged on a looser limit.

## Unplanned pair-loss events

The pair stopped being exactly one primary + one secondary for ≥ 10 s while no failover cycle was running. Something other than the benchmark's trigger broke it.

| # | started | pair unhealthy for (s) | phase | guest ICMP gap (s) |
|---|---|---|---|---|
| 1 | 05:35:22 | 98 | failover | 16.3 |
| 2 | 06:44:57 | 100 | failover | 15.9 |
| 3 | 07:10:03 | 93 | io-io2 | 17.5 |

Watchdog/rejoin journal around event 1:
- `192.168.35.104: ezlab.min4 python3[434]: 2026-12-07T05:35:34 the only live QEMU is an unpromoted COLO secondary; waiting for the failover watchdog to promote it`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T05:35:38 auto-detected role: secondary`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T05:35:38 PRIMARY QEMU DOWN: peer QMP port 4445 refused for 1.5s while the host answers -> promoting this secondary`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T05:35:38 recovery complete in 0.353s; guest now served by this host`
- `192.168.35.104: ezlab.min4 python3[434]: 2026-12-07T05:35:49 pair not healthy (primary=completed secondary=None); check 1`
- `192.168.35.104: ezlab.min4 python3[434]: 2026-12-07T05:36:04 pair not healthy (primary=completed secondary=None); check 2`
- `192.168.35.104: ezlab.min4 python3[434]: 2026-12-07T05:36:04 re-forming COLO pair in place (survivor=primary)`
- `192.168.35.104: ezlab.min4 python3[434]: 2026-12-07T05:37:00 re-formed pair in 56.0s`

Watchdog/rejoin journal around event 2:
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T06:45:10 the only live QEMU is an unpromoted COLO secondary; waiting for the failover watchdog to promote it`
- `192.168.35.104: ezlab.min4 python3[436]: 2026-12-07T06:45:12 auto-detected role: secondary`
- `192.168.35.104: ezlab.min4 python3[436]: 2026-12-07T06:45:12 PRIMARY QEMU DOWN: peer QMP port 4445 refused for 1.5s while the host answers -> promoting this secondary`
- `192.168.35.104: ezlab.min4 python3[436]: 2026-12-07T06:45:12 recovery complete in 0.376s; guest now served by this host`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T06:45:25 pair not healthy (primary=completed secondary=None); check 1`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T06:45:40 pair not healthy (primary=completed secondary=None); check 2`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T06:45:40 re-forming COLO pair in place (survivor=primary)`
- `192.168.35.104: ezlab.min4 python3[435]: 2026-12-07T06:46:36 re-formed pair in 55.6s`

Watchdog/rejoin journal around event 3:
- `192.168.35.104: ezlab.min4 python3[429]: 2026-12-07T07:10:06 the only live QEMU is an unpromoted COLO secondary; waiting for the failover watchdog to promote it`
- `192.168.35.104: ezlab.min4 python3[430]: 2026-12-07T07:10:20 auto-detected role: secondary`
- `192.168.35.104: ezlab.min4 python3[430]: 2026-12-07T07:10:20 PRIMARY QEMU DOWN: peer QMP port 4445 refused for 1.5s while the host answers -> promoting this secondary`
- `192.168.35.104: ezlab.min4 python3[430]: 2026-12-07T07:10:20 recovery complete in 0.343s; guest now served by this host`
- `192.168.35.104: ezlab.min4 python3[429]: 2026-12-07T07:10:21 pair not healthy (primary=completed secondary=None); check 1`
- `192.168.35.104: ezlab.min4 python3[429]: 2026-12-07T07:10:36 pair not healthy (primary=completed secondary=None); check 2`
- `192.168.35.104: ezlab.min4 python3[429]: 2026-12-07T07:10:37 re-forming COLO pair in place (survivor=primary)`
- `192.168.35.104: ezlab.min4 python3[429]: 2026-12-07T07:11:35 re-formed pair in 58.2s`

Check what the benchmark was doing at that moment (`run.log`, `fio.jsonl`) and the host-side kernel/QEMU evidence in `host-kernel-*.txt`.

1 short agent/QMP blip(s) (< 10 s, median 3 s) - 0 line up with a dirty-rate probe, which holds the QMP socket. Not counted as pair loss.

## Bot sessions (idle connected players)

11 sessions, 11 reached play state, median session length 61.0 min, longest 160.2 min. Keepalives answered: 888953.

- 7× ConnectionResetError: [Errno 104] Connection reset by peer [stage=play
- 4× still open at end

## Write ledger (guest-side, fsync every 0.5 s)

15805 lines over 239.7 min, last seq 15805, missing 0, duplicates 0. Every acknowledged write is there, but **201 write stalls > 2 s** (fsync blocked) added up to 6072 s = 42% of the run; 185 of them (124.4 s at worst) outside any failover/unplanned disturbance. They recur every ~61 s (median spacing).

| phase | stalls | total stalled (s) | longest (s) |
|---|---|---|---|
| baseline | 22 | 186 | 8.8 |
| io-io1 | 4 | 37 | 13.0 |
| load | 42 | 1181 | 34.9 |
| failover | 70 | 2913 | 124.4 |
| io-io2 | 3 | 58 | 43.5 |
| soak | 59 | 1689 | 40.3 |

Longest stalls (guest clock mapped to ezlab time):

- 124.4 s, 06:31:35 → 06:33:40
- 114.5 s, 06:52:09 → 06:54:03
- 114.0 s, 06:41:41 → 06:43:35
- 111.9 s, 05:32:34 → 05:34:26
- 110.4 s, 05:53:00 → 05:54:50
- 103.2 s, 07:02:13 → 07:03:56
- 96.3 s, 05:42:34 → 05:44:10
- 96.0 s, 06:03:01 → 06:04:37

## Checklist

- **PASS** — Guest never rebooted (single boot_id, uptime monotonic) (boot_ids=1, uptime resets=0)
- **PASS** — No lost acknowledged writes (ledger contiguous) (see ledger section)
- **FAIL** — No guest write stall > 5 s outside failover/unplanned windows (longest 124.4 s, 185 stalls > 2 s, 42% of run stalled)
- **PASS** — All failover cycles passed (0 of 12 cycles failed)
- **FAIL** — No unplanned pair loss outside failover cycles (3 event(s), 291 s (2.32% of non-cycle time); 1 short blip(s) ignored)
- **PASS** — Pumpkin never restarted (NRestarts 0.0 → 0.0)
- **PASS** — No ext4 / block errors in guest kernel log (guest-kernel-errors.txt)
- **PASS** — Minecraft status ping fails < 1 % in steady phases (disturbances excluded) (max 0.11%)
- **PASS** — Guest fsync p99 ≤ 50 ms under COLO (max 39.2 ms - python fallback, few samples: install fio on the guest for a trustworthy p99)
- **FAIL** — Disk benchmarks all completed (io2/T1_fsync4k)

**Overall: FAIL (3 check(s))**

Raw data (CSV/JSONL), per-cycle watchdog/rejoin journals and the guest ledger are next to this file. Diff `summary.json` between runs for like-for-like comparison.
