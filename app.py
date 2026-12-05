import os
import re
import time
import shutil
import tempfile
from collections import defaultdict, deque
from html import unescape
from urllib.parse import urlparse, urljoin

import requests
import yt_dlp
from flask import Flask, Response, jsonify, render_template, request, send_file

app = Flask(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ---------- حماية بسيطة ----------
RATE_LIMIT, RATE_WINDOW = 15, 60
_hits = defaultdict(deque)


def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr) or "").split(",")[0].strip()


def rate_limited():
    ip, now = client_ip(), time.time()
    q = _hits[ip]
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    if len(q) >= RATE_LIMIT:
        return True
    q.append(now)
    return False


def host_of(url):
    try:
        p = urlparse(url)
        return (p.hostname or "").lower() if p.scheme in ("http", "https") else ""
    except Exception:
        return ""


def valid_tiktok(url):
    h = host_of(url)
    return h == "tiktok.com" or h.endswith(".tiktok.com")


def valid_pinterest(url):
    h = host_of(url)
    return h == "pin.it" or bool(re.search(r"(^|\.)pinterest\.[a-z]{2,3}(\.[a-z]{2})?$", h))


def valid_pinimg(url):
    h = host_of(url)
    return h == "pinimg.com" or h.endswith(".pinimg.com")


YDL_BASE = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20}


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return "ok"


# =============== TikTok ===============
@app.post("/api/info")
def tiktok_info():
    if rate_limited():
        return jsonify(error="طلبات كثيرة، حاول بعد دقيقة."), 429
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not valid_tiktok(url):
        return jsonify(error="الرابط غير صالح. ألصق رابط TikTok صحيح."), 400
    try:
        with yt_dlp.YoutubeDL(YDL_BASE) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception:
        return jsonify(error="تعذّر جلب الفيديو. تأكد أنه عام وأن الرابط صحيح."), 422
    return jsonify(title=d.get("title") or "TikTok video",
                   author=d.get("uploader") or "",
                   thumbnail=d.get("thumbnail"))


@app.get("/api/download")
def tiktok_download():
    if rate_limited():
        return "طلبات كثيرة، حاول بعد دقيقة.", 429
    url = (request.args.get("url") or "").strip()
    if not valid_tiktok(url):
        return "رابط غير صالح", 400
    tmp = tempfile.mkdtemp(prefix="ttdl_")
    opts = {**YDL_BASE, "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
            "format": "best[ext=mp4]/best", "max_filesize": 150 * 1024 * 1024}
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


# =============== Pinterest ===============
def safe_get(url, hops=5):
    """يتبع التحويلات يدويًا ويتحقق من النطاق في كل خطوة."""
    for _ in range(hops):
        if not valid_pinterest(url):
            raise ValueError("bad host")
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                         timeout=15, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            url = urljoin(url, r.headers.get("Location", ""))
            continue
        return r
    raise ValueError("too many redirects")


def metas(html):
    out = {}
    for tag in re.findall(r"<meta\s[^>]*>", html, re.I):
        k = re.search(r'(?:property|name)=["\']([^"\']+)', tag, re.I)
        v = re.search(r'content=["\']([^"\']*)', tag, re.I)
        if k and v:
            out.setdefault(k.group(1).lower(), unescape(v.group(1)))
    return out


def upgrade_img(u):
    return re.sub(r"pinimg\.com/\d+x(?:\d+)?/", "pinimg.com/originals/", u)


def find_video(html, m):
    cands = [m.get("og:video"), m.get("og:video:url"), m.get("twitter:player:stream")]
    mm = re.search(r'"contentUrl"\s*:\s*"(https:[^"]+?\.mp4)"', html)
    if mm:
        cands.append(mm.group(1).replace("\\/", "/"))
    for c in cands:
        if c and valid_pinimg(c) and ".mp4" in c:
            return c
    return None


@app.post("/api/pin/info")
def pin_info():
    if rate_limited():
        return jsonify(error="طلبات كثيرة، حاول بعد دقيقة."), 429
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not valid_pinterest(url):
        return jsonify(error="ألصق رابط Pinterest صحيح."), 400
    try:
        r = safe_get(url)
        html = r.text
    except Exception:
        return jsonify(error="تعذّر فتح الرابط."), 422

    m = metas(html)
    title = m.get("og:title") or "Pinterest"
    thumb = m.get("og:image")
    video = find_video(html, m)

    if not video:  # محاولة أخيرة عبر yt-dlp
        try:
            with yt_dlp.YoutubeDL(YDL_BASE) as ydl:
                d = ydl.extract_info(r.url, download=False)
            for f in reversed(d.get("formats") or []):
                if f.get("ext") == "mp4" and (f.get("protocol") or "").startswith("http") \
                        and "m3u8" not in (f.get("protocol") or "") and valid_pinimg(f.get("url", "")):
                    video = f["url"]
                    break
        except Exception:
            pass

    if video:
        return jsonify(kind="video", title=title, thumbnail=thumb, media=video)
    if thumb and valid_pinimg(thumb):
        return jsonify(kind="image", title=title, thumbnail=thumb, media=upgrade_img(thumb))
    return jsonify(error="لم أجد صورة أو فيديو في هذا الرابط."), 422


@app.get("/api/pin/file")
def pin_file():
    if rate_limited():
        return "طلبات كثيرة", 429
    media = (request.args.get("u") or "").strip()
    if not valid_pinimg(media):
        return "رابط غير مسموح", 400
    tries = [media]
    if "/originals/" in media:
        tries.append(media.replace("/originals/", "/736x/"))
    up = None
    for t in tries:
        try:
            up = requests.get(t, headers={"User-Agent": UA, "Referer": "https://www.pinterest.com/"},
                              stream=True, timeout=20)
        except Exception:
            continue
        if up.status_code == 200:
            break
        up = None
    if up is None:
        return "فشل التحميل", 422
    ctype = up.headers.get("Content-Type", "application/octet-stream")
    ext = {"video/mp4": "mp4", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(ctype, "jpg")
    return Response(up.iter_content(64 * 1024), mimetype=ctype,
                    headers={"Content-Disposition": f'attachment; filename="pinterest.{ext}"'})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
