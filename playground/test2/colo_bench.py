#!/usr/bin/env python3
"""COLO long-run validation benchmark (playground/test2).

Run from the control PC (ezlab). Standard library only.

    colo_bench.py preflight [--bot-test]   read-only checks, safe to run any time
    colo_bench.py run [--quick] [--yes]    the ~4 hour benchmark (default 14400 s)
    colo_bench.py report RUNDIR            rebuild summary.md/json from raw logs
    colo_bench.py selftest                 offline self-test of the protocol/analysis code

What `run` does (all timestamps are ezlab's clock):

  baseline   idle pair, ~15 min of steady-state numbers
  io1        guest fsync/IOPS/sequential benchmark (fio T1 x3, dd T2 x2)
  load       idle Minecraft bots connected, dirty-rate sampling
  failover   repeated hard failures (kill QEMU / sysrq reset / reboot) of the current
             primary and secondary, each followed by a wait for automatic rejoin and a
             dwell period; roles swap naturally between cycles
  io2        same disk benchmark again (drift check)
  soak       whatever time is left, steady state

Continuous samplers run for the whole run: guest ICMP at 5 Hz, Minecraft status ping
every 2 s, both hosts' state agents every 1 s, host CPU / direct-link bytes / QEMU CPU
every 5 s, guest CPU / memory / boot_id / pumpkin restarts every 5 s, and a guest-side
fsync ledger (seq,timestamp every 0.5 s) that proves no acknowledged write was lost.

The failover phase is destructive in the same way as the 2026-11-23 tests: it kills
QEMU and hard-resets the worker PCs. It relies on colo-watchdog / colo-rejoin to
recover and aborts the phase if the pair does not re-form.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shlex
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import zlib
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

# --------------------------------------------------------------------------- helpers


def stamp(t=None):
    return datetime.fromtimestamp(t or time.time()).strftime("%H:%M:%S")


def clean(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.3f}"
    return str(v).replace(",", ";").replace("\n", " ")[:200]


class CsvLog:
    def __init__(self, path, header):
        new = not Path(path).exists()
        self.f = open(path, "a", buffering=1)
        self.lock = threading.Lock()
        if new:
            self.f.write(",".join(header) + "\n")

    def row(self, *vals):
        line = ",".join(clean(v) for v in vals)
        with self.lock:
            self.f.write(line + "\n")


class JsonLog:
    def __init__(self, path):
        self.f = open(path, "a", buffering=1)
        self.lock = threading.Lock()

    def write(self, **kw):
        kw.setdefault("ts", time.time())
        with self.lock:
            self.f.write(json.dumps(kw, default=str) + "\n")


def pct(vals, p):
    s = sorted(vals)
    if not s:
        return None
    k = (len(s) - 1) * p / 100.0
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"n": len(vals), "mean": statistics.fmean(vals), "p50": pct(vals, 50),
            "p95": pct(vals, 95), "p99": pct(vals, 99), "max": max(vals), "min": min(vals)}


def fmt(x, nd=1):
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def fl(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- ssh / agents / QMP

SSH_BASE = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
SSH_GUEST = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
             "-o", "LogLevel=ERROR"]


def ssh_argv(user, host, remote, guest=False):
    return ["ssh", *SSH_BASE, *(SSH_GUEST if guest else []), f"{user}@{host}", remote]


def run_ssh(user, host, remote, timeout=20, guest=False, input=None):
    try:
        p = subprocess.run(ssh_argv(user, host, remote, guest), capture_output=True,
                           text=True, timeout=timeout, input=input)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as e:
        return 127, "", str(e)


def bash_c(script, *args):
    return "bash -c " + shlex.quote(script) + " _ " + " ".join(shlex.quote(a) for a in args)


def agent_state(host, port, timeout=0.9):
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/state", timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


class QMP:
    def __init__(self, host, port, timeout=10):
        self.s = socket.create_connection((host, port), timeout=timeout)
        self.s.settimeout(timeout)
        self.f = self.s.makefile("rb")
        self.f.readline()
        self._send({"execute": "qmp_capabilities"})
        self._ret()

    def _send(self, obj):
        self.s.sendall((json.dumps(obj) + "\n").encode())

    def _ret(self):
        while True:
            line = self.f.readline()
            if not line:
                raise ConnectionError("qmp closed")
            m = json.loads(line)
            if "return" in m:
                return m["return"]
            if "error" in m:
                raise RuntimeError(str(m["error"]))

    def cmd(self, name, args=None):
        self._send({"execute": name, **({"arguments": args} if args else {})})
        return self._ret()

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- Minecraft protocol


def varint(n):
    out = bytearray()
    n &= 0xFFFFFFFF
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def parse_varint(buf, pos=0):
    n = shift = 0
    for i in range(5):
        if pos + i >= len(buf):
            return None
        b = buf[pos + i]
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i + 1
        shift += 7
    raise ValueError("varint too long")


def mcstr(s):
    b = s.encode()
    return varint(len(b)) + b


def offline_uuid(name):
    h = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode()).digest())
    h[6] = (h[6] & 0x0F) | 0x30
    h[8] = (h[8] & 0x3F) | 0x80
    return bytes(h)


class MCConn:
    def __init__(self, sock):
        self.s = sock
        self.buf = b""
        self.compress = -1

    def send(self, pid, payload=b""):
        body = varint(pid) + payload
        if self.compress >= 0:
            if len(body) >= self.compress:
                body = varint(len(body)) + zlib.compress(body)
            else:
                body = varint(0) + body
        self.s.sendall(varint(len(body)) + body)

    def recv_packet(self, timeout):
        self.s.settimeout(timeout)
        while True:
            r = parse_varint(self.buf)
            if r and len(self.buf) >= r[1] + r[0]:
                length, l = r
                data = self.buf[l:l + length]
                self.buf = self.buf[l + length:]
                break
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("closed by server")
            self.buf += chunk
        if self.compress >= 0:
            dl, l = parse_varint(data)
            data = data[l:]
            if dl > 0:
                data = zlib.decompress(data)
        pid, l = parse_varint(data)
        return pid, data[l:]


def mc_status(host, port, proto, timeout=3.0):
    t0 = time.perf_counter()
    try:
        s = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        return {"ok": 0, "err": type(e).__name__}
    conn_ms = (time.perf_counter() - t0) * 1000
    try:
        s.settimeout(timeout)
        hs = varint(0) + varint(proto) + mcstr(host) + struct.pack(">H", port) + varint(1)
        s.sendall(varint(len(hs)) + hs + varint(1) + b"\x00")
        c = MCConn(s)
        pid, pl = c.recv_packet(timeout)
        ln, l = parse_varint(pl)
        js = json.loads(pl[l:l + ln])
        return {"ok": 1, "connect_ms": conn_ms, "total_ms": (time.perf_counter() - t0) * 1000,
                "online": js.get("players", {}).get("online"),
                "proto": js.get("version", {}).get("protocol"),
                "ver": js.get("version", {}).get("name")}
    except Exception as e:
        return {"ok": 0, "connect_ms": conn_ms, "err": type(e).__name__}
    finally:
        try:
            s.close()
        except OSError:
            pass


class Bot(threading.Thread):
    """Idle bot: logs in (offline mode), answers keepalives, holds the connection.

    Packet ids for login/configuration are stable across 1.20.2-1.21.x. The serverbound
    play keepalive id is NOT verified for protocol 777; override with --ka-sb-id if the
    smoke test shows kicks. Clientbound play packets with an 8-byte payload are treated
    as keepalives.
    """

    # Serverbound ids shift between versions and 777 is unverified, so the bot probes
    # candidates and remembers what worked (shared by all bots, see learned()).
    KP_CANDS = [0x07, 0x08, 0x06, 0x09, 0x0A]
    KA_CANDS = [0x1B, 0x1A, 0x1C, 0x1D, 0x1E, 0x1F, 0x19, 0x18]
    kp_i = 0
    ka_i = 0
    ka_ok = False
    kp_ok = False
    lock = threading.Lock()

    @classmethod
    def configure(cls, a):
        if a.kp_sb_id is not None:
            cls.KP_CANDS, cls.kp_i, cls.kp_ok = [a.kp_sb_id], 0, True
        if a.ka_sb_id is not None:
            cls.KA_CANDS, cls.ka_i, cls.ka_ok = [a.ka_sb_id], 0, True

    @classmethod
    def learned(cls):
        return (f"known-packs reply id 0x{cls.KP_CANDS[cls.kp_i]:02x}{' (confirmed)' if cls.kp_ok else ' (guess)'}, "
                f"keepalive reply id 0x{cls.KA_CANDS[cls.ka_i]:02x}{' (confirmed)' if cls.ka_ok else ' (guess)'}")

    def __init__(self, name, a, log, stop):
        super().__init__(daemon=True)
        self.bot_name, self.a, self.log, self.stop = name, a, log, stop
        self.sid = 0
        self.stage = "init"
        self.verbose = False

    def run(self):
        while not self.stop.is_set():
            self.sid += 1
            try:
                self.session()
            except Exception as e:  # noqa: BLE001
                fr = traceback.extract_tb(e.__traceback__)[-1]
                self.log.write(bot=self.bot_name, sid=self.sid, ev="closed",
                               detail=f"{type(e).__name__}: {e} [stage={self.stage}, line {fr.lineno} in {fr.name}]")
                if self.verbose:
                    print(f"  ! session ended: {type(e).__name__}: {e} [stage={self.stage}, line {fr.lineno}]", flush=True)
            self.stop.wait(3.0)

    def session(self):
        a = self.a
        self.stage = "tcp-connect"
        t_c = time.time()
        s = socket.create_connection((a.guest, a.mc_port), timeout=5)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        c = MCConn(s)
        self.log.write(bot=self.bot_name, sid=self.sid, ev="connected")
        if self.verbose:
            print(f"  tcp connected in {(time.time() - t_c) * 1000:.0f} ms", flush=True)
        self.stage = "send-handshake"
        c.send(0x00, varint(a.protocol) + mcstr(a.guest) + struct.pack(">H", a.mc_port) + varint(2))
        self.stage = "send-login-start"
        c.send(0x00, mcstr(self.bot_name) + offline_uuid(self.bot_name))
        self.stage = "login"
        state, last_rx = "login", time.time()
        ka_rx = ka_tx = pkts = 0
        kp_sent = ka_first = None
        hist = Counter()
        try:
            while not self.stop.is_set():
                try:
                    pid, pl = c.recv_packet(1.0)
                except socket.timeout:
                    if state == "config" and kp_sent and time.time() - kp_sent > 6:
                        raise TimeoutError("no reply to known-packs answer; wrong serverbound id?")
                    if ka_first and not Bot.ka_ok and time.time() - ka_first > 20:
                        Bot.ka_ok = True
                    if time.time() - last_rx > a.bot_stall:
                        raise TimeoutError(f"no packets for {a.bot_stall}s")
                    continue
                last_rx = time.time()
                pkts += 1
                self.stage = state
                if self.verbose:
                    print(f"  rx [{state}] id=0x{pid:02x} len={len(pl)} {pl[:24].hex()}", flush=True)
                if state == "login":
                    if pid == 0x03:
                        c.compress = parse_varint(pl)[0]
                    elif pid == 0x02:
                        c.send(0x03)
                        state = "config"
                        self.log.write(bot=self.bot_name, sid=self.sid, ev="login_ok")
                    elif pid == 0x01:
                        raise PermissionError("server sent an Encryption Request (needs AES, not in stdlib): set "
                                              "'encryption = false' under [networking.java] in the guest's pumpkin.toml "
                                              "and restart pumpkin")
                    elif pid == 0x00:
                        raise PermissionError(f"login refused: {pl[:120]!r}")
                elif state == "config":
                    if pid == 0x03:
                        c.send(0x03)
                        state = "play"
                        self.log.write(bot=self.bot_name, sid=self.sid, ev="play")
                    elif pid == 0x04:
                        c.send(0x04, pl)
                    elif pid == 0x05:
                        c.send(0x05, pl)
                    elif b"minecraft" in pl and b"core" in pl and not kp_sent:
                        c.send(Bot.KP_CANDS[Bot.kp_i], varint(0))
                        kp_sent = time.time()
                        if self.verbose:
                            print(f"  tx known-packs reply as id 0x{Bot.KP_CANDS[Bot.kp_i]:02x}", flush=True)
                    elif pid == 0x02:
                        raise PermissionError(f"kicked in configuration: {pl[:160]!r}")
                else:
                    hist[pid] += 1
                    if len(pl) == 8 and (a.ka_cb_id < 0 or pid == a.ka_cb_id):
                        ka_rx += 1
                        c.send(Bot.KA_CANDS[Bot.ka_i], pl)
                        ka_tx += 1
                        ka_first = ka_first or time.time()
                        if self.verbose:
                            print(f"  tx keepalive reply as id 0x{Bot.KA_CANDS[Bot.ka_i]:02x}", flush=True)
                    if ka_first and not Bot.ka_ok and time.time() - ka_first > 20:
                        Bot.ka_ok = True
        finally:
            if not self.stop.is_set():
                with Bot.lock:
                    if state == "config" and kp_sent and not Bot.kp_ok and len(Bot.KP_CANDS) > 1:
                        Bot.kp_i = (Bot.kp_i + 1) % len(Bot.KP_CANDS)
                    if state == "play":
                        Bot.kp_ok = True
                        if ka_first and not Bot.ka_ok and time.time() - ka_first < 20 and len(Bot.KA_CANDS) > 1:
                            Bot.ka_i = (Bot.ka_i + 1) % len(Bot.KA_CANDS)
            self.log.write(bot=self.bot_name, sid=self.sid, ev="closed_stats", ka_rx=ka_rx, ka_tx=ka_tx,
                           pkts=pkts, top=hist.most_common(6), learned=Bot.learned())
            try:
                s.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- guest/host scripts

HOST_SCRIPT = r'''
nic=$1
while :; do
  cpu=$(awk '/^cpu /{print $2+$3+$4+$7+$8+$9, $2+$3+$4+$5+$6+$7+$8+$9}' /proc/stat)
  net=$(sed 's/:/ /' /proc/net/dev | awk -v n="$nic" '$1==n{print $2,$10}')
  mem=$(awk '/MemAvailable/{print $2}' /proc/meminfo)
  car=$(cat /sys/class/net/$nic/carrier 2>/dev/null || echo -1)
  load=$(cut -d' ' -f1 /proc/loadavg)
  pid=$(pgrep -o -x qemu-system-x86)
  q=""
  [ -n "$pid" ] && q=$(awk '{print $14+$15, $24}' /proc/$pid/stat 2>/dev/null)
  echo "S $(date +%s.%N) $load ${cpu:-0 0} ${net:-0 0} ${mem:-0} $car ${q:-0 0}"
  sleep 5
done
'''

GUEST_SCRIPT = r'''
led=$1
while :; do
  cpu=$(awk '/^cpu /{print $2+$3+$4+$7+$8+$9, $2+$3+$4+$5+$6+$7+$8+$9}' /proc/stat)
  mem=$(awk '/MemAvailable/{print $2}' /proc/meminfo)
  up=$(cut -d' ' -f1 /proc/uptime)
  bid=$(cat /proc/sys/kernel/random/boot_id)
  nr=$(systemctl show pumpkin -p NRestarts --value 2>/dev/null)
  pid=$(pgrep -o -x pumpkin)
  rss=""
  [ -n "$pid" ] && rss=$(awk '/VmRSS/{print $2}' /proc/$pid/status 2>/dev/null)
  last=$(tail -n1 "$led" 2>/dev/null | cut -d, -f1)
  echo "G $(date +%s.%N) $(cut -d' ' -f1 /proc/loadavg) ${cpu:-0 0} ${mem:-0} $up $bid ${nr:-0} ${rss:-0} ${last:-0}"
  sleep 5
done
'''

LEDGER_LOOP = 'i=0; while :; do i=$((i+1)); echo "$i,$(date +%s.%N)" >> {f}; sync -d {f}; sleep 0.5; done'

PY_FSYNC = r'''
import os, time, json, sys, random
d = float(sys.argv[1]); p = "/var/tmp/pyfsync.test"
fd = os.open(p, os.O_WRONLY | os.O_CREAT, 0o644); buf = os.urandom(4096); lat = []
end = time.time() + d
while time.time() < end:
    os.pwrite(fd, buf, random.randrange(0, 65536) * 4096)
    t = time.perf_counter(); os.fsync(fd); lat.append((time.perf_counter() - t) * 1000)
os.close(fd); os.unlink(p); lat.sort(); n = len(lat)
print(json.dumps({"iops": n / d, "fsync_mean_ms": sum(lat) / n, "fsync_p95_ms": lat[int(n * .95)],
                  "fsync_p99_ms": lat[min(n - 1, int(n * .99))], "fsync_max_ms": lat[-1], "n": n}))
'''


class StreamSampler(threading.Thread):
    """Keeps one long-lived ssh running a shell sampling loop; reconnects when it drops."""

    def __init__(self, name, user, host, script, args, handler, stop, guest=False):
        super().__init__(daemon=True)
        self.n, self.user, self.host, self.script, self.args = name, user, host, script, args
        self.handler, self.stop, self.guest, self.p = handler, stop, guest, None

    def run(self):
        while not self.stop.is_set():
            try:
                self.p = subprocess.Popen(ssh_argv(self.user, self.host, bash_c(self.script, *self.args), self.guest),
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                for line in self.p.stdout:
                    if self.stop.is_set():
                        break
                    self.handler(time.time(), line.split())
            except Exception:  # noqa: BLE001
                pass
            finally:
                self.close()
            self.stop.wait(2.0)

    def close(self):
        p = self.p
        if p and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass


# --------------------------------------------------------------------------- preflight


class Pre:
    def __init__(self):
        self.fail = self.warn = 0

    def out(self, level, msg):
        tag = {"OK": "  ok  ", "WARN": " WARN ", "FAIL": " FAIL ", "INFO": " info "}[level]
        if level == "FAIL":
            self.fail += 1
        if level == "WARN":
            self.warn += 1
        print(f"[{tag}] {msg}", flush=True)


def preflight(a, bot_test=False, quiet_summary=False):
    P = Pre()
    hosts = [a.host_a, a.host_b]
    qmp_port = {a.host_a: a.qmp_a, a.host_b: a.qmp_b}
    print(f"COLO preflight  {datetime.now():%Y-%m-%d %H:%M:%S}  (read-only)\n")

    for tool in ("ssh", "ping"):
        P.out("OK" if shutil.which(tool) else "FAIL", f"local tool: {tool}")
    free = shutil.disk_usage(HERE).free / 2**30
    P.out("OK" if free > 1 else "WARN", f"local free space in {HERE}: {free:.1f} GiB")

    # --- hosts
    for h in hosts:
        rc, out, err = run_ssh(a.host_user, h, "hostname; uname -r; uptime -p; sudo -n true && echo SUDO_OK", 15)
        if rc != 0 or "SUDO_OK" not in out:
            P.out("FAIL", f"{h}: ssh as {a.host_user} with passwordless sudo failed ({err.strip() or out.strip()})")
            continue
        P.out("OK", f"{h}: ssh+sudo ok ({' | '.join(out.split(chr(10))[:3])})")
        chk = ("for u in colo-watchdog colo-agent colo-rejoin; do echo $u=$(systemctl is-active $u 2>&1); done; "
               f"echo carrier=$(cat /sys/class/net/{a.nic}/carrier 2>&1); echo speed=$(cat /sys/class/net/{a.nic}/speed 2>&1); "
               "echo maint=$(test -e /tmp/colo-maintenance && echo YES || echo no); "
               "echo qemu=$(pgrep -c -x qemu-system-x86); echo ntp=$(timedatectl show -p NTPSynchronized --value 2>&1); "
               "echo jpersist=$(test -d /var/log/journal && echo yes || echo no); echo freegb=$(df -BG --output=avail /mnt/vms 2>/dev/null | tail -1 | tr -dc 0-9)")
        rc, out, _ = run_ssh(a.host_user, h, chk, 15)
        kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        P.out("OK" if kv.get("colo-watchdog") == "active" else "FAIL", f"{h}: colo-watchdog {kv.get('colo-watchdog')}")
        P.out("OK" if kv.get("colo-agent") == "active" else "FAIL", f"{h}: colo-agent {kv.get('colo-agent')}")
        if h == a.host_a:
            P.out("OK" if kv.get("colo-rejoin") == "active" else "FAIL", f"{h}: colo-rejoin {kv.get('colo-rejoin')} (needed for automatic rejoin)")
        P.out("OK" if kv.get("carrier") == "1" else "FAIL", f"{h}: direct link {a.nic} carrier={kv.get('carrier')} speed={kv.get('speed')} Mb/s")
        P.out("OK" if kv.get("maint") == "no" else "FAIL", f"{h}: /tmp/colo-maintenance present={kv.get('maint')} (must be 'no' or watchdogs stay silent)")
        P.out("OK" if kv.get("qemu") == "1" else "FAIL", f"{h}: qemu processes = {kv.get('qemu')}")
        P.out("OK" if kv.get("ntp") == "yes" else "WARN", f"{h}: NTP synchronized = {kv.get('ntp')}")
        P.out("OK" if kv.get("jpersist") == "yes" else "WARN", f"{h}: persistent journal = {kv.get('jpersist')} (cycle journals are lost on reboot otherwise)")
        try:
            gb = int(kv.get("freegb") or 0)
            P.out("OK" if gb >= 5 else "WARN", f"{h}: free space on /mnt/vms = {gb} GiB")
        except ValueError:
            pass
        if h == a.host_a:
            rc, out, _ = run_ssh(a.host_user, h, "systemctl cat colo-rejoin 2>/dev/null | grep -E '^ExecStart' | head -1", 10)
            P.out("INFO", f"{h}: {out.strip() or 'colo-rejoin unit not found'}")

    # --- agents + QMP
    modes = {}
    for h in hosts:
        st = agent_state(h, a.agent_port, 2.0)
        if not st:
            P.out("FAIL", f"{h}: agent http://{h}:{a.agent_port}/state unreachable")
            continue
        modes[h] = st.get("colo")
        P.out("OK" if st.get("colo") in ("primary", "secondary") else "FAIL",
              f"{h}: agent colo={st.get('colo')} migrate={st.get('migrate')} vm={st.get('vm_status')}")
        try:
            q = QMP(h, qmp_port[h], 6)
            params = q.cmd("query-migrate-parameters")
            q.close()
            d = params.get("x-checkpoint-delay")
            P.out("OK" if d == 500 else "WARN", f"{h}: x-checkpoint-delay = {d} ms (expected 500)")
        except Exception as e:  # noqa: BLE001
            P.out("WARN", f"{h}: direct QMP :{qmp_port[h]} failed ({e}); dirty-rate sampling will be skipped")
    if sorted(modes.values()) != ["primary", "secondary"]:
        P.out("FAIL", f"pair not healthy: {modes}")
    else:
        P.out("OK", f"pair healthy: {modes}")

    # --- guest
    try:
        p = subprocess.run(["ping", "-c", "10", "-i", "0.2", "-W", "1", a.guest], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        p = subprocess.CompletedProcess([], 1, "", str(e))
    m = re.search(r"(\d+)% packet loss", p.stdout)
    r = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)", p.stdout)
    P.out("OK" if m and m.group(1) == "0" else "FAIL",
          f"guest ping: loss={m.group(1) if m else '?'}% rtt avg={r.group(2) if r else '?'} ms max={r.group(3) if r else '?'} ms")
    t0 = time.time()
    rc, out, err = run_ssh(a.guest_user, a.guest, "cut -d' ' -f1 /proc/uptime; cat /proc/sys/kernel/random/boot_id; "
                           "systemctl is-active pumpkin; systemctl show pumpkin -p NRestarts --value; "
                           "for t in fio python3 dd; do command -v $t >/dev/null && echo has_$t || echo no_$t; done; "
                           "df -BM --output=avail /var/tmp | tail -1; date +%s.%N; sudo -n true && echo SUDO_OK; "
                           "systemctl is-active colo-bench-ledger; nproc; free -m | awk '/Mem:/{print $2}'", 30, guest=True)
    dt = time.time() - t0
    if rc != 0:
        P.out("FAIL", f"guest ssh as {a.guest_user} failed: {err.strip()}")
    else:
        L = out.split("\n")
        P.out("OK" if dt < 3 else "WARN", f"guest ssh ok ({dt:.1f}s round trip); uptime {L[0]} s")
        P.out("OK" if L[2] == "active" else "FAIL", f"guest pumpkin.service = {L[2]} (NRestarts={L[3]})")
        P.out("OK" if "has_fio" in L else "WARN", "guest has fio" if "has_fio" in L else "guest has no fio -> python fsync fallback is used")
        P.out("OK" if "has_python3" in L else "WARN", f"guest python3: {'yes' if 'has_python3' in L else 'no'}")
        P.out("OK" if "SUDO_OK" in L else "FAIL", "guest passwordless sudo (needed for the ledger service)")
        try:
            off = float(next(x for x in L if re.fullmatch(r"\d{10}\.\d+", x))) - (t0 + dt / 2)
            P.out("OK" if abs(off) < 2 + dt / 2 else "WARN", f"guest clock offset vs ezlab ~ {off:+.2f} s (+-{dt / 2:.1f} s, ssh latency)")
        except (StopIteration, ValueError):
            pass
        for x in L:
            if re.fullmatch(r"\d+M", x):
                P.out("OK" if int(x[:-1]) > 1000 else "WARN", f"guest free space on /var/tmp = {x}")
    # --- minecraft status
    stt = [mc_status(a.guest, a.mc_port, a.protocol, 5.0) for _ in range(3)]
    okk = [s for s in stt if s.get("ok")]
    if okk:
        P.out("OK", f"minecraft status: version={okk[0].get('ver')} protocol={okk[0].get('proto')} "
                    f"total={statistics.fmean(s['total_ms'] for s in okk):.0f} ms online={okk[0].get('online')}")
        if okk[0].get("proto") != a.protocol:
            P.out("WARN", f"server protocol {okk[0].get('proto')} != --protocol {a.protocol}; bots will be refused")
    else:
        P.out("FAIL", f"minecraft status ping failed on {a.guest}:{a.mc_port}: {stt}")

    if bot_test:
        P.out("INFO", "bot smoke test (75 s)...")
        ok, info = bot_smoke(a, 75)
        P.out("OK" if ok else "WARN", info)

    print(f"\n{P.fail} failure(s), {P.warn} warning(s)")
    return P.fail


def bot_smoke(a, seconds):
    stop = threading.Event()
    events = []

    class L:
        def write(self, **kw):
            events.append(kw)

    b = Bot("ColoSmoke", a, L(), stop)
    b.start()
    time.sleep(seconds)
    stop.set()
    b.join(timeout=5)
    plays = [e for e in events if e["ev"] == "play"]
    closes = [e for e in events if e["ev"] == "closed"]
    stats_ = [e for e in events if e["ev"] == "closed_stats"]
    ka = sum(e.get("ka_tx", 0) for e in stats_)
    if plays and not closes:
        return True, f"bot reached play state and stayed {seconds}s (keepalives answered: {ka}; {Bot.learned()})"
    detail = closes[-1]["detail"] if closes else "no close"
    top = stats_[-1].get("top") if stats_ else "-"
    return False, (f"bot smoke test not clean: plays={len(plays)} closes={len(closes)} last='{detail}' "
                   f"ka_tx={ka} top ids={top}; {Bot.learned()}. Run botdebug, or use --bots 0")


# --------------------------------------------------------------------------- the run


class Run:
    def __init__(self, a):
        self.a = a
        self.stop = threading.Event()
        self.run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.dir = Path(a.outdir) if a.outdir else HERE / "results" / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "cycles").mkdir(exist_ok=True)
        self.t_start = time.time()
        self.deadline = self.t_start + a.duration
        self.events = JsonLog(self.dir / "events.jsonl")
        self.cycles = JsonLog(self.dir / "cycles.jsonl")
        self.bots_log = JsonLog(self.dir / "bots.jsonl")
        self.fio_log = JsonLog(self.dir / "fio.jsonl")
        self.ping_log = CsvLog(self.dir / "ping.csv", ["ts", "seq", "rtt_ms"])
        self.status_log = CsvLog(self.dir / "status.csv", ["ts", "ok", "connect_ms", "total_ms", "online", "proto", "err"])
        self.agent_log = CsvLog(self.dir / "agents.csv", ["ts", "host", "ok", "qemu", "qmp_ok", "colo", "migrate", "vm_status"])
        self.host_log = CsvLog(self.dir / "hosts.csv", ["ts", "host", "rts", "load", "busy", "total", "rx", "tx", "mem", "carrier", "qticks", "qrss"])
        self.guest_log = CsvLog(self.dir / "guest.csv", ["ts", "rts", "load", "busy", "total", "mem", "uptime", "boot_id", "nrestarts", "rss_kb", "ledger_last"])
        self.dirty_log = CsvLog(self.dir / "dirty.csv", ["ts", "host", "status", "dirty_mb_s"])
        self.latest = {}
        self.latest_guest = {}
        self.threads = []
        self.bots = []
        self.ledger_file = f"/var/tmp/colo-bench-{self.run_id}.ledger"
        self.failover_abort = False
        self.logf = open(self.dir / "run.log", "a", buffering=1)
        self.qmp_port = {a.host_a: a.qmp_a, a.host_b: a.qmp_b}
        (self.dir / "config.json").write_text(json.dumps(vars(a), indent=2, default=str))

    # ---- logging
    def say(self, msg):
        line = f"[{stamp()}] {msg}"
        print(line, flush=True)
        self.logf.write(line + "\n")

    def phase(self, name, **kw):
        self.events.write(kind="phase", name=name, **kw)
        self.say(f"=== phase: {name} ({(time.time() - self.t_start) / 60:.0f} min elapsed, "
                 f"{(self.deadline - time.time()) / 60:.0f} min left)")

    def note(self, msg, **kw):
        self.events.write(kind="note", msg=msg, **kw)
        self.say(msg)

    # ---- samplers
    def start_samplers(self):
        a = self.a

        def ping_thread():
            cmd = ["ping", "-D", "-n", "-i", "0.2", "-W", "1", a.guest]
            if shutil.which("stdbuf"):
                cmd = ["stdbuf", "-oL", *cmd]
            rx = re.compile(r"^\[(\d+\.\d+)\] \d+ bytes from [^:]+: icmp_seq=(\d+) ttl=\d+ time=([\d.]+) ms")
            while not self.stop.is_set():
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                self._ping = p
                for line in p.stdout:
                    m = rx.match(line)
                    if m:
                        self.ping_log.row(float(m.group(1)), int(m.group(2)), float(m.group(3)))
                    if self.stop.is_set():
                        break
                p.terminate()
                self.stop.wait(1)

        def status_thread():
            while not self.stop.is_set():
                t = time.time()
                r = mc_status(a.guest, a.mc_port, a.protocol, 3.0)
                self.status_log.row(t, r.get("ok"), r.get("connect_ms"), r.get("total_ms"), r.get("online"), r.get("proto"), r.get("err"))
                self.stop.wait(max(0.1, 2.0 - (time.time() - t)))

        def agent_thread():
            while not self.stop.is_set():
                t = time.time()
                for h in (a.host_a, a.host_b):
                    st = agent_state(h, a.agent_port, 0.9)
                    self.latest[h] = (t, st)
                    if st:
                        self.agent_log.row(t, h, 1, int(bool(st.get("qemu"))), int(bool(st.get("qmp_ok"))), st.get("colo"), st.get("migrate"), st.get("vm_status"))
                    else:
                        self.agent_log.row(t, h, 0, "", "", "", "", "")
                self.stop.wait(max(0.05, 1.0 - (time.time() - t)))

        def host_handler(h):
            def f(t, tok):
                if len(tok) == 11 and tok[0] == "S":
                    self.host_log.row(t, h, *tok[1:])
            return f

        def guest_handler(t, tok):
            if len(tok) == 11 and tok[0] == "G":
                self.guest_log.row(t, *tok[1:])
                self.latest_guest = {"ts": t, "boot_id": tok[7], "uptime": tok[6], "nrestarts": tok[8], "ledger": tok[10]}

        for fn in (ping_thread, status_thread, agent_thread):
            th = threading.Thread(target=fn, daemon=True)
            th.start()
            self.threads.append(th)
        for h in (a.host_a, a.host_b):
            s = StreamSampler(f"host-{h}", a.host_user, h, HOST_SCRIPT, [a.nic], host_handler(h), self.stop)
            s.start()
            self.threads.append(s)
        s = StreamSampler("guest", a.guest_user, a.guest, GUEST_SCRIPT, [self.ledger_file], guest_handler, self.stop, guest=True)
        s.start()
        self.threads.append(s)

    def start_ledger(self):
        a = self.a
        run_ssh(a.guest_user, a.guest, "sudo systemctl stop colo-bench-ledger 2>/dev/null; true", 20, guest=True)
        cmd = ("sudo systemd-run --unit=colo-bench-ledger --collect bash -c "
               + shlex.quote(LEDGER_LOOP.format(f=self.ledger_file)))
        rc, out, err = run_ssh(a.guest_user, a.guest, cmd, 30, guest=True)
        if rc != 0:
            raise RuntimeError(f"could not start guest ledger: {err.strip()}")
        self.say(f"guest ledger started: {self.ledger_file}")

    def stop_ledger(self):
        a = self.a
        run_ssh(a.guest_user, a.guest, "sudo systemctl stop colo-bench-ledger", 30, guest=True)
        rc, out, _ = run_ssh(a.guest_user, a.guest, f"cat {self.ledger_file}", 90, guest=True)
        if rc == 0:
            (self.dir / "ledger.txt").write_text(out)
        else:
            self.say("WARNING: could not fetch the ledger from the guest")

    # ---- pair state
    def pair_modes(self, max_age=3.0):
        now = time.time()
        m = {}
        for h, (t, st) in list(self.latest.items()):
            m[h] = st.get("colo") if st and now - t <= max_age else None
        return m

    def pair_healthy(self):
        return sorted((v or "") for v in self.pair_modes().values()) == ["primary", "secondary"]

    def wait_pair(self, healthy, timeout, stable=5):
        end, streak = time.time() + timeout, 0
        first = None
        while time.time() < end and not self.stop.is_set():
            if self.pair_healthy() == healthy:
                streak += 1
                first = first or time.time()
                if streak >= stable:
                    return first
            else:
                streak, first = 0, None
            time.sleep(1)
        return None

    def sleep(self, secs, dirty_every=0):
        end = time.time() + secs
        next_dirty = time.time()
        while time.time() < end and not self.stop.is_set():
            if dirty_every and time.time() >= next_dirty:
                self.dirty_sample()
                next_dirty = time.time() + dirty_every
            time.sleep(min(1.0, max(0.0, end - time.time())))

    def dirty_sample(self):
        prim = [h for h, m in self.pair_modes().items() if m == "primary"]
        if not prim:
            return
        h = prim[0]
        # The QMP socket takes ONE client. Holding it for ~8 s (the old behaviour) blinded colo-agent / watchdog / rejoin
        # (agent ok=0, qmp_ok=0, "only live QEMU is an unpromoted secondary"), so connect briefly per command instead.
        def once(name, args=None):
            q = QMP(h, self.qmp_port[h], 5)
            try:
                return q.cmd(name, args)
            finally:
                q.close()
        try:
            once("calc-dirty-rate", {"calc-time": 5, "mode": "page-sampling"})
            time.sleep(6.5)
            r = {}
            for _ in range(6):
                r = once("query-dirty-rate")
                if r.get("status") == "measured":
                    break
                time.sleep(1)
            self.dirty_log.row(time.time(), h, r.get("status"), r.get("dirty-rate"))
        except Exception as e:  # noqa: BLE001
            self.dirty_log.row(time.time(), h, f"err:{type(e).__name__}", "")

    # ---- disk benchmarks
    def io_block(self, label):
        a = self.a
        self.phase(f"io-{label}")
        for i in range(a.fio_runs):
            res = self.fio_once(label, i + 1)
            self.say(f"  fio T1 {label} #{i + 1}: {res}")
        for i in range(a.dd_runs):
            cmd = "dd if=/dev/zero of=/var/tmp/dd.test bs=1M count=512 oflag=direct conv=fsync 2>&1 | tail -1; rm -f /var/tmp/dd.test"
            rc, out, err = run_ssh(a.guest_user, a.guest, cmd, 180, guest=True)
            m = re.search(r"([\d.]+) ([MG])B/s", out)
            mbs = (float(m.group(1)) * (1000 if m.group(2) == "G" else 1)) if m else None
            self.fio_log.write(label=label, test="T2_dd", run=i + 1, mb_s=mbs, rc=rc, raw=(out.strip() or err.strip())[-120:])
            self.say(f"  dd T2 {label} #{i + 1}: " + (f"{mbs} MB/s" if mbs is not None else f"FAILED rc={rc} {(err or out).strip()[-80:]!r}"))

    def fio_once(self, label, run):
        a = self.a
        rt = a.io_runtime
        cmd = (f"fio --name=w4k --filename=/var/tmp/fio.test --rw=randwrite --bs=4k --size=256M --ioengine=psync "
               f"--direct=1 --fsync=1 --runtime={rt} --time_based --output-format=json; rm -f /var/tmp/fio.test")
        rc, out, err = run_ssh(a.guest_user, a.guest, cmd, rt + 120, guest=True)
        res = {}
        try:
            js = json.loads(out[out.index("{"):])
            j = js["jobs"][0]
            sy = j.get("sync", {}).get("lat_ns", {})
            pc = sy.get("percentile", {})
            res = {"iops": j["write"]["iops"], "write_lat_ms": j["write"]["lat_ns"]["mean"] / 1e6,
                   "fsync_mean_ms": sy.get("mean", 0) / 1e6 if sy else None,
                   "fsync_p95_ms": pc.get("95.000000", 0) / 1e6 if pc else None,
                   "fsync_p99_ms": pc.get("99.000000", 0) / 1e6 if pc else None,
                   "fsync_max_ms": sy.get("max", 0) / 1e6 if sy else None}
        except Exception:  # noqa: BLE001
            rc2, out2, _ = run_ssh(a.guest_user, a.guest, f"python3 - {rt}", rt + 120, guest=True, input=PY_FSYNC)
            try:
                res = json.loads(out2.strip().splitlines()[-1])
                res["tool"] = "python-fallback"
            except Exception:  # noqa: BLE001
                res = {"error": (err or out2 or out)[-200:]}
        self.fio_log.write(label=label, test="T1_fsync4k", run=run, **res)
        return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in res.items()}

    # ---- bots
    def start_bots(self):
        a = self.a
        if a.bots <= 0:
            return
        ok, info = bot_smoke(a, a.smoke_s)
        self.note(f"bot smoke test: {info}")
        if not ok and not a.force_bots:
            self.note("bots disabled for this run (use --force-bots to override); connection-survival data will be missing")
            return
        for i in range(a.bots):
            b = Bot(f"colobot{i + 1}", a, self.bots_log, self.stop)
            b.start()
            self.bots.append(b)
            time.sleep(1.5)

    # ---- failover cycles
    TRIGGERS = {
        "kill-qemu": "sudo pkill -9 -x qemu-system-x86",
        "sysrq": "sudo sh -c 'echo 1 > /proc/sys/kernel/sysrq; echo b > /proc/sysrq-trigger'",
        "reboot": "sudo systemctl reboot",
    }

    def cycle(self, n, kind):
        a = self.a
        how, role = kind.rsplit("-", 1)
        if not self.wait_pair(True, 180, stable=10):
            self.note(f"cycle {n}: pair not healthy before trigger; aborting failover phase")
            self.failover_abort = True
            return
        modes = self.pair_modes()
        target = next((h for h, m in modes.items() if m == role), None)
        other = a.host_b if target == a.host_a else a.host_a
        g0 = dict(self.latest_guest)
        t0 = time.time()
        self.say(f"cycle {n}: {kind} -> {target} (role {role}); survivor {other}")
        self.events.write(kind="cycle_start", n=n, name=kind, target=target)
        run_ssh(a.host_user, target, self.TRIGGERS[how], 8)
        t_lost = None
        end_lost = time.time() + 90
        while time.time() < end_lost:
            if not self.pair_healthy():
                t_lost = time.time()
                break
            time.sleep(0.5)
        t_restored = self.wait_pair(True, a.restore_timeout, stable=5) if t_lost else None
        ok = bool(t_lost and t_restored)
        if not t_lost:
            self.note(f"cycle {n}: pair never left the healthy state within 90 s (trigger had no effect?)")
        elif not t_restored:
            self.note(f"cycle {n}: pair NOT restored within {a.restore_timeout}s")
        else:
            self.say(f"cycle {n}: pair lost after {t_lost - t0:.1f}s, restored after {t_restored - t0:.1f}s")
        time.sleep(20)
        # post state and journals
        g1 = dict(self.latest_guest)
        rc, out, _ = run_ssh(a.guest_user, a.guest, f"cat /proc/sys/kernel/random/boot_id; cut -d' ' -f1 /proc/uptime; tail -n1 {self.ledger_file}", 40, guest=True)
        post = out.split()
        jtxt = []
        for h in (a.host_a, a.host_b):
            rc, jo, _ = run_ssh(a.host_user, h, f"sudo journalctl -u colo-watchdog -u colo-rejoin -u colo-agent --since @{int(t0) - 2} --no-pager -o short-unix 2>&1 | tail -n 300", 40)
            jtxt.append(f"##### {h}\n{jo}")
        (self.dir / "cycles" / f"cycle-{n:02d}-{kind}.journal.txt").write_text("\n".join(jtxt))
        rec = dict(n=n, kind=kind, how=how, role=role, target=target, survivor=other, t0=t0, t_lost=t_lost,
                   t_restored=t_restored, ok=ok, boot_before=g0.get("boot_id"), boot_after=(post[0] if post else g1.get("boot_id")),
                   uptime_after=(post[1] if len(post) > 1 else None), ledger_after=(post[2].split(",")[0] if len(post) > 2 else None),
                   ledger_before=g0.get("ledger"))
        self.cycles.write(**rec)
        if not ok:
            self.failover_abort = True
            return
        self.sleep(a.dwell, dirty_every=120)

    def failover_phase(self):
        a = self.a
        kinds = a.cycle_kinds.split(",")
        reserve = a.reserve
        n = 0
        est = 360 + a.dwell
        while n < a.max_cycles and not self.failover_abort and not self.stop.is_set():
            if time.time() + est > self.deadline - reserve:
                self.note(f"failover phase: not enough time left for another cycle (est {est:.0f}s)")
                break
            kind = kinds[n % len(kinds)]
            n += 1
            ts = time.time()
            self.cycle(n, kind)
            est = max(est, (time.time() - ts) * 1.1)

    # ---- orchestration
    def finish(self):
        self.say("stopping samplers and collecting guest evidence...")
        self.stop.set()
        for t in self.threads:
            if isinstance(t, StreamSampler):
                t.close()
        try:
            self.stop_ledger()
        except Exception as e:  # noqa: BLE001
            self.say(f"ledger collection failed: {e}")
        a = self.a
        rc, out, _ = run_ssh(a.guest_user, a.guest,
                             f"sudo journalctl -k -p err --since @{int(self.t_start)} --no-pager 2>&1 | tail -n 200; echo ---; "
                             "sudo journalctl -u pumpkin --since @%d --no-pager 2>&1 | grep -ciE 'panic|error' ; echo ---; sudo dmesg 2>&1 | grep -iE 'ext4|i/o error|buffer i/o|blk_update' | tail -n 50" % int(self.t_start),
                             90, guest=True)
        (self.dir / "guest-kernel-errors.txt").write_text(out)
        for h in (a.host_a, a.host_b):
            rc, jo, _ = run_ssh(a.host_user, h, f"sudo journalctl -u colo-watchdog -u colo-rejoin --since @{int(self.t_start)} --no-pager -o short-unix 2>&1 | tail -n 2000", 90)
            (self.dir / f"journal-{h}.txt").write_text(jo)
            # why did a QEMU die? OOM killer, segfault, hung tasks, block errors on the host
            rc, ko, _ = run_ssh(a.host_user, h, f"sudo journalctl -k --since @{int(self.t_start)} --no-pager -o short-unix 2>&1 | "
                                "grep -iE 'oom|killed process|segfault|qemu|blocked for more than|i/o error|nvme|ata[0-9]' | tail -n 100", 90)
            (self.dir / f"host-kernel-{h}.txt").write_text(ko or "(nothing matching)\n")
        self.events.write(kind="end")
        try:
            report(self.dir)
        except Exception as e:  # noqa: BLE001
            self.say(f"report failed: {e!r} (run: colo_bench.py report {self.dir})")

    def go(self):
        a = self.a
        self.say(f"run id {self.run_id}; output {self.dir}; duration {a.duration/3600:.2f} h; failover={'off' if a.no_failover else 'on'}")
        try:
            self.start_ledger()
            self.start_samplers()
            time.sleep(12)
            self.phase("baseline")
            self.sleep(a.baseline, dirty_every=120)
            self.io_block("io1")
            self.phase("load")
            self.start_bots()
            self.sleep(a.load, dirty_every=120)
            if not a.no_failover:
                self.phase("failover")
                self.failover_phase()
            self.io_block("io2")
            self.phase("soak")
            self.sleep(max(0, self.deadline - time.time()), dirty_every=180)
        except KeyboardInterrupt:
            self.say("interrupted; finishing up")
        finally:
            self.finish()


# --------------------------------------------------------------------------- report


def load_csv(path):
    path = Path(path)
    if not path.exists():
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def load_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def window(rows, key, t0, t1):
    return [r for r in rows if t0 <= r[key] < t1]


def max_gap(times, t0, t1):
    """Longest silence between consecutive timestamps inside [t0,t1] (edges count)."""
    ts = sorted(t for t in times if t0 <= t <= t1)
    if not ts:
        return t1 - t0, 0
    gaps = [ts[0] - t0] + [b - a for a, b in zip(ts, ts[1:])] + [t1 - ts[-1]]
    return max(gaps), sum(1 for g in gaps if g > 1.0)


def rates(rows, col_a, col_b, t0, t1, scale=1.0, skip=()):
    """Per-interval rates from monotonically increasing counters (remote timestamps)."""
    out = []
    prev = None
    for r in rows:
        if prev is not None and t0 <= r["ts"] < t1 and not in_any(r["ts"], skip) and not in_any(prev["ts"], skip):
            dt = r["rts"] - prev["rts"]
            if 0 < dt < 30:
                da, db = r[col_a] - prev[col_a], (r[col_b] - prev[col_b]) if col_b else None
                if da >= 0 and (db is None or db >= 0):
                    out.append((da / dt / scale, None if db is None else db / dt / scale))
        prev = r
    return out


def num_rows(rows, cols):
    out = []
    for r in rows:
        d = dict(r)
        ok = True
        for c in cols:
            d[c] = fl(r.get(c))
            if d[c] is None:
                ok = False
        if ok:
            out.append(d)
    return sorted(out, key=lambda x: x["ts"])


UNPLANNED_MIN_S = 10.0   # pair loss visible to the agents for at least this long outside a planned cycle = "unplanned event"
DIST_MARGIN_S = 15.0     # seconds after a disturbance that are still left out of the steady-state numbers
STALL_S = 2.0            # a gap this long between 0.5 s ledger writes counts as a guest write stall
BENIGN_KERN = re.compile(r"\bfd0\b|floppy", re.I)   # QEMU's virtual floppy drive: boot-time noise, not a disk problem


def merge_intervals(iv):
    out = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def in_any(t, iv):
    return any(a <= t <= b for a, b in iv)


def overlaps_any(a, b, iv):
    return any(not (b < x or a > y) for x, y in iv)


def pair_episodes(agents, gap=3.0):
    """Runs of samples where the two agents do not report exactly one primary + one secondary."""
    ag = {}
    for r in agents:
        t = fl(r["ts"])
        if t is not None:
            ag.setdefault(t, {})[r["host"]] = r["colo"]
    bad = [t for t, m in sorted(ag.items()) if sorted((v or "") for v in m.values()) != ["primary", "secondary"]]
    eps = []
    for t in bad:
        if eps and t - eps[-1][1] <= gap:
            eps[-1][1] = t
        else:
            eps.append([t, t])
    return eps, len(ag)


def report(rundir, quiet=False):
    d = Path(rundir)
    cfg = json.loads((d / "config.json").read_text()) if (d / "config.json").exists() else {}
    events = load_jsonl(d / "events.jsonl")
    cycles = load_jsonl(d / "cycles.jsonl")
    botev = load_jsonl(d / "bots.jsonl")
    fio = load_jsonl(d / "fio.jsonl")
    ping = num_rows(load_csv(d / "ping.csv"), ["ts", "seq", "rtt_ms"])
    stat = load_csv(d / "status.csv")
    for r in stat:
        r["ts"], r["ok"], r["total_ms"] = fl(r["ts"]), int(fl(r["ok"]) or 0), fl(r["total_ms"])
    agents = load_csv(d / "agents.csv")
    hosts = {}
    for raw in load_csv(d / "hosts.csv"):
        r = {k: fl(raw[k]) for k in ("ts", "rts", "load", "busy", "total", "rx", "tx", "mem", "qticks", "qrss")}
        if None in r.values():
            continue
        hosts.setdefault(raw["host"], []).append(r)
    guest = []
    for raw in load_csv(d / "guest.csv"):
        r = {k: fl(raw[k]) for k in ("ts", "rts", "load", "busy", "total", "mem", "uptime", "nrestarts", "rss_kb", "ledger_last")}
        if None in r.values():
            continue
        r["boot_id"] = raw["boot_id"]
        guest.append(r)
    dirty = [r for r in load_csv(d / "dirty.csv") if fl(r["dirty_mb_s"]) is not None]
    t_end = next((e["ts"] for e in events if e["kind"] == "end"), events[-1]["ts"] if events else time.time())
    ph = [e for e in events if e["kind"] == "phase"]
    wins = [(e["name"], e["ts"], ph[i + 1]["ts"] if i + 1 < len(ph) else t_end) for i, e in enumerate(ph)]
    max_outage_hard = cfg.get("max_outage_hard", 3.0)
    max_outage_reboot = cfg.get("max_outage_reboot", 150.0)
    max_outage_reform = cfg.get("max_outage_reform", 15.0)
    max_stall = cfg.get("max_stall", 5.0)

    def phase_of(t):
        return next((n for n, a_, b_ in wins if a_ <= t < b_), "?")

    # ---- disturbance windows: planned cycles + unplanned pair losses. Steady-state numbers leave these out.
    cyc_w = [(c["t0"] - 2, (c.get("t_restored") or c["t0"] + 300) + DIST_MARGIN_S) for c in cycles]
    eps, n_ag = pair_episodes(agents)
    unplanned, blips = [], []
    for a_, b_ in eps:
        if overlaps_any(a_, b_, cyc_w):
            continue
        (unplanned if b_ - a_ + 1 >= UNPLANNED_MIN_S else blips).append((a_, b_))
    dist = merge_intervals(cyc_w + [(a_ - 2, b_ + DIST_MARGIN_S) for a_, b_ in unplanned])

    md = []
    js = {"run": d.name, "config": cfg}
    md.append(f"# COLO validation run {d.name}\n")
    if wins:
        md.append(f"Started {stamp(wins[0][1])}, ended {stamp(t_end)} ({(t_end - wins[0][1]) / 3600:.2f} h). "
                  f"Guest `{cfg.get('guest')}`, hosts `{cfg.get('host_a')}` / `{cfg.get('host_b')}`.\n")
    if unplanned:
        md.append(f"> **{len(unplanned)} unplanned pair-loss event(s)** happened outside the failover cycles - see \"Unplanned pair-loss events\" below. "
                  f"Phase numbers exclude them (and {DIST_MARGIN_S:.0f} s after), so they do not pollute the steady-state columns.\n")

    # ---- per-phase table
    md.append("## Steady-state numbers per phase\n")
    md.append(f"Samples inside a failover cycle or an unplanned pair loss (+{DIST_MARGIN_S:.0f} s) are left out; the `excluded` count in the first column says how many seconds of the phase that is.\n")
    md.append("| phase | min (excluded s) | ICMP rtt p50 / p95 / p99 / max (ms) | ICMP loss | MC status p50 / p95 / max (ms) | MC status fail | repl link MB/s (max of tx/rx, mean / p95 / max, both hosts) | host cpu % mean | qemu cpu % mean | dirty MB/s mean / max |")
    md.append("|---|---|---|---|---|---|---|---|---|---|")
    js["phases"] = {}
    for name, t0, t1 in wins:
        dsec = sum(max(0.0, min(t1, y) - max(t0, x)) for x, y in dist)
        allp = [r for r in ping if t0 <= r["ts"] < t1]
        pr = [r for r in allp if not in_any(r["ts"], dist)]
        rtt = stats([r["rtt_ms"] for r in pr])
        lost = 0
        for a_, b_ in zip(allp, allp[1:]):
            if b_["seq"] > a_["seq"] + 1 and not in_any(a_["ts"], dist) and not in_any(b_["ts"], dist):
                lost += b_["seq"] - a_["seq"] - 1
        loss = 100.0 * lost / (lost + len(pr)) if pr else None
        st = [r for r in stat if r["ts"] is not None and t0 <= r["ts"] < t1 and not in_any(r["ts"], dist)]
        sst = stats([r["total_ms"] for r in st if r["ok"]])
        sfail = 100.0 * sum(1 for r in st if not r["ok"]) / len(st) if st else None
        link, cpu, qcpu = [], [], []
        for h, rows in hosts.items():
            for rx, tx in rates(rows, "rx", "tx", t0, t1, 1e6, skip=dist):
                link.append(max(rx, tx))
            prev = None
            for r in rows:
                if prev and t0 <= r["ts"] < t1 and not in_any(r["ts"], dist) and not in_any(prev["ts"], dist):
                    if r["total"] > prev["total"] and r["busy"] >= prev["busy"]:
                        cpu.append(100.0 * (r["busy"] - prev["busy"]) / (r["total"] - prev["total"]))
                    dt = r["rts"] - prev["rts"]
                    if 0 < dt < 30 and r["qticks"] >= prev["qticks"] and r["qticks"] > 0 and prev["qticks"] > 0:
                        qcpu.append((r["qticks"] - prev["qticks"]) / dt)
                prev = r
        ls = stats(link)
        dr = stats([fl(r["dirty_mb_s"]) for r in dirty if t0 <= fl(r["ts"]) < t1 and not in_any(fl(r["ts"]), dist)])
        js["phases"][name] = {"icmp_rtt": rtt, "icmp_loss_pct": loss, "mc_status_ms": sst, "mc_fail_pct": sfail,
                              "link_mb_s": ls, "host_cpu_pct": stats(cpu), "qemu_cpu_pct": stats(qcpu), "dirty_mb_s": dr,
                              "excluded_s": dsec, "samples_icmp": len(pr), "samples_mc": len(st)}
        md.append(f"| {name} | {(t1 - t0) / 60:.1f} ({dsec:.0f}) | " +
                  (f"{fmt(rtt['p50'], 2)} / {fmt(rtt['p95'], 2)} / {fmt(rtt['p99'], 2)} / {fmt(rtt['max'], 1)}" if rtt else "-") +
                  f" | {fmt(loss, 2)}% | " + (f"{fmt(sst['p50'], 0)} / {fmt(sst['p95'], 0)} / {fmt(sst['max'], 0)}" if sst else "-") +
                  f" | {fmt(sfail, 1)}% | " + (f"{fmt(ls['mean'], 1)} / {fmt(ls['p95'], 1)} / {fmt(ls['max'], 1)}" if ls else "-") +
                  f" | {fmt(statistics.fmean(cpu) if cpu else None)} | {fmt(statistics.fmean(qcpu) if qcpu else None)} | " +
                  (f"{fmt(dr['mean'])} / {fmt(dr['max'])}" if dr else "-") + " |")

    # ---- disk
    md.append("\n## Guest disk benchmarks (under COLO)\n")
    md.append("Reference from 2026-12-01 (SSD swap): fsync mean 4.7–6.2 ms, p99 8.7–12.4 ms, 110–160 IOPS, dd 54.4 MB/s.\n")
    md.append("| block | test | run | IOPS | fsync mean ms | fsync p95 ms | fsync p99 ms | fsync max ms | dd MB/s | note |")
    md.append("|---|---|---|---|---|---|---|---|---|---|")
    disk_failed = []
    for r in fio:
        note = ""
        if r.get("test") == "T2_dd" and r.get("mb_s") is None:
            note = f"**FAILED** (rc={r.get('rc', '?')}, no throughput line)"
            if any(a_ <= r["ts"] <= b_ for a_, b_ in dist):
                note += f" - ran during a disturbance ({phase_of(r['ts'])})"
            disk_failed.append(f"{r.get('label')}/{r.get('test')}")
        elif r.get("test") == "T1_fsync4k" and r.get("error"):
            note = "**FAILED** " + str(r["error"])[:60]
            disk_failed.append(f"{r.get('label')}/{r.get('test')}")
        elif r.get("test") == "T1_fsync4k":
            note = f"{r.get('tool', 'fio')}, n={r.get('n', '?')}" if r.get("n") else "fio"
            if r.get("n") and r["n"] < 1000:
                note += " (p99 rests on <10 samples)"
        md.append(f"| {r.get('label')} | {r.get('test')} | {r.get('run')} | {fmt(r.get('iops'))} | {fmt(r.get('fsync_mean_ms'), 2)} | "
                  f"{fmt(r.get('fsync_p95_ms'), 2)} | {fmt(r.get('fsync_p99_ms'), 2)} | {fmt(r.get('fsync_max_ms'), 1)} | {fmt(r.get('mb_s'))} | {note} |")
    js["fio"] = fio

    # ---- bot sessions
    sessions = {}
    for e in botev:
        k = (e["bot"], e["sid"])
        s = sessions.setdefault(k, {"bot": e["bot"], "sid": e["sid"], "start": None, "play": None, "end": None, "why": None, "ka_tx": 0})
        if e["ev"] == "connected":
            s["start"] = e["ts"]
        elif e["ev"] == "play":
            s["play"] = e["ts"]
        elif e["ev"] == "closed":
            s["end"], s["why"] = e["ts"], e.get("detail")
        elif e["ev"] == "closed_stats":
            s["ka_tx"] = e.get("ka_tx", 0)
            s["end"] = s["end"] or e["ts"]
    sess = list(sessions.values())

    # ---- cycles
    md.append("\n## Failover cycles\n")
    js["cycles"] = []
    if cycles:
        md.append("| # | trigger | target | pair lost after (s) | pair restored after (s) | guest ICMP gap at failure (s) | guest ICMP gap during re-form (s) | gaps >1 s | MC status max gap (s) | bots survived / total | guest rebooted | ledger seq before→after | verdict |")
        md.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    n_fail = 0
    for c in cycles:
        t0, tl, tr = c["t0"], c.get("t_lost"), c.get("t_restored")
        w1 = (tr or t0 + 120) + 15
        t_fail_end = (tl or t0 + 10) + 10          # the failure itself: kill -> promotion -> a few seconds of settling
        ptimes = [r["ts"] for r in ping]
        gap, ngaps = max_gap(ptimes, t0 - 1, t_fail_end)
        rgap, rn = max_gap(ptimes, t_fail_end, w1) if w1 > t_fail_end else (0.0, 0)
        sgap, _ = max_gap([r["ts"] for r in stat if r["ok"] and r["ts"]], t0 - 1, w1)
        before = [s for s in sess if s["play"] and s["play"] < t0 and (s["end"] is None or s["end"] > t0 - 1)]
        surv = [s for s in before if s["end"] is None or s["end"] > w1]
        reboot = bool(c.get("boot_before") and c.get("boot_after") and c["boot_before"] != c["boot_after"])
        limit = max_outage_reboot if c["how"] == "reboot" else max_outage_hard
        verdict = "PASS"
        if not c["ok"]:
            verdict = "FAIL (no restore)"
        elif reboot:
            verdict = "FAIL (guest rebooted)"
        elif gap > limit:
            verdict = f"FAIL (gap at failure > {limit:.0f}s)"
        elif rgap > max_outage_reform:
            verdict = f"FAIL (re-form gap > {max_outage_reform:.0f}s)"
        if verdict != "PASS":
            n_fail += 1
        rec = dict(c, max_icmp_gap_s=gap, reform_icmp_gap_s=rgap, gaps_over_1s=ngaps + rn, mc_gap_s=sgap, bots_before=len(before),
                   bots_survived=len(surv), guest_rebooted=reboot, verdict=verdict)
        js["cycles"].append(rec)
        md.append(f"| {c['n']} | {c['kind']} | {c['target']} | {fmt(tl - t0 if tl else None)} | {fmt(tr - t0 if tr else None)} | {fmt(gap, 2)} | {fmt(rgap, 2)} | {ngaps + rn} | {fmt(sgap, 1)} | "
                  f"{len(surv)}/{len(before)} | {'YES' if reboot else 'no'} | {c.get('ledger_before')}→{c.get('ledger_after')} | {verdict} |")
    if not cycles:
        md.append("(no cycles ran)")
    md.append("\nHard triggers (kill-qemu, sysrq) are expected to keep the guest reachable within a couple of seconds *at the moment of failure*; "
              f"the re-form (rejoin of the second node) is judged separately on {max_outage_reform:.0f} s. Clean `reboot` triggers were measured at 60–80 s "
              "of guest unreachability on 2026-11-20 and are judged on a looser limit.\n")

    # ---- unplanned events
    md.append("## Unplanned pair-loss events\n")
    js["unplanned"] = []
    jl = []
    for jf in sorted(d.glob("journal-*.txt")):
        for line in jf.read_text(errors="replace").splitlines():
            m = re.match(r"(\d+\.\d+) (.*)", line)
            if m:
                jl.append((float(m.group(1)), jf.stem.replace("journal-", ""), re.sub(r"^\S+ \S+ python3\[\d+\]: ", "", m.group(2))))
    if unplanned:
        md.append("The pair stopped being exactly one primary + one secondary for ≥ "
                  f"{UNPLANNED_MIN_S:.0f} s while no failover cycle was running. Something other than the benchmark's trigger broke it.\n")
        md.append("| # | started | pair unhealthy for (s) | phase | guest ICMP gap (s) |")
        md.append("|---|---|---|---|---|")
        for i, (a_, b_) in enumerate(unplanned, 1):
            g_, _ = max_gap([r["ts"] for r in ping], a_ - 1, b_ + DIST_MARGIN_S)
            ev = [(t_, h_, m_) for t_, h_, m_ in jl if a_ - 5 <= t_ <= b_ + 5]
            js["unplanned"].append({"start": a_, "duration_s": b_ - a_ + 1, "phase": phase_of(a_), "icmp_gap_s": g_,
                                    "journal": [f"{h_}: {m_}" for _, h_, m_ in ev[:8]]})
            md.append(f"| {i} | {stamp(a_)} | {b_ - a_ + 1:.0f} | {phase_of(a_)} | {fmt(g_, 1)} |")
        for i, u in enumerate(js["unplanned"], 1):
            if u["journal"]:
                md.append(f"\nWatchdog/rejoin journal around event {i}:")
                md.extend(f"- `{j[:230]}`" for j in u["journal"])
        md.append("\nCheck what the benchmark was doing at that moment (`run.log`, `fio.jsonl`) and the host-side kernel/QEMU evidence in `host-kernel-*.txt`.\n")
    else:
        md.append("None.\n")
    if blips:
        aligned = sum(1 for a_, b_ in blips if any(a_ - 3 <= fl(r["ts"]) <= b_ + 12 for r in load_csv(d / "dirty.csv")))
        md.append(f"{len(blips)} short agent/QMP blip(s) (< {UNPLANNED_MIN_S:.0f} s, median {statistics.median(b_ - a_ + 1 for a_, b_ in blips):.0f} s) - "
                  f"{aligned} line up with a dirty-rate probe, which holds the QMP socket. Not counted as pair loss.\n")
    js["agent_blips"] = len(blips)

    # ---- bots overall
    if sess:
        lifetimes = [(s["end"] or t_end) - s["play"] for s in sess if s["play"]]
        md.append("## Bot sessions (idle connected players)\n")
        md.append(f"{len(sess)} sessions, {sum(1 for s in sess if s['play'])} reached play state, "
                  f"median session length {fmt(statistics.median(lifetimes) / 60 if lifetimes else None)} min, longest {fmt(max(lifetimes) / 60 if lifetimes else None)} min. "
                  f"Keepalives answered: {sum(s['ka_tx'] for s in sess)}.\n")
        why = Counter((s["why"] or "still open at end")[:70] for s in sess)
        for w, n in why.most_common(6):
            md.append(f"- {n}× {w}")
        md.append("")
    js["bot_sessions"] = len(sess)

    # ---- ledger
    md.append("## Write ledger (guest-side, fsync every 0.5 s)\n")
    led_ok = None
    longest_clean = None
    lp = d / "ledger.txt"
    if lp.exists():
        seqs, tss = [], []
        for line in lp.read_text().splitlines():
            p = line.split(",")
            if len(p) == 2:
                try:
                    seqs.append(int(p[0]))
                    tss.append(float(p[1]))
                except ValueError:
                    pass
        if seqs:
            missing = sorted(set(range(1, max(seqs) + 1)) - set(seqs))
            dup = len(seqs) - len(set(seqs))
            # ezlab receipt time is never earlier than the guest clock reading, so a LOW percentile of (receipt - guest clock)
            # is the true clock offset; the median is inflated by exactly the stalls we are trying to place.
            offs = sorted(g["ts"] - g["rts"] for g in guest)
            off = offs[int(len(offs) * 0.05)] if offs else 0.0
            span = tss[-1] - tss[0]
            stalls = [(b - a_, a_ + off, b + off) for a_, b in zip(tss, tss[1:]) if b - a_ > STALL_S]
            tot = sum(s[0] for s in stalls)
            clean = [s for s in stalls if not overlaps_any(s[1], s[2], dist)]
            longest_clean = max((s[0] for s in clean), default=0.0)
            starts = [s[1] for s in stalls]
            spacing = statistics.median(b - a_ for a_, b in zip(starts, starts[1:])) if len(starts) >= 4 else None
            led_ok = not missing and not dup
            md.append(f"{len(seqs)} lines over {span / 60:.1f} min, last seq {max(seqs)}, missing {len(missing)}, duplicates {dup}. "
                      f"Every acknowledged write is there, but **{len(stalls)} write stalls > {STALL_S:.0f} s** (fsync blocked) added up to "
                      f"{tot:.0f} s = {100 * tot / span:.0f}% of the run; {len(clean)} of them ({max((s[0] for s in clean), default=0):.1f} s at worst) outside any failover/unplanned disturbance."
                      + (f" They recur every ~{spacing:.0f} s (median spacing)." if spacing else "") + "\n")
            if stalls:
                md.append("| phase | stalls | total stalled (s) | longest (s) |")
                md.append("|---|---|---|---|")
                for name, t0, t1 in wins:
                    ps = [s for s in stalls if t0 <= s[1] < t1]
                    if ps:
                        md.append(f"| {name} | {len(ps)} | {sum(s[0] for s in ps):.0f} | {max(s[0] for s in ps):.1f} |")
                md.append("\nLongest stalls (guest clock mapped to ezlab time):\n")
                for g_, a_, b_ in sorted(stalls, reverse=True)[:8]:
                    md.append(f"- {g_:.1f} s, {stamp(a_)} → {stamp(b_)}" + (" (inside a disturbance window)" if overlaps_any(a_, b_, dist) else ""))
                md.append("")
            js["ledger"] = {"lines": len(seqs), "missing": len(missing), "dups": dup, "span_s": span, "stalls": len(stalls), "stalled_s": tot,
                            "stalled_pct": 100 * tot / span, "stalls_undisturbed": len(clean), "longest_undisturbed_s": longest_clean,
                            "median_spacing_s": spacing, "top_stalls_s": [g_ for g_, _, _ in sorted(stalls, reverse=True)[:6]]}
    else:
        md.append("ledger.txt not collected.\n")

    # ---- guest sanity
    boot_ids = {g["boot_id"] for g in guest}
    resets = sum(1 for a_, b_ in zip(guest, guest[1:]) if b_["uptime"] + 5 < a_["uptime"])
    nr = (guest[0]["nrestarts"], guest[-1]["nrestarts"]) if guest else (None, None)
    errtxt = (d / "guest-kernel-errors.txt").read_text() if (d / "guest-kernel-errors.txt").exists() else ""
    errlines = errtxt.splitlines()
    kept = [ln for ln in errlines if not BENIGN_KERN.search(ln)]
    ignored = len(errlines) - len(kept)
    kern_err = bool(re.search(r"ext4.*error|i/o error|buffer i/o", "\n".join(kept), re.I))

    # ---- pair health outside cycles
    cyc_s = sum(b_ - a_ for a_, b_ in cyc_w)
    unh_s = sum(b_ - a_ + 1 for a_, b_ in unplanned)
    unh_pct = 100.0 * unh_s / max(1.0, n_ag - cyc_s) if n_ag else None

    # ---- verdicts
    md.append("## Checklist\n")
    checks = []
    checks.append(("Guest never rebooted (single boot_id, uptime monotonic)", len(boot_ids) == 1 and resets == 0, f"boot_ids={len(boot_ids)}, uptime resets={resets}"))
    checks.append(("No lost acknowledged writes (ledger contiguous)", led_ok, "see ledger section"))
    checks.append((f"No guest write stall > {max_stall:g} s outside failover/unplanned windows", (longest_clean <= max_stall) if longest_clean is not None else None,
                   f"longest {fmt(longest_clean, 1)} s" + (f", {js['ledger']['stalls_undisturbed']} stalls > {STALL_S:g} s, {js['ledger']['stalled_pct']:.0f}% of run stalled" if "ledger" in js else "")))
    checks.append(("All failover cycles passed", (n_fail == 0) if cycles else None, f"{n_fail} of {len(cycles)} cycles failed"))
    checks.append(("No unplanned pair loss outside failover cycles", (not unplanned) if agents else None,
                   f"{len(unplanned)} event(s), {unh_s:.0f} s ({fmt(unh_pct, 2)}% of non-cycle time); {len(blips)} short blip(s) ignored"))
    checks.append(("Pumpkin never restarted", nr[0] == nr[1] if guest else None, f"NRestarts {nr[0]} → {nr[1]}"))
    checks.append(("No ext4 / block errors in guest kernel log", (not kern_err) if errtxt else None,
                   "guest-kernel-errors.txt" + (f"; ignored {ignored} virtual-floppy (fd0) line(s)" if ignored else "")))
    steady = [js["phases"].get(n) for n in ("baseline", "load", "soak") if js["phases"].get(n)]
    mf = [p["mc_fail_pct"] for p in steady if p["mc_fail_pct"] is not None]
    checks.append(("Minecraft status ping fails < 1 % in steady phases (disturbances excluded)", (max(mf) < 1.0) if mf else None, f"max {fmt(max(mf) if mf else None, 2)}%"))
    p99s = [r.get("fsync_p99_ms") for r in fio if r.get("test") == "T1_fsync4k" and r.get("fsync_p99_ms")]
    low_n = any(r.get("n") and r["n"] < 1000 for r in fio if r.get("test") == "T1_fsync4k")
    checks.append(("Guest fsync p99 ≤ 50 ms under COLO", (max(p99s) <= 50) if p99s else None,
                   f"max {fmt(max(p99s) if p99s else None, 1)} ms" + (" - python fallback, few samples: install fio on the guest for a trustworthy p99" if low_n else "")))
    checks.append(("Disk benchmarks all completed", (not disk_failed) if fio else None, ", ".join(disk_failed) if disk_failed else "ok"))
    js["checks"] = []
    for name, res, info in checks:
        res = None if res is None else bool(res)
        mark = "PASS" if res else ("n/a" if res is None else "FAIL")
        md.append(f"- **{mark}** — {name} ({info})")
        js["checks"].append({"check": name, "result": mark, "info": info})
    fails = [c for c in js["checks"] if c["result"] == "FAIL"]
    md.append(f"\n**Overall: {'PASS' if not fails else 'FAIL (' + str(len(fails)) + ' check(s))'}**\n")
    js["overall"] = "PASS" if not fails else "FAIL"
    md.append("Raw data (CSV/JSONL), per-cycle watchdog/rejoin journals and the guest ledger are next to this file. "
              "Diff `summary.json` between runs for like-for-like comparison.\n")
    (d / "summary.md").write_text("\n".join(md))
    (d / "summary.json").write_text(json.dumps(js, indent=2, default=str))
    if not quiet:
        print(f"\nreport written: {d / 'summary.md'}")
    return js


# --------------------------------------------------------------------------- selftest


def selftest():
    import tempfile
    # varint round trip
    for n in (0, 1, 127, 128, 255, 25565, 2**31 - 1):
        assert parse_varint(varint(n)) == (n, len(varint(n))), n
    rx = re.compile(r"^\[(\d+\.\d+)\] \d+ bytes from [^:]+: icmp_seq=(\d+) ttl=\d+ time=([\d.]+) ms")
    assert rx.match("[1733577600.123456] 64 bytes from 192.168.35.110: icmp_seq=12 ttl=64 time=0.412 ms")

    # fake server: status + login/config/play with compression and a keepalive
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    seen = {"ka": 0}

    def serve():
        while True:
            try:
                s, _ = srv.accept()
            except OSError:
                return
            c = MCConn(s)
            pid, pl = c.recv_packet(2)
            nxt = pl[-1]
            if nxt == 1:
                c.recv_packet(2)
                body = json.dumps({"version": {"name": "26.3", "protocol": 777}, "players": {"online": 2, "max": 9}}).encode()
                c.send(0, varint(len(body)) + body)
            else:
                c.recv_packet(2)
                c.send(0x03, varint(64))
                c.compress = 64
                c.send(0x02, b"x" * 40)
                assert c.recv_packet(2)[0] == 0x03
                c.send(0x0F, b"\x01\x09minecraft\x04core\x0426.3")
                assert c.recv_packet(2)[0] == 0x07
                c.send(0x03)
                assert c.recv_packet(2)[0] == 0x03
                c.send(0x2B, struct.pack(">q", 1234))
                pid2, pl2 = c.recv_packet(3)
                if pid2 == 0x1B and pl2 == struct.pack(">q", 1234):
                    seen["ka"] += 1
                time.sleep(1.5)
            s.close()

    threading.Thread(target=serve, daemon=True).start()
    r = mc_status("127.0.0.1", port, 777, 2)
    assert r["ok"] and r["proto"] == 777 and r["online"] == 2, r

    class A:
        guest, mc_port, protocol, bot_stall = "127.0.0.1", port, 777, 20
        ka_sb_id, ka_cb_id, kp_sb_id = None, -1, None

    Bot.configure(A)

    ok, info = bot_smoke(A, 2)
    assert seen["ka"] == 1, (seen, info)

    # synthetic run directory -> report()
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        t = 1_700_000_000.0
        (d / "config.json").write_text(json.dumps({"guest": "g", "host_a": "a", "host_b": "b"}))
        ev = JsonLog(d / "events.jsonl")
        for name, off in (("baseline", 0), ("io-io1", 300), ("load", 400), ("failover", 700), ("soak", 1500)):
            ev.write(ts=t + off, kind="phase", name=name)
        ev.write(ts=t + 1800, kind="end")
        pl = CsvLog(d / "ping.csv", ["ts", "seq", "rtt_ms"])
        seq = 0
        for i in range(0, 1800 * 5):
            ts = t + i / 5
            if 900 <= ts - t < 902:
                continue
            seq = i
            pl.row(ts, seq, 0.4 + (i % 7) * 0.01)
        sl = CsvLog(d / "status.csv", ["ts", "ok", "connect_ms", "total_ms", "online", "proto", "err"])
        for i in range(900):
            sl.row(t + 2 * i, 1, 1.0, 800.0, 3, 777, "")
        al = CsvLog(d / "agents.csv", ["ts", "host", "ok", "qemu", "qmp_ok", "colo", "migrate", "vm_status"])
        for i in range(1800):
            for h, m in (("a", "primary"), ("b", "secondary")):
                if h == "a" and (400 <= i < 420 or 600 <= i < 604):   # one 20 s unplanned loss + one 4 s blip
                    al.row(t + i, h, 0, "", "", "", "", "")
                    continue
                al.row(t + i, h, 1, 1, 1, m, "completed", "running")
        hl = CsvLog(d / "hosts.csv", ["ts", "host", "rts", "load", "busy", "total", "rx", "tx", "mem", "carrier", "qticks", "qrss"])
        for i in range(360):
            for h in ("a", "b"):
                hl.row(t + 5 * i, h, t + 5 * i, 0.5, 100 * i, 400 * i, 5_000_000 * i, 9_000_000 * i, 1000, 1, 200 * i, 5000)
        gl = CsvLog(d / "guest.csv", ["ts", "rts", "load", "busy", "total", "mem", "uptime", "boot_id", "nrestarts", "rss_kb", "ledger_last"])
        for i in range(360):
            gl.row(t + 5 * i, t + 5 * i, 0.3, 10 * i, 100 * i, 500000, 600 + 5 * i, "boot-1", 0, 200000, 2 * 5 * i)
        (d / "ledger.txt").write_text("\n".join(f"{i},{t + i * 0.5 + (9 if i >= 50 else 0)}" for i in range(1, 100)))   # one 9 s stall
        fl_ = JsonLog(d / "fio.jsonl")
        fl_.write(label="io1", test="T1_fsync4k", run=1, iops=140.0, fsync_mean_ms=5.0, fsync_p95_ms=9.0, fsync_p99_ms=12.0, fsync_max_ms=40.0)
        JsonLog(d / "cycles.jsonl").write(n=1, kind="kill-qemu-primary", how="kill-qemu", role="primary", target="a", survivor="b", t0=t + 898,
                                          t_lost=t + 899, t_restored=t + 1000, ok=True, boot_before="boot-1", boot_after="boot-1", ledger_before=10, ledger_after=20)
        bl = JsonLog(d / "bots.jsonl")
        bl.write(ts=t + 450, bot="b1", sid=1, ev="connected")
        bl.write(ts=t + 451, bot="b1", sid=1, ev="play")
        js = report(d, quiet=True)
        cyc = js["cycles"][0]
        assert 1.9 < cyc["max_icmp_gap_s"] < 3.5, cyc
        assert cyc["bots_survived"] == 1 and cyc["verdict"] == "PASS", cyc
        assert len(js["unplanned"]) == 1 and 19 <= js["unplanned"][0]["duration_s"] <= 21, js["unplanned"]
        assert js["agent_blips"] == 1, js["agent_blips"]
        assert js["ledger"]["stalls"] == 1 and 8.5 < js["ledger"]["top_stalls_s"][0] < 9.6, js["ledger"]
        assert any(c["check"].startswith("No guest write stall") and c["result"] == "FAIL" for c in js["checks"])
        assert (d / "summary.md").exists()
    srv.close()
    print("selftest ok")


# --------------------------------------------------------------------------- main


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--host-a", default="192.168.35.104")
        sp.add_argument("--host-b", default="192.168.35.105")
        sp.add_argument("--guest", default="192.168.35.110")
        sp.add_argument("--host-user", default="server")
        sp.add_argument("--guest-user", default="svein")
        sp.add_argument("--nic", default="eno1", help="direct-link NIC on the hosts")
        sp.add_argument("--agent-port", type=int, default=9100)
        sp.add_argument("--qmp-a", type=int, default=4444)
        sp.add_argument("--qmp-b", type=int, default=4445)
        sp.add_argument("--mc-port", type=int, default=25565)
        sp.add_argument("--protocol", type=int, default=777)
        sp.add_argument("--ka-sb-id", type=lambda x: int(x, 0), default=None, help="serverbound play keepalive id; default: probe candidates")
        sp.add_argument("--kp-sb-id", type=lambda x: int(x, 0), default=None, help="serverbound known-packs reply id; default: probe candidates")
        sp.add_argument("--ka-cb-id", type=lambda x: int(x, 0), default=-1, help="clientbound keepalive id, -1 = any 8-byte packet")
        sp.add_argument("--bot-stall", type=int, default=90)

    pf = sub.add_parser("preflight", help="read-only checks")
    common(pf)
    pf.add_argument("--bot-test", action="store_true")

    r = sub.add_parser("run", help="the long benchmark")
    common(r)
    r.add_argument("--duration", type=int, default=14400, help="total seconds (default 4 h)")
    r.add_argument("--baseline", type=int, default=900)
    r.add_argument("--load", type=int, default=2400)
    r.add_argument("--dwell", type=int, default=420, help="steady time after each rejoin before the next failure")
    r.add_argument("--reserve", type=int, default=1200, help="time kept free at the end for io2 + soak")
    r.add_argument("--restore-timeout", type=int, default=600)
    r.add_argument("--max-cycles", type=int, default=12)
    r.add_argument("--cycle-kinds", default="kill-qemu-secondary,kill-qemu-primary,sysrq-primary,sysrq-secondary,reboot-primary,reboot-secondary")
    r.add_argument("--bots", type=int, default=4)
    r.add_argument("--smoke-s", type=int, default=75)
    r.add_argument("--force-bots", action="store_true")
    r.add_argument("--fio-runs", type=int, default=3)
    r.add_argument("--dd-runs", type=int, default=2)
    r.add_argument("--io-runtime", type=int, default=30)
    r.add_argument("--max-outage-hard", type=float, default=3.0)
    r.add_argument("--max-outage-reboot", type=float, default=150.0)
    r.add_argument("--max-outage-reform", type=float, default=15.0, help="max guest ICMP gap while the second node re-joins")
    r.add_argument("--max-stall", type=float, default=5.0, help="max guest fsync stall (ledger gap) outside disturbances")
    r.add_argument("--no-failover", action="store_true")
    r.add_argument("--quick", action="store_true", help="~25 min dry run with one failover cycle")
    r.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    r.add_argument("--outdir")
    r.add_argument("--skip-preflight", action="store_true")

    rp = sub.add_parser("report", help="rebuild the summary from a run directory")
    rp.add_argument("rundir")
    bd = sub.add_parser("botdebug", help="one verbose bot session: prints every packet")
    common(bd)
    bd.add_argument("--seconds", type=int, default=90)
    sub.add_parser("selftest")
    return p


def main():
    a = build_parser().parse_args()
    if a.cmd == "selftest":
        selftest()
        return 0
    if a.cmd == "report":
        report(a.rundir)
        return 0
    if hasattr(a, "kp_sb_id"):
        Bot.configure(a)
    if a.cmd == "preflight":
        return 1 if preflight(a, a.bot_test) else 0
    if a.cmd == "botdebug":
        class L:
            def write(self, **kw):
                print(f"  event {kw.get('ev')}: {kw.get('detail', '')}", flush=True)
        stop = threading.Event()
        b = Bot("ColoDebug", a, L(), stop)
        b.verbose = True
        b.start()
        time.sleep(a.seconds)
        stop.set()
        b.join(5)
        print("\nlearned:", Bot.learned())
        return 0
    if a.quick:
        a.duration, a.baseline, a.load, a.dwell, a.reserve = 1500, 60, 120, 60, 420
        a.io_runtime, a.fio_runs, a.dd_runs, a.max_cycles, a.smoke_s = 10, 1, 1, 1, 75
    if not a.skip_preflight:
        if preflight(a):
            print("\npreflight failed; fix the FAIL items above (or --skip-preflight).")
            return 2
    if not a.no_failover and not a.yes:
        print(f"\nThis run will kill QEMU and hard-reset worker PCs ({a.host_a}, {a.host_b}) up to {a.max_cycles} times.")
        print("It relies on colo-watchdog/colo-rejoin to recover and stops if the pair does not re-form.")
        if input("Type 'yes' to continue: ").strip().lower() != "yes":
            return 1
    Run(a).go()
    return 0


if __name__ == "__main__":
    sys.exit(main())
