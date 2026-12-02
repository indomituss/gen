"""Structured direction and evidence-based review for Animated Story."""
import json
import tempfile
import subprocess
from pathlib import Path

from . import media, models

FRAME_DEFECTS = {"uncanny_or_cartoonish", "collage", "wrong_character", "severe_artifact", "garbled_text", "missing_subject"}
MOTION_DEFECTS = {"uncanny_or_cartoonish", "frozen", "identity_change", "severe_artifact", "missing_action", "black_bars", "unwanted_speech", "broken_contact", "lighting_flicker"}
VIDEO_REVIEW_ESTIMATE = 0.01


def direct_shots(style, characters, shots, ledger, *, brief=""):
    brief = json.dumps({"request": brief, "style": style, "characters": characters, "shots": shots}, ensure_ascii=False)
    prompt = (
        "Direct each shot in this vertical comedy reel. Preserve the script and character designs. Carry the exact full names of requested people into each applicable keyframe and motion prompt. A different person is a material error. "
        "Return a JSON array in the same order, one object per shot with three strings: "
        "keyframe (single opening composition), motion (one achievable physical action, camera and timing; specify starting grip, weight shift, and a readable final pose. Use an early action beat, keep the original frame composition, and omit repeated descriptions of faces, clothing and lighting), "
        "delivery (specific emotion, emphasis and rhythm for a separate voice synthesizer). "
        "For on-screen speakers describe mouth movement without requesting generated speech. "
        "Do not add text to the frame. Production brief: " + brief
    )
    result = models.extract_json(models.codex(prompt, timeout=400))
    if (not isinstance(result, list) or len(result) != len(shots)
            or not all(isinstance(item, dict) and all(isinstance(item.get(key), str) and item[key].strip()
                       for key in ("keyframe", "motion", "delivery")) for item in result)):
        raise ValueError("Astra must return one complete direction per shot.")
    ledger.add("direction", "astra", 0, "batched direction", **models.LAST_USAGE)
    return result


def _verdict(response, defects, *, timed=False, max_second=4):
    result = models.extract_json(response)
    if not isinstance(result, dict):
        return {"status": "unavailable"}
    if result.get("status") == "pass":
        return {"status": "pass"}
    if (result.get("status") == "reject" and result.get("defect") in defects
            and all(isinstance(result.get(key), str) and result[key].strip() for key in ("problem", "fix"))
            and (not timed or (type(result.get("second")) in (int, float) and 0 <= result["second"] <= max_second))):
        return result
    return {"status": "unavailable"}


def _prompt(intent, defects):
    return (
        "Review this material for blocking defects only: would a viewer find it broken or unwatchable? "
        "PASS if the shot is watchable and roughly matches the idea, even if timing, exact poses, start positions, "
        "gestures or lip movement differ from the plan. Only reject a clear failure a normal viewer would notice. "
        "Return JSON with status pass, reject or unavailable. A reject must include defect (one of "
        + ", ".join(sorted(defects)) + "), problem (concrete visible or audible evidence), "
        "fix (specific instruction), and second (timestamp for video). "
        + (" This shot must look like real-life phone footage, not a movie: reject with uncanny_or_cartoonish if it looks staged and cinematic, or skin looks plastic or "
           "waxy, faces look CGI or doll-like, or motion looks rubbery." if "photoreal" in intent.casefold() else "")
        + " The intended shot is: " + intent
    )


def review_frame(frame, refs, intent, ledger):
    try:
        response = models.codex(
            "First image is the proposed opening frame. Subsequent images are reference sheets. "
            + _prompt(intent, FRAME_DEFECTS), images=[frame, *refs]
        )
    except Exception:
        return {"status": "unavailable"}
    ledger.add("frame_review", "astra", 0, "opening frame", **models.LAST_USAGE)
    try:
        return _verdict(response, FRAME_DEFECTS)
    except ValueError:
        return {"status": "unavailable"}


def review_motion(clip, intent, ledger, *, needed_s=4, require_audio=True):
    from .studio_media import VEO_LENGTHS

    expected = next((length for length in VEO_LENGTHS if length >= needed_s), VEO_LENGTHS[-1])
    try:
        checks = media.file_checks(clip)
        if not checks["has_video"] or (require_audio and not checks["has_audio"]) or not expected - 0.2 <= checks["duration_s"] <= expected + 0.3:
            return {"status": "reject", "defect": "invalid_media",
                    "problem": f"Expected {expected} seconds of video" + (" with audio." if require_audio else "."),
                    "fix": "Deliver the full moving shot with natural scene audio."}
        motion_check = subprocess.run(
            [media.executable("ffmpeg"), "-hide_banner", "-nostats", "-i", str(clip),
             "-t", str(min(needed_s, expected)), "-an", "-vf", "scale=180:-2,freezedetect=n=-55dB:d=0.65",
             "-f", "null", "-"], capture_output=True, text=True, errors="replace", check=True,
        )
        if "lavfi.freezedetect.freeze_start:" in motion_check.stderr:
            return {"status": "reject", "defect": "frozen", "problem": "Local check detected a frozen segment.",
                    "fix": "Keep the subject visibly moving through the usable portion of the shot."}
        with tempfile.TemporaryDirectory() as directory:
            proxy = Path(directory) / "review.mp4"
            media.ff("-i", clip, "-t", min(needed_s, expected), "-vf", "scale=360:-2,fps=15", "-c:v", "libx264", "-preset", "fast",
                     "-crf", "26", "-c:a", "aac", "-ac", "1", "-b:a", "48k", proxy)
            ledger.check(VIDEO_REVIEW_ESTIMATE)
            response = models.gemini_watch(proxy, _prompt(intent, MOTION_DEFECTS)
                                           + " Ignore the audio. For realistic shots check stable faces and wardrobe and that the visual gag is readable.")
    except Exception:
        return {"status": "unavailable"}
    ledger.add("motion_review", "gemini-flash", VIDEO_REVIEW_ESTIMATE, "estimated proxy review")
    try:
        return _verdict(response, MOTION_DEFECTS, timed=True, max_second=min(needed_s, expected))
    except ValueError:
        return {"status": "unavailable"}


def direct_voice(shots, ledger):
    spoken = [(i, {"line": shot["line"], "speaker": shot["speaker"], "acting": shot.get("acting", "")})
              for i, shot in enumerate(shots) if shot.get("line") and shot.get("speaker") != "none"]
    if not spoken:
        return {}
    prompt = (
        "Direct these spoken lines for a natural comedy performance. Return only a JSON array of short "
        "delivery instructions, one string per line in the same order. Give a pace, one clear emphasis "
        "and the speaker's intent. Keep the direction separate from the transcript. "
        + json.dumps([item for _, item in spoken], ensure_ascii=False)
    )
    try:
        directions = models.extract_json(models.claude(prompt))
        if not isinstance(directions, list) or len(directions) != len(spoken) or not all(
            isinstance(note, str) and note.strip() for note in directions
        ):
            raise ValueError("Invalid Claude voice directions.")
        ledger.add("voice_direction", "claude-sonnet", 0, "batched performance notes", **models.LAST_USAGE)
        return {str(index): note for (index, _), note in zip(spoken, directions)}
    except (RuntimeError, ValueError, OSError):
        return {"status": "unavailable"}
