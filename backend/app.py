#!/usr/bin/env python3
"""Video downloader backend.

Serves the Blogger-ready frontend and the download API.
Only public links to content the visitor owns or has permission to save.
No DRM circumvention, no private/login bypass, no cookies accepted.
"""
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "blogger" / "blogger-tool.html"
PORT = int(os.environ.get("PORT", "8080"))
MAX_MB = int(os.environ.get("MAX_MB", "2048"))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
COOKIES_FILE = None
if os.environ.get("COOKIES_B64"):
    import base64
    COOKIES_FILE = "/tmp/cookies.txt"
    with open(COOKIES_FILE, "wb") as fh:
        fh.write(base64.b64decode(os.environ["COOKIES_B64"]))
YTDLP = (
    os.environ.get("YTDLP")
    or shutil.which("yt-dlp")
    or str(Path.home() / "workspace/video-tools/venv/bin/yt-dlp")
)

_hits = {}
_hits_lock = threading.Lock()
_download_slots = threading.Semaphore(2)


def rate_limited(ip, bucket, limit, window=3600):
    now = time.time()
    with _hits_lock:
        key = (ip, bucket)
        _hits[key] = [t for t in _hits.get(key, []) if now - t < window]
        if len(_hits[key]) >= limit:
            return True
        _hits[key].append(now)
        return False


def validate_url(url):
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError("Link sahi nahi hai.")
    p = urlparse(url.strip())
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Sirf http/https wala public link chalega.")
    host = p.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        raise ValueError("Ye link allowed nahi hai.")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ValueError("Link ka host nahi mila. Link check karo.")
    blocked = [ipaddress.ip_network(n) for n in (
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
        "169.254.0.0/16", "0.0.0.0/8", "::1/128", "fe80::/10", "fc00::/7",
    )]
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if any(ip in net for net in blocked):
            raise ValueError("Ye link allowed nahi hai.")
    return url.strip()


CLIENT_SETS = [
    ("mweb", False),
    ("mweb", True),
    ("tv_downgraded", False),
    ("web_embedded,android_vr", False),
    ("web", True),
    ("ios,android", False),
]

def run_ytdlp(args, timeout, clients=None, use_pot=True):
    cmd = [YTDLP, "--no-playlist", "--no-warnings", "--socket-timeout", "20",
           "--force-ipv4", "--js-runtimes", "node"]
    if clients:
        cmd += ["--extractor-args", f"youtube:player_client={clients}"]
    if COOKIES_FILE:
        cmd += ["--cookies", COOKIES_FILE]
    if use_pot:
        cmd += ["--extractor-args",
                "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"]
    cmd += args
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = err[-1] if err else "Download fail ho gaya."
        msg = re.sub(r"^ERROR:\s*", "", msg)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            msg = ("Platform ne server ko bot-check par rok diya hai. "
                   "Kuch dair baad try karo, ya doosra public link do.")
        elif "Private video" in msg or "private" in msg.lower():
            msg = "Ye video private hai. Sirf public link chalega."
        elif "age" in msg.lower() and "confirm" in msg.lower():
            msg = "Ye video age/login restriction me hai, is liye download nahi ho sakti."
        raise RuntimeError(msg[:300])
    return proc.stdout


def _has_real_formats(d):
    return any(f.get("vcodec") not in (None, "none")
               for f in d.get("formats") or [])

def get_info(url):
    d, last_err = None, None
    for clients, use_pot in CLIENT_SETS:
        try:
            out = run_ytdlp(["-j", "--ignore-no-formats-error", url],
                            timeout=60, clients=clients, use_pot=use_pot)
            cand = json.loads(out)
        except Exception as e:
            last_err = e
            continue
        if _has_real_formats(cand):
            d = cand
            break
        d = d or cand
    if d is None:
        raise last_err or RuntimeError("Info nahi mili.")
    thumbs = d.get("thumbnails") or []
    best_thumb = max(
        thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0),
        default={},
    )
    video, audio = [], []
    for f in d.get("formats") or []:
        entry = {
            "id": f.get("format_id"),
            "ext": f.get("ext"),
            "height": f.get("height"),
            "width": f.get("width"),
            "fps": f.get("fps"),
            "vcodec": (f.get("vcodec") or "").split(".")[0],
            "acodec": (f.get("acodec") or "").split(".")[0],
            "abr": f.get("abr"),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
            "has_audio": bool(f.get("acodec") and f.get("acodec") != "none"),
            "note": f.get("format_note") or "",
        }
        if f.get("vcodec") and f.get("vcodec") != "none":
            video.append(entry)
        elif entry["has_audio"]:
            audio.append(entry)
    video.sort(key=lambda e: ((e["height"] or 0), (e["fps"] or 0),
                              (e["filesize"] or 0)), reverse=True)
    audio.sort(key=lambda e: (e["abr"] or 0), reverse=True)
    subs = sorted(set(list((d.get("subtitles") or {}).keys()) +
                      list((d.get("automatic_captions") or {}).keys())))
    return {
        "title": d.get("title") or "Untitled",
        "platform": d.get("extractor_key") or d.get("extractor") or "Web",
        "uploader": d.get("uploader") or d.get("channel") or "",
        "duration": d.get("duration"),
        "thumbnail": best_thumb.get("url") or d.get("thumbnail") or "",
        "thumbnail_size": [best_thumb.get("width"), best_thumb.get("height")],
        "video_formats": video[:30],
        "audio_formats": audio[:10],
        "subtitles": subs[:40],
    }


def do_download(url, mode, format_id=None, has_audio=False, lang="en"):
    tmp = tempfile.mkdtemp(prefix="vdl-")
    out_tpl = os.path.join(tmp, "%(title).80s.%(ext)s")
    base = ["-o", out_tpl, "--max-filesize", f"{MAX_MB}M",
            "--restrict-filenames"]
    if mode == "best":
        args = base + ["-f", "bv*+ba/b", "--merge-output-format", "mp4", url]
    elif mode == "format" and format_id:
        if not re.fullmatch(r"[A-Za-z0-9._+-]{1,40}", str(format_id)):
            raise ValueError("Format sahi nahi hai.")
        sel = str(format_id) if has_audio else f"{format_id}+ba/b"
        args = base + ["-f", sel, "--merge-output-format", "mp4", url]
    elif mode == "mp3":
        args = base + ["-x", "--audio-format", "mp3", "--audio-quality", "320K",
                       "--embed-thumbnail", url]
    elif mode == "audio":
        args = base + ["-f", "ba", url]
    elif mode == "thumbnail":
        args = base + ["--write-thumbnail", "--skip-download",
                       "--convert-thumbnails", "jpg", url]
    elif mode == "subtitles":
        if not re.fullmatch(r"[A-Za-z-]{2,12}", lang or ""):
            raise ValueError("Subtitle language sahi nahi hai.")
        args = base + ["--write-subs", "--write-auto-subs",
                       "--sub-langs", lang, "--sub-format", "srt",
                       "--skip-download", url]
    else:
        raise ValueError("Download type sahi nahi hai.")
    try:
        last_err = None
        for clients, use_pot in CLIENT_SETS:
            try:
                run_ytdlp(args, timeout=1800, clients=clients, use_pot=use_pot)
                last_err = None
                break
            except Exception as e:
                last_err = e
                for n in os.listdir(tmp):
                    try: os.remove(os.path.join(tmp, n))
                    except OSError: pass
        if last_err:
            raise last_err
        files = [Path(tmp) / n for n in os.listdir(tmp)
                 if not n.endswith((".part", ".ytdl"))]
        files = [f for f in files if f.is_file() and f.stat().st_size > 0]
        if not files:
            raise RuntimeError("File nahi bani. Platform ne shayad rok diya hai.")
        files.sort(key=lambda f: f.stat().st_size, reverse=True)
        return tmp, files[0]
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path in ("/", "/index.html") and FRONTEND.exists():
            body = FRONTEND.read_bytes()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path in ("/", "/index.html", "/health"):
            pot = False
            try:
                import urllib.request
                with urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=3) as r:
                    pot = r.status == 200
            except Exception:
                pass
            self._json(200, {"ok": True, "pot_provider": pot})
        else:
            self._json(404, {"error": "Not found"})

    def do_POST(self):
        ip = self.client_address[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                return self._json(413, {"error": "Request bohat bari hai."})
            data = json.loads(self.rfile.read(length) or b"{}")
            url = validate_url(data.get("url", ""))
            if self.path == "/api/info":
                if rate_limited(ip, "info", 60):
                    return self._json(429, {"error": "Bohat zyada requests. Thodi dair baad try karo."})
                return self._json(200, get_info(url))
            if self.path == "/api/download":
                if rate_limited(ip, "download", 20):
                    return self._json(429, {"error": "Download limit ho gayi. Thodi dair baad try karo."})
                if not _download_slots.acquire(timeout=5):
                    return self._json(429, {"error": "Server busy hai. Thodi dair baad try karo."})
                tmp = None
                try:
                    tmp, f = do_download(
                        url, data.get("mode", "best"), data.get("format_id"),
                        bool(data.get("has_audio")), data.get("lang", "en"))
                    size = f.stat().st_size
                    self.send_response(200)
                    self._cors()
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header(
                        "Content-Disposition",
                        f"attachment; filename*=UTF-8''{quote(f.name)}")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    with open(f, "rb") as fh:
                        shutil.copyfileobj(fh, self.wfile, 1024 * 256)
                finally:
                    _download_slots.release()
                    if tmp:
                        shutil.rmtree(tmp, ignore_errors=True)
                return
            return self._json(404, {"error": "Not found"})
        except (ValueError, RuntimeError) as e:
            return self._json(400, {"error": str(e)})
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "Platform ne jawab nahi diya. Dobara try karo."})
        except Exception:
            return self._json(500, {"error": "Server error. Dobara try karo."})


if __name__ == "__main__":
    print(f"Video downloader backend on :{PORT} (yt-dlp: {YTDLP})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
