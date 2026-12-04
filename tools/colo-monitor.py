#!/usr/bin/env python3
"""Live COLO monitor: an animated scene of the pair and the guest.

The guest (192.168.35.110) is a square floating in space. Whichever host is
currently serving it holds the square. Each host pod shows one unambiguous
state, so "what is that node doing" never needs guessing:

    PRIMARY / SECONDARY   healthy COLO pair
    SERVING ALONE         guest runs here with no replica
    SYNCING               QEMU alive, being (re)joined to the pair  (not asleep)
    QMP BUSY              QEMU process alive but not answering QMP  (usually mid-sync)
    STOPPED               host is up, QEMU is not running           (asleep, zzz)
    OFFLINE               host does not answer at all               (dark, dashed)
    NO AGENT              host pings, but agent and ssh both fail
    FAILED / UNKNOWN      migration failed / guest paused for an unclear reason

The monitor polls the two hosts' state agents over HTTP (see colo-agent.py and
`tools/colo.py deploy-agent`), so it never needs SSH on the happy path and a
dead host cannot stall the page.

    tools/colo-monitor.py [--port 8080] [--interval 1.0] [--bind 0.0.0.0]

Open http://127.0.0.1:8080/ on the workstation, or over Tailscale at
http://<tailscale-ip>:8080/ since it binds all interfaces by default.
"""

import argparse
import errno
import http.client
import json
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOSTS = {
    "104": {"ip": "192.168.35.104", "agent": "http://192.168.35.104:9100",
            "ssh": "server@192.168.35.104", "qmp": 4444},
    "105": {"ip": "192.168.35.105", "agent": "http://192.168.35.105:9100",
            "ssh": "server@192.168.35.105", "qmp": 4445},
}
GUEST_IP = "192.168.35.110"
GUEST_PORTS = (25565,)   # Minecraft (Java). Pumpkin has no dashboard.

SERVING = {"primary", "standalone"}
# Hosts that are not taking part in the pair at all.
DEAD = {"offline", "noagent", "stopped", "failed"}
# QEMU migration states that mean "a sync is in flight".
IN_FLIGHT = {"setup", "active", "postcopy-active", "pre-switchover", "device",
             "wait-unplug", "inmigrate", "postmigrate"}
# After a host becomes the lone server, call it a "failover" for this long.
FAILOVER_WINDOW = 20.0

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mmmsr COLO</title>
<style>
  :root {
    --bg: #070b14;
    --panel: #111827;
    --line: #1f2a3d;
    --fg: #e6edf6;
    --dim: #7d8ba1;
    --ok: #35d07f;
    --warn: #f0b429;
    --bad: #ef4a5a;
    --busy: #22d3ee;
    --accent: #6ea8fe;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; background: var(--bg); color: var(--fg); overflow: hidden;
    font: 14px/1.4 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  #scene { position: fixed; inset: 0; width: 100%; height: 100%; display: block; }
  .overlay {
    position: fixed; inset: 0; pointer-events: none;
    display: flex; flex-direction: column; justify-content: space-between;
    padding: 20px 24px;
  }
  .top { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
  .title { font-size: 13px; letter-spacing: .18em; text-transform: uppercase; color: var(--dim); }
  .title b { color: var(--fg); letter-spacing: .1em; }
  .pill {
    display: inline-flex; align-items: center; gap: 8px;
    border: 1px solid var(--line); border-radius: 999px;
    background: rgba(17, 24, 39, .78); padding: 7px 14px;
    font-size: 12px; letter-spacing: .12em; text-transform: uppercase;
    backdrop-filter: blur(6px);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--dim); }
  .dot.ok { background: var(--ok); box-shadow: 0 0 10px var(--ok); }
  .dot.warn { background: var(--warn); box-shadow: 0 0 10px var(--warn); }
  .dot.bad { background: var(--bad); box-shadow: 0 0 10px var(--bad); }
  .dot.busy { background: var(--busy); box-shadow: 0 0 10px var(--busy);
              animation: throb 1s ease-in-out infinite; }
  @keyframes throb { 50% { opacity: .35; } }
  .bottom { display: flex; justify-content: space-between; align-items: flex-end; gap: 16px; }
  .log {
    pointer-events: auto; max-width: 460px; max-height: 18vh; overflow: hidden;
    border: 1px solid var(--line); border-radius: 10px;
    background: rgba(17, 24, 39, .78); padding: 10px 12px;
    font-size: 11.5px; line-height: 1.7; backdrop-filter: blur(6px);
  }
  .log div { color: var(--dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .log div:first-child { color: var(--fg); }
  .log time { color: #4d5b70; }
  .log b { font-weight: 600; }
  .foot { color: var(--dim); font-size: 11px; letter-spacing: .08em; text-align: right; }
  .legend {
    display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 4px 14px;
    margin-bottom: 8px; font-size: 10.5px; letter-spacing: .06em;
  }
  .legend span { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
  .legend i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
</style>
</head>
<body>
<canvas id="scene"></canvas>
<div class="overlay">
  <div class="top">
    <div class="title">Mmmsr <b>COLO</b></div>
    <div class="pill"><span class="dot" id="dot"></span><span id="pair">connecting</span></div>
  </div>
  <div class="bottom">
    <div class="log" id="log"></div>
    <div class="foot"><div class="legend" id="legend"></div><div id="foot"></div></div>
  </div>
</div>
<script>
const canvas = document.getElementById('scene');
const ctx = canvas.getContext('2d');

// roundRect is recent; fall back to a plain rect on older browsers.
if (!ctx.roundRect) {
  CanvasRenderingContext2D.prototype.roundRect = function (x, y, w, h) {
    this.rect(x, y, w, h);
    return this;
  };
}
const dotEl = document.getElementById('dot');
const pairEl = document.getElementById('pair');
const logEl = document.getElementById('log');
const footEl = document.getElementById('foot');
const legendEl = document.getElementById('legend');

const NODES = {
  '104': { label: '104', host: 'ezlab.min4' },
  '105': { label: '105', host: 'ezlab.min5' },
};
const KEYS = ['104', '105'];

const state = {
  pair: 'connecting',
  hosts: {},
  guest: { up: false, ping: null, ports: {} },
  role: null,          // '104' | '105' | null  -- who is holding the square
  updated: 0,
  receivedAt: 0,       // performance.now() of the last snapshot
};

const anim = {
  t: 0,
  square: { x: 0, y: 0, vx: 0, vy: 0, glow: 0 },
  targets: {},
  history: [],
  last: {},            // key -> last state seen, for the log
};

// Per-host identity colour (outline of a healthy pod).
const COLORS = { '104': '#6ea8fe', '105': '#c084fc' };

// One entry per node state. `look` decides how the pod is drawn:
//   awake  normal pod, bobbing           busy   spinner ring + progress bar
//   asleep dimmed, zzz (host up, QEMU off)   dead   dark, dashed, crossed out
//   alert  red pulsing border
const STATES = {
  primary:    { label: 'PRIMARY',       color: '#6ee7a8', look: 'awake', hint: 'serving the guest, replicating to peer' },
  secondary:  { label: 'SECONDARY',     color: '#6ea8fe', look: 'awake', hint: 'replica, paused by design' },
  standalone: { label: 'SERVING ALONE', color: '#f0b429', look: 'awake', hint: 'serving the guest, no replica' },
  joining:    { label: 'SYNCING',       color: '#22d3ee', look: 'busy',  hint: 'QEMU alive, being rejoined to the pair' },
  busy:       { label: 'QMP BUSY',      color: '#22d3ee', look: 'busy',  hint: 'QEMU alive but not answering QMP' },
  stopped:    { label: 'STOPPED',       color: '#94a3b8', look: 'asleep', hint: 'host is up, QEMU is not running' },
  offline:    { label: 'OFFLINE',       color: '#ef4a5a', look: 'dead',  hint: 'host does not answer' },
  noagent:    { label: 'NO AGENT',      color: '#f0b429', look: 'dead',  hint: 'host pings, agent and ssh do not answer' },
  failed:     { label: 'FAILED',        color: '#ef4a5a', look: 'alert', hint: 'migration failed, guest not running' },
  unknown:    { label: 'UNKNOWN',       color: '#94a3b8', look: 'awake', hint: 'guest not running, reason unclear' },
  connecting: { label: '...',           color: '#94a3b8', look: 'awake', hint: '' },
};

function nodeState(info) {
  if (!info) return 'connecting';
  const s = info.state || info.role;
  return STATES[s] ? s : 'unknown';
}
function def(key) { return STATES[nodeState(state.hosts[key])]; }

function nodeAge(info) {
  if (!info || info.age == null) return null;
  return info.age + (performance.now() - state.receivedAt) / 1000;
}
function fmtAge(sec) {
  if (sec == null) return '';
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm ' + (sec % 60) + 's';
  return Math.floor(sec / 3600) + 'h ' + Math.floor((sec % 3600) / 60) + 'm';
}

function resize() {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.floor(innerWidth * dpr);
  canvas.height = Math.floor(innerHeight * dpr);
  canvas.style.width = innerWidth + 'px';
  canvas.style.height = innerHeight + 'px';
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}
addEventListener('resize', resize);
resize();

const NODE_BASE = 92;   // pod size in design units
const NODE_SCALE = 4;   // how much bigger than the original design
const TEXT_BELOW = 92;  // px under the pod reserved for status text

function nodeSize() {
  // 4x the original pod, but never so wide that the pair leaves the screen.
  return Math.min(NODE_BASE * NODE_SCALE, innerWidth * 0.40);
}

function nodePositions() {
  const w = innerWidth, h = innerHeight;
  const size = nodeSize();
  const pad = Math.max(size / 2 + 28, Math.min(w * 0.18, 220));
  // Leave room under the pods for the status text and above the log box.
  const minY = size / 2 + 110;
  const maxY = h - size / 2 - TEXT_BELOW - (h * 0.18 + 20);
  const y = Math.max(minY, Math.min(h * 0.5, maxY));
  return {
    '104': { x: pad, y },
    '105': { x: w - pad, y },
  };
}

// ---- drawing ---------------------------------------------------------------
function drawStars(t) {
  const w = innerWidth, h = innerHeight;
  ctx.save();
  for (let i = 0; i < 140; i++) {
    const sx = (i * 977) % w;
    const sy = (i * 613) % h;
    const tw = 0.35 + 0.65 * Math.abs(Math.sin(t * 0.0006 + i));
    ctx.globalAlpha = 0.10 + tw * 0.35;
    ctx.fillStyle = '#cfe0ff';
    ctx.fillRect(sx, sy, i % 7 === 0 ? 2 : 1, i % 7 === 0 ? 2 : 1);
  }
  ctx.restore();
}

// What is flowing between the two pods?
function linkMode() {
  const a = nodeState(state.hosts['104']);
  const b = nodeState(state.hosts['105']);
  if (a === 'connecting' || b === 'connecting') return null;
  if (a === 'primary' && b === 'secondary') return { mode: 'sync', from: '104' };
  if (b === 'primary' && a === 'secondary') return { mode: 'sync', from: '105' };
  const serve = (s) => s === 'primary' || s === 'standalone';
  const joinish = (s) => s === 'joining' || s === 'busy' || s === 'secondary';
  if (serve(a) && joinish(b)) return { mode: 'join', from: '104' };
  if (serve(b) && joinish(a)) return { mode: 'join', from: '105' };
  return { mode: 'broken' };
}

function drawLink(positions, t) {
  const link = linkMode();
  if (!link) return;
  const real = nodeSize();
  const y = positions['104'].y;
  const x1 = positions['104'].x + real / 2 + 14;
  const x2 = positions['105'].x - real / 2 - 14;
  if (x2 - x1 < 60) return;
  const mid = (x1 + x2) / 2;
  const dirPos = (p) => (link.from === '104' ? x1 + (x2 - x1) * p : x2 - (x2 - x1) * p);

  ctx.save();
  ctx.lineWidth = 2;
  ctx.textAlign = 'center';
  ctx.font = '600 11px ui-monospace, Menlo, Consolas, monospace';

  if (link.mode === 'sync') {
    ctx.strokeStyle = 'rgba(110,231,168,0.22)';
    ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(x2, y); ctx.stroke();
    // A slow heartbeat: one checkpoint packet at a time.
    const p = (t * 0.00055) % 1;
    ctx.fillStyle = 'rgba(110,231,168,0.9)';
    ctx.shadowColor = '#6ee7a8'; ctx.shadowBlur = 12;
    ctx.beginPath(); ctx.arc(dirPos(p), y, 4, 0, Math.PI * 2); ctx.fill();
    ctx.shadowBlur = 0;
    ctx.fillStyle = 'rgba(110,231,168,0.65)';
    ctx.fillText('COLO REPLICATING', mid, y - 14);
  } else if (link.mode === 'join') {
    ctx.strokeStyle = 'rgba(34,211,238,0.35)';
    ctx.setLineDash([8, 8]);
    ctx.lineDashOffset = (link.from === '104' ? -1 : 1) * t * 0.04;
    ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(x2, y); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = 'rgba(34,211,238,0.95)';
    ctx.shadowColor = '#22d3ee'; ctx.shadowBlur = 10;
    for (let i = 0; i < 6; i++) {
      const p = ((t * 0.0011) + i / 6) % 1;
      ctx.globalAlpha = 0.35 + 0.65 * Math.sin(p * Math.PI);
      ctx.beginPath(); ctx.arc(dirPos(p), y, 3.5, 0, Math.PI * 2); ctx.fill();
    }
    ctx.globalAlpha = 1; ctx.shadowBlur = 0;
    ctx.fillStyle = 'rgba(34,211,238,0.85)';
    ctx.fillText('REJOINING \u00b7 STATE TRANSFER', mid, y - 14);
  } else {
    // broken: two short stubs with a gap and a cross in the middle
    ctx.strokeStyle = 'rgba(239,74,90,0.30)';
    ctx.setLineDash([3, 8]);
    const gap = Math.min(70, (x2 - x1) * 0.25);
    ctx.beginPath(); ctx.moveTo(x1, y); ctx.lineTo(mid - gap, y); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(mid + gap, y); ctx.lineTo(x2, y); ctx.stroke();
    ctx.setLineDash([]);
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.moveTo(mid - 7, y - 7); ctx.lineTo(mid + 7, y + 7);
    ctx.moveTo(mid + 7, y - 7); ctx.lineTo(mid - 7, y + 7);
    ctx.stroke();
    ctx.fillStyle = 'rgba(239,74,90,0.65)';
    ctx.fillText('NO REPLICATION', mid, y - 18);
  }
  ctx.restore();
}

function drawNode(key, pos, info, t) {
  const st = nodeState(info);
  const d = STATES[st];
  const look = d.look;
  const asleep = look === 'asleep';
  const dead = look === 'dead';
  const busy = look === 'busy';
  const alert = look === 'alert';
  const dim = asleep || dead;

  const size = NODE_BASE;        // design units; scaled up below
  const real = nodeSize();       // actual pixels
  const k = real / size;
  const cx = pos.x, cy = pos.y;
  const seed = key === '104' ? 0 : 1.7;
  const bob = dim ? 0 : Math.sin(t * 0.0011 + seed) * 4;
  const identity = COLORS[key];
  const accent = busy || alert ? d.color : identity;
  const pulse = 0.5 + 0.5 * Math.sin(t * (busy ? 0.006 : 0.008));

  // Halo (real pixels)
  const halo = ctx.createRadialGradient(cx, cy, real * 0.2, cx, cy, real * 1.7);
  if (dead) halo.addColorStop(0, 'rgba(239,74,90,0.05)');
  else if (asleep) halo.addColorStop(0, 'rgba(120,130,150,0.18)');
  else if (busy) halo.addColorStop(0, d.color + (pulse > 0.5 ? '55' : '33'));
  else if (alert) halo.addColorStop(0, d.color + (pulse > 0.5 ? '55' : '22'));
  else halo.addColorStop(0, accent + '44');
  halo.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.fillStyle = halo;
  ctx.beginPath();
  ctx.arc(cx, cy, real * 1.7, 0, Math.PI * 2);
  ctx.fill();

  // Spinner ring while syncing (real pixels, outside the pod)
  if (busy) {
    const r = real * 0.62;
    const a = t * 0.004 * (key === '104' ? 1 : -1);
    ctx.save();
    ctx.lineWidth = 3;
    ctx.lineCap = 'round';
    ctx.strokeStyle = d.color;
    ctx.shadowColor = d.color;
    ctx.shadowBlur = 14;
    for (let i = 0; i < 3; i++) {
      ctx.beginPath();
      ctx.arc(cx, cy + bob, r, a + i * 2.094, a + i * 2.094 + 0.9);
      ctx.stroke();
    }
    ctx.restore();
  }

  // Pod body, drawn in design units and scaled to fit.
  ctx.save();
  ctx.translate(cx, cy + bob);
  ctx.scale(k, k);

  ctx.beginPath();
  ctx.roundRect(-size / 2, -size / 2, size, size, 18);
  ctx.fillStyle = dead ? 'rgba(8,10,16,0.92)'
                : asleep ? 'rgba(26,32,45,0.75)' : 'rgba(22,30,46,0.9)';
  ctx.fill();

  ctx.lineWidth = dead ? 1.5 : asleep ? 1 : alert ? 2 + pulse * 1.5 : 2;
  if (dead) { ctx.setLineDash([5, 4]); ctx.strokeStyle = 'rgba(239,74,90,0.55)'; }
  else if (asleep) ctx.strokeStyle = 'rgba(120,130,150,0.35)';
  else ctx.strokeStyle = accent;
  ctx.globalAlpha = asleep ? 0.55 : 1;
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.globalAlpha = 1;

  // Inner screen
  const sx = -size / 2 + 12, sy = -size / 2 + 12, sw = size - 24, sh = size - 30;
  ctx.beginPath();
  ctx.roundRect(sx, sy, sw, sh, 10);
  ctx.fillStyle = dead ? 'rgba(4,6,10,0.95)'
                : asleep ? 'rgba(15,20,30,0.9)' : 'rgba(10,16,28,0.9)';
  ctx.fill();

  if (dead) {
    // "no signal": a cross over the dark screen
    ctx.strokeStyle = 'rgba(239,74,90,0.40)';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(sx + 14, sy + 28); ctx.lineTo(sx + sw - 14, sy + sh - 10);
    ctx.moveTo(sx + sw - 14, sy + 28); ctx.lineTo(sx + 14, sy + sh - 10);
    ctx.stroke();
  } else if (busy) {
    // Progress bar: real when the host reports it, a sweeping bar otherwise.
    const bx = sx + 8, bw = sw - 16, by = sy + sh / 2 - 3, bh = 6;
    ctx.fillStyle = 'rgba(34,211,238,0.15)';
    ctx.beginPath(); ctx.roundRect(bx, by, bw, bh, 3); ctx.fill();
    ctx.fillStyle = d.color;
    ctx.beginPath();
    if (info && info.progress != null) {
      ctx.roundRect(bx, by, Math.max(4, bw * info.progress), bh, 3);
    } else {
      const sweep = (t * 0.0016) % 1;
      const seg = bw * 0.35;
      ctx.roundRect(bx + (bw - seg) * Math.abs(Math.sin(sweep * Math.PI)), by, seg, bh, 3);
    }
    ctx.fill();
  }

  // LED strip
  ctx.fillStyle = dim ? 'rgba(120,130,150,0.35)' : alert ? d.color : accent;
  for (let i = 0; i < 4; i++) {
    let on = false;
    if (busy) on = (Math.floor(t * 0.012) + i) % 4 === 0;
    else if (alert) on = pulse > 0.5;
    else if (!dim) on = (Math.floor(t * 0.004) + i) % 4 === 0;
    ctx.globalAlpha = on ? 1 : 0.18;
    ctx.fillRect(-size / 2 + 20 + i * 15, size / 2 - 16, 9, 3);
  }
  ctx.globalAlpha = 1;

  // Label
  ctx.textAlign = 'center';
  ctx.fillStyle = dim ? 'rgba(150,160,178,0.6)' : '#dbe6f7';
  ctx.font = '600 13px ui-monospace, Menlo, Consolas, monospace';
  ctx.fillText(key, 0, -size / 2 + 30);
  ctx.font = '10px ui-monospace, Menlo, Consolas, monospace';
  ctx.fillStyle = dim ? 'rgba(130,140,158,0.5)' : 'rgba(160,175,196,0.7)';
  ctx.fillText(NODES[key].host, 0, size / 2 - 26);

  // Zs only for a host that is up with QEMU off. An unreachable host is not asleep.
  if (asleep) {
    ctx.fillStyle = 'rgba(170,182,205,0.75)';
    ctx.font = '600 15px ui-monospace, Menlo, Consolas, monospace';
    for (let i = 0; i < 3; i++) {
      const phase = ((t * 0.0006) + i * 0.33) % 1;
      ctx.globalAlpha = Math.sin(phase * Math.PI) * 0.9;
      ctx.fillText('z', size * 0.16 + phase * 26, -size * 0.40 - phase * 34);
    }
    ctx.globalAlpha = 1;
  }
  ctx.restore();

  // Status text under the pod, in real pixels so it stays readable.
  const base = cy + real / 2 + 34;
  const maxW = Math.max(160, real * 1.25);
  ctx.textAlign = 'center';

  let label = d.label;
  if (busy && info && info.progress != null) label += ' ' + Math.round(info.progress * 100) + '%';
  ctx.fillStyle = dim ? d.color + 'cc' : d.color;
  ctx.font = '700 17px ui-monospace, Menlo, Consolas, monospace';
  ctx.fillText(label, cx, base, maxW);

  const detail = (info && info.detail) || d.hint;
  ctx.fillStyle = 'rgba(160,175,196,0.75)';
  ctx.font = '12px ui-monospace, Menlo, Consolas, monospace';
  ctx.fillText(detail, cx, base + 22, maxW);

  const age = nodeAge(info);
  const extra = [];
  if (age != null && nodeState(info) !== 'connecting') extra.push('for ' + fmtAge(age));
  if (info && info.via === 'ssh') extra.push('via ssh, no agent');
  if (extra.length) {
    ctx.fillStyle = 'rgba(125,139,161,0.7)';
    ctx.font = '11px ui-monospace, Menlo, Consolas, monospace';
    ctx.fillText(extra.join('  \u00b7  '), cx, base + 40, maxW);
  }
}

function drawSquare(t) {
  const s = anim.square;
  const size = 34;
  const pulse = 1 + Math.sin(t * 0.003) * 0.04;

  // Trail
  for (let i = 0; i < anim.history.length; i++) {
    const p = anim.history[i];
    const age = (anim.history.length - i) / anim.history.length;
    ctx.globalAlpha = age * 0.20;
    ctx.fillStyle = '#8fd3ff';
    const sz = size * (0.35 + age * 0.45);
    ctx.fillRect(p.x - sz / 2, p.y - sz / 2, sz, sz);
  }
  ctx.globalAlpha = 1;

  // Glow
  const glow = ctx.createRadialGradient(s.x, s.y, 4, s.x, s.y, size * 2.6);
  glow.addColorStop(0, 'rgba(143,211,255,0.55)');
  glow.addColorStop(1, 'rgba(143,211,255,0)');
  ctx.fillStyle = glow;
  ctx.beginPath();
  ctx.arc(s.x, s.y, size * 2.6, 0, Math.PI * 2);
  ctx.fill();

  // The guest square
  ctx.save();
  ctx.translate(s.x, s.y);
  ctx.rotate(Math.sin(t * 0.0012) * 0.06);
  ctx.scale(pulse, pulse);
  ctx.beginPath();
  ctx.roundRect(-size / 2, -size / 2, size, size, 7);
  ctx.fillStyle = '#8fd3ff';
  ctx.shadowColor = 'rgba(143,211,255,0.9)';
  ctx.shadowBlur = 22;
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.lineWidth = 2;
  ctx.strokeStyle = 'rgba(225,245,255,0.95)';
  ctx.stroke();
  ctx.restore();

  // Label
  ctx.fillStyle = 'rgba(225,245,255,0.92)';
  ctx.font = '600 11px ui-monospace, Menlo, Consolas, monospace';
  ctx.textAlign = 'center';
  ctx.fillText('110', s.x, s.y + size / 2 + 22);

  // Tether to the holder
  const holder = state.role;
  if (holder && anim.targets[holder]) {
    const tp = anim.targets[holder];
    ctx.save();
    ctx.strokeStyle = 'rgba(143,211,255,0.28)';
    ctx.lineWidth = 1.5;
    ctx.setLineDash([4, 7]);
    ctx.lineDashOffset = -t * 0.02;
    ctx.beginPath();
    ctx.moveTo(tp.x, tp.y - nodeSize() / 2 - 4);
    ctx.lineTo(s.x, s.y);
    ctx.stroke();
    ctx.restore();
  }
}

function loop(t) {
  anim.t = t;
  const w = innerWidth, h = innerHeight;

  // Background
  const sky = ctx.createLinearGradient(0, 0, 0, h);
  sky.addColorStop(0, '#070b14');
  sky.addColorStop(0.55, '#0a1120');
  sky.addColorStop(1, '#060a12');
  ctx.fillStyle = sky;
  ctx.fillRect(0, 0, w, h);

  drawStars(t);

  const positions = nodePositions();
  anim.targets = positions;

  drawLink(positions, t);
  for (const key of KEYS) {
    drawNode(key, positions[key], state.hosts[key], t);
  }

  // Physics: the square is held by the serving host, or floats free.
  const holder = state.role;
  let tx, ty;
  if (holder) {
    const p = positions[holder];
    tx = p.x;
    ty = p.y - nodeSize() / 2 - 40;
  } else {
    tx = w / 2;
    ty = h * 0.22;
  }
  const s = anim.square;
  const k = holder ? 0.022 : 0.004;
  const damp = holder ? 0.86 : 0.985;
  s.vx = (s.vx + (tx - s.x) * k) * damp;
  s.vy = (s.vy + (ty - s.y) * k) * damp;
  s.x += s.vx;
  s.y += s.vy;

  anim.history.push({ x: s.x, y: s.y });
  if (anim.history.length > 18) anim.history.shift();

  drawSquare(t);

  requestAnimationFrame(loop);
}
requestAnimationFrame(loop);

// ---- UI --------------------------------------------------------------------
function log(msg) {
  const row = document.createElement('div');
  const stamp = new Date().toLocaleTimeString();
  row.innerHTML = '<time>' + stamp + '</time> ' + msg;
  logEl.prepend(row);
  while (logEl.children.length > 8) logEl.lastChild.remove();
}

function stateTag(st) {
  const d = STATES[st] || STATES.unknown;
  return '<b style="color:' + d.color + '">' + d.label + '</b>';
}

function trackStates(hosts) {
  for (const key of KEYS) {
    const st = nodeState(hosts[key]);
    const prev = anim.last[key];
    if (prev === st) continue;
    anim.last[key] = st;
    if (prev === undefined) log('.' + key + ' ' + stateTag(st));
    else log('.' + key + ' ' + stateTag(prev) + ' \u2192 ' + stateTag(st));
  }
}

function buildLegend() {
  const order = ['primary', 'secondary', 'standalone', 'joining', 'stopped', 'offline'];
  legendEl.innerHTML = order.map((s) => {
    const d = STATES[s];
    return '<span title="' + d.hint + '"><i style="background:' + d.color + '"></i>' +
           d.label.toLowerCase() + '</span>';
  }).join('');
  legendEl.title = 'stopped = host up, QEMU not running. offline = host does not answer.';
}
buildLegend();

function render(next) {
  const previousRole = state.role;
  state.pair = next.pair;
  state.hosts = next.hosts;
  state.guest = next.guest;
  state.role = next.role;
  state.updated = next.updated;
  state.receivedAt = performance.now();

  trackStates(next.hosts);

  pairEl.textContent = next.pair;
  dotEl.className = 'dot ' + (next.level || 'warn');

  if (previousRole !== next.role) {
    if (next.role) log('110 is held by .' + next.role);
    else log('110 is floating free');
  }

  const g = next.guest;
  const ports = g.ports && g.ports.up;
  footEl.textContent = [
    '110 ' + (g.up ? 'up' : 'unreachable'),
    ports ? 'mc' : '',
    g.ping != null ? Math.round(g.ping) + 'ms' : '',
    'updated ' + new Date().toLocaleTimeString(),
  ].filter(Boolean).join('  \u00b7  ');
}

async function poll() {
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    render(await res.json());
  } catch (err) {
    pairEl.textContent = 'monitor offline';
    dotEl.className = 'dot bad';
  }
  setTimeout(poll, 1000);
}
poll();
</script>
</body>
</html>
"""


# ---- state classification --------------------------------------------------

def _result(state, detail, progress=None):
    return {"state": state, "detail": detail, "progress": progress}


def _progress(info):
    """RAM transfer fraction while a migration is in flight, else None."""
    total = info.get("ram_total")
    done = info.get("ram_transferred")
    if info.get("migrate") in IN_FLIGHT and total and done is not None:
        return max(0.0, min(1.0, done / total))
    return None


def classify(info):
    """Describe one host from its own snapshot: {state, detail, progress}.

    States are mutually exclusive and each means one thing:

      offline   host does not answer (agent down, no ping)
      noagent   host pings but neither the agent nor ssh answer
      stopped   host is up, QEMU is not running
      busy      QEMU process is alive but QMP is silent (usually mid-sync)
      joining   QEMU alive and being (re)joined to the pair
      primary / secondary   COLO roles (query-colo-status is authoritative)
      standalone   guest running here with no COLO replica
      failed    migration failed and the guest is not running here
      unknown   guest not running and nothing explains why
    """
    if not info or not info.get("ok"):
        if info and info.get("host_alive"):
            return _result("noagent", "host pings; agent and ssh do not answer")
        return _result("offline", "host is not answering")
    if not info.get("qemu"):
        return _result("stopped", "host is up, QEMU is not running")

    migrate = info.get("migrate")
    vm = info.get("vm_status")
    running = bool(info.get("running"))

    # qmp_ok is absent from old agents and from the ssh probe: assume fine.
    if info.get("qmp_ok") is False:
        return _result("busy", "QEMU alive, QMP not answering (mid-sync?)")

    if migrate == "colo":
        # query-colo-status is authoritative. The socket-address heuristic is
        # wrong for a pair whose primary was originally started as secondary.
        colo = info.get("colo")
        if colo == "primary":
            return _result("primary", "serving the guest, replicating to peer")
        if colo == "secondary":
            return _result("secondary", "replica, paused by design")
        if info.get("has_socket"):
            return _result("secondary", "replica (role inferred from socket)")
        return _result("primary", "serving (role inferred from socket)")

    if migrate in ("failed", "cancelled"):
        if running:
            return _result("standalone", "COLO link lost; guest still running here")
        return _result("failed", "last migration " + migrate + ", guest not running")

    if running:
        if migrate in IN_FLIGHT:
            return _result("standalone", "serving, streaming state to peer",
                           _progress(info))
        return _result("standalone", "serving the guest, no replica")

    # QEMU is alive and the guest is not running, and this is not COLO.
    if vm in ("inmigrate", "prelaunch") or migrate in IN_FLIGHT:
        progress = _progress(info)
        if migrate in IN_FLIGHT:
            return _result("joining", "receiving state from peer", progress)
        return _result("joining", "waiting for peer to start the sync")
    reason = vm or migrate or "no status"
    return _result("unknown", "guest not running (" + str(reason) + ")")


def classify_pair(infos):
    """Classify both hosts, using the peer to resolve what one host cannot."""
    out = {key: classify(infos.get(key)) for key in HOSTS}
    keys = list(HOSTS)
    for key in keys:
        peer = out[keys[1] if key == keys[0] else keys[0]]
        info = infos.get(key) or {}
        # Old agents do not report vm_status. A live QEMU that is not running
        # while the peer serves the guest is the one being rejoined.
        if (out[key]["state"] == "unknown" and "vm_status" not in info
                and peer["state"] in SERVING):
            out[key] = _result("joining", "waiting to be synced by peer")
    return out


def pair_name(states):
    s = set(states)
    if s <= DEAD:
        return "both hosts down"
    if sum(x in SERVING for x in states) >= 2:
        return "split brain"
    if s == {"primary", "secondary"}:
        return "COLO pair healthy"
    if s & SERVING:
        if s & {"joining", "secondary", "busy", "unknown"}:
            return "rejoining"
        return "serving alone"
    if "secondary" in s:
        # A secondary whose peer is gone is waiting for the promotion to land.
        if s & DEAD:
            return "failover"
        return "secondary without primary"
    if s & {"joining", "busy"}:
        return "starting up"
    return "settling"


PAIR_LEVEL = {
    "COLO pair healthy": "ok",
    "rejoining": "busy",
    "starting up": "busy",
    "failover": "warn",
    "serving alone": "warn",
    "settling": "warn",
    "secondary without primary": "bad",
    "split brain": "bad",
    "both hosts down": "bad",
}


def role_of(info):
    """Compat shim: the node state for a snapshot."""
    return classify(info)["state"]


# ---- probes ----------------------------------------------------------------

def fetch_agent(url, connect_timeout=1.0, read_timeout=3.5):
    """GET /state from a host agent. Returns (info, why-not).

    A dead host fails the short connect timeout; a live but busy host gets the
    longer read timeout, since QMP is slow while a sync is running. `why-not`
    is "refused" (host is up, nothing listens) or "timeout" (no answer).
    """
    parsed = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80,
                                      timeout=connect_timeout)
    try:
        conn.connect()
        conn.sock.settimeout(read_timeout)
        conn.request("GET", "/state")
        response = conn.getresponse()
        if response.status != 200:
            return None, "error"
        return json.loads(response.read().decode()), None
    except ConnectionRefusedError:
        return None, "refused"
    except (OSError, ValueError, http.client.HTTPException):
        return None, "timeout"
    finally:
        conn.close()


SSH_PROBE = r'''
import json, socket, subprocess
port = %d
def qmp(cmd):
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=0.8)
        s.settimeout(0.8)
        f = s.makefile("rb")
        f.readline()
        s.sendall(b'{"execute": "qmp_capabilities"}\n')
        while True:
            line = f.readline()
            if not line: return None
            m = json.loads(line)
            if "return" in m: break
        s.sendall(json.dumps({"execute": cmd}).encode() + b"\n")
        while True:
            line = f.readline()
            if not line: return None
            m = json.loads(line)
            if "event" in m: continue
            if "return" in m: return m["return"]
            if "error" in m: return None
    except Exception:
        return None
    finally:
        try: s.close()
        except Exception: pass
mig = qmp("query-migrate")
st = qmp("query-status")
col = qmp("query-colo-status")
pid = None
try:
    out = subprocess.run(["pgrep", "-af", "qemu-system-x86_64"],
                         capture_output=True, text=True, timeout=2).stdout
    needle = "-qmp tcp:0.0.0.0:%%d," %% port
    for line in out.splitlines():
        if needle in line:
            pid = int(line.split()[0]); break
except Exception:
    pass
qmp_ok = mig is not None or st is not None
ram = (mig or {}).get("ram") or {}
print(json.dumps({
    "ok": True, "qemu": pid is not None or qmp_ok, "qmp_ok": qmp_ok, "pid": pid,
    "migrate": (mig or {}).get("status"),
    "colo": (col or {}).get("mode"),
    "vm_status": (st or {}).get("status"),
    "ram_total": ram.get("total"), "ram_transferred": ram.get("transferred"),
    "has_socket": bool(mig and "socket-address" in mig),
    "running": bool(st and st.get("running")),
}))
'''


def fetch_ssh(host, qmp_port, timeout):
    """Fallback probe over SSH when the host has no agent installed."""
    import subprocess
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
             "-o", "LogLevel=ERROR", host, "python3", "-", str(qmp_port)],
            input=SSH_PROBE % qmp_port, text=True,
            capture_output=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def tcp_probe(host, port, timeout):
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ping_guest(host, timeout):
    import subprocess
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", str(int(timeout)), host],
            text=True, capture_output=True, timeout=timeout + 1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if "time=" in line:
            try:
                return float(line.split("time=")[1].split()[0])
            except (ValueError, IndexError):
                return None
    return None


class Monitor:
    def __init__(self, interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.snapshot = {"pair": "connecting", "level": "warn", "hosts": {},
                         "role": None,
                         "guest": {"up": False, "ping": None, "ports": {}},
                         "updated": 0}
        self.pool = ThreadPoolExecutor(max_workers=4)
        # Guest probes get their own pool: a slow SSH fallback to a host must
        # not delay the guest ping/TCP check, or the page reports a false
        # "port down" while the server is actually healthy.
        self.guest_pool = ThreadPoolExecutor(max_workers=2)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.since = {}            # host key -> (state, monotonic start)
        self._pair_prev = None     # last raw pair name
        self._alone_since = None   # when "serving alone" began

    def start(self):
        self.thread.start()

    def _run(self):
        while True:
            started = time.monotonic()
            # Fire every probe at once so the poll costs one round trip, not
            # the sum of them. A dead host must not delay the live one.
            futures = {
                key: self.pool.submit(self._probe, key, cfg)
                for key, cfg in HOSTS.items()
            }
            ping_future = self.guest_pool.submit(ping_guest, GUEST_IP, 1.0)
            # COLO withholds guest output until the next checkpoint, so a
            # healthy guest can take over a second to answer a SYN. A 0.5 s
            # timeout produced false "port down" readings on a live server.
            port_future = self.guest_pool.submit(
                tcp_probe, GUEST_IP, GUEST_PORTS[0], 2.0)
            infos = {}
            for key, future in futures.items():
                try:
                    infos[key] = future.result()
                except Exception:
                    infos[key] = {"ok": False, "host_alive": False}
            views = classify_pair(infos)
            role = None
            for key in ("104", "105"):
                if views[key]["state"] in SERVING:
                    role = key
                    break
            try:
                ping = ping_future.result()
            except Exception:
                ping = None
            try:
                port_open = port_future.result()
            except Exception:
                port_open = False
            guest = {
                "up": ping is not None or port_open,
                "ping": ping,
                "ports": {"up": port_open},
            }
            now = time.monotonic()
            name = self._pair_state([views[k]["state"] for k in HOSTS], now)
            with self.lock:
                self.snapshot = {
                    "pair": name,
                    "level": PAIR_LEVEL.get(name, "warn"),
                    "hosts": {k: self._decorate(k, infos.get(k), views[k], now)
                              for k in HOSTS},
                    "role": role,
                    "guest": guest,
                    "updated": time.time(),
                }
            elapsed = time.monotonic() - started
            time.sleep(max(0.05, self.interval - elapsed))

    def _pair_state(self, states, now):
        """Pair name, with "failover" held for a short while after a takeover."""
        name = pair_name(states)
        raw = name
        if raw == "serving alone":
            if self._alone_since is None:
                # First poll ever: assume it has been alone for a long time.
                self._alone_since = now if self._pair_prev is not None else 0.0
            if now - self._alone_since < FAILOVER_WINDOW:
                name = "failover"
        else:
            self._alone_since = None
        self._pair_prev = raw
        return name

    def _probe(self, key, cfg):
        """Ask the agent; if it fails work out whether the host is even up."""
        info, why = fetch_agent(cfg["agent"])
        if info is not None:
            info["via"] = "agent"
            return info
        # "refused" means the host answered with a reset: it is alive, there
        # is just no agent. Otherwise a single ping tells a dead host from a
        # hung agent, and a dead host skips the slow SSH attempt entirely.
        alive = why == "refused" or ping_guest(cfg["ip"], 1.0) is not None
        if not alive:
            return {"ok": False, "host_alive": False}
        info = fetch_ssh(cfg["ssh"], cfg["qmp"], 3.0)
        if info is not None:
            info["via"] = "ssh"
            return info
        return {"ok": False, "host_alive": True}

    def _decorate(self, key, info, view, now):
        info = info or {}
        state = view["state"]
        prev = self.since.get(key)
        if prev is None or prev[0] != state:
            self.since[key] = (state, now)
        age = now - self.since[key][1]
        return {
            "state": state,
            "role": state,          # kept for older pages / scripts
            "detail": view["detail"],
            "progress": view["progress"],
            "age": round(age, 1),
            "migrate": info.get("migrate"),
            "vm_status": info.get("vm_status"),
            "running": info.get("running"),
            "pid": info.get("pid"),
            "host": HOSTS[key]["ip"],
            "via": info.get("via"),
        }

    def get(self):
        with self.lock:
            return dict(self.snapshot)


class Handler(BaseHTTPRequestHandler):
    monitor = None

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/state":
            body = json.dumps(self.monitor.get()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--bind", default="0.0.0.0",
                        help="listen address (default 0.0.0.0, so Tailscale works)")
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args(argv)

    monitor = Monitor(args.interval)
    monitor.start()
    Handler.monitor = monitor
    try:
        server = ThreadingHTTPServer((args.bind, args.port), Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(f"port {args.port} is already in use. Something else owns it:",
                  file=sys.stderr)
            print(f"  ss -ltnp 'sport = :{args.port}'      # find the pid",
                  file=sys.stderr)
            print(f"  pkill -f colo-monitor                # or stop that process",
                  file=sys.stderr)
            print(f"  python3 tools/colo-monitor.py --port {args.port + 1}",
                  file=sys.stderr)
        else:
            print(f"cannot listen on {args.bind}:{args.port}: {exc}",
                  file=sys.stderr)
        return 1
    print(f"COLO monitor on http://{args.bind}:{args.port}/", flush=True)
    if args.bind in ("0.0.0.0", "::"):
        print(f"  reachable over Tailscale at http://<tailscale-ip>:{args.port}/",
              flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
