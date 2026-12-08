"""
AI Video Clipper - Main Application
====================================
A web tool that downloads online videos or takes uploaded videos,
transcribes them with Groq Whisper Large v3 / captions, uses Groq Llama 3.3 / Gemini AI
to suggest viral clip moments, and renders high-quality clips in 9:16 vertical ratio
with pixel-accurate Instagram Reel style subtitles.
Supports multi-hour videos, configurable clip quantities, fast downloads, and ZIP export.
"""

import os
import sys
import json
import uuid
import time
import shutil
import subprocess
import threading
import re
import io
import html
import zipfile
from pathlib import Path
from datetime import timedelta

from flask import (
    Flask, render_template, request, jsonify,
    send_file, send_from_directory
)
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
# 16 GB max upload limit for large multi-hour local video files
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024 * 1024

# --- Configuration ---
BASE_DIR = Path(__file__).parent.resolve()
DOWNLOADS_DIR = BASE_DIR / "downloads"
CLIPS_DIR = BASE_DIR / "clips"
JOBS_DIR = BASE_DIR / "jobs_store"
COOKIES_FILE = BASE_DIR / "cookies.txt"

DOWNLOADS_DIR.mkdir(exist_ok=True)
CLIPS_DIR.mkdir(exist_ok=True)
JOBS_DIR.mkdir(exist_ok=True)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
YOUTUBE_COOKIES = os.getenv("YOUTUBE_COOKIES", "").strip()
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "base").strip()
# 0 = No duration limit (supports videos of duration in hours)
MAX_VIDEO_DURATION = int(os.getenv("MAX_VIDEO_DURATION", 0))
CLIP_FORMAT = os.getenv("CLIP_FORMAT", "mp4").strip()
DEFAULT_ASPECT_RATIO = os.getenv("DEFAULT_ASPECT_RATIO", "9:16_blur").strip()
DEFAULT_NUM_CLIPS = int(os.getenv("DEFAULT_NUM_CLIPS", 8))

# Initialize cookies.txt from env if provided
if YOUTUBE_COOKIES:
    try:
        COOKIES_FILE.write_text(YOUTUBE_COOKIES.replace("\\n", "\n"), encoding="utf-8")
    except Exception:
        pass

# In-memory + disk-backed job store (thread-safe)
jobs = {}
jobs_lock = threading.Lock()


def save_job(job):
    """Persist job state to memory and disk."""
    if not job or "id" not in job:
        return
    job_id = job["id"]
    with jobs_lock:
        jobs[job_id] = job
        try:
            job_path = JOBS_DIR / f"{job_id}.json"
            job_path.write_text(json.dumps(job), encoding="utf-8")
        except Exception as e:
            print(f"save_job warning: {e}")


def get_job(job_id):
    """Retrieve job state from memory or disk."""
    with jobs_lock:
        if job_id in jobs:
            return jobs[job_id]
        job_path = JOBS_DIR / f"{job_id}.json"
        if job_path.exists():
            try:
                data = json.loads(job_path.read_text(encoding="utf-8"))
                jobs[job_id] = data
                return data
            except Exception:
                pass
    return None


# ===================== ERROR HANDLERS =====================

@app.errorhandler(413)
def request_entity_too_large(error):
    """Handle large file upload error with JSON instead of HTML."""
    return jsonify({
        "error": "The uploaded video exceeds the 16GB limit. Please upload files under 16GB."
    }), 413


# ===================== UTILITIES =====================

def format_timestamp(seconds):
    """Convert seconds to HH:MM:SS format."""
    seconds = max(0, float(seconds))
    td = timedelta(seconds=int(seconds))
    hours, remainder = divmod(int(td.total_seconds()), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_timestamp(ts_str):
    """Convert HH:MM:SS or MM:SS to seconds."""
    if isinstance(ts_str, (int, float)):
        return float(ts_str)
    parts = str(ts_str).strip().replace(",", ".").split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    elif len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    else:
        return float(parts[0])


def get_ffmpeg_path():
    """Find ffmpeg binary reliably across Windows and Linux."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass

    exe = shutil.which("ffmpeg")
    if exe:
        return exe

    common_paths = [
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\tools\ffmpeg\bin\ffmpeg.exe",
        r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
    ]
    for p in common_paths:
        if os.path.exists(p):
            return p

    return "ffmpeg"


FFMPEG_PATH = get_ffmpeg_path()


def get_js_runtime_info():
    """Detect Node.js or Deno binary for yt-dlp YouTube JS challenge solver."""
    deno = shutil.which("deno")
    if deno:
        return ("deno", deno)
    node = shutil.which("node") or shutil.which("nodejs")
    if node:
        return ("node", node)
    return (None, None)


def build_ytdlp_base_cmd():
    """Build base yt-dlp command with JS runtime and optional cookies."""
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings"]

    runtime_name, runtime_path = get_js_runtime_info()
    if runtime_name and runtime_path:
        cmd.extend(["--js-runtimes", f"{runtime_name}:{runtime_path}"])

    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 20:
        cmd.extend(["--cookies", str(COOKIES_FILE)])

    return cmd


def clean_ytdlp_error(stderr_text):
    """Extract readable, actionable error message from yt-dlp stderr."""
    if not stderr_text:
        return "Could not access video URL."
    low = stderr_text.lower()
    if "sign in to confirm you" in low or "confirm you’re not a bot" in low or "confirm you're not a bot" in low:
        return (
            "YouTube blocked this cloud server IP ('Sign in to confirm you're not a bot'). "
            "Add your YouTube cookies in Settings (⚙️) or upload the video file directly."
        )
    if "private video" in low:
        return "This video is private and cannot be accessed."
    if "video unavailable" in low or "unavailable" in low:
        return "This video is unavailable or region-restricted."
    lines = [ln.strip() for ln in stderr_text.splitlines() if "ERROR:" in ln]
    if lines:
        return lines[-1].replace("ERROR:", "").strip()[:260]
    return stderr_text.strip()[-240:]


def is_groq_configured():
    return bool(GROQ_API_KEY and GROQ_API_KEY not in ["your_groq_api_key_here"])


def is_gemini_configured():
    return bool(GEMINI_API_KEY and GEMINI_API_KEY not in ["your_gemini_api_key_here", "your_actual_key_here"])


# ===================== SUBTITLE CLEANING, GROQ TRANSCRIPTION & REEL ASS =====================

def clean_subtitle_text(raw_text):
    """
    Cleans raw subtitle text:
    - Decodes HTML entities (&gt;&gt;, &amp;, &quot;, &#39;, etc.)
    - Strips speaker tags, sound annotations [Music], (Laughter), >>, >>>
    - Strips formatting tags (<c>, <b>, <00:01:23.456>)
    """
    if not raw_text:
        return ""

    text = html.unescape(raw_text)
    text = html.unescape(text)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\[[^\]]*\]', '', text)
    text = re.sub(r'\([^\)]*\)', '', text)
    text = re.sub(r'^(?:>{1,4}|-{1,4})\s*', '', text)
    text = re.sub(r'\s+(?:>{1,4}|-{1,4})\s+', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def parse_vtt(content):
    """Parse WebVTT subtitle text into clean, deduplicated timestamped segments."""
    pattern = re.compile(
        r'(\d{2}:\d{2}:\d{2}[\.,]\d{3}|\d{2}:\d{2}[\.,]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[\.,]\d{3}|\d{2}:\d{2}[\.,]\d{3})[^\n]*\n([\s\S]*?)(?=\n\s*\n|\Z)'
    )
    segments = []

    def to_secs(ts):
        ts = ts.replace(',', '.')
        parts = ts.split(':')
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
        return float(parts[0]) * 60 + float(parts[1])

    last_text = ""
    for m in pattern.finditer(content):
        start, end, raw_text = m.groups()
        # Take only the newest bottom line in YouTube rolling VTT if multi-line repeats previous cue
        raw_lines = [clean_subtitle_text(ln) for ln in raw_text.splitlines()]
        raw_lines = [ln for ln in raw_lines if ln]
        if not raw_lines:
            continue

        # Remove duplicate prefix line caused by YouTube VTT two-line roll-up
        if len(raw_lines) >= 2 and last_text and raw_lines[0] in last_text:
            clean_text = " ".join(raw_lines[1:]).strip()
        else:
            clean_text = " ".join(raw_lines).strip()

        if not clean_text or clean_text == last_text:
            continue

        s_sec = round(to_secs(start), 2)
        e_sec = round(to_secs(end), 2)

        if e_sec > s_sec + 0.08:
            # Close previous segment cleanly if overlapping
            if segments and s_sec < segments[-1]["end"]:
                segments[-1]["end"] = round(max(segments[-1]["start"] + 0.1, s_sec - 0.02), 2)
            segments.append({
                "id": len(segments),
                "start": s_sec,
                "end": e_sec,
                "start_str": format_timestamp(s_sec),
                "end_str": format_timestamp(e_sec),
                "text": clean_text
            })
            last_text = clean_text

    return segments


def group_words_into_reel_cues(words, max_words=4, max_chars=24):
    """
    Groups word-level timestamps [(word, start, end), ...] into snappy,
    medium-width Instagram Reel captions (3-4 words per screen, max 24 chars).
    """
    cues = []
    cur_words = []
    cur_chars = 0
    cur_start = None
    last_end = None

    for raw_w, w_start, w_end in words:
        w = clean_subtitle_text(raw_w)
        if not w:
            continue
        w_start = float(w_start)
        w_end = max(w_start + 0.12, float(w_end))

        # Break phrase on long silence gap (> 0.45s) or width/word limit
        gap_too_long = (last_end is not None and (w_start - last_end) > 0.45)
        would_exceed = (
            len(cur_words) >= max_words or
            (cur_chars + len(w) + (1 if cur_words else 0) > max_chars and len(cur_words) >= 2)
        )

        if cur_words and (gap_too_long or would_exceed):
            cues.append([cur_start, last_end, " ".join(cur_words)])
            cur_words = []
            cur_chars = 0
            cur_start = None

        if cur_start is None:
            cur_start = w_start
        cur_words.append(w)
        cur_chars += len(w) + (1 if len(cur_words) > 1 else 0)
        last_end = w_end

        # Break immediately after sentence-ending punctuation if >= 2 words
        if w[-1] in ".?!" and len(cur_words) >= 2:
            cues.append([cur_start, last_end, " ".join(cur_words)])
            cur_words = []
            cur_chars = 0
            cur_start = None

    if cur_words:
        cues.append([cur_start, last_end, " ".join(cur_words)])

    # Ensure smooth transitions without overlap or micro-flicker
    for i in range(len(cues) - 1):
        next_start = cues[i + 1][0]
        if cues[i][1] > next_start:
            cues[i][1] = round(max(cues[i][0] + 0.1, next_start - 0.01), 3)
        elif next_start - cues[i][1] < 0.25:
            # Extend slightly to eliminate flicker between rapid words
            cues[i][1] = round(next_start - 0.01, 3)

    return [(round(s, 3), round(e, 3), txt) for s, e, txt in cues if e > s + 0.08]


def split_segment_into_reel_cues(start_sec, end_sec, text, max_words=4):
    """Splits a longer transcript segment proportionally into crisp 3-4 word Reel cues."""
    words = [w for w in clean_subtitle_text(text).split() if w]
    if not words:
        return []
    total_dur = max(0.3, end_sec - start_sec)
    if len(words) <= max_words:
        return [(start_sec, end_sec, " ".join(words))]

    chunks = [words[i:i + max_words] for i in range(0, len(words), max_words)]
    total_chars = sum(len(" ".join(c)) for c in chunks) or 1
    cues = []
    cur_t = start_sec
    for idx, ch in enumerate(chunks):
        ch_text = " ".join(ch)
        if idx == len(chunks) - 1:
            ch_end = end_sec
        else:
            frac = len(ch_text) / total_chars
            ch_end = min(end_sec, cur_t + total_dur * frac)
        if ch_end > cur_t + 0.1:
            cues.append((round(cur_t, 3), round(ch_end, 3), ch_text))
        cur_t = ch_end
    return cues


def transcribe_clip_audio_to_cues(video_path, start_seconds, duration, is_already_trimmed=False):
    """
    Extracts lightweight 16kHz mono MP3 audio for the exact clip window and transcribes
    using Groq Whisper Large v3 (with word-level timestamps for all English accents!)
    or local Whisper as fallback.
    Returns list of (rel_start, rel_end, text) tuples.
    """
    temp_mp3 = DOWNLOADS_DIR / f"audio_{uuid.uuid4().hex[:8]}.mp3"
    try:
        cmd = [FFMPEG_PATH]
        if not is_already_trimmed:
            cmd.extend(["-ss", str(start_seconds), "-i", str(Path(video_path).resolve()), "-t", str(duration)])
        else:
            cmd.extend(["-i", str(Path(video_path).resolve())])
        cmd.extend(["-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", "-y", str(temp_mp3)])

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode != 0 or not temp_mp3.exists() or temp_mp3.stat().st_size < 500:
            return None

        # 1. Primary: Groq Whisper Large v3 (accurate across all English accents + word timestamps!)
        if is_groq_configured():
            try:
                from groq import Groq
                client = Groq(api_key=GROQ_API_KEY)
                with open(temp_mp3, "rb") as audio_file:
                    transcription = client.audio.transcriptions.create(
                        file=(temp_mp3.name, audio_file.read()),
                        model="whisper-large-v3",
                        response_format="verbose_json",
                        timestamp_granularities=["word", "segment"],
                        temperature=0.0
                    )

                raw_words = getattr(transcription, "words", None)
                if raw_words:
                    word_tuples = []
                    for w in raw_words:
                        txt = w.get("word") if isinstance(w, dict) else getattr(w, "word", "")
                        ws = w.get("start") if isinstance(w, dict) else getattr(w, "start", 0)
                        we = w.get("end") if isinstance(w, dict) else getattr(w, "end", 0)
                        if txt:
                            word_tuples.append((txt, ws, we))
                    cues = group_words_into_reel_cues(word_tuples, max_words=4, max_chars=24)
                    if cues:
                        return cues

                raw_segs = getattr(transcription, "segments", None)
                if raw_segs:
                    cues = []
                    for seg in raw_segs:
                        txt = seg.get("text") if isinstance(seg, dict) else getattr(seg, "text", "")
                        ss = float(seg.get("start") if isinstance(seg, dict) else getattr(seg, "start", 0))
                        se = float(seg.get("end") if isinstance(seg, dict) else getattr(seg, "end", 0))
                        cues.extend(split_segment_into_reel_cues(ss, se, txt, max_words=4))
                    if cues:
                        return cues
            except Exception as e:
                print(f"Groq Whisper Large v3 error: {e}")

        # 2. Optional local Whisper fallback (only if installed locally)
        try:
            import whisper
            model = whisper.load_model(WHISPER_MODEL)
            result = model.transcribe(str(temp_mp3), verbose=False, word_timestamps=True)
            word_tuples = []
            for seg in result.get("segments", []):
                for w in seg.get("words", []):
                    word_tuples.append((w.get("word", ""), w.get("start", 0), w.get("end", 0)))
            if word_tuples:
                cues = group_words_into_reel_cues(word_tuples, max_words=4, max_chars=24)
                if cues:
                    return cues
            cues = []
            for seg in result.get("segments", []):
                cues.extend(split_segment_into_reel_cues(float(seg["start"]), float(seg["end"]), seg["text"], max_words=4))
            if cues:
                return cues
        except Exception:
            pass

    finally:
        if temp_mp3.exists():
            try:
                os.remove(temp_mp3)
            except Exception:
                pass

    return None


def write_instagram_reel_ass(cues, ass_path):
    """
    Writes cues [(start_sec, end_sec, text), ...] into a pixel-exact ASS file
    targeting 1080x1920 PlayRes so Instagram Reel subtitles are ALWAYS crisp,
    medium-sized, centered in the lower-third safe zone, and properly styled.
    """
    if not cues:
        return False

    def ass_ts(seconds):
        sec = max(0.0, float(seconds))
        h = int(sec // 3600)
        m = int((sec % 3600) // 60)
        s = int(sec % 60)
        cs = int(round((sec - int(sec)) * 100))
        if cs >= 100:
            cs = 99
        return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

    # Medium Instagram Reel style on 1080x1920 virtual canvas
    # Fontsize 50 on 1920px height (~2.6% of frame height), Bold, White with clean dark border
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: ReelStyle,Arial,50,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,3.5,1.5,2,70,70,250,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    for s, e, txt in cues:
        safe_txt = txt.replace("{", "(").replace("}", ")").replace("\n", "\\N")
        events.append(f"Dialogue: 0,{ass_ts(s)},{ass_ts(e)},ReelStyle,,0,0,0,,{safe_txt}")

    Path(ass_path).write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return True


def generate_clip_ass_file(job_id, start_seconds, end_seconds, temp_ass_path,
                           video_path=None, is_already_trimmed=False):
    """
    Generates synchronized Instagram Reel .ass subtitles for a clip.
    Prioritizes Groq Whisper Large v3 on the exact clip audio for accent-accurate
    word-level sync, falling back cleanly to job transcript / YouTube captions.
    """
    duration = max(0.5, end_seconds - start_seconds)

    # 1. Best accuracy: transcribe exact clip audio with Groq Whisper Large v3 (or local whisper)
    if video_path and os.path.exists(video_path):
        cues = transcribe_clip_audio_to_cues(
            video_path=video_path,
            start_seconds=start_seconds,
            duration=duration,
            is_already_trimmed=is_already_trimmed
        )
        if cues:
            return write_instagram_reel_ass(cues, temp_ass_path)

    # 2. Fallback: extract from stored job transcript/captions
    job = get_job(job_id) or {}
    transcript = job.get("transcript", [])
    if not transcript:
        return False

    cues = []
    for seg in transcript:
        s = seg.get("start", 0)
        e = seg.get("end", 0)
        text = clean_subtitle_text(seg.get("text", ""))
        if e > start_seconds and s < end_seconds and text:
            rel_s = max(0.0, s - start_seconds)
            rel_e = min(duration, e - start_seconds)
            if rel_e > rel_s + 0.2:
                cues.extend(split_segment_into_reel_cues(rel_s, rel_e, text, max_words=4))

    return write_instagram_reel_cues_if_valid(cues, temp_ass_path)


def write_instagram_reel_cues_if_valid(cues, temp_ass_path):
    if not cues:
        return False
    return write_instagram_reel_ass(cues, temp_ass_path)


# ===================== VIDEO METADATA & INFO =====================

def get_video_info(url):
    """
    Get video metadata without downloading the full video.
    Uses JS runtime + multi-client fallback for maximum reliability on cloud servers.
    Returns (info_dict, error_message).
    """
    base_cmd = build_ytdlp_base_cmd()
    strategies = [
        [],
        ["--extractor-args", "youtube:player_client=android_vr,tv,web_safari"],
        ["--extractor-args", "youtube:player_client=ios,mweb"],
        ["--extractor-args", "youtube:player_client=android,web_embedded"],
    ]

    last_err = ""
    for extra in strategies:
        cmd = base_cmd + [
            "--no-playlist",
            "--dump-json",
            "--no-download",
        ] + extra + [url]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
            if result.returncode == 0 and result.stdout.strip():
                info = json.loads(result.stdout.strip().splitlines()[0])
                duration = float(info.get("duration") or 0)
                return {
                    "title": info.get("title", "Unknown Title"),
                    "duration": duration,
                    "duration_str": format_timestamp(duration),
                    "thumbnail": info.get("thumbnail", ""),
                    "uploader": info.get("uploader", "Unknown"),
                    "view_count": info.get("view_count", 0),
                    "description": (info.get("description", "") or "")[:500],
                }, None
            else:
                last_err = result.stderr or last_err
        except Exception as e:
            last_err = str(e)

    return None, clean_ytdlp_error(last_err)


def fetch_video_subtitles(url, job_id):
    """Try to extract subtitles from video without downloading video stream."""
    sub_prefix = str(DOWNLOADS_DIR / f"{job_id}_sub")
    cmd = build_ytdlp_base_cmd() + [
        "--skip-download",
        "--write-subs",
        "--write-auto-subs",
        "--sub-lang", "en,en-US,en-GB,en-orig,en-AU,en-CA,en-IN,hi,es,auto",
        "--sub-format", "vtt/srt/best",
        "-o", f"{sub_prefix}.%(ext)s",
        url
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        for f in DOWNLOADS_DIR.iterdir():
            if f.stem.startswith(f"{job_id}_sub") and f.suffix.lower() in [".vtt", ".srt"]:
                content = f.read_text(encoding="utf-8", errors="ignore")
                segments = parse_vtt(content)
                if segments:
                    return segments
    except Exception:
        pass
    return None


# ===================== TRANSCRIPTION & MOMENTS GENERATOR =====================

def generate_multi_hour_suggestions(duration, transcript=None, num_clips=8):
    """
    Generate the user's requested number of strategic viral clip moments across any video timeline.
    Works for videos from 1 minute up to 10+ hours.
    """
    duration = float(duration or 0)
    suggestions = []
    num_clips = max(1, min(int(num_clips or 8), 25))

    if duration <= 1.5:
        return []

    if duration <= 10:
        return [{
            "title": "Full Highlight Clip",
            "start": format_timestamp(0),
            "end": format_timestamp(duration),
            "start_seconds": 0.0,
            "end_seconds": round(duration, 2),
            "reason": "Short high-impact 9:16 vertical clip",
            "score": 9
        }]

    titles_pool = [
        ("Opening Hook", "First 30 seconds hook to instantly grab attention", 9),
        ("Early Action Scene", "Early key gameplay / discussion moment", 8),
        ("Topic Introduction", "Setting up the main conflict or topic", 8),
        ("Rising Excitement", "Building tension and engaging discussion", 8),
        ("Mid-Video Turning Point", "Central intense highlight / plot twist", 9),
        ("Peak Engagement Moment", "High-energy action and reactions", 9),
        ("Major Story Development", "Surprising reveal or key milestone", 8),
        ("Intense Showdown", "High-stakes segment with rapid engagement", 9),
        ("Dramatic Twist", "Unexpected turn of events / memorable quote", 8),
        ("Climactic Peak", "The biggest moment before the ending", 9),
        ("Final Climax", "High-energy conclusion to the main event", 8),
        ("Ending Takeaway", "Punchy closing scene for viral loop", 8),
    ]

    if transcript and len(transcript) >= num_clips:
        total_segs = len(transcript)
        step = total_segs / num_clips
        for i in range(num_clips):
            seg_idx = min(int(i * step), total_segs - 1)
            start_sec = transcript[seg_idx]["start"]
            target_dur = 35.0
            end_sec = min(start_sec + target_dur, duration if duration > 0 else start_sec + target_dur)

            t_idx = int((i / max(1, num_clips - 1)) * (len(titles_pool) - 1))
            t_info = titles_pool[t_idx]
            title = f"Moment #{i+1}: {t_info[0]}" if num_clips > 5 else t_info[0]

            if end_sec > start_sec + 5:
                suggestions.append({
                    "title": title,
                    "start": format_timestamp(start_sec),
                    "end": format_timestamp(end_sec),
                    "start_seconds": round(start_sec, 2),
                    "end_seconds": round(end_sec, 2),
                    "reason": t_info[1],
                    "score": t_info[2]
                })
        return suggestions

    usable_start = min(15.0, duration * 0.02)
    usable_end = max(usable_start + 30.0, duration * 0.98)
    total_range = max(10.0, usable_end - usable_start)

    step = total_range / num_clips
    clip_len = min(45.0, max(20.0, step * 0.75))

    for i in range(num_clips):
        start_s = round(usable_start + (i * step), 2)
        end_s = round(min(start_s + clip_len, duration), 2)

        t_idx = int((i / max(1, num_clips - 1)) * (len(titles_pool) - 1))
        t_info = titles_pool[t_idx]
        title = f"Moment #{i+1}: {t_info[0]}" if num_clips > 5 else t_info[0]

        if end_s > start_s + 5:
            suggestions.append({
                "title": title,
                "start": format_timestamp(start_s),
                "end": format_timestamp(end_s),
                "start_seconds": start_s,
                "end_seconds": end_s,
                "reason": t_info[1],
                "score": t_info[2]
            })

    return suggestions


def suggest_clips_with_ai(job_id, num_clips=8):
    """Use Groq (Llama 3.3 70B), Gemini AI, or timeline generator to produce requested number of viral 9:16 clip moments."""
    job = get_job(job_id)
    if not job:
        return []

    job["status"] = "analyzing"
    job["message"] = f"Analyzing timeline for top {num_clips} viral 9:16 moments..."
    save_job(job)

    transcript = job.get("transcript", [])
    duration = job.get("duration", 0)
    num_clips = max(1, min(int(num_clips or DEFAULT_NUM_CLIPS), 25))

    has_groq = is_groq_configured()
    has_gemini = is_gemini_configured()

    if not has_groq and not has_gemini:
        suggestions = generate_multi_hour_suggestions(duration, transcript, num_clips=num_clips)
        job["suggestions"] = suggestions
        job["message"] = f"Generated {len(suggestions)} suggested 9:16 clip moments across the timeline!"
        job["status"] = "ready"
        save_job(job)
        return suggestions

    if transcript and len(transcript) > 0:
        transcript_text = ""
        for seg in transcript[:250]:
            transcript_text += f"[{seg['start_str']}] {seg['text']}\n"

        prompt = f"""You are a professional viral video editor specializing in 9:16 vertical shorts, Reels, and TikToks.
Analyze this video transcript and identify exactly {num_clips} of the most viral, captivating, or insightful clips.

Video Duration: {format_timestamp(duration)}

TRANSCRIPT:
{transcript_text[:10000]}

INSTRUCTIONS:
1. Identify exactly {num_clips} of the absolute best moments (hooks, punchlines, dramatic statements, intense gameplay, tips).
2. Each clip must be 15 to 90 seconds long.
3. For each clip provide:
   - "title": Catchy, viral title
   - "start": Start timestamp (HH:MM:SS)
   - "end": End timestamp (HH:MM:SS)
   - "reason": Why this makes a viral 9:16 vertical clip
   - "score": Virality score from 1 to 10

Return ONLY valid JSON in this exact structure:
{{
  "clips": [
    {{
      "title": "Clip Title Here",
      "start": "00:01:30",
      "end": "00:02:15",
      "reason": "Why this is interesting",
      "score": 9
    }}
  ]
}}"""

        if has_groq:
            groq_models = [
                "openai/gpt-oss-120b",
                "qwen/qwen3.8-27b",
                "openai/gpt-oss-20b",
                "llama-3.3-70b-versatile",
            ]
            from groq import Groq
            client = Groq(api_key=GROQ_API_KEY)
            for g_model in groq_models:
                try:
                    chat_completion = client.chat.completions.create(
                        messages=[
                            {"role": "system", "content": "You are a professional viral short-form video editor. You respond only in valid JSON format."},
                            {"role": "user", "content": prompt}
                        ],
                        model=g_model,
                        response_format={"type": "json_object"},
                        temperature=0.3
                    )
                    raw_res = chat_completion.choices[0].message.content
                    data = json.loads(raw_res)
                    clips = data.get("clips", [])
                    valid_clips = []
                    for clip in clips:
                        try:
                            s_sec = parse_timestamp(clip["start"])
                            e_sec = parse_timestamp(clip["end"])
                            if e_sec > s_sec:
                                clip["start_seconds"] = round(s_sec, 2)
                                clip["end_seconds"] = round(e_sec, 2)
                                valid_clips.append(clip)
                        except Exception:
                            continue

                    valid_clips.sort(key=lambda x: x.get("score", 0), reverse=True)
                    if valid_clips:
                        job["suggestions"] = valid_clips
                        job["message"] = f"Groq AI ({g_model}) identified {len(valid_clips)} high-virality 9:16 moments!"
                        job["status"] = "ready"
                        save_job(job)
                        return valid_clips
                except Exception as e:
                    print(f"Groq API call error ({g_model}): {e}")

        if has_gemini:
            try:
                import google.generativeai as genai
                genai.configure(api_key=GEMINI_API_KEY)

                try:
                    model = genai.GenerativeModel("gemini-2.0-flash")
                    response = model.generate_content(prompt)
                except Exception:
                    model = genai.GenerativeModel("gemini-1.5-flash")
                    response = model.generate_content(prompt)

                json_match = re.search(r'\{[\s\S]*\}', response.text)
                if json_match:
                    data = json.loads(json_match.group())
                    clips = data.get("clips", [])
                    valid_clips = []
                    for clip in clips:
                        try:
                            s_sec = parse_timestamp(clip["start"])
                            e_sec = parse_timestamp(clip["end"])
                            if e_sec > s_sec:
                                clip["start_seconds"] = round(s_sec, 2)
                                clip["end_seconds"] = round(e_sec, 2)
                                valid_clips.append(clip)
                        except Exception:
                            continue

                    valid_clips.sort(key=lambda x: x.get("score", 0), reverse=True)
                    if valid_clips:
                        job["suggestions"] = valid_clips
                        job["message"] = f"Gemini discovered {len(valid_clips)} high-virality 9:16 moments!"
                        job["status"] = "ready"
                        save_job(job)
                        return valid_clips
            except Exception as e:
                print(f"Gemini call error: {e}")

    suggestions = generate_multi_hour_suggestions(duration, transcript, num_clips=num_clips)
    job["suggestions"] = suggestions
    job["message"] = f"Generated {len(suggestions)} strategic 9:16 clip moments!"
    job["status"] = "ready"
    save_job(job)
    return suggestions


# ===================== CLIPPING ENGINE (9:16, SUBTITLES & HIGH SPEED / QUALITY) =====================

def render_ffmpeg_9_16(input_video_path, output_clip_path, start_seconds, duration,
                       aspect_ratio="9:16_blur", quality="fast", is_already_trimmed=False,
                       subtitles_ass_path=None):
    """
    Renders input video into 9:16 vertical video with optional burnt-in ASS Reel subtitles.
    Supports:
    - 'fast': Ultrafast render (~1s), CRF 23, 720x1280 9:16, for fast preview & quick download
    - 'high': High Quality, CRF 18, 1080x1920 Full HD 9:16
    """
    if quality == "fast":
        crf = "23"
        preset = "ultrafast"
        audio_bitrate = "128k"
        width = 720
        height = 1280
        bg_w = 240
        bg_h = 426
    else:
        crf = "18"
        preset = "fast"
        audio_bitrate = "192k"
        width = 1080
        height = 1920
        bg_w = 360
        bg_h = 640

    cmd = [FFMPEG_PATH]
    abs_input = str(Path(input_video_path).resolve())

    if not is_already_trimmed:
        cmd.extend([
            "-ss", str(start_seconds),
            "-i", abs_input,
            "-t", str(duration),
        ])
    else:
        cmd.extend(["-i", abs_input])

    # Pixel-exact ASS filter (running in cwd of ASS file avoids Windows drive-colon issues)
    sub_filter = ""
    run_cwd = os.getcwd()
    if subtitles_ass_path and os.path.exists(subtitles_ass_path):
        run_cwd = str(Path(subtitles_ass_path).parent.resolve())
        rel_ass = Path(subtitles_ass_path).name
        sub_filter = f"ass={rel_ass}"

    if aspect_ratio == "9:16_blur":
        filter_complex = (
            f"[0:v]scale={bg_w}:{bg_h}:force_original_aspect_ratio=increase,"
            f"crop={bg_w}:{bg_h},boxblur=6:1,"
            f"scale={width}:{height}:flags=fast_bilinear[bg];"
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2"
        )
        if sub_filter:
            filter_complex += f",{sub_filter}"
        cmd.extend(["-filter_complex", filter_complex])
    elif aspect_ratio == "9:16_crop":
        vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
        if sub_filter:
            vf += f",{sub_filter}"
        cmd.extend(["-vf", vf])
    elif aspect_ratio == "9:16_fit":
        vf = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"
        if sub_filter:
            vf += f",{sub_filter}"
        cmd.extend(["-vf", vf])
    else:
        vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        if sub_filter:
            vf += f",{sub_filter}"
        cmd.extend(["-vf", vf])

    cmd.extend([
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", crf,
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", audio_bitrate,
        "-threads", "0",
        "-movflags", "+faststart",
        "-y",
        str(Path(output_clip_path).resolve())
    ])

    result = subprocess.run(cmd, cwd=run_cwd, capture_output=True, text=True, timeout=300)
    return result


def create_clip_from_url(url, start_seconds, end_seconds, clip_name, job_id,
                         aspect_ratio="9:16_blur", quality="fast", with_subtitles=True):
    """
    Directly extracts and downloads the requested timestamp section from an online URL
    using yt-dlp's --download-sections, generates Groq Whisper Large v3 Reel subtitles,
    and renders into 9:16 MP4.
    """
    clean_name = re.sub(r'[^\w\-_\. ]', '_', clip_name.strip())[:40] or "clip"
    unique_suffix = uuid.uuid4().hex[:6]
    clip_filename = f"{job_id}_{clean_name}_{unique_suffix}.{CLIP_FORMAT}"
    clip_path = CLIPS_DIR / clip_filename
    temp_section = DOWNLOADS_DIR / f"temp_{job_id}_{unique_suffix}.mp4"
    temp_ass = DOWNLOADS_DIR / f"temp_{job_id}_{unique_suffix}.ass"

    duration = max(0.5, end_seconds - start_seconds)
    start_ts = format_timestamp(start_seconds)
    end_ts = format_timestamp(end_seconds)

    format_choice = (
        "bestvideo[height<=720]+bestaudio/best[height<=720]/best"
        if quality == "fast"
        else "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
    )

    base_cmd = build_ytdlp_base_cmd()
    strategies = [
        [],
        ["--extractor-args", "youtube:player_client=android_vr,tv"],
        ["--extractor-args", "youtube:player_client=ios,mweb"],
    ]

    try:
        downloaded = False
        last_err = ""
        for extra in strategies:
            if temp_section.exists():
                try:
                    os.remove(temp_section)
                except Exception:
                    pass
            cmd_dl = base_cmd + [
                "--ffmpeg-location", FFMPEG_PATH,
                "--download-sections", f"*{start_ts}-{end_ts}",
                "-f", format_choice,
                "--merge-output-format", "mp4",
                "-o", str(temp_section),
                "--concurrent-fragments", "4",
            ] + extra + [url]

            res_dl = subprocess.run(cmd_dl, capture_output=True, text=True, timeout=180)
            if res_dl.returncode == 0 and temp_section.exists() and temp_section.stat().st_size > 1000:
                downloaded = True
                break
            last_err = res_dl.stderr or last_err

        if not downloaded:
            return {
                "success": False,
                "error": f"Failed to download clip section: {clean_ytdlp_error(last_err)}"
            }

        ass_file = None
        if with_subtitles:
            has_subs = generate_clip_ass_file(
                job_id=job_id,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                temp_ass_path=temp_ass,
                video_path=temp_section,
                is_already_trimmed=True
            )
            if has_subs:
                ass_file = temp_ass

        res_ff = render_ffmpeg_9_16(
            input_video_path=temp_section,
            output_clip_path=clip_path,
            start_seconds=0,
            duration=duration,
            aspect_ratio=aspect_ratio,
            quality=quality,
            is_already_trimmed=True,
            subtitles_ass_path=ass_file
        )

        for p in [temp_section, temp_ass]:
            if p.exists():
                try:
                    os.remove(p)
                except Exception:
                    pass

        if res_ff.returncode == 0 and clip_path.exists():
            size_mb = round(clip_path.stat().st_size / (1024 * 1024), 2)
            ratio_label = {
                "9:16_blur": "9:16 Vertical (Blur Background)",
                "9:16_crop": "9:16 Vertical (Fill / Crop)",
                "9:16_fit": "9:16 Vertical (Fit / Black Bars)",
                "original": "Original Ratio"
            }.get(aspect_ratio, "9:16 Vertical")

            quality_label = "720x1280 (Fast)" if quality == "fast" else "1080x1920 (Full HD)"
            sub_label = " • 💬 Subtitles" if (with_subtitles and ass_file) else ""

            return {
                "success": True,
                "filename": clip_filename,
                "title": clip_name,
                "path": str(clip_path),
                "size_mb": size_mb,
                "duration": round(duration, 2),
                "duration_str": format_timestamp(duration),
                "aspect_ratio": aspect_ratio,
                "ratio_label": ratio_label + sub_label,
                "quality": quality_label,
                "has_subtitles": bool(with_subtitles and ass_file),
                "download_url": f"/api/download-clip/{clip_filename}?name={clean_name}_9x16",
                "preview_url": f"/clips/{clip_filename}",
            }
        else:
            return {"success": False, "error": f"FFmpeg render error: {res_ff.stderr[-300:]}"}

    except Exception as e:
        for p in [temp_section, temp_ass]:
            if p.exists():
                try:
                    os.remove(p)
                except Exception:
                    pass
        return {"success": False, "error": str(e)}


def create_clip_from_local(video_path, start_seconds, end_seconds, clip_name, job_id,
                           aspect_ratio="9:16_blur", quality="fast", with_subtitles=True):
    """Render 9:16 clip directly from a local uploaded video file with optional Reel subtitles."""
    clean_name = re.sub(r'[^\w\-_\. ]', '_', clip_name.strip())[:40] or "clip"
    unique_suffix = uuid.uuid4().hex[:6]
    clip_filename = f"{job_id}_{clean_name}_{unique_suffix}.{CLIP_FORMAT}"
    clip_path = CLIPS_DIR / clip_filename
    temp_ass = DOWNLOADS_DIR / f"temp_{job_id}_{unique_suffix}.ass"

    duration = max(0.5, end_seconds - start_seconds)

    try:
        ass_file = None
        if with_subtitles:
            has_subs = generate_clip_ass_file(
                job_id=job_id,
                start_seconds=start_seconds,
                end_seconds=end_seconds,
                temp_ass_path=temp_ass,
                video_path=video_path,
                is_already_trimmed=False
            )
            if has_subs:
                ass_file = temp_ass

        res_ff = render_ffmpeg_9_16(
            input_video_path=video_path,
            output_clip_path=clip_path,
            start_seconds=start_seconds,
            duration=duration,
            aspect_ratio=aspect_ratio,
            quality=quality,
            is_already_trimmed=False,
            subtitles_ass_path=ass_file
        )

        if temp_ass.exists():
            try:
                os.remove(temp_ass)
            except Exception:
                pass

        if res_ff.returncode == 0 and clip_path.exists():
            size_mb = round(clip_path.stat().st_size / (1024 * 1024), 2)
            ratio_label = {
                "9:16_blur": "9:16 Vertical (Blur Background)",
                "9:16_crop": "9:16 Vertical (Fill / Crop)",
                "9:16_fit": "9:16 Vertical (Fit / Black Bars)",
                "original": "Original Ratio"
            }.get(aspect_ratio, "9:16 Vertical")

            quality_label = "720x1280 (Fast)" if quality == "fast" else "1080x1920 (Full HD)"
            sub_label = " • 💬 Subtitles" if (with_subtitles and ass_file) else ""

            return {
                "success": True,
                "filename": clip_filename,
                "title": clip_name,
                "path": str(clip_path),
                "size_mb": size_mb,
                "duration": round(duration, 2),
                "duration_str": format_timestamp(duration),
                "aspect_ratio": aspect_ratio,
                "ratio_label": ratio_label + sub_label,
                "quality": quality_label,
                "has_subtitles": bool(with_subtitles and ass_file),
                "download_url": f"/api/download-clip/{clip_filename}?name={clean_name}_9x16",
                "preview_url": f"/clips/{clip_filename}",
            }
        else:
            return {"success": False, "error": f"FFmpeg render error: {res_ff.stderr[-300:]}"}

    except Exception as e:
        if temp_ass.exists():
            try:
                os.remove(temp_ass)
            except Exception:
                pass
        return {"success": False, "error": str(e)}


# ===================== BACKGROUND PIPELINE =====================

def process_video_pipeline(url, job_id, is_local_upload=False, local_filepath=None, num_clips=8):
    """
    High-performance pipeline:
    - For URLs: fetches metadata in seconds; prepares requested number of clips.
    - For Local Uploads: probes duration and transcribes short videos with Groq Whisper Large v3.
    - Works seamlessly for multi-hour videos!
    """
    job = get_job(job_id)
    if not job:
        return

    if is_local_upload and local_filepath:
        video_path = local_filepath
        job["video_path"] = video_path
        job["status"] = "processing"
        job["message"] = "Local video loaded. Inspecting timeline..."
        save_job(job)

        try:
            cmd = [FFMPEG_PATH, "-i", video_path, "-hide_banner"]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            duration_match = re.search(r'Duration:\s*(\d+):(\d+):(\d+\.?\d*)', result.stderr)
            if duration_match:
                h, m, s = duration_match.groups()
                job["duration"] = int(h) * 3600 + int(m) * 60 + float(s)
        except Exception:
            job["duration"] = 0

        # If video <= 25 mins, transcribe full audio quickly using Groq Whisper Large v3 (or local whisper)
        if 0 < job["duration"] <= 1500 and is_groq_configured():
            job["status"] = "transcribing"
            job["message"] = "Transcribing with Groq Whisper Large v3..."
            save_job(job)
            cues = transcribe_clip_audio_to_cues(video_path, 0, job["duration"], is_already_trimmed=True)
            if cues:
                job["transcript"] = [
                    {
                        "id": idx,
                        "start": s,
                        "end": e,
                        "start_str": format_timestamp(s),
                        "end_str": format_timestamp(e),
                        "text": txt
                    }
                    for idx, (s, e, txt) in enumerate(cues)
                ]
        elif 0 < job["duration"] <= 1200:
            try:
                import whisper
                job["status"] = "transcribing"
                job["message"] = "Transcribing with local Whisper AI..."
                save_job(job)
                model = whisper.load_model(WHISPER_MODEL)
                result = model.transcribe(video_path, verbose=False, word_timestamps=False)
                segments = []
                for seg in result.get("segments", []):
                    s_sec = round(float(seg["start"]), 2)
                    e_sec = round(float(seg["end"]), 2)
                    segments.append({
                        "id": seg["id"],
                        "start": s_sec,
                        "end": e_sec,
                        "start_str": format_timestamp(s_sec),
                        "end_str": format_timestamp(e_sec),
                        "text": seg["text"].strip(),
                    })
                job["transcript"] = segments
            except Exception:
                job["transcript"] = []

        suggest_clips_with_ai(job_id, num_clips=num_clips)
        job = get_job(job_id) or job
        job["status"] = "ready"
        job["message"] = f"Ready! {len(job.get('suggestions', []))} moments prepared from {format_timestamp(job['duration'])} video."
        save_job(job)

    else:
        job["status"] = "downloading"
        job["message"] = "Fetching video details & timeline..."
        save_job(job)

        info, err_msg = get_video_info(url)
        if not info:
            job["status"] = "error"
            job["message"] = err_msg or "Could not fetch video info from URL. Please check the link."
            save_job(job)
            return

        job["title"] = info.get("title", "Video")
        job["duration"] = info.get("duration", 0)
        save_job(job)

        job["status"] = "transcribing"
        job["message"] = "Loading captions & timeline markers..."
        save_job(job)

        captions = fetch_video_subtitles(url, job_id)
        job["transcript"] = captions if captions else []
        save_job(job)

        suggest_clips_with_ai(job_id, num_clips=num_clips)
        job = get_job(job_id) or job
        job["status"] = "ready"
        job["message"] = f"Ready! {len(job.get('suggestions', []))} viral 9:16 moments prepared. Choose any moment for instant download!"
        save_job(job)


# ===================== ROUTES =====================

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/health")
def api_health():
    runtime_name, runtime_path = get_js_runtime_info()
    return jsonify({
        "status": "ok",
        "js_runtime": runtime_name or "none",
        "groq_configured": is_groq_configured(),
        "gemini_configured": is_gemini_configured(),
        "cookies_configured": COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 20,
    })


@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    """Get or update app configuration."""
    global GEMINI_API_KEY, GROQ_API_KEY, YOUTUBE_COOKIES
    if request.method == "POST":
        data = request.get_json() or {}
        new_gemini = data.get("gemini_api_key", "").strip()
        new_groq = data.get("groq_api_key", "").strip()
        new_cookies = data.get("youtube_cookies", "").strip()

        env_path = BASE_DIR / ".env"
        content = ""
        if env_path.exists():
            content = env_path.read_text(encoding="utf-8")

        if new_gemini:
            GEMINI_API_KEY = new_gemini
            if "GEMINI_API_KEY=" in content:
                content = re.sub(r'GEMINI_API_KEY=.*', f'GEMINI_API_KEY={new_gemini}', content)
            else:
                content += f"\nGEMINI_API_KEY={new_gemini}\n"

        if new_groq:
            GROQ_API_KEY = new_groq
            if "GROQ_API_KEY=" in content:
                content = re.sub(r'GROQ_API_KEY=.*', f'GROQ_API_KEY={new_groq}', content)
            else:
                content += f"\nGROQ_API_KEY={new_groq}\n"

        if new_cookies:
            YOUTUBE_COOKIES = new_cookies
            COOKIES_FILE.write_text(new_cookies, encoding="utf-8")

        try:
            env_path.write_text(content, encoding="utf-8")
        except Exception:
            pass
        return jsonify({"success": True, "message": "Settings updated!"})

    runtime_name, _ = get_js_runtime_info()
    return jsonify({
        "gemini_configured": is_gemini_configured(),
        "groq_configured": is_groq_configured(),
        "cookies_configured": COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 20,
        "js_runtime": runtime_name or "none",
        "whisper_model": WHISPER_MODEL,
        "ffmpeg_path": FFMPEG_PATH,
        "default_aspect_ratio": DEFAULT_ASPECT_RATIO,
        "clip_format": CLIP_FORMAT,
        "max_video_duration": MAX_VIDEO_DURATION,
        "default_num_clips": DEFAULT_NUM_CLIPS
    })


@app.route("/api/video-info", methods=["POST"])
def api_video_info():
    """Get video metadata from URL."""
    data = request.get_json() or {}
    url = data.get("url", "").strip()

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    info, err_msg = get_video_info(url)
    if info:
        return jsonify(info)
    return jsonify({"error": err_msg or "Could not fetch video info. Please verify the URL."}), 400


@app.route("/api/upload", methods=["POST"])
def api_upload():
    """Upload a local video file directly (supports multi-hour files up to 16GB)."""
    if 'video' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files['video']
    if not file or file.filename == '':
        return jsonify({"error": "No file selected"}), 400

    num_clips = int(request.form.get("num_clips", DEFAULT_NUM_CLIPS))
    job_id = uuid.uuid4().hex[:12]
    ext = Path(file.filename).suffix or ".mp4"
    saved_filename = f"{job_id}{ext}"
    saved_path = DOWNLOADS_DIR / saved_filename
    file.save(str(saved_path))

    job = {
        "id": job_id,
        "url": file.filename,
        "title": file.filename,
        "status": "queued",
        "message": "Local video uploaded. Inspecting timeline...",
        "video_path": str(saved_path),
        "transcript": [],
        "suggestions": [],
        "clips": [],
        "duration": 0,
        "num_clips": num_clips,
        "created_at": time.time(),
    }
    save_job(job)

    thread = threading.Thread(
        target=process_video_pipeline,
        args=(None, job_id, True, str(saved_path), num_clips)
    )
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id, "message": "Upload complete, pipeline running!"})


@app.route("/api/process", methods=["POST"])
def api_process():
    """Start video processing pipeline from URL with requested clip count."""
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    num_clips = int(data.get("num_clips", DEFAULT_NUM_CLIPS))

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "url": url,
        "status": "queued",
        "message": "Starting video analysis...",
        "video_path": None,
        "transcript": [],
        "suggestions": [],
        "clips": [],
        "duration": 0,
        "num_clips": num_clips,
        "created_at": time.time(),
    }
    save_job(job)

    thread = threading.Thread(target=process_video_pipeline, args=(url, job_id, False, None, num_clips))
    thread.daemon = True
    thread.start()

    return jsonify({"job_id": job_id, "message": "Processing started!"})


@app.route("/api/status/<job_id>")
def api_status(job_id):
    """Check processing status and retrieve suggestions."""
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    return jsonify({
        "id": job.get("id", job_id),
        "status": job.get("status", "unknown"),
        "message": job.get("message", ""),
        "duration": job.get("duration", 0),
        "duration_str": format_timestamp(job.get("duration", 0)),
        "transcript": job.get("transcript", []),
        "suggestions": job.get("suggestions", []),
        "clips": job.get("clips", []),
        "num_clips": job.get("num_clips", DEFAULT_NUM_CLIPS),
        "has_transcript": len(job.get("transcript", [])) > 0,
        "has_suggestions": len(job.get("suggestions", [])) > 0,
    })


@app.route("/api/clip", methods=["POST"])
def api_create_clip():
    """
    Create a 9:16 clip from processed video with fast or high quality and Reel subtitles.
    Works for online URLs and local video files, including multi-hour content.
    """
    data = request.get_json() or {}
    job_id = data.get("job_id")
    start = float(data.get("start", 0))
    end = float(data.get("end", 0))
    name = data.get("name", "clip")
    aspect_ratio = data.get("aspect_ratio", DEFAULT_ASPECT_RATIO)
    quality = data.get("quality", "fast")
    with_subtitles = bool(data.get("subtitles", True))

    job = get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    video_path = job.get("video_path")
    url = job.get("url")

    if end <= start:
        return jsonify({"error": "End time must be greater than start time"}), 400

    if end - start > 600:
        return jsonify({"error": "Single clip duration must be under 10 minutes"}), 400

    if video_path and os.path.exists(video_path):
        result = create_clip_from_local(video_path, start, end, name, job_id, aspect_ratio, quality, with_subtitles=with_subtitles)
    elif url:
        result = create_clip_from_url(url, start, end, name, job_id, aspect_ratio, quality, with_subtitles=with_subtitles)
    else:
        return jsonify({"error": "No source video available to clip"}), 400

    if result.get("success"):
        job["clips"].append(result)
        save_job(job)
        return jsonify(result)
    else:
        return jsonify({"error": result.get("error", "Failed to render clip")}), 500


@app.route("/api/batch-clip", methods=["POST"])
def api_batch_clip():
    """Render all suggested clips in batch for one-click ZIP download."""
    data = request.get_json() or {}
    job_id = data.get("job_id")
    aspect_ratio = data.get("aspect_ratio", DEFAULT_ASPECT_RATIO)
    quality = data.get("quality", "fast")
    with_subtitles = bool(data.get("subtitles", True))

    job = get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    suggestions = job.get("suggestions", [])
    if not suggestions:
        return jsonify({"error": "No suggestions available to render"}), 400

    video_path = job.get("video_path")
    url = job.get("url")

    created_titles = {c.get("title") for c in job.get("clips", [])}
    rendered_count = 0

    for idx, s in enumerate(suggestions):
        if s.get("title") in created_titles:
            continue
        start = s.get("start_seconds", 0)
        end = s.get("end_seconds", 30)
        name = s.get("title", f"Clip {idx+1}")

        if video_path and os.path.exists(video_path):
            res = create_clip_from_local(video_path, start, end, name, job_id, aspect_ratio, quality, with_subtitles=with_subtitles)
        elif url:
            res = create_clip_from_url(url, start, end, name, job_id, aspect_ratio, quality, with_subtitles=with_subtitles)
        else:
            continue

        if res.get("success"):
            job["clips"].append(res)
            save_job(job)
            rendered_count += 1

    return jsonify({
        "success": True,
        "rendered_count": rendered_count,
        "total_clips": len(job.get("clips", [])),
        "download_zip_url": f"/api/download-all/{job_id}"
    })


@app.route("/api/download-clip/<filename>")
def api_download_clip(filename):
    """Download a created clip with attachment header and friendly filename."""
    clip_path = CLIPS_DIR / filename
    if clip_path.exists():
        friendly_name = request.args.get("name", "").strip()
        if not friendly_name:
            friendly_name = filename
        if not friendly_name.endswith(f".{CLIP_FORMAT}"):
            friendly_name = f"{friendly_name}.{CLIP_FORMAT}"
        friendly_name = re.sub(r'[^\w\-_\. ]', '_', friendly_name)

        return send_file(
            str(clip_path),
            as_attachment=True,
            download_name=friendly_name,
            mimetype="video/mp4"
        )
    return jsonify({"error": "Clip file not found"}), 404


@app.route("/api/download-all/<job_id>")
def api_download_all(job_id):
    """Download all clips for a job in a single ZIP file."""
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    clips = job.get("clips", [])
    if not clips:
        return jsonify({"error": "No clips created yet. Render some clips first!"}), 400

    mem_zip = io.BytesIO()
    with zipfile.ZipFile(mem_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, c in enumerate(clips):
            fname = c.get("filename")
            if fname:
                c_path = CLIPS_DIR / fname
                if c_path.exists():
                    clean_title = re.sub(r'[^\w\-_\. ]', '_', c.get('title', f'clip_{idx+1}'))
                    zip_name = f"{idx+1:02d}_{clean_title}_9x16.{CLIP_FORMAT}"
                    zf.write(str(c_path), arcname=zip_name)

    mem_zip.seek(0)
    video_title = re.sub(r'[^\w\-_\. ]', '_', job.get("title", f"clips_{job_id}"))[:30]
    return send_file(
        mem_zip,
        as_attachment=True,
        download_name=f"{video_title}_9x16_Clips.zip",
        mimetype="application/zip"
    )


@app.route("/clips/<filename>")
def serve_clip(filename):
    """Stream clip for inline HTML5 video player."""
    return send_from_directory(str(CLIPS_DIR), filename)


@app.route("/api/cleanup/<job_id>", methods=["DELETE"])
def api_cleanup(job_id):
    """Clean up downloaded files for a job."""
    job = get_job(job_id)
    if job:
        video_path = job.get("video_path")
        if video_path and os.path.exists(video_path):
            try:
                os.remove(video_path)
            except Exception:
                pass
        with jobs_lock:
            jobs.pop(job_id, None)
            job_path = JOBS_DIR / f"{job_id}.json"
            if job_path.exists():
                try:
                    os.remove(job_path)
                except Exception:
                    pass
        return jsonify({"message": "Cleaned up successfully"})
    return jsonify({"error": "Job not found"}), 404


# ===================== MAIN =====================

if __name__ == "__main__":
    runtime_name, _ = get_js_runtime_info()
    print("\n" + "=" * 65)
    print("  🎬  AI Video Clipper (9:16 Fast & HD Vertical Clips)")
    print("=" * 65)
    print(f"  Downloads:      {DOWNLOADS_DIR}")
    print(f"  Clips:          {CLIPS_DIR}")
    print(f"  Default Ratio:  9:16 Vertical (Blur Background)")
    print(f"  Fast Download:  ⚡ Enabled (Instant render + ZIP export)")
    print(f"  Clips Default:  {DEFAULT_NUM_CLIPS} clips (User configurable)")
    print(f"  Max Duration:   No Limit (Hours Supported)")
    print(f"  Max Upload:     16 GB")
    print(f"  JS Runtime:     {runtime_name or 'None'}")
    print(f"  Groq AI:        {'✅ Configured (Whisper Large v3 + Llama 3.3)' if is_groq_configured() else '⚠️ Not set'}")
    print(f"  Gemini AI:      {'✅ Configured' if is_gemini_configured() else '⚠️ Not set'}")
    print(f"  FFmpeg:         {FFMPEG_PATH}")
    print("=" * 65)
    print("  Open http://localhost:5000 in your browser")
    print("=" * 65 + "\n")

    app.run(debug=True, host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
