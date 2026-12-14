#!/usr/bin/env python3
"""Proactive COLO role rotation before the primary QEMU OOMs.

The primary QEMU leaks ~240 bytes per dirty RAM page transferred at
checkpoint (measured Dec 2026: ~915 MB/h idle at a 500 ms checkpoint
delay), ballooning from ~1.1 GB RSS to the ~7.3 GB OOM kill in ~11 hours.
Left alone, every cycle ends in an OOM/hang plus a watchdog promotion.

This script (run by colo-rotate.timer on .104, the rejoin host) checks the
current primary's VmRSS. Once it exceeds --threshold-mb, it performs a
controlled rotation instead of waiting for the crash:

  1. promote the secondary (nbd-server-stop + x-colo-lost-heartbeat),
  2. wait for the promotion to complete,
  3. stop the old primary QEMU,
  4. clear the maintenance flag so colo-rejoin rebuilds the old primary
     as a fresh secondary (whose RSS is stable, ~2.2 GB, by design).

The guest is frozen only for the promotion (~0.4 s) plus the rejoin
disk switchover a minute later. Aborts without touching anything unless
exactly one host reports COLO primary and the other COLO secondary.
"""

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import time

HOSTS = {
    "104": {"lan": "192.168.35.104", "direct": "10.0.0.1", "qmp": 4444},
    "105": {"lan": "192.168.35.105", "direct": "10.0.0.2", "qmp": 4445},
}
MAINTENANCE = "/tmp/colo-maintenance"
LOCKFILE = "/tmp/colo-rotate.lock"


def log(message):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} colo-rotate: {message}",
          flush=True)


class QMP:
    def __init__(self, host, port, timeout=5.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.stream = self.sock.makefile("rb")
        self.stream.readline()
        self.execute("qmp_capabilities")

    def execute(self, command, arguments=None):
        request = {"execute": command}
        if arguments:
            request["arguments"] = arguments
        self.sock.sendall((json.dumps(request) + "\n").encode())
        while True:
            line = self.stream.readline()
            if not line:
                raise RuntimeError("QMP connection closed")
            message = json.loads(line)
            if "event" in message:
                continue
            if "error" in message:
                raise RuntimeError(message["error"])
            return message.get("return")

    def close(self):
        try:
            self.stream.close()
            self.sock.close()
        except OSError:
            pass


def qmp_on(name, command, arguments=None):
    """Run a QMP command on a host, trying its LAN then direct address."""
    spec = HOSTS[name]
    last = None
    for host in (spec["lan"], spec["direct"]):
        try:
            client = QMP(host, spec["qmp"])
            try:
                return client.execute(command, arguments)
            finally:
                client.close()
        except (OSError, RuntimeError) as exc:
            last = exc
    raise last


def colo_mode(name):
    try:
        return qmp_on(name, "query-colo-status").get("mode")
    except Exception:
        return None


def migrate_status(name):
    try:
        return qmp_on(name, "query-migrate").get("status")
    except Exception:
        return None


def primary_rss_kb(primary_name):
    """VmRSS of the primary's QEMU, read locally or over SSH (direct)."""
    if primary_name == "104":
        out = subprocess.run(
            ["bash", "-c",
             "pid=$(pgrep -f qemu-system-x86_64 | head -1); "
             "awk '/VmRSS/{print $2}' /proc/$pid/status"],
            capture_output=True, text=True, timeout=15)
    else:
        out = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             "-o", "StrictHostKeyChecking=no", "peer-direct",
             "pid=$(pgrep -f qemu-system-x86_64 | head -1); "
             "awk '/VmRSS/{print $2}' /proc/$pid/status"],
            capture_output=True, text=True, timeout=20)
    out.check_returncode()
    return int(out.stdout.strip())


def stop_qemu(name):
    """SIGTERM the QEMU on a host (locally on .104, SSH peer-direct else)."""
    script = ("pid=$(pgrep -f qemu-system-x86_64 | head -1); "
              "[ -n \"$pid\" ] || exit 0; kill $pid; "
              "for i in $(seq 1 20); do kill -0 $pid 2>/dev/null || exit 0; "
              "sleep 0.5; done; kill -9 $pid")
    if name == "104":
        cmd = ["bash", "-c", script]
    else:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               "-o", "StrictHostKeyChecking=no", "peer-direct", script]
    subprocess.run(cmd, timeout=30)


def rotate(threshold_mb, dry_run=False):
    modes = {name: colo_mode(name) for name in HOSTS}
    primaries = [n for n, m in modes.items() if m == "primary"]
    secondaries = [n for n, m in modes.items() if m == "secondary"]
    if len(primaries) != 1 or len(secondaries) != 1:
        log(f"abort: expected one primary and one secondary, got {modes}")
        return 1
    primary, secondary = primaries[0], secondaries[0]

    rss_kb = primary_rss_kb(primary)
    log(f"primary={primary} secondary={secondary} "
        f"primary VmRSS={rss_kb // 1024} MiB (threshold {threshold_mb} MiB)")
    if rss_kb < threshold_mb * 1024:
        log("below threshold; nothing to do")
        return 0
    if dry_run:
        log("dry-run: would rotate now")
        return 0

    log(f"rotating: promoting secondary {secondary}, "
        f"then stopping old primary {primary}")
    # Pause .104's rejoin/watchdog automatic paths while we drive.
    with open(MAINTENANCE, "w"):
        pass
    try:
        try:
            qmp_on(secondary, "nbd-server-stop")
        except Exception as exc:
            log(f"nbd-server-stop on {secondary}: {exc} (continuing)")
        qmp_on(secondary, "x-colo-lost-heartbeat")
        deadline = time.time() + 30
        while time.time() < deadline:
            status = migrate_status(secondary)
            if status == "completed":
                break
            if status in ("failed", "cancelled"):
                log(f"abort: promotion of {secondary} failed ({status})")
                return 1
            time.sleep(0.2)
        else:
            log(f"abort: promotion of {secondary} timed out")
            return 1
        log(f"{secondary} promoted; stopping old primary {primary}")
        stop_qemu(primary)
    finally:
        try:
            os.unlink(MAINTENANCE)
        except OSError:
            pass
    log("rotation done; rejoin will rebuild the old primary as secondary")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threshold-mb", type=int, default=3500,
                        help="rotate when primary VmRSS exceeds this "
                             "(default: 3500 MiB)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report the primary's RSS and decision only")
    args = parser.parse_args(argv)

    lock = open(LOCKFILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another rotation is in progress; skipping")
        return 0
    return rotate(args.threshold_mb, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
