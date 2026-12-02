"""Admin panel server for the voice bot.
Run: python admin_server.py  →  http://<PC-IP>:8000/?key=<ADMIN_TOKEN>
"""
import json
import os
import secrets
import time
import urllib.request
import urllib.parse

from flask import Flask, request, jsonify, Response

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
USERS_FILE = os.path.join(BASE_DIR, "users.json")
BANS_FILE = os.path.join(BASE_DIR, "bans.json")
TOKEN_FILE = os.path.join(BASE_DIR, "admin_token.txt")
ENV_FILE = os.path.join(BASE_DIR, ".env")

app = Flask(__name__)


def load_env() -> dict:
    env = {}
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    except Exception:
        pass
    return env


ENV = load_env()
TELEGRAM_TOKEN = ENV.get("TELEGRAM_TOKEN", "")


def get_admin_token() -> str:
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            t = f.read().strip()
            if t:
                return t
    except Exception:
        pass
    token = secrets.token_hex(12)
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(token)
    return token


ADMIN_TOKEN = get_admin_token()


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def check_key() -> bool:
    return request.args.get("key") == ADMIN_TOKEN or request.headers.get("X-Admin-Key") == ADMIN_TOKEN


PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bot Admin</title>
<style>
body{font-family:sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:16px}
h1{font-size:20px} .card{background:#1e293b;border-radius:12px;padding:16px;margin:12px 0}
button{background:#3b82f6;color:#fff;border:0;border-radius:8px;padding:8px 14px;margin:4px;cursor:pointer}
button.red{background:#ef4444} button.green{background:#22c55e}
input,textarea{width:100%;box-sizing:border-box;background:#0f172a;color:#fff;border:1px solid #334155;border-radius:8px;padding:10px;margin:6px 0}
.user{display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid #334155;padding:10px 0;flex-wrap:wrap}
.tag{font-size:12px;color:#94a3b8}.banned{color:#f87171}
.stat{display:inline-block;background:#334155;border-radius:8px;padding:8px 14px;margin:4px}
</style></head><body>
<h1>🤖 Voice Bot — Admin Panel</h1>
<div class="card"><div id="stats"></div></div>
<div class="card"><b>📢 Broadcast</b><br>
<textarea id="bc" rows="3" placeholder="Message to all users..."></textarea>
<button onclick="broadcast()">Send to all</button> <span id="bcResult"></span></div>
<div class="card"><b>👥 Users</b> <button onclick="loadUsers()">Refresh</button><div id="users"></div></div>
<script>
const KEY = new URLSearchParams(location.search).get('key') || '';
async function api(path, opts){opts=opts||{};opts.headers=Object.assign({'Content-Type':'application/json','X-Admin-Key':KEY},opts.headers||{});return fetch(path+(path.includes('?')?'&':'?')+'key='+KEY,opts)}
async function loadStats(){let r=await api('/api/stats');let s=await r.json();document.getElementById('stats').innerHTML=
 '<span class="stat">👥 Users: '+s.users+'</span><span class="stat">🚫 Banned: '+s.banned+'</span><span class="stat">💬 Total msgs: '+s.messages+'</span>'}
async function loadUsers(){let r=await api('/api/users');let d=await r.json();let h='';
 d.users.forEach(u=>{h+='<div class="user"><div><b>'+(u.first_name||'?')+'</b> '+(u.username?'@'+u.username:'')+'<div class="tag">ID: '+u.id+' · '+u.messages+' msgs · last: '+(u.last_seen||'-')+'</div></div><div>'+(u.banned?'<span class="banned">BANNED</span> <button class="green" onclick="unban(\''+u.id+'\')">Unban</button>':'<button class="red" onclick="ban(\''+u.id+'\')">Ban</button>')+'</div></div>'});
 document.getElementById('users').innerHTML=h||'No users'}
async function ban(id){await api('/api/ban',{method:'POST',body:JSON.stringify({user_id:id})});loadUsers();loadStats()}
async function unban(id){await api('/api/unban',{method:'POST',body:JSON.stringify({user_id:id})});loadUsers();loadStats()}
async function broadcast(){let t=document.getElementById('bc').value;if(!t)return;
 let r=await api('/api/broadcast',{method:'POST',body:JSON.stringify({text:t})});let d=await r.json();
 document.getElementById('bcResult').textContent='Sent: '+d.sent+' / Failed: '+d.failed;loadStats()}
loadStats();loadUsers();
</script></body></html>"""


@app.route("/")
def index():
    if not check_key():
        return "Forbidden — invalid key", 403
    return Response(PAGE, mimetype="text/html")


@app.route("/api/stats")
def stats():
    if not check_key():
        return jsonify({"error": "forbidden"}), 403
    users = load_json(USERS_FILE, {})
    bans = load_json(BANS_FILE, {})
    total_msgs = sum(u.get("messages", 0) for u in users.values())
    return jsonify({
        "users": len(users),
        "banned": len([1 for b in bans.values() if b]),
        "messages": total_msgs,
    })


@app.route("/api/users")
def users():
    if not check_key():
        return jsonify({"error": "forbidden"}), 403
    users = load_json(USERS_FILE, {})
    bans = load_json(BANS_FILE, {})
    out = []
    for uid, u in users.items():
        out.append({
            "id": uid,
            "first_name": u.get("first_name", ""),
            "username": u.get("username", ""),
            "messages": u.get("messages", 0),
            "first_seen": u.get("first_seen", ""),
            "last_seen": u.get("last_seen", ""),
            "banned": bool(bans.get(uid)),
        })
    out.sort(key=lambda x: x.get("last_seen", ""), reverse=True)
    return jsonify({"users": out})


@app.route("/api/ban", methods=["POST"])
def ban():
    if not check_key():
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(force=True)
    uid = str(data.get("user_id", ""))
    bans = load_json(BANS_FILE, {})
    bans[uid] = True
    save_json(BANS_FILE, bans)
    return jsonify({"ok": True})


@app.route("/api/unban", methods=["POST"])
def unban():
    if not check_key():
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(force=True)
    uid = str(data.get("user_id", ""))
    bans = load_json(BANS_FILE, {})
    bans.pop(uid, None)
    save_json(BANS_FILE, bans)
    return jsonify({"ok": True})


@app.route("/api/broadcast", methods=["POST"])
def broadcast():
    if not check_key():
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(force=True)
    text = data.get("text", "")
    if not text:
        return jsonify({"error": "empty text"}), 400
    users = load_json(USERS_FILE, {})
    bans = load_json(BANS_FILE, {})
    sent, failed = 0, 0
    for uid in users:
        if bans.get(uid):
            continue
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
            body = urllib.parse.urlencode({"chat_id": uid, "text": text}).encode()
            urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=10)
            sent += 1
        except Exception:
            failed += 1
    return jsonify({"sent": sent, "failed": failed})


if __name__ == "__main__":
    print(f"Admin panel: http://<PC-IP>:8000/?key={ADMIN_TOKEN}")
    app.run(host="0.0.0.0", port=8000, debug=False)
