# test2 — 4-hour COLO validation run

`colo_bench.py` runs on the control PC (ezlab), stdlib Python only. Copy this folder to
`~/Mmmsr/playground/test2/`.

```sh
cd ~/Mmmsr/playground/test2
python3 colo_bench.py selftest            # offline code check, no lab needed
python3 colo_bench.py preflight --bot-test  # read-only checks of the real lab
python3 colo_bench.py run --quick         # ~25 min dry run, one failover cycle
python3 colo_bench.py run                 # the real thing, 4 h (asks for confirmation)
python3 colo_bench.py report results/<run-id>   # rebuild summary from raw logs
```

Run it inside `tmux`/`screen`. Ctrl-C finishes cleanly and still writes the report.

## Timeline (defaults)

| phase | length | what happens |
|---|---|---|
| baseline | 15 min | idle pair, steady-state numbers |
| io-io1 | ~3 min | guest fio 4k fsync ×3, dd 512 MiB ×2 |
| load | 40 min | 4 idle Minecraft bots joined, dirty-rate sampled every 2 min |
| failover | up to ~2.7 h | cycles of: trigger → wait for pair loss → wait for auto-rejoin → 7 min dwell |
| io-io2 | ~3 min | same disk benchmark again (drift check) |
| soak | rest (≥ ~15 min) | steady state with bots |

Cycle triggers rotate (roles swap after each cycle, so "primary"/"secondary" is resolved live):
`kill-qemu-secondary, kill-qemu-primary, sysrq-primary, sysrq-secondary, reboot-primary, reboot-secondary`.
`sysrq` (`echo b > /proc/sysrq-trigger`) is an immediate hard reset, the closest scriptable
stand-in for pulling power. A real power pull still needs a human (or a smart PDU).

The failover phase aborts if the pair does not re-form within `--restore-timeout` (600 s);
it never tries to repair things itself — it relies on `colo-watchdog` / `colo-rejoin`.

## Always-on samplers

ICMP to the guest at 5 Hz; Minecraft status ping every 2 s; both state agents every 1 s;
per host every 5 s: load, CPU, direct-link rx/tx bytes, carrier, QEMU CPU/RSS; per guest every
5 s: CPU, MemAvailable, uptime, boot_id, pumpkin NRestarts/RSS; plus a guest-side ledger that
`fsync`s `seq,timestamp` every 0.5 s (gap in seq = lost write, gap in timestamps = guest freeze).

## Output (`results/<run-id>/`)

`summary.md`, `summary.json` (diff these between runs), raw `ping.csv status.csv agents.csv hosts.csv
guest.csv dirty.csv`, `fio.jsonl`, `bots.jsonl`, `cycles.jsonl`, `events.jsonl`, `ledger.txt`,
`cycles/*.journal.txt` (watchdog/rejoin journals per cycle), `guest-kernel-errors.txt`, `run.log`.

## Known limits / things to check

- **Bots are idle.** They log in and answer keepalives; they do not move or build, so dirty-rate
  and chunk-load are lower than with real players. This does not replace the real-client Phase 4 test.
- **Bot packet ids for protocol 777 are unverified.** Login/configuration ids are stable since 1.20.2,
  but the serverbound play keepalive id (`--ka-sb-id`, default 0x1B) is a guess. `preflight --bot-test`
  and the automatic smoke test at the start of `load` tell you if bots get kicked; the run continues
  without bots unless `--force-bots`.
- `x-checkpoint-delay`, watchdog/rejoin/agent units, `/tmp/colo-maintenance`, journald persistence and
  guest tools are checked by `preflight`. Fix FAILs first.
- Clean `reboot` cycles are judged on a loose limit (150 s) because earlier tests saw 60–80 s of guest
  unreachability; `kill-qemu` / `sysrq` are judged on 3 s (`--max-outage-hard`).
- Calc-dirty-rate runs over direct QMP (ports 4444/4445) from ezlab; if blocked it is skipped.

## Report semantics (changed)

- **Phase numbers exclude disturbances.** Failover cycles and *unplanned* pair losses (agents see no primary+secondary pair for >= 10 s outside a cycle), plus 15 s after, are left out of the per-phase table; the `excluded s` figure shows how much was dropped.
- **Unplanned pair-loss events** get their own section (with the matching watchdog/rejoin journal lines) and a checklist line. `host-kernel-<host>.txt` is now collected (OOM / segfault / qemu / I/O error lines) to explain them.
- **Failover cycles** judge the guest ICMP gap *at the failure* (`--max-outage-hard` / `--max-outage-reboot`) separately from the gap while the second node *re-joins* (`--max-outage-reform`, default 15 s).
- **Write stalls**: the ledger section now counts every fsync stall > 2 s, how much of the run was stalled, how often they recur, and the checklist fails if any stall outside a disturbance exceeds `--max-stall` (default 5 s).
- Virtual floppy (`fd0`) read errors in the guest kernel log are ignored.
- A failed dd/fio test is a FAIL (`Disk benchmarks all completed`) instead of a silent `-`.
- The dirty-rate probe no longer holds the (single-client) QMP socket for ~8 s; that used to blind colo-agent/watchdog/rejoin and showed up as fake "unhealthy" samples.
