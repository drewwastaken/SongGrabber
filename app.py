"""SongGrabber - search songs/artists, queue them, download as MP3 into Artist folders.

Run:  python app.py      (opens http://127.0.0.1:5000)
Needs: pip install -r requirements.txt  and  ffmpeg installed on your system.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from flask import Flask, jsonify, request
from yt_dlp import YoutubeDL
from yt_dlp.utils import match_filter_func

app = Flask(__name__)

CONFIG = Path.home() / ".songgrabber.json"
lock = threading.Lock()
state = {
    "folder": str(Path.home() / "Music" / "SongGrabber"),
    "running": False,
    "items": [],  # {id, artist, title, status, error}
}
# status: waiting | downloading | done | skipped | failed


# ---------- persistence (queue survives restarts, so downloads can resume) ----------
def save():
    CONFIG.write_text(json.dumps({"folder": state["folder"], "items": state["items"]}), encoding="utf-8")


def load():
    if not CONFIG.exists():
        return
    try:
        data = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return
    state["folder"] = data.get("folder", state["folder"])
    state["items"] = data.get("items", [])
    for it in state["items"]:
        if it["status"] == "downloading":
            it["status"] = "waiting"


# ---------- Deezer metadata ----------
def deezer(path, **params):
    url = "https://api.deezer.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "SongGrabber/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}
    return {} if isinstance(data, dict) and "error" in data else data


def simple_track(t):
    return {"artist": t.get("artist", {}).get("name", "Unknown"), "title": t.get("title", "")}


@app.route("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    artists = deezer("/search/artist", q=q, limit=5).get("data", [])
    tracks = deezer("/search/track", q=q, limit=30).get("data", [])
    return jsonify(
        artists=[{"id": a["id"], "name": a["name"], "fans": a.get("nb_fan", 0)} for a in artists],
        tracks=[simple_track(t) for t in tracks],
    )


@app.route("/api/artist/<int:artist_id>/tracks")
def api_artist_tracks(artist_id):
    mode = request.args.get("mode", "top")
    if mode == "top":
        data = deezer(f"/artist/{artist_id}/top", limit=50).get("data", [])
        return jsonify(tracks=[simple_track(t) for t in data])

    # all songs: walk every album, keep this artist's tracks, dedupe by title
    albums = deezer(f"/artist/{artist_id}/albums", limit=100).get("data", [])
    seen, out = set(), []
    for al in albums:
        for t in deezer(f"/album/{al['id']}/tracks", limit=200).get("data", []):
            if t.get("artist", {}).get("id") != artist_id:
                continue
            key = re.sub(r"\s*[\(\[].*?[\)\]]", "", t["title"]).strip().lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(simple_track(t))
    return jsonify(tracks=out)


# ---------- queue ----------
@app.route("/api/add", methods=["POST"])
def api_add():
    tracks = (request.get_json() or {}).get("tracks", [])
    added = 0
    with lock:
        existing = {(i["artist"].lower(), i["title"].lower()) for i in state["items"]}
        next_id = max([i["id"] for i in state["items"]], default=0) + 1
        for t in tracks:
            key = (t["artist"].lower(), t["title"].lower())
            if not t["title"] or key in existing:
                continue
            existing.add(key)
            state["items"].append(
                {"id": next_id, "artist": t["artist"], "title": t["title"], "status": "waiting", "error": ""}
            )
            next_id += 1
            added += 1
        save()
    return jsonify(added=added)


@app.route("/api/state")
def api_state():
    with lock:
        return jsonify(folder=state["folder"], running=state["running"], items=state["items"])


@app.route("/api/start", methods=["POST"])
def api_start():
    with lock:
        state["running"] = True
    return jsonify(ok=True)


@app.route("/api/pause", methods=["POST"])
def api_pause():
    with lock:
        state["running"] = False
    return jsonify(ok=True)


@app.route("/api/retry", methods=["POST"])
def api_retry():
    with lock:
        for it in state["items"]:
            if it["status"] == "failed":
                it["status"], it["error"] = "waiting", ""
        save()
    return jsonify(ok=True)


@app.route("/api/clear", methods=["POST"])
def api_clear():
    with lock:
        state["items"] = [i for i in state["items"] if i["status"] in ("waiting", "downloading", "failed")]
        save()
    return jsonify(ok=True)


@app.route("/api/folder", methods=["POST"])
def api_folder():
    folder = (request.get_json() or {}).get("folder", "").strip()
    if folder:
        with lock:
            state["folder"] = str(Path(folder).expanduser())
            save()
    return jsonify(ok=True)


# ---------- downloader ----------
def safe(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f%]', "", name).strip(" .")
    return name[:120] or "Unknown"


def download(item):
    artist_dir = Path(state["folder"]) / safe(item["artist"])
    artist_dir.mkdir(parents=True, exist_ok=True)
    stem = safe(item["title"])
    target = artist_dir / f"{stem}.mp3"
    if target.exists():
        return "skipped", ""

    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(artist_dir / f"{stem}.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "socket_timeout": 20,
        "match_filter": match_filter_func("duration < 900"),  # skip hour-long mixes
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
        "postprocessor_args": {
            "extractaudio": ["-metadata", f"title={item['title']}", "-metadata", f"artist={item['artist']}"]
        },
    }
    with YoutubeDL(opts) as ydl:
        ydl.download([f"ytsearch1:{item['artist']} - {item['title']} audio"])
    if target.exists():
        return "done", ""
    return "failed", "No suitable match found"


def worker():
    while True:
        item = None
        with lock:
            if state["running"]:
                item = next((i for i in state["items"] if i["status"] == "waiting"), None)
                if item:
                    item["status"] = "downloading"
                else:
                    state["running"] = False  # queue finished
        if not item:
            time.sleep(0.5)
            continue
        try:
            status, err = download(item)
        except Exception as e:  # one bad song never stops the batch
            status, err = "failed", str(e)[:160]
        with lock:
            item["status"], item["error"] = status, err
            save()


# ---------- UI ----------
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>SongGrabber</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;margin:0;background:#0f1115;color:#e8e8ea}
.wrap{max-width:1100px;margin:0 auto;padding:20px;display:grid;grid-template-columns:1fr 1fr;gap:20px}
@media(max-width:800px){.wrap{grid-template-columns:1fr}}
h2{margin:0 0 10px;font-size:16px;color:#9aa0aa;text-transform:uppercase;letter-spacing:.05em}
.card{background:#181b22;border-radius:12px;padding:16px}
input[type=text]{width:100%;padding:12px;border-radius:8px;border:1px solid #2b303b;background:#0f1115;color:#fff;font-size:15px}
button{background:#3b82f6;color:#fff;border:0;border-radius:8px;padding:8px 12px;cursor:pointer;font-size:13px}
button.alt{background:#2b303b}
button:disabled{opacity:.5;cursor:default}
.row{display:flex;gap:8px;align-items:center;padding:8px 0;border-bottom:1px solid #232734}
.row .t{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row small{color:#8b919c}
.btns{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.list{max-height:60vh;overflow:auto}
.s-done{color:#4ade80}.s-failed{color:#f87171}.s-downloading{color:#facc15}.s-skipped{color:#8b919c}.s-waiting{color:#9aa0aa}
.bar{height:6px;background:#2b303b;border-radius:3px;margin:8px 0;overflow:hidden}
.bar div{height:100%;background:#3b82f6;width:0}
.top{display:flex;gap:8px;margin-bottom:12px}
</style></head><body>
<div class="wrap">
 <div>
  <div class="card" style="margin-bottom:20px">
   <h2>Save folder</h2>
   <div class="top"><input type="text" id="folder"><button class="alt" onclick="setFolder()">Save</button></div>
   <h2>Search song or artist</h2>
   <div class="top"><input type="text" id="q" placeholder="e.g. Taylor Swift, Bohemian Rhapsody…" onkeydown="if(event.key==='Enter')search()"><button onclick="search()">Search</button></div>
  </div>
  <div class="card"><div id="results" class="list"><small>Search to see results.</small></div></div>
 </div>
 <div class="card">
  <h2>Download queue</h2>
  <div class="top">
   <button id="startBtn" onclick="api('/api/start',{})">▶ Start</button>
   <button class="alt" onclick="api('/api/pause',{})">⏸ Pause</button>
   <button class="alt" onclick="api('/api/retry',{})">Retry failed</button>
   <button class="alt" onclick="api('/api/clear',{})">Clear finished</button>
  </div>
  <div id="summary"></div>
  <div class="bar"><div id="fill"></div></div>
  <div id="queue" class="list"></div>
 </div>
</div>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let tracks=[];
async function api(url,body){
  const r=await fetch(url,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json(); refresh(); return d;
}
async function search(){
  const q=$('#q').value.trim(); if(!q)return;
  $('#results').innerHTML='<small>Searching…</small>';
  const d=await (await fetch('/api/search?q='+encodeURIComponent(q))).json();
  tracks=d.tracks;
  let h='';
  if(d.artists.length){
    h+='<h2>Artists</h2>';
    d.artists.forEach(a=>{
      h+=`<div class="row" style="display:block"><b>${esc(a.name)}</b> <small>${a.fans.toLocaleString()} fans</small>
      <div class="btns"><button onclick="addArtist(${a.id},'top',this)">+ Top 50 songs</button>
      <button class="alt" onclick="addArtist(${a.id},'all',this)">+ All songs</button></div></div>`;
    });
  }
  if(tracks.length){
    h+='<h2 style="margin-top:16px">Songs</h2><div class="btns" style="margin:0 0 6px"><button class="alt" onclick="addTracks(tracks,this)">+ Add all results</button></div>';
    tracks.forEach((t,i)=>{
      h+=`<div class="row"><div class="t">${esc(t.title)}<br><small>${esc(t.artist)}</small></div><button onclick="addTracks([tracks[${i}]],this)">+ Add</button></div>`;
    });
  }
  $('#results').innerHTML=h||'<small>No results.</small>';
}
async function addTracks(list,btn){
  const r=await api('/api/add',{tracks:list});
  btn.textContent=r.added?`Added ${r.added}`:'Already queued';
}
async function addArtist(id,mode,btn){
  btn.disabled=true; btn.textContent='Loading…';
  const d=await (await fetch(`/api/artist/${id}/tracks?mode=${mode}`)).json();
  const r=await api('/api/add',{tracks:d.tracks});
  btn.textContent=`Added ${r.added}`; btn.disabled=false;
}
async function setFolder(){ await api('/api/folder',{folder:$('#folder').value}); }
let folderSet=false;
async function refresh(){
  const s=await (await fetch('/api/state')).json();
  if(!folderSet){$('#folder').value=s.folder;folderSet=true;}
  const n=s.items.length, c=k=>s.items.filter(i=>i.status===k).length;
  const finished=c('done')+c('skipped')+c('failed');
  $('#summary').innerHTML=`<small>${s.running?'<b style="color:#facc15">Running</b> · ':'Paused · '}${c('done')} done · ${c('skipped')} skipped · ${c('failed')} failed · ${c('waiting')+c('downloading')} left</small>`;
  $('#fill').style.width=(n?finished/n*100:0)+'%';
  $('#queue').innerHTML=s.items.slice(0,500).map(i=>
    `<div class="row"><div class="t">${esc(i.title)}<br><small>${esc(i.artist)}${i.error?' · '+esc(i.error):''}</small></div><span class="s-${i.status}">${i.status}</span></div>`
  ).join('')+(n>500?`<small>…and ${n-500} more</small>`:'')||'<small>Queue is empty.</small>';
}
setInterval(refresh,1500); refresh();
</script></body></html>"""


@app.route("/")
def index():
    return PAGE


if __name__ == "__main__":
    load()
    threading.Thread(target=worker, daemon=True).start()
    threading.Timer(1.0, lambda: webbrowser.open("http://127.0.0.1:5000")).start()
    app.run(host="127.0.0.1", port=5000)
