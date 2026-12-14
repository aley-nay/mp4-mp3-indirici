from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlsplit
import json
import os
import shutil
import sys
import threading
import time
import uuid
import webbrowser

BASE = Path(__file__).resolve().parent
JOBS = BASE / ".indirmeler"
HOST = "127.0.0.1"
PORT = 8765
ORIGIN = f"http://{HOST}:{PORT}"
PLATFORMS = {
    "youtube.com", "youtu.be", "youtube-nocookie.com", "instagram.com",
    "tiktok.com", "pinterest.com", "pinterest.com.tr", "pin.it",
    "vimeo.com", "dailymotion.com", "dai.ly", "reddit.com", "redd.it",
    "x.com", "twitter.com", "facebook.com", "fb.watch", "soundcloud.com",
}
DOWNLOAD_SLOT = threading.BoundedSemaphore(1)
FILE_TTL = 3600


def is_media_url(value):
    if not isinstance(value, str) or len(value) > 4000 or any(c.isspace() for c in value):
        return False
    if any(c in value for c in ("\\", "<", ">")):
        return False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        return (
            parsed.scheme in {"https", "http"}
            and parsed.username is None
            and parsed.password is None
            and parsed.port is None
            and parsed.path not in {"", "/"}
            and any(host == domain or host.endswith("." + domain) for domain in PLATFORMS)
        )
    except ValueError:
        return False


def ffmpeg_path():
    binary = shutil.which("ffmpeg")
    if binary:
        return binary
    import imageio_ffmpeg
    target = BASE / ".ffmpeg" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not target.is_file():
        target.parent.mkdir(exist_ok=True)
        shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(), target)
    return str(target)


def download_media(url, workdir, output_format=None):
    from yt_dlp import YoutubeDL
    from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP, FFmpegVideoConvertorPP
    from yt_dlp.postprocessor.common import PostProcessor

    class MediaFormat(PostProcessor):
        def run(self, info):
            tracks = info.get("requested_formats") or [info]
            has_video = any(track.get("vcodec") not in (None, "none") for track in tracks)
            if output_format == "mp3" or (output_format is None and not has_video):
                return FFmpegExtractAudioPP(self._downloader, preferredcodec="mp3", preferredquality="192").run(info)
            return FFmpegVideoConvertorPP(self._downloader, preferedformat="mp4").run(info)

    runtime = {name: {} for name in ("deno", "node") if shutil.which(name)}
    selectors = {"mp3": "ba/b", "mp4": "bv*+ba/b/bv", None: "bv*+ba/b/ba"}
    options = {
        "format": selectors[output_format],
        "format_sort": ["vcodec:h264", "acodec:aac", "res"],
        "merge_output_format": "mp4",
        "outtmpl": str(workdir / "%(title).120B.%(ext)s"),
        "windowsfilenames": True,
        "ffmpeg_location": ffmpeg_path(),
        "noplaylist": True,
        "playlistend": 1,
        "quiet": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 2,
        "fragment_retries": 2,
        "js_runtimes": runtime,
        "match_filter": lambda info, **_: "Canlı yayın desteklenmiyor" if info.get("is_live") else None,
    }
    with YoutubeDL(options) as downloader:
        downloader.add_post_processor(MediaFormat(downloader), when="post_process")
        downloader.download([url])
    extensions = {f".{output_format}"} if output_format else {".mp4", ".mp3"}
    return next((p for p in workdir.iterdir() if p.suffix in extensions and p.stat().st_size), None)


def prune_downloads():
    for folder in JOBS.iterdir():
        if folder.is_dir() and time.time() - folder.stat().st_mtime > FILE_TTL:
            shutil.rmtree(folder, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    def valid_host(self):
        return self.headers.get("Host") == f"{HOST}:{PORT}"

    def send_data(self, status, data, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, **body):
        self.send_data(status, json.dumps(body, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if not self.valid_host():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.path == "/":
            self.send_data(200, (BASE / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if not self.path.startswith("/dosya/"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        token = self.path.removeprefix("/dosya/")
        if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        folder = JOBS / token
        try:
            media = next((p for p in folder.iterdir() if p.suffix in {".mp4", ".mp3"}), None)
        except FileNotFoundError:
            media = None
        if media is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        with media.open("rb") as stream:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4" if media.suffix == ".mp4" else "audio/mpeg")
            self.send_header("Content-Length", str(media.stat().st_size))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(media.name)}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                shutil.copyfileobj(stream, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                return

    def do_POST(self):
        if not self.valid_host() or self.headers.get("Origin") != ORIGIN:
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if self.path != "/indir":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:
                raise ValueError
            payload = json.loads(self.rfile.read(size))
            url = payload["url"]
            output_format = payload.get("format")
            if output_format not in (None, "mp4", "mp3"):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            self.send_json(400, error="Geçerli bir bağlantı yapıştır.")
            return
        if not is_media_url(url):
            self.send_json(400, error="Desteklenen bir platformdan doğrudan içerik bağlantısı yapıştır.")
            return
        if not DOWNLOAD_SLOT.acquire(blocking=False):
            self.send_json(429, error="Bir indirme hazırlanıyor. Bittiğinde bağlantıyı tekrar yapıştır.")
            return
        token = uuid.uuid4().hex
        folder = JOBS / token
        try:
            prune_downloads()
            folder.mkdir()
            media = download_media(url, folder, output_format)
            if media is None:
                raise ValueError("MP4 veya MP3 dosyası oluşturulamadı")
        except Exception as error:
            print(f"İndirme hatası: {error}", flush=True)
            shutil.rmtree(folder, ignore_errors=True)
            reason = str(error).lower()
            message = "İçerik indirilemedi."
            if "10013" in reason:
                message = "İnternet erişimi engellendi. BASLAT.bat dosyasını Windows’tan aç."
            elif isinstance(error, PermissionError):
                message = "İndirme klasörüne yazılamıyor."
            elif "sign in" in reason or "login required" in reason:
                message = "Platform oturum açmanı istiyor."
            elif "private video" in reason:
                message = "Video gizli."
            elif "timed out" in reason or "connection" in reason:
                message = "Platforma bağlanılamadı."
            elif "ffmpeg" in reason:
                message = "Medya dönüştürülemedi."
            self.send_json(502, error=message)
        else:
            os.utime(folder)
            self.send_json(200, download=f"/dosya/{token}", format=media.suffix[1:].upper())
        finally:
            DOWNLOAD_SLOT.release()


if __name__ == "__main__":
    JOBS.mkdir(exist_ok=True)
    # Windows can otherwise assign the same port to two copies of the app.
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        listener = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        import errno
        from http.client import HTTPConnection, HTTPException
        if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) != 10048:
            raise
        conn = HTTPConnection(HOST, PORT, timeout=3)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            page = response.read(262144)
            active = response.status == 200 and page == (BASE / "index.html").read_bytes()
        except (OSError, HTTPException):
            active = False
        finally:
            conn.close()
        if not active:
            sys.exit(f"{PORT} portu kullanimda. mp4/3 dogrulanamadi.")
        print(f"mp4/3 zaten acik: {ORIGIN}")
        if "--no-browser" not in sys.argv:
            webbrowser.open(ORIGIN)
        sys.exit(0)
    with listener as server:
        print(f"mp4/3 hazır: {ORIGIN}", flush=True)
        if "--no-browser" not in sys.argv:
            webbrowser.open(ORIGIN)
        server.serve_forever()

