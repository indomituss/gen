"""Local timeline rendering and the optional paid Veo opening."""
import base64
import os
import time

from dotenv import load_dotenv

from . import config, media

load_dotenv(config.ROOT / ".env")


def veo_hook(run, prompt, ledger):
    import httpx

    out = run / "hook.mp4"
    if out.exists():
        return
    key = os.environ["VERTEX_API_KEY"]
    project = os.environ.get("VERTEX_PROJECT", "psychic-kite-516510-f7")
    region = "us-central1"
    model = "veo-3.1-fast-generate-001"
    url = f"https://{region}-aiplatform.googleapis.com/v1/projects/{project}/locations/{region}/publishers/google/models/{model}"
    cost = 4 * config.PRICES["veo-3.1-fast-720p_per_s"]
    ledger.check(cost)
    payload = {
        "instances": [{"prompt": "Full bleed vertical video. Fill the frame, no black bars or text. "
                        "Use natural scene sounds without speech or music. " + prompt}],
        "parameters": {"aspectRatio": "9:16", "durationSeconds": 4, "resolution": "720p",
                       "sampleCount": 1, "generateAudio": True},
    }
    operation_file = run / "hook_operation.txt"
    with httpx.Client(timeout=60, headers={"x-goog-api-key": key}) as client:
        if operation_file.exists():
            operation = operation_file.read_text()
        else:
            for wait in (15, 30, 60, None):  # 429 = trial rate limit: wait and retry, never double-submit
                response = client.post(url + ":predictLongRunning", json=payload)
                if response.status_code not in (429, 500, 503) or wait is None:
                    break
                print(f"   Veo busy (HTTP {response.status_code}), retrying in {wait}s")
                time.sleep(wait)
            if not response.is_success:
                raise RuntimeError(f"Veo rejected the opening shot (HTTP {response.status_code}).")
            operation = response.json()["name"]
            operation_file.write_text(operation)
            ledger.add("opening", model, cost, "estimated cost for one 4-second attempt")
        deadline = time.monotonic() + 480
        while time.monotonic() < deadline:
            response = client.post(url + ":fetchPredictOperation", json={"operationName": operation})
            if response.status_code in (429, 500, 503):
                time.sleep(15)  # status checks are free; just wait and ask again
                continue
            if not response.is_success:
                raise RuntimeError(f"Veo status request failed (HTTP {response.status_code}).")
            result = response.json()
            if result.get("done"):
                videos = result.get("response", {}).get("videos", [])
                if not videos or not videos[0].get("bytesBase64Encoded"):
                    raise RuntimeError("Veo completed without returning a downloadable shot.")
                tmp = out.with_suffix(".tmp")
                tmp.write_bytes(base64.b64decode(videos[0]["bytesBase64Encoded"]))
                tmp.replace(out)
                return
            time.sleep(5)
    raise RuntimeError("Veo is still processing. Start the same job again to resume checking it.")


def tempo_filter(value):
    factors = []
    while value > 2:
        factors.append(2)
        value /= 2
    factors.append(max(0.5, value))
    return ",".join(f"atempo={factor:.6f}" for factor in factors)


def render_segment(source, out, start, length, *, speed=1, gain=1, caption=""):
    checks = media.file_checks(source)
    if not checks["has_video"]:
        raise ValueError("A timeline clip must contain video.")
    args = ["-ss", start, "-i", source]
    audio = "0:a:0"
    if not checks["has_audio"]:
        args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        audio = "1:a:0"
    vf = (f"setpts=(PTS-STARTPTS)/{speed},scale=1080:1920:force_original_aspect_ratio=increase,"
          "crop=1080:1920,setsar=1,fps=30,tpad=stop_mode=clone:stop_duration=1")
    if caption:
        caption_path = out.with_suffix(".txt")
        caption_path.write_text(caption, encoding="utf-8")
        relative = caption_path.relative_to(config.ROOT).as_posix()
        vf += (f",drawtext=fontfile='{config.CAPTION_FONT}':textfile='{relative}':expansion=none:"
               "fontsize=65:fontcolor=white:borderw=5:x=(w-text_w)/2:y=h*0.75")
    media.ff(*args, "-map", "0:v:0", "-map", audio, "-vf", vf,
             "-af", f"{tempo_filter(speed)},volume={gain},apad", "-t", length,
             "-c:v", "libx264", "-threads", "4", "-preset", "veryfast", "-crf", "21",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2", out)


def fit_duration(source, out, seconds, hook=None):
    duration = media.duration(source)
    opening = min(4, media.duration(hook)) if hook else 0
    body_duration = seconds - opening
    speed = max(1, duration / body_duration)
    parts = []
    if hook:
        hook_part = out.parent / "opening_fit.mp4"
        render_segment(hook, hook_part, 0, opening)
        parts.append(hook_part)
    body = out.parent / "body_fit.mp4"
    # Extend the last picture for longer requested slots, without synthesizing extra speech.
    if duration + 0.9 < body_duration:
        short = out.parent / "body_short.mp4"
        render_segment(source, short, 0, duration)
        media.ff("-i", short, "-vf", f"tpad=stop_mode=clone:stop_duration={body_duration}",
                 "-af", "apad", "-t", body_duration, "-c:v", "libx264", "-preset", "veryfast", body)
    else:
        render_segment(source, body, 0, body_duration, speed=speed)
    parts.append(body)
    join_segments(parts, out, seconds)



def join_segments(parts, out, duration=None):
    playlist = out.with_suffix(".ffconcat")
    playlist.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    length = ["-t", duration] if duration is not None else []
    media.ff("-f", "concat", "-safe", "1", "-i", playlist, *length,
             "-c", "copy", "-movflags", "+faststart", out)


VEO_LENGTHS = (4, 6, 8)


def veo_clip(run, index, prompt, keyframe, needed_s, ledger, *, attempt=0, text_fallback=True, generate_audio=True,
             speech=False):
    """Animate one keyframe into a real Veo clip (image-to-video). Cached, resumable, rate-limit safe.

    Returns the clip path. Clip length = shortest Veo length covering the voice line (max 8 s);
    the assembler trims or holds the last frame to match exactly.
    """
    import httpx

    stem = (f"motion{index}" + ("_speech" if speech else "" if generate_audio else "_silent")
            + (f"_retry{attempt}" if attempt else ""))
    out = run / f"{stem}.mp4"
    if out.exists():
        return out
    seconds = next((s for s in VEO_LENGTHS if s >= needed_s), VEO_LENGTHS[-1])
    key = os.environ["VERTEX_API_KEY"]
    project = os.environ.get("VERTEX_PROJECT", "psychic-kite-516510-f7")
    region = "us-central1"
    model, per_s = config.VEO_TIERS.get(config.VEO_TIER, config.VEO_TIERS["fast"])
    url = f"https://{region}-aiplatform.googleapis.com/v1/projects/{project}/locations/{region}/publishers/google/models/{model}"
    cost = seconds * per_s
    op_file = run / f"{stem}_operation{'' if keyframe is not None else '_text'}.txt"
    direction = prompt.strip()
    if generate_audio and not speech:
        direction += " Natural scene ambience only."
    instance = {"prompt": direction}
    if keyframe is not None:
        instance["image"] = {"bytesBase64Encoded": base64.b64encode(keyframe.read_bytes()).decode(), "mimeType": "image/png"}
    payload = {"instances": [instance],
               "parameters": {"aspectRatio": "9:16", "durationSeconds": seconds, "resolution": "1080p" if config.VEO_TIER == "premium" else "720p",
                              "sampleCount": 1, "generateAudio": generate_audio,
                              "negativePrompt": "letterboxing, captions, watermarks, abrupt scene changes, flickering"}}
    with httpx.Client(timeout=90, transport=httpx.HTTPTransport(retries=2),
                      headers={"x-goog-api-key": key}) as client:
        if op_file.exists():
            operation = op_file.read_text()
        else:
            ledger.check(cost)
            for wait in (15, 30, 60, 90, None):
                response = client.post(url + ":predictLongRunning", json=payload)
                if response.status_code not in (429, 500, 503) or wait is None:
                    break
                print(f"   Veo busy (HTTP {response.status_code}), retrying in {wait}s")
                time.sleep(wait)
            if not response.is_success:
                raise RuntimeError(f"Veo rejected shot {index + 1} (HTTP {response.status_code}): {response.text[:200]}")
            operation = response.json()["name"]
            op_file.write_text(operation)
            ledger.add("motion", model, cost, f"shot {index + 1}, {seconds}s clip")
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            response = client.post(url + ":fetchPredictOperation", json={"operationName": operation})
            if response.status_code in (429, 500, 503):
                time.sleep(15)
                continue
            if not response.is_success:
                raise RuntimeError(f"Veo status check failed for shot {index + 1} (HTTP {response.status_code}).")
            result = response.json()
            if result.get("done"):
                if "error" in result:
                    op_file.unlink(missing_ok=True)  # let a retry resubmit
                    err = str(result["error"])
                    if text_fallback and keyframe is not None and "input image" in err:
                        # Veo's image filter has false positives (e.g. groups of people in a cartoon).
                        # Fall back to text-to-video so the reel still gets real motion.
                        print(f"   shot {index + 1}: keyframe refused by Veo filter, animating from text instead")
                        return veo_clip(run, index, prompt, None, needed_s, ledger,
                                        attempt=attempt, generate_audio=generate_audio)
                    raise RuntimeError(f"Veo failed on shot {index + 1}: {err[:200]}")
                videos = result.get("response", {}).get("videos", [])
                if not videos or not videos[0].get("bytesBase64Encoded"):
                    op_file.unlink(missing_ok=True)
                    why = result.get("response", {}).get("raiMediaFilteredReasons") or "no reason given"
                    if text_fallback and keyframe is not None:
                        print(f"   shot {index + 1}: Veo filtered the image version ({why}); trying from text")
                        return veo_clip(run, index, prompt, None, needed_s, ledger,
                                        attempt=attempt, generate_audio=generate_audio)
                    raise RuntimeError(f"Veo filtered shot {index + 1}: {str(why)[:160]}")
                tmp = out.with_suffix(".tmp")
                tmp.write_bytes(base64.b64decode(videos[0]["bytesBase64Encoded"]))
                tmp.replace(out)
                return out
            time.sleep(8)
    raise RuntimeError("Veo is still processing. Start the same job again to resume without paying twice.")
