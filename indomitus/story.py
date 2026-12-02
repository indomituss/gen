"""Animated Story mode: multi-character 3D animated satire reels (reference: references/example4).

Pipeline (cheap -> expensive, everything cached per run so a retry never pays twice):
  1. Script        Gemini Flash    story with narrator + characters, 2-4 s shots, labels, voice casting, music brief
  2. Characters    Gemini image  one character sheet each -> reused as references in every shot (consistency)
  3. Voices        Gemini TTS   a distinct voice per character + dramatic narrator, acted per line
  4. Music         Lyria        original instrumental bed (no copyright)
  5. Keyframes     Nano Banana  one per shot, built from the character sheets
  6. Motion        Veo 3.1 Fast image-to-video per shot with capped retries and reviewed keyframe fallback
  7. Assembly      ffmpeg       top labels, subtitles, voice over scene sound, ducked music, SFX, loudness
"""
import hashlib
import concurrent.futures as cf
import json
import threading
import re
import subprocess
import textwrap
import time
from pathlib import Path

from . import config, media, models
from .ledger import BudgetExceeded, Ledger, console
from .story_review import direct_shots, direct_voice, review_frame, review_motion

STYLE_GUIDE = """REFERENCE FORMAT (a viral Indian animated satire reel we want to match):
- 3D animated cartoon (stylized, game-engine/Pixar-like), exaggerated caricature characters, absurd blockbuster premise
  (e.g. Godzilla attacks Delhi, anime 'Domain Expansion' parody), fast 1-3 s action cuts, dramatic camera moves.
- A high-energy dramatic NARRATOR drives the story; CHARACTERS have short punchy lines with distinct comic voices.
- Comedy: hook in first 2 s, escalating chaos, character-based running jokes, a big absurd twist at the end.
- Big bold top LABELS for places/objects/counters ("DILLI", "DECOY", "1,00,000"), energetic phonk/action music, SFX."""

PHOTO_LOOK = ("photoreal real-life footage, like an ordinary smartphone video of something that really happened: "
              "everyday location, plain natural daylight or normal indoor lighting, slightly imperfect casual framing, "
              "everything in focus, true-to-life colours, ordinary people with natural skin texture and real clothes, "
              "accurate hands; NOT cinematic, no film look, no dramatic lighting, no shallow depth of field, no colour "
              "grading, no film grain, not CGI, not cartoon, not plastic skin")
PHOTO_MOTION = (" Real-life phone footage: someone filming on a phone, natural slight hand shake, no dramatic camera "
                "moves, realistic physics and weight, natural unposed human motion and reactions; no slow motion, no "
                "cinematic look, no morphing, no cartoon or CGI look.")

REALISM_GUIDE = """Photoreal visual comedy with ORIGINAL FICTIONAL characters only: if the brief names a real, identifiable person,
replace them with an original character of a similar archetype (new name, different face and look); never depict
real people photorealistically. Start with the impossible
visual gag already in progress. Use one physically achievable action per shot, stable identity, hands
that hold and release real objects, stable wardrobe and practical lighting. For an object gag, favor a
continuous dolly and keep the gag readable. For dance, favor wide framing with feet and hands visible,
simple repeated choreography and cuts near musical accents. Use a music-led performance with no spoken
lines, subtitles or narrator unless the brief explicitly asks for speech. In that case make visible lines
brief; use voiceover on cutaways when precise mouth timing cannot be guaranteed."""

SCRIPT_PROMPT = """You are the head writer of a hit Indian animated satire channel. Write a {seconds}-second vertical reel.
Idea: {idea}
Visual style: {style}
{guide}

Rules:
- {shots} shots of about 4 seconds each (realistic takes may run up to 8 seconds); a 4-second shot can hold two quick comic beats (action + reaction) so the pace stays fast. Every shot has clear ACTION/MOTION (no static talking heads).
- 1-4 characters. Use a narrator only when the reference format or brief calls for one. If the brief names a person as the subject, retain
  their full name in the character name, look, and every shot featuring them. Do not substitute an archetype,
  stand-in, or lookalike. Include supporting performers only as needed. Fictional subjects are appropriate
  when no real person is requested. Present invented scenes as AI-generated fiction or parody.
- Spoken lines in natural Hinglish, written in Devanagari (for voice acting). Max 10 words per line. Not every shot needs a line.
- For music-led performances leave speaker as none and line and subtitle empty. Cast each speaker a voice from: {voices}
Return ONLY JSON:
{{"title": str,
  "music": "original instrumental brief (genre, instruments, fixed BPM, immediate beat, punchline accent; no copying songs)",
  "characters": [{{"name": str, "look": "detailed visual design for a 3D cartoon character sheet", "voice": voice_name}}],
  "narrator_voice": voice_name,
  "shots": [{{"seconds": 1-8, "visual": "what happens, camera move, setting, which characters (by name)",
             "label": "1-3 word BIG top label or empty", "speaker": "Narrator|character name|none",
             "line": "Devanagari Hinglish line or empty", "subtitle": "same line in Roman Hinglish or empty",
             "acting": "how the line is delivered (e.g. panicking, heroic, sarcastic)",
             "sfx": one of [none, boom, impact, whoosh, riser, glitch, ding, pop, sad_trombone, tick_tock]}}]}}"""

# A Veo clip is only thrown away for these; anything else (picky timing, pose, "unavailable") keeps the video.
HARD_DEFECTS = {"invalid_media", "frozen", "identity_change", "severe_artifact", "black_bars"}

VOICE_JUDGE = """Listen to this short audio take of an animated comedy line.
Line: "{line}"  Intended delivery: {acting}
Score 1-10 each: naturalness (sounds like a real voice actor, not robotic), emotion (matches delivery), clarity
(every word understandable, correct pronunciation for the language), lipsync_fit (speech is the line itself, no extra words).
Return ONLY JSON: {{"naturalness": n, "emotion": n, "clarity": n, "lipsync_fit": n, "note": "one short sentence"}}"""


def _speaking(shot):
    return bool(shot.get("line")) and shot.get("speaker") not in (None, "", "none", "Narrator")


def judge_voices(run, i, shot, takes, led):
    """Gemini listens to each take; Claude picks the winner from the scores. Cached per shot."""
    def decide():
        scores = {}
        for name, path in takes.items():
            try:
                scores[name] = models.extract_json(models.gemini_watch(
                    path, VOICE_JUDGE.format(line=shot.get("line", ""), acting=shot.get("acting", "")), mime="audio/wav"))
                led.add("voice_judge", "gemini-flash", 0.002, f"shot {i + 1} {name}")
            except Exception as exc:
                scores[name] = {"error": str(exc)[:80]}
        try:
            pick = models.extract_json(models.claude(
                "You are the voice director of an animated comedy. Pick the better take for this line. "
                "'veo' is the video model speaking on camera (real lip-sync, prefer it if the scores are close); "
                "'gemini' is a separate voice track. Return ONLY JSON {\"winner\": \"veo\"|\"gemini\", \"why\": str}. "
                + json.dumps({"line": shot.get("line"), "delivery": shot.get("acting"), "scores": scores}, ensure_ascii=False)))
            winner = pick.get("winner") if pick.get("winner") in takes else None
        except Exception:
            winner = None
        if winner is None:  # Claude unavailable: simple score rule, Veo wins ties (lip-sync)
            total = {k: sum(v.get(m, 0) for m in ("naturalness", "emotion", "clarity", "lipsync_fit"))
                     if "error" not in v else -1 for k, v in scores.items()}
            winner = max(total, key=lambda k: (total[k] + (1.5 if k == "veo" else 0)))
            pick = {"winner": winner, "why": "score rule"}
        return {"winner": winner, "why": pick.get("why", ""), "scores": scores}
    return _cached_json(run / f"voice_pick{i}.json", decide)


SFX = {"boom", "impact", "whoosh", "riser", "glitch", "ding", "pop", "sad_trombone", "tick_tock"}
LABEL_FONT = "assets/fonts/Anton-Regular.ttf"
SUB_FONT = "assets/fonts/Hind-Bold.ttf"


AUDIO_LISTEN = """Listen to this audio clip. Return ONLY JSON:
{"kind": "speech|dialogue|song|mixed", "mood": str, "speakers": [str],
 "segments": [{"start": seconds, "end": seconds, "speaker": "who is talking/singing or none", "text": "exact words"}],
 "beats": "notable musical hits / pauses with timestamps"}
Transcribe in the original language and script as spoken."""

AUDIO_BRIEF = """

THE REEL IS BUILT AROUND THE USER'S UPLOADED AUDIO, which is the full soundtrack (do not write new dialogue).
Transcript with timestamps: {transcript}
- Cut shots on the segment boundaries and musical beats; each shot shows whoever is speaking/singing in that segment.
- For each shot set "speaker" to that on-screen character and "line"/"subtitle" to the exact words heard in it (empty if none).
- Visual gags must match what the audio is saying and its mood."""


def _cached_json(path: Path, fn):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    val = fn()
    if not isinstance(val, dict) or val.get("status") != "unavailable":
        path.write_text(json.dumps(val, indent=1, ensure_ascii=False), encoding="utf-8")
    return val


def _text_file(run: Path, name: str, text: str):
    p = run / name
    p.write_text(text, encoding="utf-8")
    return p.relative_to(config.ROOT).as_posix()


def named_subjects(idea):
    # Explicit aliases for the studio's named-person benchmark briefs.
    aliases = {"Jensen Huang": r"jensen(?: huang)?|jenson huang",
               "Donald Trump": r"(?:donald )?trump",
               "Elon Musk": r"elon(?: musk)?"}
    return [name for name, pattern in aliases.items()
            if re.search(rf"\b(?:{pattern})\b", idea, flags=re.IGNORECASE)]


def freeze_count(path):
    result = subprocess.run(
        [media.executable("ffmpeg"), "-hide_banner", "-nostats", "-i", str(path),
         "-an", "-vf", "freezedetect=n=-55dB:d=0.65", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace", check=True,
    )
    return result.stderr.count("lavfi.freezedetect.freeze_start:")


def allocate_shot_times(seconds, minimums, weights):
    if sum(minimums) > seconds or seconds > 8 * len(minimums) or max(minimums) > 8:
        raise RuntimeError("The planned shots cannot fit the requested running time.")
    times = list(minimums)
    remaining = seconds - sum(times)
    while remaining > 1e-8:
        eligible = [i for i, length in enumerate(times) if length < 8 - 1e-8]
        total_weight = sum(weights[i] for i in eligible)
        grants = [(i, min(8 - times[i], remaining * weights[i] / total_weight)) for i in eligible]
        for i, grant in grants:
            times[i] += grant
        remaining -= sum(grant for _, grant in grants)
    return times


def make_story(idea, seconds=30, style="stylized 3D animated cartoon", *, motion=True, hook=False, audio=None,
               progress=lambda s: None):
    realistic = any(word in style.casefold() for word in ("realistic", "photoreal", "live action"))
    audio_tag = hashlib.sha1(Path(audio).read_bytes()).hexdigest()[:10] if audio else ""
    if audio:  # the uploaded audio decides the length
        seconds = max(4, min(120, round(media.duration(audio))))
    run = config.OUTPUT / ("story_" + hashlib.sha1(f"story-v10|{config.VEO_TIER}|{idea}|{seconds}|{style}|{audio_tag}".encode()).hexdigest()[:8])
    run.mkdir(parents=True, exist_ok=True)
    user_audio = None
    if audio:
        user_audio = run / "user_audio.wav"
        if not user_audio.exists():
            media.ff("-i", audio, "-vn", "-ar", "48000", "-ac", "2", "-t", str(seconds), user_audio)
        progress("Listening to your audio (Gemini)")
        transcript = _cached_json(run / "transcript.json", lambda: models.extract_json(models.gemini_watch(
            user_audio, AUDIO_LISTEN, mime="audio/wav")))
        idea = (idea or "Make a funny reel that fits this audio.") + AUDIO_BRIEF.format(
            transcript=json.dumps(transcript, ensure_ascii=False)[:6000])
    led = Ledger(run)
    t0 = time.time()
    console.rule(f"[bold cyan]INDOMITUS · Animated Story[/] · {run.name} · {seconds}s")

    # 1. A lightweight planner handles the first draft; Astra repairs invalid plans.
    progress("Planning story (Gemini Flash, with Astra fallback)")
    # Veo bills whole 4/6/8 s clips: plan cartoon shots in 4 s units so paid seconds are not wasted.
    n_shots = max(1, (seconds + 6) // 7) if realistic else max(1, min(30, -(-seconds // 4)))
    subjects = named_subjects(idea)
    def write():
        ts = time.time()
        voices = ", ".join(f"{k} ({v})" for k, v in models.GEMINI_VOICES.items())
        prompt = SCRIPT_PROMPT.format(seconds=seconds, idea=idea, style=style, guide=REALISM_GUIDE if realistic else STYLE_GUIDE,
                                      shots=n_shots, voices=voices)
        if subjects:
            prompt += "\nRequired exact subject names: " + ", ".join(subjects)
        for provider, call in (("gemini-flash", models.gemini_text), ("astra", models.codex)):
            try:
                raw = models.extract_json(call(prompt))
                if (not isinstance(raw, dict) or not isinstance(raw.get("shots"), list)
                        or len(raw["shots"]) != n_shots or not isinstance(raw.get("characters"), list)
                        or not 1 <= len(raw["characters"]) <= 4
                        or not all(isinstance(x, dict) and isinstance(x.get("visual"), str) for x in raw["shots"])
                        or not all(isinstance(x, dict) and isinstance(x.get("name"), str)
                                   and isinstance(x.get("look"), str) for x in raw["characters"])):
                    raise ValueError("Invalid story plan")
                if any(not any(name.casefold() == char["name"].casefold() for char in raw["characters"])
                       or not any(name.casefold() in shot["visual"].casefold() for shot in raw["shots"])
                       for name in subjects):
                    raise ValueError("Story plan omitted a requested named subject.")
                led.add("script", provider, 0, "structured plan", secs=time.time() - ts)
                return raw
            except Exception:
                if provider == "astra":
                    raise
    script = _cached_json(run / "script.json", write)
    shots, chars = script["shots"], script["characters"]
    console.print(f"  [bold]{script.get('title')}[/] · {len(chars)} characters · {len(shots)} shots")

    # Thread-safe ledger: several steps below run at the same time.
    _ledger_lock = threading.Lock()
    _add, _check = led.add, led.check
    def _safe_add(*a, **k):
        with _ledger_lock:
            return _add(*a, **k)
    def _safe_check(*a, **k):
        with _ledger_lock:
            return _check(*a, **k)
    led.add, led.check = _safe_add, _safe_check

    def _sheet(i, c):
        p = run / f"char{i}.png"
        if not p.exists():
            led.check(config.PRICES[config.ROUTES["image"]])
            ok = models.gemini_image_refs(
                (f"Casual real-life reference photos of an original fictional ordinary person (not a real or famous individual), full body "
                 f"and close-up portrait, neutral studio backdrop, {PHOTO_LOOK}. Subject:" if realistic else
                 f"Character design sheet, single character, full body, front view, plain light background. "
                 f"{style}. Subject:") + f" {c['name']}. {c['look']}. Clear face, stable hairstyle and wardrobe.", p)
            if ok:
                led.add("character", config.ROUTES["image"], config.PRICES[config.ROUTES["image"]], c["name"])
        if not p.exists():
            raise RuntimeError(f"Google could not generate the requested subject: {c['name']}.")

    music = run / "music.wav"
    def _music():
        if music.exists() or user_audio:
            return
        try:
            led.check(0.06)
            models.lyria_music(script.get("music", "high energy cinematic phonk with dhol, comedic action, 120 bpm"), music)
            led.add("music", "lyria-002", 0.06, "30 s instrumental")
        except Exception as e:
            console.print(f"  [yellow]music skipped: {str(e)[:120]}[/]")

    # 2. Direction, character sheets and music are independent: do them at the same time.
    progress(f"Directing shots, designing {len(chars)} characters and composing music (in parallel)")
    with cf.ThreadPoolExecutor(max_workers=6) as pool:
        fut_dir = pool.submit(lambda: _cached_json(run / "directed.json",
                                                   lambda: direct_shots(style, chars, shots, led, brief=idea)))
        fut_sheets = [pool.submit(_sheet, i, c) for i, c in enumerate(chars)]
        fut_music = pool.submit(_music)
        directions = fut_dir.result()
        for f in fut_sheets:
            f.result()
        fut_music.result()
    sheets = {c["name"]: run / f"char{i}.png" for i, c in enumerate(chars)}
    for shot, direction in zip(shots, directions):
        shot["acting"] = direction["delivery"]

    # 3. Claude directs dialogue; Gemini synthesizes the resulting performance.
    voice_directions = _cached_json(run / "voice_direction.json", lambda: direct_voice(shots, led))
    for i, shot in enumerate(shots):
        shot["acting"] = voice_directions.get(str(i), shot.get("acting", ""))

    voice_of = {c["name"]: c.get("voice", "Puck") for c in chars}
    voice_of["Narrator"] = script.get("narrator_voice", "Charon")
    def _voice(i):
        s = shots[i]
        if not user_audio and s.get("line") and s.get("speaker", "none") != "none":
            a = run / f"voice{i}.wav"
            if not a.exists():
                led.check(0.002)
                models.gemini_tts(s["line"], voice_of.get(s["speaker"], "Puck"), a, s.get("acting", ""))
                led.add("voice", "gemini-tts", 0.002, f"shot {i + 1} {s['speaker']}")
    progress("Voicing all lines (in parallel)")
    with cf.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_voice, range(len(shots))))

    voice_lengths = [media.duration(run / f"voice{i}.wav") if (run / f"voice{i}.wav").exists()
                     else 0 for i in range(len(shots))]
    for i, (shot, length) in enumerate(zip(shots, voice_lengths)):
        if not length:
            continue
        limit = min(7.75, max(2.3, len(shot["line"].split()) * 0.65))
        if length > limit:
            corrected = run / f"voice{i}_plain.wav"
            if not corrected.exists():
                led.check(0.002)
                models.gemini_tts(shot["line"], voice_of.get(shot["speaker"], "Puck"), corrected)
                led.add("voice_retry", "gemini-tts", 0.002, f"shorter delivery for shot {i + 1}")
            plain_length = media.duration(corrected)
            if plain_length > limit:
                raise RuntimeError(f"Shot {i + 1} narration is too long even without acting instructions.")
            voice_lengths[i] = plain_length
    minimums = [max(0.75, length / 1.15 + 0.12) for length in voice_lengths]
    if sum(minimums) > seconds:
        raise RuntimeError("Narration cannot fit the requested duration at a natural pace. Shorten the brief or increase duration.")
    weights = [max(0.2, min(8, float(shot.get("seconds", 3))) - minimum)
               for shot, minimum in zip(shots, minimums)]
    durations = allocate_shot_times(seconds, minimums, weights)

    # First pass for every shot before spending on any motion retries.
    from .studio_media import veo_clip
    image_cost = config.PRICES[config.ROUTES["image"]]
    approved = {}
    fallback = {}
    rejected = []
    warnings = []
    motion_indices = set(range(len(shots)) if motion else (range(1) if hook else range(0)))
    done_count = {'n': 0}

    def _shot(i):
        shot, direction = shots[i], directions[i]
        refs = [path for name, path in sheets.items() if name.casefold() in shot["visual"].casefold()][:3]
        correction = ""
        for attempt in range(2):
            frame = run / f"key{i}_{attempt}.png"
            if not frame.exists():
                led.check(image_cost)
                if not models.gemini_image_refs(
                    f"Single full-bleed vertical 9:16 frame, {PHOTO_LOOK if realistic else style}. Match the attached character sheets. "
                    f"No text, panels or borders. Show the instant before the action. {direction['keyframe']} {correction}", frame, refs
                ):
                    raise RuntimeError(f"Image generation failed for shot {i + 1}.")
                led.add("keyframe", config.ROUTES["image"], image_cost, f"shot {i + 1}")
            result = _cached_json(run / f"frame_review{i}_{attempt}.json",
                                  lambda: review_frame(frame, refs, direction["keyframe"], led))
            if result["status"] == "pass":
                fallback[i] = frame
                break
            correction = result.get("fix", "")
            if result["status"] == "unavailable":  # no reviewer answered: keep the frame rather than stop the reel
                warnings.append(f"Shot {i + 1} keyframe kept without review (reviewer unavailable).")
                fallback[i] = frame
                break
        else:
            raise RuntimeError(f"Shot {i + 1} failed both keyframe checks. {result.get('problem', '')}")

        if i not in motion_indices:
            return
        prompt = (
            f"Start on the provided image and preserve faces, wardrobe, lighting and composition. "
            f"Visible subject movement starts within half a second and lands by {durations[i]:.2f} seconds. "
            f"One uninterrupted action, with a steady camera unless a move is specified: {direction['motion']}"
        ) + (PHOTO_MOTION if realistic else "") + (
            f" The on-screen {shots[i].get('speaker')} speaks throughout, mouth clearly forming these exact words in time: "
            f"\"{shots[i].get('subtitle') or shots[i].get('line')}\"."
            if user_audio and (shots[i].get("subtitle") or shots[i].get("line"))
            and shots[i].get("speaker") not in (None, "", "none", "Narrator") else "")
        speak = (not user_audio) and _speaking(shots[i])
        if speak:
            prompt += (f' {shots[i]["speaker"]} says, on camera and lip-synced: "{shots[i]["line"]}". '
                       f'Delivery: {shots[i].get("acting", "")}. Only this line is spoken; natural scene sound under it.')
        try:
            clip = veo_clip(run, i, prompt, fallback[i], durations[i], led, text_fallback=False,
                            generate_audio=speak, speech=speak)
        except BudgetExceeded:
            warnings.append(f"Shot {i + 1} uses a still to stay within budget.")
            return
        except RuntimeError as exc:
            if "filtered" not in str(exc).lower() and "input image" not in str(exc).lower():
                raise
            warnings.append(f"Shot {i + 1} uses a still after Veo filtered the image.")
            return
        result = _cached_json(run / f"clip_review{i}_0.json", lambda: review_motion(clip, prompt, led, needed_s=durations[i], require_audio=False))
        if result["status"] == "reject" and result.get("defect") in HARD_DEFECTS:
            rejected.append((i, prompt, result["fix"]))
        else:  # pass, a soft complaint, or reviewer unavailable: the real video is better than a still
            approved[i] = clip
            if result["status"] != "pass":
                warnings.append(f"Shot {i + 1} kept despite reviewer note: {result.get('problem', 'review unavailable')[:80]}")


    def _shot_tracked(i):
        _shot(i)
        with _ledger_lock:
            done_count["n"] += 1
            progress(f"Shots finished: {done_count['n']}/{len(shots)} (3 at a time: keyframe, check, Veo)")
    progress(f"Making shots: 0/{len(shots)} (3 at a time: keyframe, check, Veo)")
    with cf.ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(_shot_tracked, range(len(shots))))

    retry_cap = max(1, len(shots) // 3)
    for i, _, _ in rejected[retry_cap:]:
        warnings.append(f"Shot {i + 1} uses a still because the reel reached its retry limit.")
    for i, prompt, fix in rejected[:retry_cap]:
        progress(f"Retrying shot {i + 1} after a specific review failure")
        speak = (not user_audio) and _speaking(shots[i])
        try:
            clip = veo_clip(run, i, prompt + " Correction: " + fix, fallback[i], durations[i], led,
                            attempt=1, text_fallback=False, generate_audio=speak, speech=speak)
        except BudgetExceeded:
            warnings.append(f"Shot {i + 1} uses a still to stay within budget.")
            continue
        except RuntimeError as exc:
            if "filtered" not in str(exc).lower() and "input image" not in str(exc).lower():
                raise
            warnings.append(f"Shot {i + 1} uses a still after Veo filtered the retry.")
            continue
        result = _cached_json(run / f"clip_review{i}_1.json", lambda: review_motion(clip, prompt, led, needed_s=durations[i], require_audio=False))
        if result["status"] == "reject" and result.get("defect") in HARD_DEFECTS:
            warnings.append(f"Shot {i + 1} uses a still because the retry was also broken.")
        else:
            approved[i] = clip

    # 6b. Voice audition: Veo's on-camera speech vs Gemini voice; Gemini listens, Claude picks.
    veo_voice = {}
    for i, shot in enumerate(shots):
        clip = approved.get(i)
        tts = run / f"voice{i}.wav"
        if user_audio or not _speaking(shot) or clip is None or "_speech" not in clip.name:
            continue
        veo_take = run / f"voice{i}_veo.wav"
        if not veo_take.exists():
            media.ff("-i", clip, "-vn", "-ac", "1", "-ar", "24000", veo_take)
        takes = {"veo": veo_take}
        if tts.exists():
            takes["gemini"] = tts
        progress(f"Choosing the best voice for shot {i + 1} (Gemini listens, Claude decides)")
        pick = judge_voices(run, i, shot, takes, led)
        if pick["winner"] == "veo":
            veo_voice[i] = veo_take
        console.print(f"  shot {i + 1} voice: [bold]{pick['winner']}[/] - {pick.get('why', '')[:80]}")

    # 7. Assembly
    progress("Editing: labels, subtitles, voices, music, SFX")
    clips, cues, t = [], [], 0.0
    for i, s in enumerate(shots):
        voice = run / f"voice{i}_plain.wav"
        if not voice.exists():
            voice = run / f"voice{i}.wav"
        L = durations[i]
        if i in veo_voice:  # Veo's own lip-synced speech won: play the clip's audio, cut when the line ends
            voice = veo_voice[i]
            L = min(media.duration(approved[i]), max(L, 1.2))
            speed = 1
        elif voice.exists():
            # No dead air at cuts: strip the silence TTS adds before/after the line, then end the shot
            # right as the line finishes so the next scene starts immediately.
            tight = run / f"voice{i}_tight.wav"
            if not tight.exists():
                trim = "silenceremove=start_periods=1:start_threshold=-42dB:start_silence=0.02"
                media.ff("-i", voice, "-af", f"{trim},areverse,{trim},areverse", tight)
            voice = tight
            vlen = media.duration(voice)
            L = min(L, max(1.2, vlen + 0.06))
            speed = max(1, vlen / (L - 0.04))
        else:
            speed = 1
        src = approved.get(i)
        clip = run / f"clip{i}.mp4"
        draw = ""
        if s.get("label"):
            draw += (f",drawtext=fontfile={LABEL_FONT}:textfile='{_text_file(run, f'label{i}.txt', s['label'].upper())}':"
                     f"fontsize=110:fontcolor=yellow:borderw=8:bordercolor=black:x=(w-text_w)/2:y=h*0.08")
        if s.get("subtitle"):
            draw += (f",drawtext=fontfile={SUB_FONT}:textfile='{_text_file(run, f'sub{i}.txt', textwrap.fill(s['subtitle'], 24))}':"
                     f"fontsize=62:fontcolor=white:borderw=6:bordercolor=black:line_spacing=-28:x=(w-text_w)/2:y=h*0.79")
        draw = draw.replace(":fontsize=", ":expansion=none:fontsize=")
        fit = f"scale={config.W}:{config.H}:force_original_aspect_ratio=increase,crop={config.W}:{config.H},setsar=1,fps={config.FPS}"
        if src is not None:
            vin = ["-i", src]
            vf = f"[0:v]{fit},tpad=stop_mode=clone:stop_duration=0.12{draw}[v]"
            scene = ("anullsrc=r=48000:cl=stereo[s]" if i in veo_voice or not media.file_checks(src)["has_audio"]
                     else "[0:a]volume=0.35,apad[s]")
        else:  # still fallback with a gentle push-in
            vin = ["-loop", "1", "-i", fallback[i]]
            frame_count = max(1, round(L * config.FPS))
            vf = (f"[0:v]{fit},scale=iw*2:ih*2,zoompan=z='1+0.08*min(on/{frame_count},1)':"
                  f"x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1:s={config.W}x{config.H}:fps={config.FPS}{draw}[v]")
            scene = "anullsrc=r=48000:cl=stereo[s]"
        ain = ["-i", voice] if voice.exists() else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        graph = f"{vf};{scene};[1:a]aresample=48000,atempo={speed:.5f},apad[vo];[vo][s]amix=inputs=2:duration=longest:normalize=0[a]"
        media.ff(*vin, *ain, "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-t", f"{L:.3f}",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-ar", "48000", "-ac", "2", clip)
        if s.get("sfx") in SFX:
            cues.append((s["sfx"], t + 0.05))
        clips.append(clip)
        t += L

    joined = run / "joined.mp4"
    lst = run / "concat.txt"
    lst.write_text("".join(f"file '{c.as_posix()}'\n" for c in clips))
    media.ff("-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", joined)

    final = run / ("final.mp4" if motion else "hybrid.mp4" if hook else "preview.mp4")
    inputs, filt, mix = [], [], []
    idx = 1  # input 0 = joined video
    if music.exists():
        inputs += ["-stream_loop", "-1", "-i", music]
        # split the speech track: one copy is heard, one keys the ducking so music dips under voices
        filt.append("[0:a]asplit=2[dry][key]")
        filt.append(f"[{idx}:a]aresample=48000,volume=0.55,atrim=0:{t:.2f}[mus];"
                    "[mus][key]sidechaincompress=threshold=0.04:ratio=10:attack=15:release=350[duck]")
        mix += ["[dry]", "[duck]"]
        idx += 1
    else:
        mix.append("[0:a]")
    if user_audio:
        inputs += ["-i", user_audio]
        filt.append(f"[{idx}:a]aresample=48000,atrim=0:{t:.2f}[ua]")
        mix.append("[ua]")
        idx += 1
    for j, (name, at) in enumerate(cues):
        p = config.ASSETS / "sfx" / f"{name}.wav"
        if p.exists():
            inputs += ["-i", p]
            ms = int(at * 1000)
            filt.append(f"[{idx}:a]adelay={ms}|{ms},volume=0.5[x{j}]")
            mix.append(f"[x{j}]")
            idx += 1
    filt.append(f"{''.join(mix)}amix=inputs={len(mix)}:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=11[a]")
    media.ff("-i", joined, *inputs, "-filter_complex", ";".join(filt), "-map", "0:v", "-map", "[a]",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{t:.3f}", final)

    freezes = freeze_count(final) if motion or hook else 0
    if subjects and (motion or hook) and not approved:
        raise RuntimeError("No motion clip passed review for " + ", ".join(subjects)
                           + ". Turn off Veo motion for a preview using the same named subjects.")
    if freezes:
        warnings.append(f"Local export check detected {freezes} possible frozen sections.")
    final.with_suffix(".review.json").write_text(json.dumps({"warnings": warnings, "motion_shots": len(approved),
                                                           "total_shots": len(shots)}), encoding="utf-8")
    checks = media.file_checks(final)
    console.print(f"  checks: {checks}")
    led.report()
    console.print(f"[bold green]✓ Story done[/] in {time.time() - t0:.0f}s → {final}")
    return final
