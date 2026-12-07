#!/usr/bin/env python3
"""Auto-rejoin daemon: keeps the COLO pair formed without dropping players.

Runs on the designated primary (.104). The failover watchdogs keep the guest
alive when a host dies, but after a rebooted host comes back the pair is *not*
automatically re-formed: one side serves the guest as a lone standalone QEMU
and the other sits idle. That leaves a single point of failure, which is exactly
what made "reboot one box, then pull the other" drop the guest.

This daemon closes that gap. Every interval it checks whether both QMP
endpoints report `colo`. If the peer host is reachable but the pair is not
healthy for two consecutive checks, it re-forms the pair with
`colo.py resume-replication`, which keeps the surviving guest running: the
returning host is started as a secondary, the survivor's disk is resynced into
it with drive-mirror, and the pair is re-COLOed with a live migration. The guest
is only briefly paused for the COLO RAM sync, so connected players are not
dropped.

The daemon runs on .104, so it cannot assume which host survived; it works that
out from the QMP endpoints and tells `resume-replication` which host kept
serving the guest. The old `setup` + `start` sequence is kept only as a
last-resort fallback for a pair with no survivor at all (both QEMUs gone); that
path does reboot the guest.

Usage:
    colo-rejoin.py [--colo-py /home/server/colo.py] [--peer-lan 192.168.35.105] \
                   [--primary-qmp 192.168.35.104:4444] \
                   [--secondary-qmp 192.168.35.105:4445] [--interval 15]
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time


def log(message):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    print(f"{stamp} {message}", flush=True)


def migrate_status(host, port, timeout=4.0):
    """Return query-migrate status, or None if QMP is unreachable."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        stream = sock.makefile("rb")
        stream.readline()  # greeting

        def execute(command):
            sock.sendall((json.dumps({"execute": command}) + "\n").encode())
            while True:
                line = stream.readline()
                if not line:
                    raise RuntimeError("closed")
                message = json.loads(line)
                if "event" in message:
                    continue
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message.get("return")

        execute("qmp_capabilities")
        status = execute("query-migrate").get("status")
        stream.close()
        sock.close()
        return status
    except (OSError, RuntimeError, socket.timeout):
        return None


def ping_alive(host, timeout=1):
    result = subprocess.run(
        ["ping", "-c", "1", "-W", str(timeout), host],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def ssh(host, command):
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", host, command],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60,
    )


def split_host_port(value):
    host, _, port = value.partition(":")
    return host, int(port)


def query_status(host, port, timeout=4.0):
    """Return query-status for a QMP endpoint, or None if unreachable."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError:
        return None
    try:
        sock.settimeout(timeout)
        stream = sock.makefile("rb")
        stream.readline()  # greeting
        sock.sendall(b'{"execute": "qmp_capabilities"}\n')
        json.loads(stream.readline())
        sock.sendall(b'{"execute": "query-status"}\n')
        while True:
            message = json.loads(stream.readline())
            if "event" in message:
                continue
            return message.get("return")
    except (OSError, ValueError, RuntimeError):
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def query_colo(host, port, timeout=4.0):
    """Return the COLO mode for a QMP endpoint, or None if unreachable."""
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError:
        return None
    try:
        sock.settimeout(timeout)
        stream = sock.makefile("rb")
        stream.readline()  # greeting
        sock.sendall(b'{"execute": "qmp_capabilities"}\n')
        json.loads(stream.readline())
        sock.sendall(b'{"execute": "query-colo-status"}\n')
        while True:
            message = json.loads(stream.readline())
            if "event" in message:
                continue
            return (message.get("return") or {}).get("mode")
    except (OSError, ValueError, RuntimeError):
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def survivor_hint(primary, secondary):
    """Return the --survivor value for colo.py resume-replication.

    ``primary``/``secondary`` are status dicts for .104/.105 (None when the
    endpoint is unreachable). A COLO secondary is paused by design, so
    ``query-status.running`` is false on both hosts for most of the time. The
    COLO mode is the reliable signal: a primary reports "primary", a secondary
    reports "secondary", and a standalone/failed host reports "none".
    """
    if primary is None and secondary is None:
        return None
    if secondary is None:
        return "primary"
    if primary is None:
        return "secondary"

    p_mode = (primary.get("colo") or "").lower()
    s_mode = (secondary.get("colo") or "").lower()
    if p_mode == "primary" and s_mode != "primary":
        return "primary"
    if s_mode == "primary" and p_mode != "primary":
        return "secondary"

    # No COLO authority: fall back to a running guest, but never pick a
    # paused secondary during a migration transition.
    p_run = bool(primary.get("running"))
    s_run = bool(secondary.get("running"))
    if p_run and not s_run:
        return "primary"
    if s_run and not p_run:
        return "secondary"
    return None


def set_maintenance(hosts, on):
    action = "touch" if on else "rm -f"
    for host in hosts:
        try:
            ssh(host, f"{action} /tmp/colo-maintenance")
        except Exception as exc:
            log(f"maintenance {action} on {host} failed: {exc}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--colo-py", default="/home/server/colo.py")
    parser.add_argument("--peer-lan", default="192.168.35.105")
    parser.add_argument("--self-host", default="server@192.168.35.104")
    parser.add_argument("--peer-host", default="server@192.168.35.105")
    parser.add_argument("--primary-qmp", default="192.168.35.104:4444")
    parser.add_argument("--secondary-qmp", default="192.168.35.105:4445")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--attempts", type=int, default=4,
                        help="how many times to retry forming the pair")
    parser.add_argument("--maintenance-file", default="/tmp/colo-maintenance",
                        help="while this file exists, the daemon will not re-form")
    parser.add_argument("--memory", type=int, default=2048)
    parser.add_argument("--smp", type=int, default=1)
    args = parser.parse_args(argv)

    p_host, p_port = split_host_port(args.primary_qmp)
    s_host, s_port = split_host_port(args.secondary_qmp)
    hosts = [args.self_host, args.peer_host]

    log(f"rejoin daemon started: peer={args.peer_lan} "
        f"primary={args.primary_qmp} secondary={args.secondary_qmp} "
        f"interval={args.interval}s")
    unhealthy = 0
    while True:
        try:
            time.sleep(args.interval)

            if os.path.exists(args.maintenance_file):
                unhealthy = 0
                continue

            if not ping_alive(args.peer_lan, timeout=1):
                # Peer host is down. The failover watchdog owns this case.
                unhealthy = 0
                continue

            p_status = migrate_status(p_host, p_port)
            s_status = migrate_status(s_host, s_port)

            # A lone COLO *secondary* is not a survivor yet: its primary died
            # and nothing has promoted it. resume-replication assumes a promoted
            # host, and the setup + start fallback would reboot the guest, so
            # leave it to the failover watchdog.
            if (p_status is None) != (s_status is None):
                lone_host, lone_port = (s_host, s_port) if p_status is None else (p_host, p_port)
                if (query_colo(lone_host, lone_port) or "").lower() == "secondary":
                    log("the only live QEMU is an unpromoted COLO secondary; "
                        "waiting for the failover watchdog to promote it")
                    unhealthy = 0
                    continue
            if p_status == "colo" and s_status == "colo":
                unhealthy = 0
                continue

            # A QEMU mid-migration reports "setup"/"inmigrate"/"active" for a
            # few seconds. That is a healthy in-flight rejoin, not a broken
            # pair; leave it alone so the daemon cannot pick a paused
            # secondary as the survivor.
            in_flight = {"setup", "inmigrate", "active", "postmigrate"}
            if p_status in in_flight or s_status in in_flight:
                unhealthy = 0
                continue

            unhealthy += 1
            log(f"pair not healthy (primary={p_status} secondary={s_status}); "
                f"check {unhealthy}")
            if unhealthy < 2:
                continue

            set_maintenance(hosts, True)
            started = time.time()
            ok = False

            # Prefer the non-disruptive path: the host that is still running
            # keeps serving the guest while the returning host is resynced.
            # Only fall back to setup + start (which reboots the guest) when
            # neither QEMU is running, so there is no survivor to keep.
            p_state = query_status(p_host, p_port)
            s_state = query_status(s_host, s_port)
            if p_state is not None:
                p_state["colo"] = query_colo(p_host, p_port)
            if s_state is not None:
                s_state["colo"] = query_colo(s_host, s_port)
            hint = survivor_hint(p_state, s_state)
            if hint is None and p_state and s_state:
                # Both QEMUs are alive but the pair is not COLO. That is a
                # split brain; setup + start would kill both and reboot the
                # guest. Refuse and leave the watchdogs to sort it out.
                log("both QEMUs are running but the pair is not COLO "
                    "(split brain); refusing to reboot the guest")
                set_maintenance(hosts, False)
                unhealthy = 0
                continue
            if hint is not None:
                log(f"re-forming COLO pair in place (survivor={hint})")
                for attempt in range(1, args.attempts + 1):
                    result = subprocess.run(
                        ["python3", args.colo_py, "--memory", str(args.memory),
                         "--smp", str(args.smp), "resume-replication",
                         "--survivor", hint],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                        timeout=900,
                    )
                    if result.returncode == 0:
                        ok = True
                        break
                    tail = "\n".join(result.stdout.strip().splitlines()[-8:])
                    log(f"resume-replication failed on attempt {attempt} "
                        f"(rc={result.returncode}):\n{tail}")
                    time.sleep(5)
            else:
                log("no running survivor; re-forming COLO pair (setup + start)")
                for attempt in range(1, args.attempts + 1):
                    for step in ("setup", "start"):
                        result = subprocess.run(
                            ["python3", args.colo_py, "--memory", str(args.memory),
                             "--smp", str(args.smp), step],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            timeout=900,
                        )
                        if result.returncode != 0:
                            tail = "\n".join(result.stdout.strip().splitlines()[-6:])
                            log(f"{step} failed on attempt {attempt} "
                                f"(rc={result.returncode}):\n{tail}")
                            break
                    else:
                        # both steps succeeded
                        ok = True
                        break
                    # The known QMP greeting race makes start flaky right after
                    # a reboot; tear down and try again.
                    subprocess.run(["python3", args.colo_py, "cleanup"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=120)
                    time.sleep(5)
            set_maintenance(hosts, False)
            if ok:
                log(f"re-formed pair in {time.time() - started:.1f}s")
            else:
                log(f"re-form gave up after {args.attempts} attempts")
            unhealthy = 0
        except Exception as exc:  # never let the daemon die
            log(f"rejoin loop error (continuing): {type(exc).__name__}: {exc}")
            try:
                set_maintenance(hosts, False)
            except Exception:
                pass
            time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
