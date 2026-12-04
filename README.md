# Multi Machine Minecraft Server Redundancy project

## Plans:

### Progress so far:

Arch Linux LTS is set up on all mini pc's. They have ssh keys for eachother and password/root ssh access is disabled. 

The two worker pc's are setup with a direct gigabit line between them. with external usb nics's to connect to the network switch.

qemu-full, iperf3. tcpdump and htop is installed on all mini pc's

First test on .104:

1. Follow /playground/test1/README.md

### Current status (2026-12-04)

A working two-node COLO pair runs a Minecraft server in a guest VM. The server
is now **Pumpkin 0.2.2+26.3-26.60** (protocol 777), configured from
`server/configs/pumpkin.toml` and running as `pumpkin.service`; FerrumC is
disabled. Pumpkin has not yet been re-measured under COLO. Measurements below
that mention FerrumC were taken with FerrumC.

- `.104` is the primary QEMU host, `.105` the secondary, over the direct link.
- The guest is reachable at `192.168.35.110` (Minecraft `25565`).
- The guest installs Pumpkin into `/home/svein/pumpkin-server`; fresh
  `colo.py` builds provision a `pumpkin.service` that starts only after the
  binary is copied in. Older already-provisioned guests must be switched
  manually (see "Guest server (Pumpkin)" in `tools/README.md`).
- COLO's checkpoint interval is set to 500 ms. QEMU's 20 s default is longer than
  Minecraft's client timeout, so a reachable server would still look "offline";
  the tools set 500 ms automatically.
- **Hardware upgrade (2026-12-01):** both workers now boot and store the COLO
  images on **80 GB enterprise SATA SSDs with power-loss protection**
  (`VK0080GEYJN`), replacing the original 320 GB HDDs. This removed the
  dominant COLO bottleneck: guest fsync latency under COLO dropped from
  443–721 ms to **4.7–6.2 ms** (~100×), random-write IOPS went from ~1–2 to
  **110–160**, and FerrumC world generation went from 9m 39s to **7.9 s**.
  Before the upgrade the Minecraft client could not complete login under
  COLO; that blocker is gone.
- **Automatic failover works in both directions** via `tools/colo-watchdog.py`
  (one instance per host): pulling the power on either box keeps the guest
  reachable in roughly 0.3 s. See `tools/README.md` for details. A healthy COLO
  secondary is paused by design, so the watchdog promotes on the COLO role
  (`query-colo-status`), not on `query-status.running`; gating on `running`
  blocked legitimate failover when the primary died.
- **Automatic rejoin is non-disruptive** via `tools/colo-rejoin.py`: when the
  pulled host returns, the surviving host stays primary and the returning host
  is resynced and re-COLOed as the new secondary. The guest is never rebooted;
  it is frozen only for the ~5 s COLO RAM transfer. Pulling power on the
  re-formed pair works too. See `tools/README.md` for details.
- **Durability validated (2026-11-23):** 8 failover/rejoin cycles under write
  load (rebooting the primary, the secondary, both in sequence, and during a
  FerrumC chunk-generation burst) all passed: no acknowledged writes lost, no
  ext4 errors, guest never rebooted, and `fsck.ext4` was clean on **both**
  hosts' images afterwards. See
  `playground/colo-test/RESULTS-2026-11-23.md`.

The guest uses **ext4** (not btrfs — COLO replication corrupted btrfs roots
twice). Guest SSH is enabled with key auth and a LAN-only password documented
in `playground/colo-test/REBUILD-2026-11-23.md`.

### Remaining / roadmap

1. **Phase 4 client-connected failover test** — a real Minecraft client
   (Prism Launcher, a version matching Pumpkin's protocol 777) connected while failover/rejoin cycles run.
   The disk-I/O blocker is resolved; this is the next step. Measure whether
   the client stays connected, how long it freezes, and whether it must
   reconnect.
2. **PXE/iPXE boot server** on the i5-9500 system to (re)install the mini
   PCs centrally — useful now that the disks were swapped.
3. **Fleet expansion** — the other three mini-PCs could serve as control
   node, test clients, or a second COLO pair.
4. **Longer soak test** — leave the pair running for days with periodic
   failovers to catch slow drift (clock, memory, journal growth).

Control: `tools/colo.py {setup,start,status,failover,resume-replication,cleanup}`.
Watch it live: `python3 tools/colo.py deploy-agent` installs a tiny HTTP state
agent on both hosts, then `python3 tools/colo-monitor.py` serves an animated page
on `http://127.0.0.1:8080/` (or `http://<tailscale-ip>:8080/` from another
machine) where the guest `110` is a square held by whichever host is primary.

### Idea:

Experiment with redundancy for minecraft servers.
Where if one physical server fails the players connected won't notice anything.

The goal is to use COLO "**Co**arse-grained **lo**ck-stepping"

It is to run on a control pc, that then proxy's network requests to the worker pc's.

Those two worker pc's will have one primary and one seccondary pc.
They will both run the same minecraft server in parallel. 
When they both recive network signals they will both send back network singals tunneled through the main pc.
The main pc will then review the outgoing network signals and if they arent the same;
It will pause the main pc's minecraft server and send a direct copy of the process to the seccondary pc.
Hence why a determenistic or atleast a low-cpu cost minecraft server would be ideal.

The primary pc will proably also need a backup as that would be a single point of failure.

### Server setup:

My setup includes 5 Mini-PC's with these specs:

- CPU: Intel Core i5-3470T 2c/4t
- SSD (`.104`/`.105` upgraded): 80GB (74.5 GiB) enterprise SATA SSD (`VK0080GEYJN`) (originally 300GB WD3200BEKT SATA HDD)
- RAM: 7.6GiB
- NIC: 1Gbe

The two worker servers use their internal nics to talk to eachother directly.
So they have usb to gigabit ethernet nics that connect correctly to the switch.

### For server:

Test these server options (the lab has moved to Pumpkin; see
"Guest server (Pumpkin)" in `tools/README.md`):

1. https://github.com/ferrumc-rs/ferrumc/
    1. Is a rust-based low resource usage limited minecraft server
    2. Might work as low cpu usage means less data to send over
    3. Not meant for "normal" survival servers but for 
2. https://github.com/vertoforce/detmc.git
    1. Is a determenistic minecraft server
    2. COLO works best with determenistic tasks
    3. Seems to be entirely unmaintained and vibe coded
    4. Is a research tool not meant for players
3. https://github.com/Pumpkin-MC/Pumpkin.git
    1. Another rust-based low resource usage minecraft server
    2. Great for the same reasons as FerrumC but more complete as a server
    3. Might have too many features compared to FerrumC
    4. **The active guest server** (0.2.2+26.3-26.60, `pumpkin-X64-Linux`,
       `/home/svein/pumpkin-server`). Not yet re-measured under COLO: world
       generation time, dirty-page rate and client-connected failover still
       need a run.
4. https://github.com/PaperMC/Paper.git
    1. If all-else fails, theres always paper

### Way out plan:

Make the i5-9500 system host a PXE/iPXE server to setup the mini pc's faster and more centralised.
