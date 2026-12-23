#!/usr/bin/env python3
"""
BlockVerse — single-file multiplayer block-building platform (Roblox-style revival clone).

Not a reverse-engineered Roblox client/server — an original sandbox with accounts,
a world catalog, and a Three.js in-browser 3D client, served entirely from this script.

Run:
    python3 blockverse.py            # serves on http://0.0.0.0:8000
    PORT=9000 python3 blockverse.py  # custom port

No pip installs required — stdlib only. Client pulls three.js from a CDN in-browser.
Data lives in blockverse.db (sqlite) next to this file, created on first run.
"""

import os
import re
import json
import time
import sqlite3
import secrets
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlsplit, parse_qs

# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------

PORT = int(os.environ.get("PORT", "8000"))
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blockverse.db")
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
PLAYER_TIMEOUT = 8.0                 # seconds of no /pos before a player is dropped
EVENT_TRIM_KEEP = 4000               # per-world events kept during prune sweep
AVATAR_COLORS = ["#e74c3c", "#3498db", "#2ecc71", "#f1c40f", "#9b59b6",
                  "#1abc9c", "#e67e22", "#ecf0f1"]
BASEPLATE_SIZE = 20  # half-extent; plate is (2*SIZE)x(2*SIZE)

# --------------------------------------------------------------------------
# db
# --------------------------------------------------------------------------

DB_LOCK = threading.RLock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row


def init_db():
    with DB_LOCK:
        _conn.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            pw_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            color TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS worlds(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            owner_id INTEGER NOT NULL,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS blocks(
            world_id INTEGER NOT NULL,
            x INTEGER NOT NULL,
            y INTEGER NOT NULL,
            z INTEGER NOT NULL,
            color TEXT NOT NULL,
            PRIMARY KEY(world_id, x, y, z)
        );
        CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            world_id INTEGER NOT NULL,
            type TEXT NOT NULL,
            data TEXT NOT NULL,
            ts REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_world ON events(world_id, id);
        CREATE INDEX IF NOT EXISTS idx_blocks_world ON blocks(world_id);
        """)
        _conn.commit()


def hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000).hex()


def create_user(username: str, password: str):
    salt = secrets.token_bytes(16)
    pw_hash = hash_password(password, salt)
    color = secrets.choice(AVATAR_COLORS)
    with DB_LOCK:
        cur = _conn.execute(
            "INSERT INTO users(username, pw_hash, salt, color, created_at) VALUES (?,?,?,?,?)",
            (username, pw_hash, salt.hex(), color, time.time()),
        )
        _conn.commit()
        return cur.lastrowid


def verify_user(username: str, password: str):
    with DB_LOCK:
        row = _conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row:
        return None
    salt = bytes.fromhex(row["salt"])
    if hash_password(password, salt) != row["pw_hash"]:
        return None
    return row


def create_session(user_id: int) -> str:
    token = secrets.token_hex(24)
    with DB_LOCK:
        _conn.execute(
            "INSERT INTO sessions(token, user_id, created_at) VALUES (?,?,?)",
            (token, user_id, time.time()),
        )
        _conn.commit()
    return token


def user_from_token(token: str):
    if not token:
        return None
    with DB_LOCK:
        row = _conn.execute("""
            SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token=? AND s.created_at > ?
        """, (token, time.time() - SESSION_MAX_AGE)).fetchone()
    return row


def delete_session(token: str):
    with DB_LOCK:
        _conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        _conn.commit()


def generate_baseplate(world_id: int):
    rows = []
    for x in range(-BASEPLATE_SIZE, BASEPLATE_SIZE):
        for z in range(-BASEPLATE_SIZE, BASEPLATE_SIZE):
            color = "#5b8a3c" if (x + z) % 2 == 0 else "#6b9c47"
            rows.append((world_id, x, 0, z, color))
    with DB_LOCK:
        _conn.executemany(
            "INSERT OR IGNORE INTO blocks(world_id,x,y,z,color) VALUES (?,?,?,?,?)", rows
        )
        _conn.commit()


def add_event(world_id: int, type_: str, data: dict) -> int:
    with DB_LOCK:
        cur = _conn.execute(
            "INSERT INTO events(world_id,type,data,ts) VALUES (?,?,?,?)",
            (world_id, type_, json.dumps(data), time.time()),
        )
        _conn.commit()
        return cur.lastrowid


# --------------------------------------------------------------------------
# live in-memory world state (players only — blocks are persisted in sqlite)
# --------------------------------------------------------------------------

WLOCK = threading.RLock()
WORLD_PLAYERS = {}  # world_id -> {user_id: {name,color,x,y,z,ry,last}}


def prune_loop():
    while True:
        time.sleep(2)
        now = time.time()
        with WLOCK:
            for wid, players in list(WORLD_PLAYERS.items()):
                for uid, p in list(players.items()):
                    if now - p["last"] > PLAYER_TIMEOUT:
                        del players[uid]
                        add_event(wid, "leave", {"id": uid, "name": p["name"]})
                if not players:
                    del WORLD_PLAYERS[wid]
        with DB_LOCK:
            for wid in list(WORLD_PLAYERS.keys()):
                row = _conn.execute(
                    "SELECT COUNT(*) c, MIN(id) m FROM events WHERE world_id=?", (wid,)
                ).fetchone()
                if row and row["c"] and row["c"] > EVENT_TRIM_KEEP:
                    cutoff = _conn.execute(
                        "SELECT id FROM events WHERE world_id=? ORDER BY id DESC LIMIT 1 OFFSET ?",
                        (wid, EVENT_TRIM_KEEP),
                    ).fetchone()
                    if cutoff:
                        _conn.execute(
                            "DELETE FROM events WHERE world_id=? AND id<?", (wid, cutoff["id"])
                        )
            _conn.commit()


# --------------------------------------------------------------------------
# static client pages
# --------------------------------------------------------------------------

INDEX_HTML = '''<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BlockVerse</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; background: #12161c; color: #e8ecf1;
    font-family: -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif;
    display: flex; align-items: flex-start; justify-content: center;
    padding: 48px 16px;
  }
  .wrap { width: 100%; max-width: 560px; display: flex; flex-direction: column; gap: 18px; }
  h1 { font-size: 30px; margin: 0 0 4px; letter-spacing: -0.5px; }
  .sub { color: #8b96a5; margin-bottom: 8px; font-size: 14px; }
  .card { background: #1a2028; border: 1px solid #272f3a; border-radius: 12px; padding: 20px; }
  .card h2 { margin: 0 0 14px; font-size: 16px; color: #c7d0db; text-transform: uppercase; letter-spacing: 0.08em; }
  input { width: 100%; padding: 10px 12px; margin-bottom: 10px; border-radius: 8px;
    border: 1px solid #2d3644; background: #11151b; color: #e8ecf1; font-size: 14px; }
  input:focus { outline: none; border-color: #4e8cff; }
  button { cursor: pointer; border: none; border-radius: 8px; padding: 10px 16px;
    font-size: 14px; font-weight: 600; margin-right: 8px; margin-bottom: 4px; }
  .btn-primary { background: #4e8cff; color: #06101f; }
  .btn-ghost { background: #232b36; color: #cdd6e0; }
  .btn-primary:hover { background: #6ea0ff; }
  .btn-ghost:hover { background: #2c3644; }
  #auth-msg { color: #ff8080; font-size: 13px; min-height: 18px; }
  #user-bar { display: flex; align-items: center; justify-content: space-between; }
  .world-row {
    display: flex; justify-content: space-between; align-items: center;
    padding: 12px; border-radius: 8px; background: #11151b; color: #e8ecf1;
    text-decoration: none; margin-bottom: 8px; border: 1px solid #222a34;
  }
  .world-row:hover { border-color: #4e8cff; }
  .world-row .name { font-weight: 600; }
  .world-row .meta { color: #8b96a5; font-size: 12px; }
  #world-list:empty::after { content: 'No worlds yet — create one below.'; color: #8b96a5; font-size: 13px; }
  .hint { color: #5d6b7c; font-size: 12px; margin-top: 10px; }
</style>
</head>
<body>
<div class="wrap">
  <div>
    <h1>&#9634; BlockVerse</h1>
    <div class="sub">a free block-building world. make an account, pick a world, go build.</div>
  </div>

  <div class="card" id="auth-card">
    <div id="auth-forms">
      <h2>Log in / Register</h2>
      <input id="login-user" placeholder="username" autocomplete="username">
      <input id="login-pass" type="password" placeholder="password" autocomplete="current-password">
      <div>
        <button class="btn-primary" id="btn-login">Log in</button>
        <button class="btn-ghost" id="btn-register">Register</button>
      </div>
      <div id="auth-msg"></div>
    </div>
    <div id="user-bar" style="display:none">
      <div>Logged in as <b id="who"></b></div>
      <button class="btn-ghost" id="btn-logout">Log out</button>
    </div>
  </div>

  <div class="card">
    <h2>Worlds</h2>
    <div id="world-list"></div>
    <div id="create-world" style="display:none">
      <input id="new-world-name" placeholder="New world name" maxlength="40">
      <button class="btn-primary" id="btn-create">Create world</button>
    </div>
    <div class="hint">WASD to fly around, click to place blocks, right-click to remove, T to chat.</div>
  </div>
</div>

<script>
function el(id){ return document.getElementById(id); }

async function api(path, body){
  const opts = { method: body ? 'POST' : 'GET', headers: {} };
  if (body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  const r = await fetch(path, opts);
  let data = null;
  try { data = await r.json(); } catch (e) { data = {}; }
  return { ok: r.ok, data };
}

async function refreshMe(){
  const { data: me } = await api('/api/me');
  if (me.logged_in) {
    el('auth-forms').style.display = 'none';
    el('user-bar').style.display = 'flex';
    el('who').textContent = me.username;
    el('create-world').style.display = 'block';
  } else {
    el('auth-forms').style.display = 'block';
    el('user-bar').style.display = 'none';
    el('create-world').style.display = 'none';
  }
}

async function refreshWorlds(){
  const { data: list } = await api('/api/worlds');
  const div = el('world-list');
  div.innerHTML = '';
  (list || []).forEach(w => {
    const a = document.createElement('a');
    a.href = '/play/' + w.id;
    a.className = 'world-row';
    const left = document.createElement('div');
    const name = document.createElement('div'); name.className = 'name'; name.textContent = w.name;
    const meta = document.createElement('div'); meta.className = 'meta'; meta.textContent = 'by ' + w.owner;
    left.appendChild(name); left.appendChild(meta);
    const right = document.createElement('div'); right.className = 'meta'; right.textContent = w.online + ' online';
    a.appendChild(left); a.appendChild(right);
    div.appendChild(a);
  });
}

el('btn-login').addEventListener('click', async () => {
  const username = el('login-user').value.trim();
  const password = el('login-pass').value;
  const { ok, data } = await api('/api/login', { username, password });
  el('auth-msg').textContent = ok ? '' : (data.error || 'login failed');
  if (ok) { refreshMe(); refreshWorlds(); }
});

el('btn-register').addEventListener('click', async () => {
  const username = el('login-user').value.trim();
  const password = el('login-pass').value;
  const { ok, data } = await api('/api/register', { username, password });
  el('auth-msg').textContent = ok ? '' : (data.error || 'registration failed');
  if (ok) { refreshMe(); refreshWorlds(); }
});

el('btn-logout').addEventListener('click', async () => {
  await api('/api/logout', {});
  refreshMe(); refreshWorlds();
});

el('btn-create').addEventListener('click', async () => {
  const name = el('new-world-name').value.trim() || 'Untitled World';
  const { ok, data } = await api('/api/worlds', { name });
  if (ok) location.href = '/play/' + data.id;
});

refreshMe();
refreshWorlds();
setInterval(refreshWorlds, 4000);
</script>
</body>
</html>
'''

PLAY_HTML = '''<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BlockVerse — playing</title>
<style>
  html, body { margin: 0; height: 100%; overflow: hidden; background: #000;
    font-family: -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif; color: #fff; }
  #canvas-wrap { position: fixed; inset: 0; }
  #canvas-wrap canvas { display: block; }
  #hud { position: fixed; inset: 0; pointer-events: none; }
  #hud * { pointer-events: auto; }
  #world-name { position: absolute; top: 12px; left: 12px; font-weight: 700;
    background: rgba(0,0,0,0.4); padding: 6px 10px; border-radius: 6px; font-size: 14px; }
  #help { position: absolute; top: 12px; right: 12px; background: rgba(0,0,0,0.4);
    padding: 6px 10px; border-radius: 6px; font-size: 11px; color: #cfd8e3; max-width: 240px; text-align: right; }
  #crosshair { position: absolute; top: 50%; left: 50%; width: 6px; height: 6px;
    margin: -3px 0 0 -3px; border-radius: 50%; background: rgba(255,255,255,0.8); }
  #palette { position: absolute; bottom: 16px; left: 50%; transform: translateX(-50%);
    display: flex; gap: 6px; background: rgba(0,0,0,0.4); padding: 6px; border-radius: 8px; }
  .swatch { width: 26px; height: 26px; border-radius: 5px; cursor: pointer; border: 2px solid transparent; }
  .swatch.active { border-color: #fff; }
  #player-list { position: absolute; top: 52px; right: 12px; background: rgba(0,0,0,0.4);
    padding: 6px 10px; border-radius: 6px; font-size: 12px; min-width: 120px; }
  #chat-log { position: absolute; bottom: 60px; left: 12px; width: 320px; max-height: 140px;
    overflow: hidden; font-size: 13px; display: flex; flex-direction: column; gap: 2px; }
  #chat-log div { background: rgba(0,0,0,0.35); padding: 2px 6px; border-radius: 4px; width: fit-content; }
  #chat-input { position: absolute; bottom: 16px; left: 12px; width: 320px; display: none;
    padding: 8px 10px; border-radius: 6px; border: none; font-size: 13px; }
  #back { position: absolute; bottom: 16px; right: 12px; background: rgba(0,0,0,0.4);
    color: #fff; border: none; padding: 8px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; }
</style>
</head>
<body>
<div id="canvas-wrap"></div>
<div id="hud">
  <div id="world-name">Loading...</div>
  <div id="help">WASD move &middot; mouse look &middot; Space/Ctrl fly up/down<br>
    click = place &middot; right-click = remove &middot; 1-8 color &middot; T chat</div>
  <div id="crosshair"></div>
  <div id="palette"></div>
  <div id="player-list"></div>
  <div id="chat-log"></div>
  <input id="chat-input" maxlength="200" placeholder="message, Enter to send">
  <button id="back">&larr; leave world</button>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
<script>
const worldId = location.pathname.split('/').filter(Boolean).pop();

document.getElementById('back').addEventListener('click', () => { location.href = '/'; });

// ---------- scene ----------
const scene = new THREE.Scene();
scene.background = new THREE.Color(0x8fc6e8);
scene.fog = new THREE.Fog(0x8fc6e8, 40, 150);

const camera = new THREE.PerspectiveCamera(75, innerWidth/innerHeight, 0.1, 1000);
camera.position.set(0, 3, 8);
camera.rotation.order = 'YXZ';

const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setSize(innerWidth, innerHeight);
document.getElementById('canvas-wrap').appendChild(renderer.domElement);

scene.add(new THREE.AmbientLight(0xffffff, 0.65));
const sun = new THREE.DirectionalLight(0xffffff, 0.75);
sun.position.set(60, 90, 40);
scene.add(sun);

window.addEventListener('resize', () => {
  camera.aspect = innerWidth / innerHeight;
  camera.updateProjectionMatrix();
  renderer.setSize(innerWidth, innerHeight);
});

// ---------- blocks ----------
const blockGeo = new THREE.BoxGeometry(1, 1, 1);
const blockGroup = new THREE.Group();
scene.add(blockGroup);
const blockMeshes = new Map();

function key(x,y,z){ return x+','+y+','+z; }

function addBlock(x,y,z,color){
  const k = key(x,y,z);
  if (blockMeshes.has(k)) return;
  const mat = new THREE.MeshLambertMaterial({ color });
  const mesh = new THREE.Mesh(blockGeo, mat);
  mesh.position.set(x + 0.5, y + 0.5, z + 0.5);
  mesh.userData = { x, y, z };
  blockGroup.add(mesh);
  blockMeshes.set(k, mesh);
}

function removeBlockLocal(x,y,z){
  const k = key(x,y,z);
  const mesh = blockMeshes.get(k);
  if (mesh) {
    blockGroup.remove(mesh);
    mesh.material.dispose();
    blockMeshes.delete(k);
  }
}

// ---------- other players ----------
const players = new Map(); // id -> mesh
function ensurePlayerMesh(id, color){
  if (players.has(id)) return players.get(id);
  const mesh = new THREE.Mesh(new THREE.BoxGeometry(0.6, 1.6, 0.6), new THREE.MeshLambertMaterial({ color }));
  scene.add(mesh);
  players.set(id, mesh);
  return mesh;
}
function removePlayerMesh(id){
  const mesh = players.get(id);
  if (mesh) { scene.remove(mesh); mesh.material.dispose(); players.delete(id); }
}

// ---------- look & move (pointer lock, creative fly) ----------
let yaw = 0, pitch = 0;
const keys = {};
let chatOpen = false;
const palette = ['#8d6e63','#4caf50','#2196f3','#f44336','#ffeb3b','#9c27b0','#607d8b','#ffffff'];
let selectedColor = palette[0];

const paletteDiv = document.getElementById('palette');
palette.forEach((c, i) => {
  const sw = document.createElement('div');
  sw.className = 'swatch';
  sw.style.background = c;
  sw.addEventListener('click', () => { selectedColor = c; updatePaletteUI(); });
  paletteDiv.appendChild(sw);
});
function updatePaletteUI(){
  [...paletteDiv.children].forEach((el, i) => el.classList.toggle('active', palette[i] === selectedColor));
}
updatePaletteUI();

renderer.domElement.addEventListener('click', () => {
  if (!chatOpen) renderer.domElement.requestPointerLock();
});
renderer.domElement.addEventListener('contextmenu', e => e.preventDefault());

document.addEventListener('mousemove', e => {
  if (document.pointerLockElement !== renderer.domElement) return;
  yaw -= e.movementX * 0.0022;
  pitch -= e.movementY * 0.0022;
  pitch = Math.max(-1.5, Math.min(1.5, pitch));
});

document.addEventListener('keydown', e => {
  if (chatOpen) return;
  keys[e.code] = true;
  if (e.code === 'KeyT' && document.pointerLockElement === renderer.domElement) {
    e.preventDefault();
    openChat();
  }
  const idx = '12345678'.indexOf(e.key);
  if (idx >= 0) { selectedColor = palette[idx]; updatePaletteUI(); }
});
document.addEventListener('keyup', e => { keys[e.code] = false; });

function tickMovement(dt){
  const speed = (keys['ShiftLeft'] ? 16 : 8) * dt;
  let mx = 0, mz = 0;
  if (keys['KeyW']) mz -= 1;
  if (keys['KeyS']) mz += 1;
  if (keys['KeyA']) mx -= 1;
  if (keys['KeyD']) mx += 1;
  const len = Math.hypot(mx, mz);
  if (len > 0) { mx /= len; mz /= len; }
  const forward = new THREE.Vector3(-Math.sin(yaw), 0, -Math.cos(yaw));
  const right = new THREE.Vector3(Math.cos(yaw), 0, -Math.sin(yaw));
  const move = new THREE.Vector3();
  move.addScaledVector(forward, -mz);
  move.addScaledVector(right, mx);
  if (move.lengthSq() > 0) move.normalize().multiplyScalar(speed);
  camera.position.add(move);
  if (keys['Space']) camera.position.y += speed;
  if (keys['ControlLeft']) camera.position.y -= speed;
}

// ---------- block interaction ----------
const raycaster = new THREE.Raycaster();
const REACH = 8;

renderer.domElement.addEventListener('mousedown', e => {
  if (document.pointerLockElement !== renderer.domElement) return;
  const dir = camera.getWorldDirection(new THREE.Vector3());
  raycaster.set(camera.position, dir);
  const hits = raycaster.intersectObjects(blockGroup.children);
  const hit = hits.find(h => h.distance <= REACH);

  if (e.button === 0) {
    let px, py, pz;
    if (hit) {
      const n = hit.face.normal;
      px = hit.object.userData.x + n.x;
      py = hit.object.userData.y + n.y;
      pz = hit.object.userData.z + n.z;
    } else {
      const p = camera.position.clone().addScaledVector(dir, REACH);
      px = Math.floor(p.x); py = Math.floor(p.y); pz = Math.floor(p.z);
    }
    addBlock(px, py, pz, selectedColor);
    fetch('/api/worlds/' + worldId + '/block', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ op: 'set', x: px, y: py, z: pz, color: selectedColor })
    });
  } else if (e.button === 2 && hit) {
    const { x, y, z } = hit.object.userData;
    removeBlockLocal(x, y, z);
    fetch('/api/worlds/' + worldId + '/block', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ op: 'remove', x, y, z })
    });
  }
});

// ---------- chat ----------
function openChat(){
  chatOpen = true;
  document.exitPointerLock();
  const input = document.getElementById('chat-input');
  input.style.display = 'block';
  input.focus();
}
function closeChat(){
  chatOpen = false;
  const input = document.getElementById('chat-input');
  input.style.display = 'none';
  input.value = '';
}
document.getElementById('chat-input').addEventListener('keydown', e => {
  e.stopPropagation();
  if (e.code === 'Enter') {
    const msg = e.target.value.trim();
    if (msg) {
      fetch('/api/worlds/' + worldId + '/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ msg })
      });
    }
    closeChat();
  } else if (e.code === 'Escape') {
    closeChat();
  }
});
function addChatLine(name, msg){
  const log = document.getElementById('chat-log');
  const div = document.createElement('div');
  div.textContent = name + ': ' + msg;
  log.appendChild(div);
  while (log.children.length > 8) log.removeChild(log.firstChild);
}

function updatePlayerList(list, myName){
  const div = document.getElementById('player-list');
  const names = [myName + ' (you)'].concat(list.map(p => p.name));
  div.innerHTML = '<b>Players (' + names.length + ')</b><br>' + names.join('<br>');
}

// ---------- networking ----------
let lastEventId = 0;
let myName = 'guest';

async function init(){
  const meR = await fetch('/api/me');
  const me = await meR.json();
  if (!me.logged_in) { location.href = '/'; return; }
  myName = me.username;

  const jr = await fetch('/api/worlds/' + worldId + '/join', { method: 'POST' });
  if (!jr.ok) { location.href = '/'; return; }
  const j = await jr.json();
  document.getElementById('world-name').textContent = j.name;
  lastEventId = j.last_event_id;
  j.blocks.forEach(b => addBlock(b.x, b.y, b.z, b.color));
  camera.position.set(0, 3, 6);

  setInterval(sendPos, 100);
  setInterval(pollEvents, 500);
  window.addEventListener('beforeunload', () => {
    navigator.sendBeacon('/api/worlds/' + worldId + '/leave');
  });
}

async function sendPos(){
  try {
    const r = await fetch('/api/worlds/' + worldId + '/pos', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ x: camera.position.x, y: camera.position.y, z: camera.position.z, ry: yaw })
    });
    const data = await r.json();
    const seen = new Set();
    for (const p of data.players) {
      seen.add(p.id);
      const mesh = ensurePlayerMesh(p.id, p.color);
      mesh.position.set(p.x, p.y - 0.8, p.z);
      mesh.rotation.y = p.ry;
    }
    for (const id of Array.from(players.keys())) if (!seen.has(id)) removePlayerMesh(id);
    updatePlayerList(data.players, myName);
  } catch (e) { /* network hiccup, ignore */ }
}

async function pollEvents(){
  try {
    const r = await fetch('/api/worlds/' + worldId + '/events?since=' + lastEventId);
    const data = await r.json();
    for (const ev of data.events) {
      lastEventId = Math.max(lastEventId, ev.id);
      if (ev.type === 'block_set') addBlock(ev.data.x, ev.data.y, ev.data.z, ev.data.color);
      else if (ev.type === 'block_remove') removeBlockLocal(ev.data.x, ev.data.y, ev.data.z);
      else if (ev.type === 'chat') addChatLine(ev.data.name, ev.data.msg);
    }
  } catch (e) { /* network hiccup, ignore */ }
}

// ---------- render loop ----------
let last = performance.now();
function animate(now){
  requestAnimationFrame(animate);
  const dt = Math.min((now - last) / 1000, 0.1);
  last = now;
  if (document.pointerLockElement === renderer.domElement) tickMovement(dt);
  camera.rotation.y = yaw;
  camera.rotation.x = pitch;
  renderer.render(scene, camera);
}
requestAnimationFrame(animate);
init();
</script>
</body>
</html>
'''

# --------------------------------------------------------------------------
# http server
# --------------------------------------------------------------------------

USERNAME_RE = re.compile(r'^[A-Za-z0-9_]{3,20}$')
ROUTE_WORLD_SUB = re.compile(r'^/api/worlds/(\d+)/(join|pos|block|chat|leave|events)$')
ROUTE_PLAY = re.compile(r'^/play/(\d+)$')


class Handler(BaseHTTPRequestHandler):
    server_version = "BlockVerse/1.0"

    def log_message(self, fmt, *args):
        pass  # quiet; polling is chatty

    # ---- helpers ----
    def _send(self, code, body_bytes, content_type, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body_bytes)))
        for k, v in (extra_headers or {}):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body_bytes)

    def _html(self, code, html):
        self._send(code, html.encode("utf-8"), "text/html; charset=utf-8")

    def _json(self, code, obj, extra_headers=None):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", extra_headers)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _cookie_token(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        c = SimpleCookie()
        c.load(raw)
        if "session" in c:
            return c["session"].value
        return None

    def _current_user(self):
        token = self._cookie_token()
        return user_from_token(token)

    def _set_session_cookie(self, token):
        return [("Set-Cookie", f"session={token}; Path=/; HttpOnly; Max-Age={SESSION_MAX_AGE}; SameSite=Lax")]

    def _clear_session_cookie(self):
        return [("Set-Cookie", "session=; Path=/; HttpOnly; Max-Age=0; SameSite=Lax")]

    # ---- GET ----
    def do_GET(self):
        path, _, query = self.path.partition("?")
        qs = parse_qs(query)

        if path == "/":
            return self._html(200, INDEX_HTML)

        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")

        m = ROUTE_PLAY.match(path)
        if m:
            return self._html(200, PLAY_HTML)

        if path == "/api/me":
            user = self._current_user()
            if user:
                return self._json(200, {"logged_in": True, "username": user["username"], "color": user["color"]})
            return self._json(200, {"logged_in": False})

        if path == "/api/worlds":
            with DB_LOCK:
                rows = _conn.execute("""
                    SELECT w.id, w.name, u.username as owner
                    FROM worlds w JOIN users u ON u.id = w.owner_id
                    ORDER BY w.created_at DESC
                """).fetchall()
            with WLOCK:
                out = []
                for r in rows:
                    online = len(WORLD_PLAYERS.get(r["id"], {}))
                    out.append({"id": r["id"], "name": r["name"], "owner": r["owner"], "online": online})
            return self._json(200, out)

        m = re.match(r'^/api/worlds/(\d+)/events$', path)
        if m:
            world_id = int(m.group(1))
            since = int((qs.get("since") or ["0"])[0])
            with DB_LOCK:
                rows = _conn.execute(
                    "SELECT id,type,data FROM events WHERE world_id=? AND id>? ORDER BY id ASC LIMIT 200",
                    (world_id, since),
                ).fetchall()
            events = [{"id": r["id"], "type": r["type"], "data": json.loads(r["data"])} for r in rows]
            return self._json(200, {"events": events})

        return self._json(404, {"error": "not found"})

    # ---- POST ----
    def do_POST(self):
        path = self.path.partition("?")[0]
        body = self._body()

        if path == "/api/register":
            username = (body.get("username") or "").strip()
            password = body.get("password") or ""
            if not USERNAME_RE.match(username):
                return self._json(400, {"error": "username must be 3-20 letters/digits/underscore"})
            if len(password) < 4:
                return self._json(400, {"error": "password too short (min 4 chars)"})
            try:
                uid = create_user(username, password)
            except sqlite3.IntegrityError:
                return self._json(400, {"error": "username taken"})
            token = create_session(uid)
            return self._json(200, {"ok": True}, self._set_session_cookie(token))

        if path == "/api/login":
            username = (body.get("username") or "").strip()
            password = body.get("password") or ""
            user = verify_user(username, password)
            if not user:
                return self._json(400, {"error": "invalid username or password"})
            token = create_session(user["id"])
            return self._json(200, {"ok": True}, self._set_session_cookie(token))

        if path == "/api/logout":
            token = self._cookie_token()
            if token:
                delete_session(token)
            return self._json(200, {"ok": True}, self._clear_session_cookie())

        if path == "/api/worlds":
            user = self._current_user()
            if not user:
                return self._json(401, {"error": "login required"})
            name = (body.get("name") or "Untitled World").strip()[:40] or "Untitled World"
            with DB_LOCK:
                cur = _conn.execute(
                    "INSERT INTO worlds(name, owner_id, created_at) VALUES (?,?,?)",
                    (name, user["id"], time.time()),
                )
                _conn.commit()
                world_id = cur.lastrowid
            generate_baseplate(world_id)
            return self._json(200, {"ok": True, "id": world_id})

        m = ROUTE_WORLD_SUB.match(path)
        if m:
            world_id = int(m.group(1))
            action = m.group(2)
            user = self._current_user()
            if not user:
                return self._json(401, {"error": "login required"})
            return self._world_action(world_id, action, user, body)

        return self._json(404, {"error": "not found"})

    def _world_action(self, world_id, action, user, body):
        with DB_LOCK:
            world = _conn.execute("SELECT * FROM worlds WHERE id=?", (world_id,)).fetchone()
        if not world:
            return self._json(404, {"error": "no such world"})

        uid = user["id"]

        if action == "join":
            with WLOCK:
                WORLD_PLAYERS.setdefault(world_id, {})[uid] = {
                    "name": user["username"], "color": user["color"],
                    "x": 0.0, "y": 3.0, "z": 0.0, "ry": 0.0, "last": time.time(),
                }
            with DB_LOCK:
                blocks = _conn.execute(
                    "SELECT x,y,z,color FROM blocks WHERE world_id=?", (world_id,)
                ).fetchall()
                last_id_row = _conn.execute(
                    "SELECT COALESCE(MAX(id),0) m FROM events WHERE world_id=?", (world_id,)
                ).fetchone()
            add_event(world_id, "join", {"id": uid, "name": user["username"]})
            return self._json(200, {
                "name": world["name"],
                "blocks": [dict(b) for b in blocks],
                "last_event_id": last_id_row["m"],
            })

        if action == "pos":
            x, y, z, ry = body.get("x", 0), body.get("y", 0), body.get("z", 0), body.get("ry", 0)
            with WLOCK:
                players = WORLD_PLAYERS.setdefault(world_id, {})
                players[uid] = {
                    "name": user["username"], "color": user["color"],
                    "x": float(x), "y": float(y), "z": float(z), "ry": float(ry),
                    "last": time.time(),
                }
                others = [
                    {"id": pid, "name": p["name"], "color": p["color"],
                     "x": p["x"], "y": p["y"], "z": p["z"], "ry": p["ry"]}
                    for pid, p in players.items() if pid != uid
                ]
            return self._json(200, {"players": others})

        if action == "block":
            op = body.get("op")
            x, y, z = int(body.get("x", 0)), int(body.get("y", 0)), int(body.get("z", 0))
            if op == "set":
                color = str(body.get("color") or "#ffffff")[:16]
                with DB_LOCK:
                    _conn.execute(
                        "INSERT OR REPLACE INTO blocks(world_id,x,y,z,color) VALUES (?,?,?,?,?)",
                        (world_id, x, y, z, color),
                    )
                    _conn.commit()
                add_event(world_id, "block_set", {"x": x, "y": y, "z": z, "color": color})
            elif op == "remove":
                with DB_LOCK:
                    _conn.execute(
                        "DELETE FROM blocks WHERE world_id=? AND x=? AND y=? AND z=?",
                        (world_id, x, y, z),
                    )
                    _conn.commit()
                add_event(world_id, "block_remove", {"x": x, "y": y, "z": z})
            return self._json(200, {"ok": True})

        if action == "chat":
            msg = str(body.get("msg") or "").strip()[:200]
            if msg:
                add_event(world_id, "chat", {"name": user["username"], "msg": msg})
            return self._json(200, {"ok": True})

        if action == "leave":
            with WLOCK:
                players = WORLD_PLAYERS.get(world_id, {})
                if uid in players:
                    del players[uid]
            add_event(world_id, "leave", {"id": uid, "name": user["username"]})
            return self._json(200, {"ok": True})

        return self._json(404, {"error": "unknown action"})


def main():
    init_db()
    threading.Thread(target=prune_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"BlockVerse running -> http://localhost:{PORT}  (Ctrl+C to stop)")
    print(f"DB file: {DB_PATH}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down.")
        server.shutdown()


if __name__ == "__main__":
    main()
