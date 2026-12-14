# COLO control tools

`colo.py` prepares and controls the two-node COLO lab:

- `192.168.35.104` is the primary QEMU host and uses `tap2` on `br0`.
- `192.168.35.105` is the secondary QEMU host and uses `tap0` on `br0`.
- `10.0.0.1` (.104) and `10.0.0.2` (.105) are the direct-link addresses used by COLO replication.
- The guest uses `192.168.35.110` and MAC `52:54:00:12:34:56`.

Those are the original roles. After a failover the live pair can be reversed;
the role is whatever QMP reports (`query-colo-status`), not the host address.

The script must be run from a workstation with passwordless SSH access to both
hosts as the `server` user. It also expects passwordless sudo on both hosts for
bridge/TAP setup.

## Commands

```sh
tools/colo.py setup
tools/colo.py start
tools/colo.py status
tools/colo.py failover
tools/colo.py resume-replication [--survivor auto|primary|secondary]
tools/colo.py cleanup --reset-disks
```

`setup` downloads/resizes the guest image, builds the cloud-init seed, copies the
image to `.105` over the direct link, recreates the secondary replication disks,
and creates the two TAP interfaces. Existing QEMU VMs are not killed by `setup`.

`start` runs the required order:

1. stop the stale secondary and recreate its replication disks,
2. start the secondary with NBD and incoming migration,
3. stop the stale primary and start it paused,
4. add the secondary's NBD backing node to the primary,
5. migrate the primary and wait until both sides report `colo`.

`--memory` and `--smp` can be placed before any subcommand. `start` defaults to
1 GiB RAM and one vCPU; a restart therefore resets the guest to cloud-init state
unless the base image is manually preserved. `resume-replication` ignores those
flags and adopts the surviving QEMU's live RAM/vCPU shape, because migration
requires an identical machine.

`resume-replication` is the non-disruptive rejoin. It keeps the surviving guest
running, starts the returning host as a fresh secondary, resyncs the survivor's
disk into it with `drive-mirror`, then re-forms the pair with a COLO migration.
It implements QEMU's "Primary resume replication" and "Secondary resume
replication" sequences, so it works in either direction: after a primary
failover (survivor has the primary topology) or after a secondary promotion
(survivor still has the `f1`/`f2`/`rew0` rewriter, which is removed and replaced
with the primary filters inserted before `rew0`). `--survivor` defaults to
`auto`, which picks the host whose QEMU is running; pass `primary`/`secondary`
explicitly when both or neither are running.

`start` and `resume-replication` set the COLO checkpoint interval to 500 ms
(`--checkpoint-delay`, default `500` ms). COLO withholds guest output until the
next checkpoint; QEMU's 20 s default is longer than Minecraft's client timeout,
so players saw "LAN server" entries that then timed out. The 500 ms interval keeps
the same guest running while staying inside the client timeout. On this pair a
500 ms interval measured a steady ~0.8 s Minecraft status ping.

`failover` promotes the secondary after the primary heartbeat is lost. It stops
the secondary's NBD server, sends `x-colo-lost-heartbeat` to the secondary, waits
for `query-migrate` to report `completed`, and stops the old primary if it is
still listening. Promote the secondary **before** killing the primary; a primary
that disappears without promotion leaves the guest frozen in COLO mode. A
verified direct-link run received 23/23 pings across the handoff with a 0.201 s
maximum gap, so the guest remained reachable throughout.

## Important limitations

- Automatic failover is provided by `colo-watchdog.py` (see below), not by
  QEMU itself. QEMU has no heartbeat daemon; the watchdog supplies the
  missing heartbeat.
- Failover does not reverse roles. Whichever host recovered keeps serving
  the guest. Re-forming a `.104`-primary / `.105`-secondary pair is the job
  of `colo-rejoin.py`.
- Re-forming the pair with `setup` + `start` restarts the guest. Use
  `resume-replication` instead to keep the guest running; it only pauses it
  for the COLO RAM transfer (about 5 s for the 1 GiB guest here), which is
  well inside Minecraft's connection timeout.
- COLO's checkpoint delay defaults to 20 s in QEMU. Always set it to 500 ms
  on a live Minecraft server; otherwise a reachable server still looks like
  a timeout to clients. The tools now do this automatically.
- `cleanup --reset-disks` only recreates replication disks while QEMU is
  stopped.
- A successful migration leaves the original primary's QEMU process in a
  post-migration state; use `cleanup` before starting a fresh pair.
- **COLO disk I/O needs power-loss-protected enterprise storage.** Before
  the 2026-12-01 drive swap, the secondary's 320 GB HDD made COLO guest fsync
  latency 440–660 ms (p99 >1 s) vs 40–53 ms standalone. Both workers now use
  80 GB HPE `VK0080GEYJN` enterprise SATA SSDs with PLP, reducing COLO guest
  fsync latency to 4.7–6.2 ms. Keep both hosts' COLO images and replication
  disks on PLP enterprise SSD/NVMe; roles can swap after failover, so both
  replication targets must be equally fast (see
  `playground/colo-test/RESULTS-2026-11-23.md`).
- **Do not use btrfs for the guest root.** COLO replication corrupted a
  btrfs root twice. The guest now uses ext4, which survived 8 failover /
  rejoin cycles under write load with zero errors (`fsck.ext4 -fn` clean on
  both hosts' images).

## Guest server (Pumpkin)

The workload under test is [Pumpkin](https://github.com/Pumpkin-MC/Pumpkin), a
Rust Minecraft server (it replaced FerrumC once that reached a working state).
The current release is `0.2.2+26.3-26.60`, which speaks Java protocol **777**
(the status ping reports version name `26.3`). Download the x86_64 Linux build
and verify it against the release's checksum file:

```sh
curl -LO https://github.com/Pumpkin-MC/Pumpkin/releases/latest/download/pumpkin-X64-Linux
curl -LO https://github.com/Pumpkin-MC/Pumpkin/releases/latest/download/checksums.sha256
sha256sum -c --ignore-missing checksums.sha256
chmod +x pumpkin-X64-Linux
```

`latest/download/<asset>` keeps working across releases. Use the plain
`pumpkin-X64-Linux` asset. **Do not use `pumpkin-X64-v3-Linux`**: the v3 build
needs AVX2, and the COLO guest runs with `-cpu qemu64`, which has no AVX, so it
would die with an illegal instruction. Other assets (`ARM64`, `Windows`,
`macOS`, `android`) are not used here.

The release is a single binary (about 130 MB, dynamically linked against glibc,
which the Arch guest image provides). It creates `pumpkin.toml`, `world/`,
`data/`, `logs/` and `plugins/` next to itself on first run. The lab config is
`server/configs/pumpkin.toml`; it pins the seed, turns off Bedrock, telemetry
and the update checker (the guest is LAN-only), and sets `online_mode = false`.
Flip that back to `true` if players must be authenticated.

Copy both into the guest:

```sh
ssh svein@192.168.35.110 'mkdir -p ~/pumpkin-server'
scp pumpkin-X64-Linux svein@192.168.35.110:pumpkin-server/pumpkin
scp server/configs/pumpkin.toml svein@192.168.35.110:pumpkin-server/pumpkin.toml
```

A guest provisioned from a fresh `colo.py` seed already has the unit below and
starts Pumpkin on boot once the binary exists. An **already-provisioned** guest
only has the old `ferrumc.service`, because cloud-init runs once. Switch it over
by hand (both servers want port 25565, so stop FerrumC first):

```sh
ssh svein@192.168.35.110 'sudo systemctl disable --now ferrumc.service'
ssh svein@192.168.35.110 'sudo tee /etc/systemd/system/pumpkin.service >/dev/null' <<'UNIT'
[Unit]
Description=Pumpkin Minecraft server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=svein
WorkingDirectory=/home/svein/pumpkin-server
ExecStart=/home/svein/pumpkin-server/pumpkin
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT
ssh svein@192.168.35.110 'sudo systemctl daemon-reload && sudo systemctl enable --now pumpkin.service'
```

Pumpkin serves Minecraft (Java) on `25565` and has no dashboard. The old FerrumC
world is not compatible; Pumpkin generates a fresh one in
`~/pumpkin-server/world`. The guest is reachable at `192.168.35.110` and keeps
that address across COLO failover. Start it by hand with
`ssh 192.168.35.110 'sudo systemctl start pumpkin'`, and watch it with
`ssh 192.168.35.110 'journalctl -u pumpkin -f'`.

Pumpkin logs one harmless `ERROR Failed to fetch Bedrock OIDC keys` line at
startup even with Bedrock disabled (the guest has no internet).

### Guest SSH access

The guest image has SSH enabled for the `svein` user with key
authentication (the seed installs the host's public key) and password
authentication. The password is intentionally weak and is documented in
the rebuild notes; the guest is local-LAN only and must never be exposed
to the internet. See `playground/colo-test/REBUILD-2026-11-23.md` for the
setup details.

## Automatic failover (either direction)

`colo-watchdog.py` runs on **both** hosts as `colo-watchdog.service` (enabled,
`Restart=always`). Each instance watches the *other* host and, when the peer is
confirmed dead, recovers the guest locally. The recovery action depends on the
role the host currently holds, which the watchdog auto-detects from QMP:

- **This host is the secondary and the primary died** -> promote: stop the local
  NBD server, send `x-colo-lost-heartbeat`, wait for `query-migrate: completed`,
  then broadcast a gratuitous ARP so the switch/router relearn the guest port.
  The guest keeps running.
- **This host is the primary and the secondary died** -> primary failover:
  reset the dead peer's TCP sockets (`ss -K`; the dead NBD link otherwise blocks
  QEMU's main loop and QMP stops answering), detach the NBD child, delete the
  `colo-compare`/filter objects, send `x-colo-lost-heartbeat`, then `cont`.

Detection uses signals that do not depend on the peer's QEMU main loop:

- the direct-link NIC carrier (`/sys/class/net/eno1/carrier`), which drops the
  instant the peer's NIC powers off,
- kernel-level ICMP to the peer host on the LAN / direct link, and
- a TCP probe of the peer's QMP port over **both** the LAN and the direct link
  (`peer_qmp_state_both`): a refusal on either path while the host answers
  means its QEMU died; a timeout on both paths for `--qemu-timeout-after`
  (default 30 s) while ICMP still answers means the host kernel is alive but
  its TCP stack is silently dropping SYNs.

The peer is declared dead when the carrier is down **and** the peer stops
answering ICMP, when its QMP refuses on a path the host answers on, or on the
sustained both-path QMP timeout above. A lone cable pull or a brief QEMU
restart is ignored, so a false promotion (split-brain) cannot happen from a
transient. After recovering, the watchdog stays quiet until the peer returns
(so a primary that still reports `colo` after failover is not re-processed on
every poll).

> Why the timeout case exists (2026-12-11): `.104`'s primary QEMU ballooned to
> ~7.6 GB RSS on a 7.5 GB host and OOM-died/hung around 11:17. The host kernel
> still answered ICMP/ARP on the direct link, but new TCP SYNs (SSH, QMP,
> agent) were silently dropped -- no RST ever came back -- and the LAN
> (USB NIC/`br0`) stopped answering ARP. The old watchdog only probed QMP over
> the LAN and treated a timeout as "unknown", so `.105` neither promoted its
> secondary nor could `.104` be administered over the direct link; only a
> power pull recovered it. Cross-access is now explicit on both hosts:
> `ssh peer-direct` / `ssh peer-lan` (server user), `colo-peer-direct` /
> `colo-peer-lan` in `/etc/hosts`, IP forwarding on (`/etc/sysctl.d/99-colo-
> forward.conf`), a 2 GB swapfile, and `OOMScoreAdjust=-500` drop-ins for
> `sshd`/`systemd-journald` so the kernel OOM-kills the ballooning QEMU
> instead of starving journald/sshd. From the workstation,
> `ssh colo104-direct` jumps via `.105` to `10.0.0.1`.

Role detection uses `query-colo-status`, not `query-status.running`. A healthy
COLO secondary is *paused* while it waits for the primary's checkpoints, so
`running: false` is normal and must not be treated as "no usable guest". An
earlier version gated promotion on `running`, which left `.105` stuck as a
paused primary when `.104` went down. The gate is removed.

Measured on 2026-11-17 (50 pings/s at the guest, peer QEMU killed and both its
links dropped):

| Direction | Recovery action | Recovery time |
|-----------|-----------------|---------------|
| `.104` dies, `.105` promotes | `x-colo-lost-heartbeat` | ~0.35 s |
| `.105` dies, `.104` resumes | socket reset + primary failover | ~0.33 s |

Control (per host):

```sh
ssh server@192.168.35.104 'sudo systemctl status colo-watchdog.service'
# planned maintenance (restart the pair) - suppress recovery on both hosts:
ssh server@192.168.35.104 'touch /tmp/colo-maintenance'
ssh server@192.168.35.105 'touch /tmp/colo-maintenance'
ssh server@192.168.35.104 'rm -f /tmp/colo-maintenance'
ssh server@192.168.35.105 'rm -f /tmp/colo-maintenance'
```

### Proactive rotation (primary memory leak)

The primary QEMU leaks ~240 bytes per dirty RAM page transferred at
checkpoint (measured Dec 2026), ballooning from ~1.1 GB to the ~7.3 GB OOM
kill in ~11 hours; the secondary's RSS is stable. Failover+rejoin recovered
every cycle automatically (including the both-paths QMP-timeout promotion),
but each cycle still ended in an OOM/hang, and coredumps accumulated
(3.5 GB on `.104`, 2.6 GB on `.105` by Dec 14).

`tools/colo-rotate.py` (deployed to `.104`, run by `colo-rotate.timer`
every 15 minutes, units in `tools/colo-rotate.{service,timer}`) checks the
current primary's VmRSS and, above `--threshold-mb` (default 3500 MiB),
rotates roles in a controlled way: promote the secondary
(`x-colo-lost-heartbeat`), stop the old primary, and let `colo-rejoin`
rebuild it as a fresh secondary. The guest stays up throughout (verified
2026-12-14: rotation at 6.7 GB, re-formed in 57 s, guest pinging the whole
time). Coredump growth is capped on both hosts via
`/etc/systemd/coredump.conf.d/99-colo.conf` (`StorageMax=200M`,
`ProcessSizeMax=20M`).

## Automatic rejoin

`colo-rejoin.py` runs on the designated primary (`.104`) as
`colo-rejoin.service`. The watchdog keeps the guest alive when a host dies, but
after a rebooted host comes back the pair is *not* automatically re-formed: one
side serves the guest as a lone standalone QEMU and the other sits idle, which
is a single point of failure. This is exactly what made "reboot one box, then
pull the other" drop the guest.

The daemon polls both QMP endpoints every `--interval` seconds. If the peer host
is reachable but the pair is not healthy (`colo` on both sides) for two
consecutive checks, it works out which QEMU is still running (the survivor) and
runs `colo.py resume-replication --survivor <role>`. Mid-migration states
(`setup`, `inmigrate`, `active`, `postmigrate`) are treated as healthy in-flight
rejoins and skipped, so the daemon cannot latch onto a paused secondary during a
transition. That keeps the surviving guest running while the returning host is
resynced and re-COLOed. It sets
`/tmp/colo-maintenance` on both hosts while it works so the watchdogs do not
interfere.

The old `setup` + `start` sequence is kept only as a last-resort fallback for the
case where **both** QEMUs are gone (no survivor); that path does reboot the
guest. Whenever one host is still serving the guest, the daemon uses the
non-disruptive path. If both QEMUs are alive but the pair is not COLO (a split
brain), the daemon refuses to act rather than rebooting a guest that is still
running.

Measured on 2026-11-19: `pull .105 -> .104 primary-failover -> .105 returns ->
daemon auto-rejoin -> pull .104 -> .105 resumes -> daemon auto-rejoin` kept the
guest connected throughout. Each automatic rejoin froze the guest for ~5 s (the
COLO RAM transfer) and neither rejoin rebooted the guest. The returning host's
disk resync (~20 s for the ~1 GiB used image) runs while the guest stays live.

Reboot test on 2026-11-20 (`reboot .105`, wait for rejoin, then `reboot .104`):
the first run exposed the paused-secondary gate and `.105` failed to promote;
after the fix, `.105` promoted in **0.356 s** when `.104` went down. The guest
stayed reachable throughout, but the Minecraft client saw a ~2 s connection
drop on each switch and had to reconnect. The guest itself came back healthy.

Control:

```sh
ssh server@192.168.35.104 'sudo systemctl status colo-rejoin.service'
ssh server@192.168.35.104 'sudo systemctl stop colo-rejoin.service'   # pause
```

## Live monitor

`tools/colo-monitor.py` serves an animated page of the pair. The guest (`110`)
is a square floating in space; whichever host is primary holds it. When that host
dies it dims and falls asleep, and the square drifts over to the other host.

The monitor polls each host's **state agent** over HTTP, so it never SSHes and a
dead host cannot stall the page. Deploy the agents once:

```sh
python3 tools/colo.py deploy-agent
```

That installs `tools/colo-agent.py` as `colo-agent.service` on both hosts
(enabled, so it survives reboots) and serves `GET /state` on port 9100. Then run
the monitor on the workstation:

```sh
python3 tools/colo-monitor.py            # http://127.0.0.1:8080/
python3 tools/colo-monitor.py --port 8080 --bind 0.0.0.0   # reachable over Tailscale
```

It binds all interfaces by default, so `http://<tailscale-ip>:8080/` works from
another machine. Pass `--bind 127.0.0.1` to keep it local-only.

The agent is read-only: it runs QMP `query-migrate` / `query-colo-status` /
`query-status` and `pgrep` locally and returns JSON. The monitor polls both agents plus a ping to the guest
once a second and drives the scene from that.

The scene shows the pair state (`COLO pair healthy`, `rejoining`, `failover`,
`serving alone`, `split brain`, `both hosts down`) and a log of every node's
state change. Each pod shows exactly one state, and the legend (bottom right)
spells out the ones that used to be confused:

| State | Look | Meaning |
|---|---|---|
| `PRIMARY` / `SECONDARY` | green / blue | healthy COLO pair, replication link animates |
| `SERVING ALONE` | amber | guest runs here with no replica |
| `SYNCING` | cyan ring, progress bar | QEMU alive and being rejoined. **Not asleep.** Shows RAM % when known |
| `QMP BUSY` | cyan ring | QEMU process alive but QMP not answering, usually mid-sync |
| `STOPPED` | dim, zzz | host is up, QEMU is not running |
| `OFFLINE` | dark, dashed, crossed out | host does not answer (no agent, no ping) |
| `NO AGENT` | dark, dashed | host pings, but agent and ssh both fail |
| `FAILED` / `UNKNOWN` | red pulse / grey | migration failed / guest paused for an unclear reason |

Each pod also shows a one-line reason and how long it has been in that state.
During a rejoin the surviving host reads `SERVING ALONE · streaming state to
peer` and the returning host `SYNCING`, with dots flowing between them.

The newer agent also reports `vm_status` and RAM progress. Redeploy it
(`python3 tools/colo.py deploy-agent`) to get the progress bar and the exact
rejoin detection; the monitor still works with the old agent and falls back to
"live QEMU, not running, peer is serving" to recognise a rejoin.

## Troubleshooting

**Minecraft says "connection reset" but the guest pings.** Check two things
before suspecting a wedge:

1. **Protocol version.** Pumpkin 0.2.2+26.3-26.60 speaks one Minecraft protocol,
   777 (version name `26.3`). A status ping with a different protocol version
   will connect and then fail or time out, which looks like a wedged server.
   Use the matching client version.
2. **Disk I/O under COLO.** Chunk generation and saves go through the
   replication path. On the pre-swap HDDs, generation could take 10+ minutes
   and the guest's I/O thread sat in uninterruptible sleep; on the current
   power-loss-protected enterprise SSDs this is no longer the dominant cost.
   Check `journalctl -u pumpkin` and the guest's I/O latency before assuming a
   crash.

If the server is truly wedged (the journal is silent and a status ping with the
right protocol still times out), restart `pumpkin.service`. The guest seed does
not enable `sshd` by default; the current image has it enabled with password
auth for `svein` (see the rebuild doc). `colo.py` does not restart the guest's
server.

If `pumpkin.service` crash-loops right after the move, run
`journalctl -u pumpkin -n 50`. An `Illegal instruction` means the wrong build
(use `pumpkin-X64-Linux`, not the v3 one) or a CPU model without an instruction
the build assumes.

**Failover drops the client connection.** During a host reboot the guest
is unreachable for 60–80 s (the whole host restarts, not just QEMU).
Watchdog failover itself is 0.3–0.4 s, but the reboot window is what the
client sees. A power-pull test (not a reboot) keeps the gap under 1 s.
The client must reconnect after the rejoin completes.

**The monitor shows the wrong primary.** The agent reports the role from QMP
`query-colo-status`, not from the migration socket. If a host shows a stale
role, redeploy the agents with `python3 tools/colo.py deploy-agent` and restart
`tools/colo-monitor.py`.

**A host refuses to promote after the peer dies.** Check that the deployed
watchdog is the fixed version: a healthy COLO secondary is paused, so promotion
must key off `query-colo-status`, not `query-status.running`. Re-copy
`tools/colo-watchdog.py` to both hosts and restart the service.

## Deployment summary

Both watchdogs and the rejoin daemon run as systemd services and are enabled at
boot. The watchdogs need `CAP_NET_RAW` (gratuitous ARP) and `CAP_NET_ADMIN`
(`ss -K` socket reset):

- `.104`: `colo-watchdog.service` (`--role auto --peer-lan 192.168.35.105
  --peer-direct 10.0.0.2 --peer-qmp 4445 --local-qmp 4444`) and `colo-rejoin.service`.
- `.105`: `colo-watchdog.service` (`--role auto --peer-lan 192.168.35.104
  --peer-direct 10.0.0.1 --peer-qmp 4444 --local-qmp 4445`).

## Installing the failover services

`python3 tools/colo.py deploy-services` installs `colo-watchdog.service` on both
hosts and `colo-rejoin.service` on `.104` straight from this repo (the units are
generated by `colo.py`, so a reinstalled host is restored with one command).
Pass `--no-rejoin` to install only the watchdogs, `--nic` if the direct-link NIC
is not `eno1`. A watchdog that is already running, whether a transient
`systemd-run` unit or a process started by hand, is stopped first.

The rejoin daemon runs `colo.py` on `.104`, which SSHes to both hosts; the
command prints a warning if `.104` cannot SSH to them without a password.

### Peer QEMU crash detection

The watchdog used to recover only from a power loss (direct-link carrier down
**and** peer ICMP dead). A peer QEMU that crashes or is killed while its host
stays up changes neither signal, so nothing promoted the survivor. With
`--peer-qmp PORT` (set by `deploy-services`) the watchdog also probes the peer's
QMP port every `--probe-interval` seconds (default 0.5). A *refused* connection
on a host that otherwise answers, for `--qemu-dead-after` seconds (default 1.5),
means the QEMU process is gone, and the host recovers exactly as for a power
loss: a secondary promotes itself, a primary detaches its dead secondary.

- A timeout is not treated as a crash: that is a dead host or link, which the
  carrier/ICMP check already handles.
- A **hung** QEMU still accepts the TCP connection and is left alone on purpose;
  promoting next to a process that may wake up risks split-brain and would need
  fencing first.
- Planned restarts of the pair (`colo.py start`, `cleanup`) refuse the QMP port
  too. Touch `/tmp/colo-maintenance` on both hosts first, as before.
