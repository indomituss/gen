"""All tunable knobs in one place. Change behaviour here, not in the pipeline."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
OUTPUT = ROOT / "output"

# ---- Tiers: "test" is cheap, "demo" spends more where viewers notice ----
TIER = "test"

# ---- Budget (USD). Hard caps: the ledger refuses paid calls beyond these ----
BUDGET = {"per_reel": {"test": 10.0, "demo": 15.0}, "total": 250.0}  # full-motion 60 s reel ~ $7

# ---- Model routing: each model does what it is best at ----
ROUTES = {
    "script": "codex",          # script via Astra; no Claude calls
    "prompt_refine": "codex",    # ChatGPT tightens image/video prompts (`codex exec`)
    "review_text": "gemini",     # cheap checks
    "image": "gemini-3.1-flash-image",   # Nano Banana on Vertex (verified 2026-12-02)
    "gemini_text": "gemini-3.5-flash",   # available on Vertex
    "video": None,               # "veo-3.1-fast" once Vertex/billing works; None = animated stills
}
USE_PROMPT_REFINE = True         # one batched ChatGPT pass over all prompts (cheap)

# ---- Estimated prices (USD). Subscriptions / free tier = 0 ----
VEO_TIERS = {  # model, USD per generated second (720p, audio)
    "draft": ("veo-3.1-lite-generate-001", 0.05),   # cheap preview to test an idea; not for final reels
    "fast": ("veo-3.1-fast-generate-001", 0.10),
    "premium": ("veo-3.1-generate-001", 0.40),
}
VEO_TIER = "fast"   # Studio switches to "premium" per job when "Premium final render" is ticked

PRICES = {
    "claude": 0.0, "codex": 0.0, "gemini-2.5-flash": 0.0,
    "gemini-2.5-flash-image": 0.0, "edge-tts": 0.0,
    "gemini-3.1-flash-image": 0.07,   # Vertex, paid from trial credits (conservative estimate)
    "gemini-3.5-flash": 0.0,           # tiny text calls, cents at most
    "veo-3.1-fast-720p_per_s": 0.10, "veo-3.1-fast-1080p_per_s": 0.12,
    "veo-3.1-std_per_s": 0.40, "veo-3.1-lite-720p_per_s": 0.05,
}

# ---- Voices (free neural). Pick per language ----
VOICES = {
    "english": "en-IN-PrabhatNeural",
    "hindi": "hi-IN-MadhurNeural",
    "hinglish": "en-IN-PrabhatNeural",
}
VOICE_STYLE = {"sarcastic": {"rate": "-6%", "pitch": "-4Hz"}, "default": {"rate": "+0%", "pitch": "+0Hz"}}

# ---- Video / caption look ----
W, H, FPS = 1080, 1920, 30
CAPTION_FONT = "assets/fonts/Anton-Regular.ttf"   # relative to ROOT (ffmpeg runs in ROOT)
CAPTION_SIZE = 78
LINE_PAD_S = 0.04                 # breathing room after each line (comic timing)
TARGET_LUFS = -14                 # reel loudness standard
MAX_RETRIES = 2                   # per step; keep best attempt, never loop forever

CODEX_MODEL = "gpt-6-astra"
