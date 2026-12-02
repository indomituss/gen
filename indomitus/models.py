"""Thin wrappers around each AI provider. Subscriptions run headless via their CLIs."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from dotenv import load_dotenv

from . import config

load_dotenv(config.ROOT / ".env")
LAST_USAGE = {"tin": 0, "tout": 0}   # token usage of the most recent call, read by the ledger


def _extract_json(text):
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S) or re.search(r"(\{.*\}|\[.*\])", text, re.S)
    if not m:
        raise ValueError("no JSON in model output:\n" + text[:500])
    return json.loads(m.group(1))


def claude(prompt, timeout=240):
    LAST_USAGE.update(tin=0, tout=0)
    exe = shutil.which("claude.cmd") or shutil.which("claude") or "claude"
    r = subprocess.run([exe, "-p", "--model", "sonnet", "--tools", "", "--max-turns", "1", "--output-format", "json"],
                       input=prompt, capture_output=True,
                       text=True, encoding="utf-8", timeout=timeout)
    if r.returncode:
        raise RuntimeError("claude failed: " + r.stderr[:300])
    j = json.loads(r.stdout)
    u = j.get("usage", {})
    LAST_USAGE.update(tin=u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                      + u.get("cache_creation_input_tokens", 0), tout=u.get("output_tokens", 0))
    return j.get("result", "").strip()


def _astra(prompt, timeout=300, images=()):
    LAST_USAGE.update(tin=0, tout=0)
    exe = shutil.which("codex.cmd") or shutil.which("codex")
    if not exe:
        raise RuntimeError("Codex CLI is not installed")
    r = subprocess.run(
        [exe, "exec", "--skip-git-repo-check", "--ephemeral", "--json",
         "-m", config.CODEX_MODEL, "-s", "read-only",
         *[arg for img in images for arg in ("-i", str(img))], "-"],
        input="Return only the requested content. Do not use tools or inspect files.\n\n" + prompt, capture_output=True, text=True, encoding="utf-8",
        timeout=timeout, cwd=config.ROOT)
    messages, errors = [], []
    for line in r.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "item.completed":
            item = event.get("item", {})
            if item.get("type") == "agent_message":
                messages.append(item.get("text", ""))
        if event.get("type") == "turn.completed":
            usage = event.get("usage", {})
            LAST_USAGE.update(tin=usage.get("input_tokens", 0), tout=usage.get("output_tokens", 0))
        if event.get("type") in {"error", "turn.failed"}:
            errors.append(str(event.get("message") or event.get("error")))
    if r.returncode or errors or not messages:
        raise RuntimeError("Astra call failed: " + ("; ".join(errors) or r.stderr[-500:] or "no final response"))
    return messages[-1].strip()


_CLIENT = None


def _gemini():
    """One shared client: a throwaway client gets garbage-collected and closes mid-request."""
    global _CLIENT
    if _CLIENT is None:
        from google import genai
        vk = os.environ.get("VERTEX_API_KEY")  # Vertex = free-trial credits; AI Studio key = free tier
        _CLIENT = genai.Client(vertexai=True, api_key=vk) if vk else genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _CLIENT


def gemini_text(prompt):
    return _gemini().models.generate_content(model=config.ROUTES["gemini_text"], contents=prompt).text


def gemini_image(prompt, out: Path):
    """Returns True if an image was written. Free tier may have no image quota -> False."""
    import time
    from google.genai import types
    LAST_USAGE.update(tin=0, tout=0)
    # Vertex trial projects have a small per-minute image quota: back-to-back shots hit 429.
    # Rate limits and network blips are temporary, so wait and retry instead of failing the reel.
    waits = [10, 20, 40, 60]
    for attempt in range(len(waits) + 1):
        try:
            r = _gemini().models.generate_content(
                model=config.ROUTES["image"], contents=prompt,
                config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                                   image_config=types.ImageConfig(aspect_ratio="9:16")))
            um = r.usage_metadata
            LAST_USAGE.update(tin=getattr(um, "prompt_token_count", 0) or 0,
                              tout=getattr(um, "candidates_token_count", 0) or 0)
            parts = (r.candidates[0].content.parts or []) if r.candidates and r.candidates[0].content else []
            for part in parts:
                if part.inline_data:
                    out.write_bytes(part.inline_data.data)
                    return True
            reason = r.candidates[0].finish_reason if r.candidates else r.prompt_feedback
            print(f"   image refused (no image returned): {reason}")
            return False  # content refusal: retrying the same prompt won't help
        except Exception as e:
            msg = str(e)
            transient = any(s in msg for s in ("429", "RESOURCE_EXHAUSTED", "500", "503", "UNAVAILABLE", "SSL", "EOF", "timed out", "Connection"))
            if not transient or attempt == len(waits):
                print("   image failed:", msg[:160])
                return False
            print(f"   Google busy (rate limit), retrying in {waits[attempt]}s…")
            time.sleep(waits[attempt])
    return False


async def _tts(text, voice, rate, pitch, out):
    import edge_tts
    await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(str(out))


def tts(text, out: Path, language="english", style="sarcastic"):
    import asyncio
    s = config.VOICE_STYLE.get(style, config.VOICE_STYLE["default"])
    asyncio.run(_tts(text, config.VOICES.get(language, config.VOICES["english"]), s["rate"], s["pitch"], out))


extract_json = _extract_json


# ---------------- Vertex REST helpers (US/global regions; the SDK picks a region lacking these) ----------------
def _vertex_url(location, model, verb):
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    project = os.environ.get("VERTEX_PROJECT", "psychic-kite-516510-f7")
    return f"https://{host}/v1/projects/{project}/locations/{location}/publishers/google/models/{model}:{verb}"


def _vertex_post(location, model, verb, body, timeout=180):
    import time as _t
    import httpx
    for wait in (10, 20, 40, 60, None):
        try:
            r = httpx.post(_vertex_url(location, model, verb), json=body, timeout=timeout,
                           headers={"x-goog-api-key": os.environ["VERTEX_API_KEY"]})
        except httpx.HTTPError as e:
            if wait is None:
                raise RuntimeError(f"{model}: network error {e}")
            _t.sleep(wait); continue
        if r.status_code in (429, 500, 503) and wait is not None:
            print(f"   {model} busy ({r.status_code}), retrying in {wait}s"); _t.sleep(wait); continue
        if r.status_code != 200:
            raise RuntimeError(f"{model} HTTP {r.status_code}: {r.text[:200]}")
        return r.json()


GEMINI_VOICES = {  # prebuilt Gemini TTS voices and their character
    "Charon": "deep, dramatic male narrator", "Fenrir": "excitable, energetic male", "Orus": "firm, commanding male",
    "Puck": "upbeat, playful male", "Algenib": "gravelly older male", "Enceladus": "breathy, nervous male",
    "Umbriel": "easy-going male", "Iapetus": "clear, plain male", "Sadachbia": "lively, cheeky male",
    "Kore": "firm, strict female", "Gacrux": "mature, authoritative female", "Leda": "youthful female",
    "Zephyr": "bright, cheerful female", "Aoede": "breezy female", "Sulafat": "warm female",
    "Despina": "smooth female news reporter",
}


def gemini_tts(text, voice, out: Path, direction="", model="gemini-2.5-flash-tts"):
    """One line of character speech as WAV. `direction` = acting note (e.g. 'panicking, fast')."""
    import base64, wave
    prompt = (f"Performance direction (do not speak): {direction}\n"
              f"Read only the following transcript, verbatim and without introduction:\n{text}"
              if direction else text)
    j = _vertex_post("global", model, "generateContent", {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice if voice in GEMINI_VOICES else "Charon"}}}}})
    data = base64.b64decode(j["candidates"][0]["content"]["parts"][0]["inlineData"]["data"])
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(data)
    return out


def lyria_music(prompt, out: Path):
    """~30 s instrumental track from Google's Lyria (original, no copyright issues)."""
    import base64
    j = _vertex_post("us-central1", "lyria-002", "predict", {
        "instances": [{"prompt": prompt, "negative_prompt": "vocals, singing, speech"}], "parameters": {"sample_count": 1}})
    pred = j["predictions"][0]
    out.write_bytes(base64.b64decode(pred.get("bytesBase64Encoded") or pred.get("audioContent")))
    return out


def gemini_image_refs(prompt, out: Path, refs=()):
    """Nano Banana with reference images (character sheets) for consistent characters across shots."""
    import time as _t
    from google.genai import types
    contents = [types.Part.from_bytes(data=Path(r).read_bytes(), mime_type="image/png") for r in refs] + [prompt]
    for wait in (10, 20, 40, 60, None):
        try:
            r = _gemini().models.generate_content(
                model=config.ROUTES["image"], contents=contents,
                config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                                   image_config=types.ImageConfig(aspect_ratio="9:16")))
            parts = (r.candidates[0].content.parts or []) if r.candidates and r.candidates[0].content else []
            for part in parts:
                if part.inline_data:
                    out.write_bytes(part.inline_data.data)
                    return True
            print("   image refused:", r.candidates[0].finish_reason if r.candidates else r.prompt_feedback)
            return False
        except Exception as e:
            msg = str(e)
            if wait is None or not any(s in msg for s in ("429", "RESOURCE_EXHAUSTED", "500", "503", "SSL", "EOF", "timed out")):
                print("   image failed:", msg[:160]); return False
            print(f"   Google busy, retrying in {wait}s"); _t.sleep(wait)
    return False


def gemini_watch(video: Path, prompt: str, model="gemini-3.5-flash", mime="video/mp4"):
    """Gemini watches a clip (motion + audio) and answers; used by the shot reviewer."""
    import time as _t
    from google.genai import types
    for wait in (10, 20, 40, None):
        try:
            r = _gemini().models.generate_content(
                model=model, contents=[types.Part.from_bytes(data=Path(video).read_bytes(), mime_type=mime), prompt])
            return r.text
        except Exception as e:
            if wait is None:
                raise
            _t.sleep(wait)


_ASTRA_DOWN_UNTIL = 0.0  # when ChatGPT's usage limit is hit, skip Astra for a while instead of failing every call


def codex(prompt, timeout=300, images=()):
    """Astra (ChatGPT) first; if it is unavailable (usage limit, outage) fall back automatically:
    text -> Claude, text+images -> Gemini Flash (which can see the images)."""
    import time as _t
    global _ASTRA_DOWN_UNTIL
    if _t.time() >= _ASTRA_DOWN_UNTIL:
        try:
            return _astra(prompt, timeout=timeout, images=images)
        except Exception as exc:
            msg = str(exc).lower()
            if "usage limit" in msg or "rate limit" in msg or "429" in msg:
                _ASTRA_DOWN_UNTIL = _t.time() + 1800
            print(f"   Astra unavailable ({str(exc)[:70]}); falling back")
    if images:
        from google.genai import types
        parts = [types.Part.from_bytes(data=Path(i).read_bytes(), mime_type="image/png") for i in images] + [prompt]
        r = _gemini().models.generate_content(model="gemini-3.5-flash", contents=parts)
        LAST_USAGE.update(tin=0, tout=0)
        return r.text
    return claude(prompt, timeout=max(timeout, 240))
