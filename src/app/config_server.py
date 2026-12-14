"""Small web service to add RFID tag entries to conf.json.

The PN532 reader is owned by player.service, so this service does not talk to
the hardware. Instead the player's NFC worker writes the last tag it saw to a
small JSON file (``LAST_TAG_FILE``) which is read here.
"""

import argparse
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel

logger = logging.getLogger("guguto-config")

# Shared with app.main: kept in tmp to avoid SD card writes on every read.
LAST_TAG_FILE = os.path.join(tempfile.gettempdir(), "guguto_last_tag.json")

SUPPORTED_TYPES = ("track", "album", "playlist", "show", "episode")

_URL_RE = re.compile(
    r"^https?://open\.spotify\.com/"
    r"(?:intl-[a-zA-Z-]+/)?(?:embed/)?"
    r"(?P<type>[a-z]+)/(?P<id>[A-Za-z0-9]+)"
)
_URI_RE = re.compile(r"^spotify:(?P<type>[a-z]+):(?P<id>[A-Za-z0-9]+)$")

app = FastAPI()
settings = {"conf": "conf.json", "last_tag": LAST_TAG_FILE}
_write_lock = threading.Lock()


def parse_spotify_link(link: str) -> dict:
    """Turn an open.spotify.com link (or a spotify: URI) into a config URI."""
    link = link.strip()
    m = _URL_RE.match(link) or _URI_RE.match(link)
    if not m:
        raise ValueError("Not a recognized Spotify link")
    kind, sid = m.group("type"), m.group("id")
    if kind not in SUPPORTED_TYPES:
        raise ValueError(
            f"Unsupported Spotify type '{kind}' (use one of: {', '.join(SUPPORTED_TYPES)})"
        )
    return {
        "type": kind,
        "id": sid,
        "uri": f"spotify:{kind}:{sid}",
        "url": f"https://open.spotify.com/{kind}/{sid}",
    }


def lookup_title(url: str) -> str | None:
    """Best-effort title lookup through Spotify's public oEmbed endpoint."""
    q = urllib.parse.urlencode({"url": url})
    try:
        req = urllib.request.Request(
            f"https://open.spotify.com/oembed?{q}",
            headers={"User-Agent": "guguto-config"},
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            return json.load(resp).get("title")
    except Exception as e:
        logger.warning(f"oEmbed lookup failed for {url}: {e}")
        return None


def load_conf() -> dict:
    with open(settings["conf"], "rb") as f:
        return json.load(f)


def save_conf(conf: dict):
    path = settings["conf"]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(conf, f, indent=3, ensure_ascii=False)
        f.write("\n")
    if os.path.exists(path):
        os.replace(path, path + ".bak")
    os.replace(tmp, path)


class ParseRequest(BaseModel):
    link: str


class SaveRequest(BaseModel):
    tag_id: str
    link: str
    name: str = ""
    overwrite: bool = False


def _normalize_tag(tag_id: str) -> str:
    tag_id = tag_id.strip().lower().replace(":", "").replace(" ", "")
    if not re.fullmatch(r"[0-9a-f]+", tag_id):
        raise HTTPException(status_code=400, detail="Tag ID must be hexadecimal")
    return tag_id


@app.get("/api/last_tag")
def last_tag():
    try:
        with open(settings["last_tag"], "rb") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"tag_id": None}
    data["age_secs"] = max(0.0, time.time() - data.get("timestamp", 0))
    return data


@app.get("/api/tag/{tag_id}")
def get_tag(tag_id: str):
    tag_id = _normalize_tag(tag_id)
    entry = load_conf().get("tags", {}).get(tag_id)
    return {"tag_id": tag_id, "exists": entry is not None, "entry": entry}


@app.get("/api/conf", response_class=PlainTextResponse)
def get_conf():
    with open(settings["conf"], encoding="utf-8") as f:
        return f.read()


@app.post("/api/parse")
def parse(req: ParseRequest):
    try:
        info = parse_spotify_link(req.link)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    info["title"] = lookup_title(info["url"])
    return info


@app.post("/api/save")
def save(req: SaveRequest):
    tag_id = _normalize_tag(req.tag_id)
    try:
        info = parse_spotify_link(req.link)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    name = req.name.strip() or lookup_title(info["url"]) or info["uri"]

    with _write_lock:
        conf = load_conf()
        tags = conf.setdefault("tags", {})
        existing = tags.get(tag_id)
        if existing is not None and not req.overwrite:
            raise HTTPException(
                status_code=409,
                detail={"message": "Tag already exists", "entry": existing},
            )
        tags[tag_id] = {"tracks": [{"name": name, "uri": info["uri"]}]}
        save_conf(conf)

    logger.info(f"Saved tag {tag_id} -> {info['uri']} ({name})")
    return {
        "status": "overwritten" if existing is not None else "created",
        "tag_id": tag_id,
        "entry": tags[tag_id],
        "previous": existing,
    }


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Guguto tag setup</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 560px; margin: 0 auto;
         padding: 16px; background: #f6f6f4; color: #222; }
  h1 { font-size: 1.3rem; }
  .card { background: #fff; border-radius: 10px; padding: 16px; margin-bottom: 16px;
          box-shadow: 0 1px 3px rgba(0,0,0,.08); }
  .tag { font-family: ui-monospace, monospace; font-size: 1.6rem; letter-spacing: .05em; }
  .muted { color: #777; font-size: .9rem; }
  label { display: block; margin: 12px 0 4px; font-weight: 600; }
  input { width: 100%; box-sizing: border-box; padding: 8px; font-size: 1rem;
          border: 1px solid #ccc; border-radius: 6px; }
  .mono { font-family: ui-monospace, monospace; }
  button { margin-top: 16px; padding: 10px 16px; font-size: 1rem; border: 0;
           border-radius: 6px; background: #2b6cb0; color: #fff; cursor: pointer; }
  button.small { margin: 6px 0 0; padding: 4px 10px; font-size: .85rem; background: #555; }
  button.danger { background: #c05621; }
  button:disabled { opacity: .5; cursor: default; }
  .warn { background: #fff4e5; border: 1px solid #f0a64a; color: #7a4100;
          padding: 10px; border-radius: 6px; margin-top: 12px; }
  .ok { background: #e8f6ec; border: 1px solid #5bb974; color: #1d5c2e;
        padding: 10px; border-radius: 6px; margin-top: 12px; }
  .err { background: #fdecec; border: 1px solid #e06666; color: #7a1d1d;
         padding: 10px; border-radius: 6px; margin-top: 12px; }
  .hidden { display: none; }
  details summary { cursor: pointer; font-weight: 600; }
  details summary .muted { font-weight: normal; }
  #conf { max-height: 60vh; overflow: auto; background: #fafafa; border: 1px solid #eee;
          border-radius: 6px; padding: 8px; margin: 12px 0 0; font-size: .8rem;
          line-height: 1.35; white-space: pre; }
  #conf mark { background: #ffe58a; }
</style>
</head>
<body>
<h1>Guguto tag setup</h1>

<div class="card">
  <div class="muted">Last RFID tag read</div>
  <div id="reader" class="tag">-</div>
  <div id="readerInfo" class="muted">Place a tag on the reader</div>
  <button class="small" id="useLatest">Use this tag</button>
</div>

<div class="card">
  <label for="tag">Tag ID</label>
  <input id="tag" class="mono" autocomplete="off" placeholder="e.g. 04bb9ca7100289">
  <div id="tagWarn" class="warn hidden"></div>

  <label for="link">Spotify link</label>
  <input id="link" autocomplete="off"
         placeholder="https://open.spotify.com/track/...">
  <div id="parsed" class="muted mono"></div>

  <label for="name">Name</label>
  <input id="name" autocomplete="off" placeholder="Filled from Spotify if empty">

  <button id="save" disabled>Save entry</button>
  <div id="result" class="hidden"></div>
</div>

<details class="card" id="confBox">
  <summary>conf.json preview <span class="muted">(current tag highlighted)</span></summary>
  <button class="small" id="confRefresh">Refresh</button>
  <pre id="conf" class="mono">Loading...</pre>
</details>

<script>
const $ = id => document.getElementById(id);
let latestTag = null, tagEdited = false, linkOk = false, tagExists = false;

async function api(path, body) {
  const opts = body ? { method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(body) } : {};
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  return { ok: r.ok, status: r.status, data };
}

function describe(entry) {
  const t = (entry && entry.tracks) || [];
  if (!t.length) return "(empty entry)";
  const first = t[0].name || t[0].title || t[0].uri;
  return t.length > 1 ? `${first} (+${t.length - 1} more)` : first;
}

function updateButton() {
  $("save").disabled = !($("tag").value.trim() && linkOk);
  $("save").textContent = tagExists ? "Overwrite entry" : "Save entry";
  $("save").className = tagExists ? "danger" : "";
}

async function checkTag() {
  const id = $("tag").value.trim();
  tagExists = false;
  $("tagWarn").classList.add("hidden");
  if (id) {
    const r = await api("/api/tag/" + encodeURIComponent(id));
    if (r.ok && r.data.exists) {
      tagExists = true;
      $("tagWarn").textContent =
        `Warning: tag ${r.data.tag_id} already exists in conf.json ` +
        `(${describe(r.data.entry)}). Saving will overwrite it.`;
      $("tagWarn").classList.remove("hidden");
    }
  }
  updateButton();
  if (confText) renderConf();
}

let confText = "";

function renderConf() {
  const pre = $("conf");
  pre.textContent = "";
  const id = $("tag").value.trim().toLowerCase();
  const key = id ? `"${id}":` : null;
  let depth = -1, marked = null;
  for (const line of confText.split("\\n")) {
    // Highlight the entry for the current tag: its key line up to the matching brace.
    if (depth < 0 && key && line.trimStart().startsWith(key)) depth = 0;
    let node = document.createTextNode(line + "\\n");
    if (depth >= 0) {
      const m = document.createElement("mark");
      m.appendChild(node);
      node = m;
      if (!marked) marked = m;
      for (const c of line) depth += c === "{" || c === "[" ? 1 : c === "}" || c === "]" ? -1 : 0;
      if (depth <= 0) depth = -1;
    }
    pre.appendChild(node);
  }
  if (marked) pre.scrollTop = marked.offsetTop - pre.offsetTop - 20;
}

async function loadConf() {
  if (!$("confBox").open) return;
  const r = await fetch("/api/conf");
  confText = r.ok ? await r.text() : "Could not load conf.json";
  renderConf();
}

function setTag(id) {
  $("tag").value = id;
  tagEdited = false;
  checkTag();
}

async function pollReader() {
  try {
    const r = await api("/api/last_tag");
    const d = r.data;
    if (d.tag_id) {
      $("reader").textContent = d.tag_id;
      const age = Math.round(d.age_secs);
      $("readerInfo").textContent =
        `${age < 2 ? "just now" : age + " s ago"} - ` +
        (d.known ? "already configured" : "not configured yet");
      if (d.tag_id !== latestTag) {
        latestTag = d.tag_id;
        if (!tagEdited) setTag(d.tag_id);
      }
    }
  } catch (e) {}
  setTimeout(pollReader, 1000);
}

let parseTimer = null;
async function parseLink() {
  const link = $("link").value.trim();
  linkOk = false;
  $("parsed").textContent = "";
  if (link) {
    const r = await api("/api/parse", { link });
    if (r.ok) {
      linkOk = true;
      $("parsed").textContent = r.data.uri;
      if (r.data.title && !$("name").value.trim()) $("name").value = r.data.title;
    } else {
      $("parsed").textContent = r.data.detail || "Invalid link";
    }
  }
  updateButton();
}

$("tag").addEventListener("input", () => { tagEdited = true; checkTag(); });
$("link").addEventListener("input", () => {
  clearTimeout(parseTimer); parseTimer = setTimeout(parseLink, 400);
});
$("useLatest").addEventListener("click", () => { if (latestTag) setTag(latestTag); });
$("confBox").addEventListener("toggle", loadConf);
$("confRefresh").addEventListener("click", loadConf);

$("save").addEventListener("click", async () => {
  if (tagExists && !confirm("This tag already exists and will be overwritten. Continue?"))
    return;
  const body = { tag_id: $("tag").value, link: $("link").value,
                 name: $("name").value, overwrite: tagExists };
  const r = await api("/api/save", body);
  const res = $("result");
  res.classList.remove("hidden");
  if (r.ok) {
    res.className = "ok";
    res.textContent = `${r.data.status === "overwritten" ? "Overwrote" : "Created"} ` +
      `tag ${r.data.tag_id}: ${describe(r.data.entry)}`;
    $("link").value = ""; $("name").value = ""; $("parsed").textContent = "";
    linkOk = false;
    checkTag();
    loadConf();
  } else if (r.status === 409) {
    res.className = "warn";
    res.textContent = "Tag already exists, confirm to overwrite.";
    checkTag();
  } else {
    res.className = "err";
    res.textContent = (r.data.detail && (r.data.detail.message || r.data.detail)) ||
      "Save failed";
  }
});

pollReader();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


def main():
    parser = argparse.ArgumentParser(description="Guguto tag configuration page")
    parser.add_argument("--conf", default="conf.json", help="JSON configuration file")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument(
        "--last-tag", default=LAST_TAG_FILE, help="file written by the NFC worker"
    )
    args = parser.parse_args()

    settings["conf"] = os.path.abspath(args.conf)
    settings["last_tag"] = args.last_tag
    logging.basicConfig(level=logging.INFO)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
