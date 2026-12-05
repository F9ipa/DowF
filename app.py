import os
import re
import time
import shutil
import tempfile
from collections import defaultdict, deque
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, jsonify, render_template, request, send_file

app = Flask(__name__)

# ---------- حماية بسيطة ----------
RATE_LIMIT = 10          # عدد الطلبات
RATE_WINDOW = 60         # خلال كم ثانية
_hits = defaultdict(deque)


def rate_limited(ip: str) -> bool:
    now = time.time()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


def valid_tiktok_url(url: str) -> bool:
    """يقبل روابط tiktok.com فقط (يمنع SSRF)."""
    try:
        p = urlparse(url)
    except Exception:
        return False
    host = (p.hostname or "").lower()
    return p.scheme in ("http", "https") and (
        host == "tiktok.com" or host.endswith(".tiktok.com")
    )


def client_ip() -> str:
    return (request.headers.get("X-Forwarded-For", request.remote_addr) or "").split(",")[0].strip()


BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "socket_timeout": 20,
}


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return "ok"


@app.post("/api/info")
def info():
    if rate_limited(client_ip()):
        return jsonify(error="طلبات كثيرة، حاول بعد دقيقة."), 429
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not valid_tiktok_url(url):
        return jsonify(error="الرابط غير صالح. ألصق رابط TikTok صحيح."), 400
    try:
        with yt_dlp.YoutubeDL(BASE_OPTS) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception:
        return jsonify(error="تعذّر جلب الفيديو. تأكد أنه عام وأن الرابط صحيح."), 422
    return jsonify(
        title=d.get("title") or "TikTok video",
        author=d.get("uploader") or d.get("creator") or "",
        thumbnail=d.get("thumbnail"),
        duration=d.get("duration"),
    )


@app.get("/api/download")
def download():
    if rate_limited(client_ip()):
        return "طلبات كثيرة، حاول بعد دقيقة.", 429
    url = (request.args.get("url") or "").strip()
    if not valid_tiktok_url(url):
        return "رابط غير صالح", 400

    tmp = tempfile.mkdtemp(prefix="ttdl_")
    opts = {
        **BASE_OPTS,
        "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "max_filesize": 150 * 1024 * 1024,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            d = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(d)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return "فشل التحميل", 422

    name = re.sub(r"[^\w\-]+", "_", d.get("id") or "video") + ".mp4"
    resp = send_file(path, as_attachment=True, download_name=name, mimetype="video/mp4")
    resp.call_on_close(lambda: shutil.rmtree(tmp, ignore_errors=True))
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
