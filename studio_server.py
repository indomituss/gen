"""Start the private IndomitusGen studio using the existing Python environment."""
import time
import argparse
import json
import mimetypes
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from indomitus import config, media
from indomitus.pipeline import FORMATS, make_reel
from indomitus.studio_media import join_segments, render_segment

WEB = config.ROOT / "studio"
STUDIO = config.OUTPUT / "studio"
JOBS = {}
WORKER = ThreadPoolExecutor(max_workers=1)


def number(value, minimum, maximum):
    result = float(value)
    if not minimum <= result <= maximum:
        raise ValueError(f"Expected a number from {minimum} to {maximum}.")
    return result


def asset(url):
    route = urlsplit(url)
    if route.netloc or route.scheme or not route.path.startswith("/media/"):
        raise ValueError("Select media from this studio.")
    path = (config.OUTPUT / route.path.removeprefix("/media/")).resolve()
    if not path.is_relative_to(config.OUTPUT) or not path.is_file():
        raise ValueError("This media file could not be found.")
    return path


def url_for(path):
    return "/media/" + path.relative_to(config.OUTPUT).as_posix()


def generation(data, job):
    idea = str(data.get("idea", "")).strip()
    if (not idea and not data.get("audio")) or len(idea) > 2000:
        raise ValueError("Enter a brief between 1 and 2,000 characters.")
    seconds = int(number(data["seconds"], 8, 120))
    language = data["language"]
    style = data["style"]
    fmt = data["format"]
    if language not in config.VOICES or fmt not in FORMATS:
        raise ValueError("Choose a supported language and format.")
    config.VEO_TIER = ("premium" if data.get("premium") is True
                       else "draft" if data.get("draft") is True else "fast")
    audio = None
    if data.get("audio"):  # a /media/... URL returned by /api/audio; must stay inside the output folder
        audio = (config.OUTPUT / str(data["audio"]).removeprefix("/media/")).resolve()
        if config.OUTPUT.resolve() not in audio.parents or not audio.is_file():
            raise ValueError("Uploaded audio not found. Upload it again.")
        fmt = "animated_story"  # audio-driven reels use the story engine
    final = make_reel(idea, fmt, language, seconds, style[:100], studio=True,
                      hook=data.get("hook") is True, motion=data.get("motion") is True, audio=audio, progress=lambda stage: job.update(stage=stage))
    costs = json.loads((final.parent / "costs.json").read_text())
    review_file = final.with_suffix(".review.json")
    review = json.loads(review_file.read_text(encoding="utf-8")) if review_file.exists() else None
    return {"url": url_for(final), "duration": media.duration(final), "review": review,
            "cost": round(sum(item["usd"] for item in costs), 4),
            "tokens": sum(item.get("tin", 0) + item.get("tout", 0) for item in costs)}


def export(data, job):
    clips = data["clips"]
    if not isinstance(clips, list) or not 1 <= len(clips) <= 40:
        raise ValueError("Add between 1 and 40 clips to the timeline.")
    directory = STUDIO / uuid.uuid4().hex
    directory.mkdir(parents=True)
    parts = []
    for i, clip in enumerate(clips):
        job["stage"] = f"Rendering clip {i + 1} of {len(clips)}"
        path = asset(clip["url"])
        duration = media.duration(path)
        start = number(clip["start"], 0, max(0, duration - .09))
        end = number(clip["end"], start + .08, duration + .05)
        speed = number(clip["speed"], .5, 2)
        gain = number(clip["gain"], 0, 2)
        out = directory / f"clip{i}.mp4"
        render_segment(path, out, start, (end - start) / speed, speed=speed,
                       gain=gain, caption=str(clip.get("caption", ""))[:140])
        parts.append(out)
    job["stage"] = "Assembling export"
    final = directory / "final.mp4"
    soundtrack = data.get("soundtrack")
    if soundtrack:
        joined = directory / "video_only.mp4"
        join_segments(parts, joined)
        audio = asset(soundtrack["url"])
        gain = number(soundtrack["gain"], 0, 1)
        media.ff("-i", joined, "-stream_loop", "-1", "-i", audio,
                 "-filter_complex", f"[1:a:0]volume={gain}[music];[0:a:0][music]"
                                    "amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]",
                 "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", final)
    else:
        join_segments(parts, final)
    return {"url": url_for(final), "duration": media.duration(final)}


def run_job(fn, data, job):
    try:
        job.update(state="running")
        job.update(fn(data, job))
        job.update(state="done", stage="Ready")
    except Exception as exc:
        import re, traceback
        traceback.print_exc()
        text = (str(exc).splitlines() or [""])[0]
        message = f"{type(exc).__name__}: {text}"[:300]
        message = re.sub(r"(AIza|AQ\.)[\w.-]+|Bearer \S+", "[hidden key]", message)  # never show secrets
        log = config.OUTPUT / "studio_errors.log"
        with log.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + traceback.format_exc() + chr(10))
        job.update(state="failed", stage="Failed", error=message)


class Handler(BaseHTTPRequestHandler):
    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        """Public mode (STUDIO_PASSWORD set, e.g. behind a Cloudflare Tunnel) requires HTTP Basic auth."""
        import base64, hmac, os
        password = os.environ.get("STUDIO_PASSWORD", "")
        if not password:
            return True
        header = self.headers.get("Authorization", "")
        try:
            supplied = base64.b64decode(header.removeprefix("Basic ")).decode().split(":", 1)[1]
        except Exception:
            supplied = ""
        if header.startswith("Basic ") and hmac.compare_digest(supplied.encode(), password.encode()):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="IndomitusGen Studio"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_POST(self):
        import os
        if not self._authorized():
            return
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        public = bool(os.environ.get("STUDIO_PASSWORD"))
        local = host in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if (not local and not public) or (origin and origin not in (f"http://{host}", f"https://{host}")):
            return self.send_json({"error": "Open the studio on localhost."}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.path in {"/api/upload", "/api/audio"}:
                audio_only = self.path == "/api/audio"
                if not 0 < size <= 250 * 1024 * 1024:
                    raise ValueError("Choose a video under 250 MB.")
                STUDIO.mkdir(parents=True, exist_ok=True)
                suffix = ".audio" if audio_only else ".mp4"
                path = STUDIO / (uuid.uuid4().hex + suffix)
                try:
                    with path.open("wb") as stream:
                        remaining = size
                        while remaining:
                            chunk = self.rfile.read(min(remaining, 1024 * 1024))
                            if not chunk:
                                raise ValueError("Upload ended early.")
                            stream.write(chunk)
                            remaining -= len(chunk)
                    if not media.file_checks(path)["has_audio" if audio_only else "has_video"]:
                        raise ValueError("Choose a valid video file.")
                    duration = media.duration(path)
                    return self.send_json({"url": url_for(path), "duration": duration})
                except Exception:
                    path.unlink(missing_ok=True)
                    raise ValueError("Could not import that media file.") from None
            operation = {"/api/generate": generation, "/api/export": export}.get(self.path)
            if not operation:
                return self.send_json({"error": "Unknown endpoint."}, 404)
            if not 0 < size <= 65536:
                raise ValueError("Invalid request size.")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("Expected an object.")
            identifier = uuid.uuid4().hex
            job = JOBS[identifier] = {"state": "queued", "stage": "Queued"}
            WORKER.submit(run_job, operation, data, job)
            return self.send_json({"id": identifier}, 202)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, 400)

    def do_GET(self):
        if not self._authorized():
            return
        route = urlsplit(self.path).path
        if route.startswith("/api/jobs/"):
            job = JOBS.get(route.rsplit("/", 1)[-1])
            return self.send_json(dict(job) if job else {"error": "Job not found."}, 200 if job else 404)
        if route in {"/", "/studio.css", "/studio.js"}:
            path = WEB / (route.lstrip("/") or "index.html")
        elif route.startswith("/media/"):
            try:
                path = asset(route)
            except ValueError:
                return self.send_error(404)
            if path.suffix.lower() != ".mp4":
                return self.send_error(404)
        else:
            return self.send_error(404)
        size = path.stat().st_size
        first, last = 0, size - 1
        requested = self.headers.get("Range")
        if requested:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", requested)
            if not match:
                return self.send_error(416)
            first = int(match[1])
            if match[2]:
                last = min(last, int(match[2]))
            if not 0 <= first <= last:
                return self.send_error(416)
        self.send_response(206 if requested else 200)
        if requested:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(last - first + 1))
        self.end_headers()
        with path.open("rb") as source:
            source.seek(first)
            remaining = last - first + 1
            try:
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"IndomitusGen Studio: http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()

