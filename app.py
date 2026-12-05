from functools import lru_cache
import io
import os
import re
from urllib.parse import quote
from bs4 import BeautifulSoup
from flask import Flask, jsonify, render_template, request, send_file
from PIL import Image, ImageFilter
import requests

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # حد أقصى 20 ميجابايت للصور

TIKTOK_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Referer": "https://www.tiktok.com/",
}

DOWNLOAD_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"
    ),
    "Accept": "video/webm,video/ogg,video/*;q=0.9,application/ogg;q=0.7,audio/*;q=0.6,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
    "Referer": "https://www.tiktok.com/",
    "Origin": "https://www.tiktok.com",
}


def extract_tiktok_id(url: str) -> str | None:
    match = re.search(r"/(?:video|photo)/(\d+)", url)
    return match.group(1) if match else None


def _clean_escaped_url(raw_url: str) -> str:
    try:
        decoded = raw_url.encode("utf-8").decode("unicode_escape")
    except Exception:
        decoded = raw_url
    return decoded.replace("\\/", "/").replace("\\u0026", "&").strip()


def _extract_via_snaptik_api(session: requests.Session, tiktok_url: str) -> dict | None:
    x_verify = os.environ.get("SNAPTIK_X_VERIFY", "").strip()
    if not x_verify:
        return None

    headers = {
        "User-Agent": TIKTOK_HEADERS["User-Agent"],
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        "X-Requested-With": "XMLHttpRequest",
        "X-Verify": x_verify,
        "Referer": "https://snaptik.app/ar3",
    }

    try:
        resp = session.get(
            "https://snaptik.app/api/extract",
            params={"url": tiktok_url},
            headers=headers,
            timeout=20,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("success") and isinstance(payload.get("data"), dict):
            data = payload["data"]
            dl = data.get("downloadUrl")
            if isinstance(dl, str) and dl.startswith("http"):
                return {
                    "media_url": _clean_escaped_url(dl),
                    "thumbnail": _clean_escaped_url(data.get("thumbnail") or ""),
                    "author": (data.get("author") or {}).get("name") or "",
                }
    except Exception:
        return None

    return None


def _pick_clean_tiktok_candidate(html: str) -> str | None:
    patterns = [
        r'"(?:playAddr|downloadAddr|play_url|url)"\s*:\s*"(https?:[^"]+)"',
        r'https?://[^"\'\\s<>]*(?:tiktokcdn|muscdn|byteoversea)[^"\'\\s<>]*(?:\.mp4|video)[^"\'\\s<>]*',
    ]
    candidates: list[str] = []
    for pat in patterns:
        for raw in re.findall(pat, html):
            clean = _clean_escaped_url(raw)
            if clean.startswith("http") and clean not in candidates:
                candidates.append(clean)

    for link in candidates:
        low = link.lower()
        if "watermark" not in low and "/wm" not in low and "wm_" not in low:
            return link

    return candidates[0] if candidates else None


def resolve_tiktok_media(input_url: str) -> dict | None:
    session = requests.Session()
    resp = session.get(input_url, headers=TIKTOK_HEADERS, allow_redirects=True, timeout=20)
    resp.raise_for_status()

    final_url = resp.url
    video_id = extract_tiktok_id(final_url)

    # 1. المحاولة عبر /api/extract إذا تم ضبط SNAPTIK_X_VERIFY
    via_extract = _extract_via_snaptik_api(session, final_url)
    if via_extract:
        return via_extract

    # 2. البحث في الصفحة النهائية بعد فك التحويلات
    found = _pick_clean_tiktok_candidate(resp.text)
    if found:
        return {"media_url": found, "thumbnail": "", "author": ""}

    # 3. محاولة طلب رابط الفيديو المباشر بالمعرف
    if video_id:
        for alt_url in (
            f"https://www.tiktok.com/@i/video/{video_id}",
            f"https://m.tiktok.com/v/{video_id}.html",
        ):
            try:
                alt_resp = session.get(alt_url, headers=TIKTOK_HEADERS, timeout=20)
                if alt_resp.ok:
                    alt_found = _pick_clean_tiktok_candidate(alt_resp.text)
                    if alt_found:
                        return {"media_url": alt_found, "thumbnail": "", "author": ""}
            except requests.RequestException:
                continue

    # 4. مسار احتياطي عبر متغير بيئة اختياري إن تم ضبطه على Render
    resolver_api = os.environ.get("TIKTOK_RESOLVER_API", "").strip()
    if resolver_api:
        try:
            api_resp = session.get(
                resolver_api,
                params={"url": final_url, "id": video_id or ""},
                timeout=20,
            )
            if api_resp.ok:
                data = api_resp.json()
                for key in ("no_watermark", "play", "download_url", "downloadUrl", "video_url", "url"):
                    val = data.get(key)
                    if isinstance(val, str) and val.startswith("http"):
                        return {
                            "media_url": _clean_escaped_url(val),
                            "thumbnail": _clean_escaped_url(data.get("thumbnail") or ""),
                            "author": str(data.get("author") or ""),
                        }
        except Exception:
            pass

    return None


def resolve_pinterest_media(input_url: str) -> dict | None:
    pin_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.pinterest.com/",
    }
    resp = requests.get(input_url, headers=pin_headers, allow_redirects=True, timeout=20)
    resp.raise_for_status()
    html = resp.text

    mp4_matches = re.findall(
        r"https?://v[0-9a-zA-Z.-]*\.pinimg\.com/[^\"'\\s<>]+\.mp4", html
    )
    if mp4_matches:
        return {"type": "video", "url": _clean_escaped_url(mp4_matches[0])}

    soup = BeautifulSoup(html, "html.parser")
    og_img = soup.find("meta", property="og:image")
    if og_img and og_img.get("content"):
        img_url = (
            og_img["content"]
            .replace("/236x/", "/originals/")
            .replace("/474x/", "/originals/")
        )
        return {"type": "image", "url": img_url}

    img_matches = re.findall(
        r"https?://i\.pinimg\.com/(?:originals|\d+x)/[^\"'\\s<>]+\.(?:jpg|jpeg|png|webp)",
        html,
    )
    if img_matches:
        best = _clean_escaped_url(img_matches[0])
        best = re.sub(r"i\.pinimg\.com/\d+x/", "i.pinimg.com/originals/", best)
        return {"type": "image", "url": best}

    return None


@lru_cache(maxsize=1)
def get_rembg_session():
    from rembg import new_session

    return new_session("u2netp")


def remove_background_smart(img: Image.Image) -> Image.Image:
    rgba = img.convert("RGBA")
    max_side = 1600
    if max(rgba.size) > max_side:
        rgba.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    try:
        from rembg import remove

        session = get_rembg_session()
        buf = io.BytesIO()
        rgba.save(buf, format="PNG")
        out_bytes = remove(buf.getvalue(), session=session)
        result = Image.open(io.BytesIO(out_bytes)).convert("RGBA")
        alpha = result.split()[3].filter(ImageFilter.GaussianBlur(radius=0.4))
        result.putalpha(alpha)
        return result
    except Exception:
        pixels = rgba.load()
        w, h = rgba.size
        bg = pixels[0, 0][:3]
        tolerance = 30
        for y in range(h):
            for x in range(w):
                r, g, b, _ = pixels[x, y]
                if (
                    abs(r - bg[0]) <= tolerance
                    and abs(g - bg[1]) <= tolerance
                    and abs(b - bg[2]) <= tolerance
                ):
                    pixels[x, y] = (r, g, b, 0)
        return rgba


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/tiktok", methods=["POST"])
def api_tiktok():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url or "tiktok.com" not in url:
        return jsonify({"error": "يرجى إدخال رابط فيديو TikTok صحيح."}), 400

    try:
        result = resolve_tiktok_media(url)
        if not result or not result.get("media_url"):
            return (
                jsonify(
                    {
                        "error": "تعذر استخراج رابط مباشر غير موسوم حالياً. تأكد من ضبط SNAPTIK_X_VERIFY أو TIKTOK_RESOLVER_API في Render."
                    }
                ),
                404,
            )
        media_url = result["media_url"]
        proxy_url = f"/proxy?url={quote(media_url, safe='')}&filename=tiktok_video.mp4"
        return jsonify(
            {
                "status": "ok",
                "media_url": media_url,
                "proxy_url": proxy_url,
                "thumbnail": result.get("thumbnail", ""),
                "author": result.get("author", ""),
            }
        )
    except requests.RequestException as exc:
        return jsonify({"error": f"تعذر الوصول إلى الرابط: {exc}"}), 502


@app.route("/api/pinterest", methods=["POST"])
def api_pinterest():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url or ("pinterest." not in url and "pin.it" not in url):
        return jsonify({"error": "يرجى إدخال رابط منشور Pinterest صحيح."}), 400

    try:
        result = resolve_pinterest_media(url)
        if not result:
            return jsonify({"error": "تعذر العثور على وسائط في هذا الرابط."}), 404
        ext = "mp4" if result["type"] == "video" else "jpg"
        proxy_url = f"/proxy?url={quote(result['url'], safe='')}&filename=pinterest_media.{ext}"
        return jsonify(
            {
                "status": "ok",
                "media_type": result["type"],
                "media_url": result["url"],
                "proxy_url": proxy_url,
            }
        )
    except requests.RequestException as exc:
        return jsonify({"error": f"تعذر الوصول إلى Pinterest: {exc}"}), 502


@app.route("/proxy")
def proxy_download():
    target_url = (request.args.get("url") or "").strip()
    filename = (request.args.get("filename") or "download.mp4").strip()
    if not target_url.startswith(("http://", "https://")):
        return jsonify({"error": "رابط غير صالح."}), 400

    try:
        r = requests.get(target_url, headers=DOWNLOAD_HEADERS, timeout=45)
        r.raise_for_status()
        content_type = r.headers.get("Content-Type", "application/octet-stream")
        buf = io.BytesIO(r.content)
        buf.seek(0)
        return send_file(
            buf,
            mimetype=content_type,
            as_attachment=True,
            download_name=filename,
        )
    except requests.RequestException as exc:
        return jsonify({"error": f"فشل تنزيل الملف: {exc}"}), 502


@app.route("/api/to-png", methods=["POST"])
def api_to_png():
    file = request.files.get("image")
    if not file or not file.filename:
        return jsonify({"error": "يرجى اختيار صورة أولاً."}), 400

    try:
        img = Image.open(file.stream)
        out_buf = io.BytesIO()
        img.save(out_buf, format="PNG")
        out_buf.seek(0)
        base_name = os.path.splitext(file.filename)[0] or "converted"
        return send_file(
            out_buf,
            mimetype="image/png",
            as_attachment=True,
            download_name=f"{base_name}.png",
        )
    except Exception as exc:
        return jsonify({"error": f"تعذر تحويل الصورة: {exc}"}), 400


@app.route("/api/remove-bg", methods=["POST"])
def api_remove_bg():
    file = request.files.get("image")
    if not file or not file.filename:
        return jsonify({"error": "يرجى اختيار صورة أولاً."}), 400

    try:
        img = Image.open(file.stream)
        cleaned = remove_background_smart(img)
        out_buf = io.BytesIO()
        cleaned.save(out_buf, format="PNG")
        out_buf.seek(0)
        base_name = os.path.splitext(file.filename)[0] or "no_bg"
        return send_file(
            out_buf,
            mimetype="image/png",
            as_attachment=True,
            download_name=f"{base_name}_no_bg.png",
        )
    except Exception as exc:
        return jsonify({"error": f"تعذر حذف الخلفية: {exc}"}), 400


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
