#!/usr/bin/env python3
"""
Mindforge - AI voiceover pipeline (Phase 2)
===========================================
Turns a daily content package (JSON) into a synchronized 60-second narration
track and mixes it into the Phase 1 renderer.

  python narrator.py content/2026-11-14.json --outdir voice
  ->  voice/2026-11-14/scene_1.mp3 ... scene_5.mp3
      voice/2026-11-14/narration.wav   (exactly 60s, ready for render.py)
      voice/2026-11-14/report.json     (engine, durations, tempo, warnings)

What is spoken: ONLY the script itself (hook, misconception, truth, mechanism,
evidence, action, CTA). Scene directions, visual descriptions, CapCut notes,
hashtags and production metadata are never narrated.

TTS engines (configurable via MF_TTS_ENGINE env: auto | edge | gtts):
  edge - Microsoft Edge neural voices (free, no key, best quality).
         UNOFFICIAL service: known to occasionally 403 datacenter/CI IPs.
  gtts - Google Translate TTS fallback (free, no key, plainer voice).
Both fail -> pipeline FAILS LOUDLY. A video without narration is never
produced unless --engine none is passed explicitly.

Synchronization: each scene's narration starts ~0.25s after its scene begins.
If narration is longer than the scene window it is sped up with ffmpeg
`atempo` (max 1.45x). If still too long it BLEEDS into the next scene rather
than truncating words - and a warning is recorded in report.json.

Phase 6A: one voice is locked for the whole video. Auto mode uses Edge only;
a failed line is retried on the same engine and then fails loudly. It never
switches to a different engine mid-video. Narration is measured against each
scene, excessive silence is reported, and the final mix is normalized to a
configurable loudness target (default -14 LUFS / -1.5 dBTP).

Configuration (env or CLI):
  MF_TTS_VOICE       e.g. en-US-AndrewNeural (auto voice per language otherwise)
  MF_TTS_RATE        e.g. +8%  (default)
  MF_MUSIC_PATH      optional royalty-free audio file YOU provide (never downloaded)
  MF_MUSIC_GAIN      music volume, default 0.08, only used when path is set
  MF_ADAPTIVE_TIMING 1/0 (CLI default: 1) adapt scene length to the speech
  MF_LOUDNESS_NORMALIZE 1/0 (default 1)
  MF_LOUDNESS_LUFS   integrated loudness target, default -14
  MF_TRUE_PEAK_DBTP  true peak ceiling, default -1.5
  MF_MAX_SILENCE_RATIO  default 0.40 (natural pauses included)
  MF_MAX_GAP_SECONDS    default 3.0
"""

import asyncio
import io
import json
import math
import os
import re
import struct
import subprocess
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOTAL_SECONDS = 60.0
MIN_TOTAL_SECONDS = 8.0
SAMPLE_RATE = 24000
START_GAP = 0.25          # narration starts this long after scene start
FIRST_START_GAP = 0.15    # scene 1 starts almost immediately
END_GAP = 0.45            # narration should end this long before scene end
SCENE_TAIL = 0.35         # breathing room after each spoken line (adaptive)
MAX_TEMPO = 1.45          # fastest safe speech speed-up
MIN_TEMPO = 1.0           # never slow speech down artificially
WORDS_PER_SECOND = 2.7    # planning estimate at default rate

# Phase 6A audio quality defaults.
LOUDNESS_TARGET = -14.0   # integrated LUFS (YouTube target)
# Operate below the -1.5 dBTP delivery ceiling so independent measurement
# still meets it after encoder/inter-sample overshoot. The ceiling is kept
# separately so callers can reason about the hard requirement.
TRUE_PEAK_TARGET = -2.0   # dBTP operating target (0.5 dB safety margin)
TRUE_PEAK_CEILING = -1.5  # dBTP hard ceiling
LOUDNESS_LRA = 11.0
# Natural narration (breaths, sentence pauses, scene lead-in/tail) measures
# around 30-38% silence. The 40% default flags the dead-air failure mode
# (fixed 60s layout: 58-84%) without crying wolf on well-paced speech.
MAX_SILENCE_RATIO = 0.40
MAX_GAP_SECONDS = 3.0
SILENCE_MIN_GAP = 0.80

# ---------------------------------------------------------------------------
# Language detection & voices
# ---------------------------------------------------------------------------
def detect_language(text):
    """Cheap unicode-range detection; content is authored, not user text."""
    if re.search(r"[\u0400-\u04FF]", text):
        return "ru"
    if re.search(r"[\u4E00-\u9FFF]", text):
        return "zh"
    if re.search(r"[\u3040-\u30FF]", text):
        return "ja"
    if re.search(r"[\uAC00-\uD7AF]", text):
        return "ko"
    if re.search(r"[\u0600-\u06FF]", text):
        return "ar"
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if re.search(r"[\u00C0-\u024F]", text):
        return "es"
    return "en"


VOICES = {
    "en": "en-US-AndrewNeural",     # natural, engaging US male
    "ru": "ru-RU-DmitryNeural",
    "zh": "zh-CN-YunxiNeural",
    "ja": "ja-JP-KeitaNeural",
    "ko": "ko-KR-InJoonNeural",
    "ar": "ar-SA-HamedNeural",
    "hi": "hi-IN-MadhurNeural",
    "es": "es-ES-AlvaroNeural",
}


def resolve_voice(text, override=None):
    if override:
        return override
    return VOICES.get(detect_language(text), VOICES["en"])


# ---------------------------------------------------------------------------
# Narration text: composed ONLY from script fields - never from directions
# ---------------------------------------------------------------------------
def _strip_production(text):
    """Legacy packages derive narration from scene overlays, which may carry
    production leftovers. Strip everything that must never be spoken."""
    t = text
    t = re.sub(r"#[\w\-']+", "", t)                     # hashtags
    t = t.replace("✗", " ")                             # strike-through glyph
    t = re.sub(r"(?i)capcut\s*:.*", "", t)              # editor notes
    t = re.sub(r"(?im)^\s*(stickman|bar chart|split screen|export|canvas|logo)\s*:\s*", "", t)
    return t


def clean_spoken(text):
    """Make written-grammar fields comfortable to hear."""
    t = _strip_production(text)
    t = re.sub(r"\((\d{4})\)\s*:\s*", r" in \1, ", t)   # "Chen (2012): x" -> "Chen in 2012, x"
    t = re.sub(r"\((\d{4})\)", r", in \1,", t)          # remaining bare years
    t = re.sub(r"\(([^)]*)\)", r" \1", t)              # remaining parentheses -> spoken plain
    t = t.replace("et al.", "and colleagues")
    t = t.replace("e.g.", "for example").replace("i.e.", "that is")
    t = t.replace("~", "about ")
    t = t.replace("—", ", ").replace("–", " to ")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\s+([,.!?])", r"\1", t)               # no space before punctuation
    return t


def _cap_words(text, seconds, wps=WORDS_PER_SECOND):
    """Keep only whole sentences that plausibly fit the scene window.
    Never cuts mid-sentence: if the first sentence alone is too long it is
    kept in full and the tempo/bleed machinery handles the overrun."""
    limit = max(6, int(seconds * wps))
    words = text.split()
    if len(words) <= limit:
        return text
    kept, count = [], 0
    for sent in re.split(r"(?<=[.!?]) +", text):
        w = len(sent.split())
        if count + w <= limit or not kept:
            kept.append(sent)
            count += w
        else:
            break
    return " ".join(kept)


def build_narration(pkg):
    """Return a list of 5 spoken lines, one per scene (HOOK..PAYOFF).
    Backward compatible: works on any JSON that has the Phase 0 fields."""
    s = pkg["scenes"]
    hook = clean_spoken(pkg.get("hook", ""))
    misconception = clean_spoken(s[1].get("overlay", ""))
    # New packages carry dedicated top-level narration sources; legacy packages
    # fall back to the scene overlays (scene 3's overlay IS its content there).
    truth = clean_spoken(pkg.get("truth") or s[2].get("overlay", ""))
    mechanism = clean_spoken(pkg.get("mechanism") or "")
    evidence = clean_spoken(s[3].get("overlay", ""))
    action = clean_spoken(s[4].get("overlay", ""))

    windows = parse_windows(pkg)
    durs = [e - st for st, e in windows]

    n1 = _cap_words(hook, durs[0] - END_GAP)
    n2 = _cap_words(f"You probably believe this: {misconception} But that's not the full story.", durs[1] - END_GAP)
    n3 = _cap_words(f"{truth} Here's what's happening: {mechanism}".strip() if mechanism else truth,
                    durs[2] - END_GAP)
    n4 = _cap_words(evidence, durs[3] - END_GAP)
    n5 = _cap_words(f"{action} That's your Mindforge move for today. Follow for tomorrow's.", durs[4] - END_GAP)
    return [n1, n2, n3, n4, n5]


# ---------------------------------------------------------------------------
# Scene windows (same format as render.py, but standalone/stdlib)
# ---------------------------------------------------------------------------
def parse_windows(pkg):
    edges = []
    for sc in pkg["scenes"]:
        m = re.findall(r"(\d+):(\d+(?:\.\d+)?)", sc["time"])
        if len(m) != 2:
            raise ValueError(f"Unparseable scene time: {sc['time']!r}")
        edges.append((int(m[0][0]) * 60 + float(m[0][1]),
                      int(m[1][0]) * 60 + float(m[1][1])))
    edges.sort()
    return edges


def _format_seconds(seconds):
    """Format a duration as m:ss or m:ss.xx (accepted by both parsers)."""
    seconds = max(0.0, float(seconds))
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    if abs(rest - round(rest)) < 0.005:
        return "%d:%02d" % (minutes, int(round(rest)))
    return "%d:%05.2f" % (minutes, rest)


def _format_duration(seconds):
    seconds = max(0.0, float(seconds))
    if abs(seconds - round(seconds)) < 0.005:
        return "%ds" % int(round(seconds))
    return "%.2fs" % seconds


def update_package_timing(pkg, timing):
    """Write real (possibly adaptive) timing into package metadata.

    This is the single source of truth shared with ``timing.json``. It updates
    ``duration_seconds``, ``timing``, ``format`` and each scene's ``time`` /
    ``duration`` so the package cannot contradict the rendered audio.
    """
    if not isinstance(pkg, dict) or not isinstance(timing, dict):
        return pkg
    windows = timing.get("windows") or []
    total = timing.get("total_seconds")
    if total is None and windows:
        total = windows[-1][1]
    total = round(float(total), 3) if total is not None else None
    pkg["duration_seconds"] = total
    pkg["timing"] = {
        "mode": timing.get("mode", "fixed"),
        "source": timing.get("source", "narrator"),
        "total_seconds": total,
        "windows": [[round(float(a), 3), round(float(b), 3)]
                    for a, b in windows],
        "speech_seconds": timing.get("speech_seconds"),
        "silence_seconds": timing.get("silence_seconds"),
        "silence_ratio": timing.get("silence_ratio"),
        "longest_gap": timing.get("longest_gap"),
    }
    if total is not None:
        pkg["format"] = ("YouTube Short - %.1fs, 9:16, stickman animation"
                         % total)
    if len(windows) == len(pkg.get("scenes") or []):
        for scene, (start, end) in zip(pkg["scenes"], windows):
            scene["time"] = "%s - %s" % (_format_seconds(start),
                                         _format_seconds(end))
            scene["duration"] = _format_duration(float(end) - float(start))
    return pkg


# ---------------------------------------------------------------------------
# TTS engines
# ---------------------------------------------------------------------------
def _ffmpeg():
    exe = os.environ.get("MF_FFMPEG")
    if exe:
        return exe
    import shutil
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("ffmpeg not found (needed for audio processing)")


def _run_ffmpeg(args, timeout=120):
    subprocess.run([_ffmpeg(), "-y", *args],
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                   timeout=timeout, check=True)


def synth_edge(text, voice, out_path, rate, timeout=90, retries=3):
    """Microsoft Edge neural TTS. Unofficial - may 403 from datacenter IPs."""
    import edge_tts

    async def _once():
        com = edge_tts.Communicate(text, voice, rate=rate)
        await asyncio.wait_for(com.save(str(out_path)), timeout=timeout)

    last = None
    for attempt in range(retries):
        try:
            asyncio.run(_once())
            if Path(out_path).stat().st_size > 1000:
                return "edge"
        except Exception as e:  # noqa: BLE001 - report any failure to caller
            last = e
            import time
            time.sleep([3, 7, 15][min(attempt, 2)])
    raise RuntimeError(f"edge-tts failed after {retries} attempts: {last}")


def synth_gtts(text, voice, out_path, rate, **_):
    """Google Translate TTS fallback. `voice` is ignored (lang from prefix)."""
    from gtts import gTTS
    lang = voice.split("-")[0] if "-" in voice else "en"
    gTTS(text=text, lang=lang if lang in {"en", "ru", "zh", "ja", "ko", "ar", "hi", "es"} else "en").save(str(out_path))
    return "gtts"


def synth_none(text, voice, out_path, rate, **_):
    """Explicit silent mode (--engine none): writes a header-only track."""
    Path(out_path).write_bytes(b"")
    return "none"


ENGINES = {"edge": synth_edge, "gtts": synth_gtts, "none": synth_none}


def synth_with_fallback(text, voice, out_path, engine="auto", rate=None):
    """Synthesize one line with ONE locked engine.

    Auto mode selects Edge for the whole video. The engine's own retry loop
    handles transient failures; if it still fails, the pipeline raises. It must
    never silently switch to gTTS mid-video, because that changes the voice.
    gTTS remains available explicitly with ``engine="gtts"``.
    """
    rate = rate or os.environ.get("MF_TTS_RATE", "+8%")
    if engine in ENGINES:
        order = [engine]                      # explicit engine (incl. test fakes)
    else:
        order = ["edge"]                      # auto: one locked voice
    errors = []
    for name in order:
        try:
            used = ENGINES[name](text, voice, out_path, rate)
            return used
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
    raise RuntimeError("Locked TTS voice failed -> " + " | ".join(errors))


# ---------------------------------------------------------------------------
# Audio measurement / tempo / mixing (stdlib `wave` + ffmpeg decode)
# ---------------------------------------------------------------------------
def wav_duration(path):
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate())


def decode_to_wav(src, dst, tempo=None):
    """Decode any audio to 24kHz mono 16-bit PCM wav (optionally tempo-scaled)."""
    args = ["-i", str(src)]
    if tempo and abs(tempo - 1.0) > 0.01:
        args += ["-filter:a", f"atempo={tempo:.4f}"]
    args += ["-ar", str(SAMPLE_RATE), "-ac", "1", str(dst)]
    _run_ffmpeg(args)


def wav_samples(path):
    with wave.open(str(path), "rb") as w:
        raw = w.readframes(w.getnframes())
    n = len(raw) // 2
    return [struct.unpack("<h", raw[i * 2:i * 2 + 2])[0] for i in range(n)]


def normalize(samples, peak=0.82):
    m = max(1, max(abs(x) for x in samples) if samples else 1)
    if m <= int(peak * 32767):
        return samples, 1.0
    gain = peak * 32767 / m
    return [int(x * gain) for x in samples], gain


def analyze_wav_silence(path, min_gap=SILENCE_MIN_GAP, threshold_ratio=0.005):
    """Measure speech vs silence in a WAV using a relative amplitude gate.

    Returns duration, speech/silence seconds, the silence ratio, the longest
    gap, and every gap >= ``min_gap`` seconds with its start/end.
    """
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        raw = w.readframes(w.getnframes())
    total_samples = len(raw) // 2
    if total_samples <= 0:
        return {"duration": 0.0, "speech_seconds": 0.0,
                "silence_seconds": 0.0, "silence_ratio": 1.0,
                "longest_gap": 0.0, "gaps": []}
    samples = struct.unpack("<%dh" % total_samples, raw)
    peak = max(abs(v) for v in samples) or 1
    threshold = max(180, int(peak * threshold_ratio))
    speech = sum(1 for v in samples if abs(v) > threshold)
    gaps, run_start = [], None
    for idx, value in enumerate(samples):
        if abs(value) <= threshold:
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            seconds = (idx - run_start) / float(rate)
            if seconds >= min_gap:
                gaps.append({"start": round(run_start / float(rate), 2),
                             "end": round(idx / float(rate), 2),
                             "duration": round(seconds, 2)})
            run_start = None
    if run_start is not None:
        seconds = (total_samples - run_start) / float(rate)
        if seconds >= min_gap:
            gaps.append({"start": round(run_start / float(rate), 2),
                         "end": round(total_samples / float(rate), 2),
                         "duration": round(seconds, 2)})
    duration = total_samples / float(rate)
    speech_seconds = speech / float(rate)
    silence_seconds = max(0.0, duration - speech_seconds)
    return {
        "duration": round(duration, 3),
        "speech_seconds": round(speech_seconds, 3),
        "silence_seconds": round(silence_seconds, 3),
        "silence_ratio": round(silence_seconds / duration, 3) if duration else 1.0,
        "longest_gap": max((g["duration"] for g in gaps), default=0.0),
        "gaps": gaps,
    }


def _parse_loudnorm(stderr):
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def measure_loudness(path, target_i=LOUDNESS_TARGET,
                     target_tp=TRUE_PEAK_TARGET, target_lra=LOUDNESS_LRA):
    """Run ffmpeg's loudnorm analysis pass and return its JSON measurement."""
    af = ("loudnorm=I=%.1f:TP=%.1f:LRA=%.1f:print_format=json"
          % (target_i, target_tp, target_lra))
    proc = subprocess.run(
        [_ffmpeg(), "-hide_banner", "-i", str(path), "-af", af,
         "-f", "null", "-"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
    return _parse_loudnorm(proc.stderr.decode(errors="replace"))


def normalize_loudness(src, dst, target_i=LOUDNESS_TARGET,
                       target_tp=TRUE_PEAK_TARGET, target_lra=LOUDNESS_LRA):
    """Two-pass ffmpeg loudnorm. Falls back to a single pass, then a copy."""
    info = measure_loudness(src, target_i, target_tp, target_lra)
    if info:
        af = (
            "loudnorm=I=%.1f:TP=%.1f:LRA=%.1f:"
            "measured_I=%s:measured_TP=%s:measured_LRA=%s:"
            "measured_thresh=%s:offset=%s:linear=true"
            % (target_i, target_tp, target_lra,
               info.get("input_i", "-70"), info.get("input_tp", "0"),
               info.get("input_lra", "0"), info.get("input_thresh", "-70"),
               info.get("target_offset", "0"))
        )
        try:
            _run_ffmpeg(["-i", str(src), "-af", af,
                         "-ar", str(SAMPLE_RATE), "-ac", "1", str(dst)])
        except Exception:
            info = None
    if not info:
        af = "loudnorm=I=%.1f:TP=%.1f:LRA=%.1f" % (
            target_i, target_tp, target_lra)
        try:
            _run_ffmpeg(["-i", str(src), "-af", af,
                         "-ar", str(SAMPLE_RATE), "-ac", "1", str(dst)])
        except Exception:
            import shutil as _shutil
            _shutil.copyfile(str(src), str(dst))
            return {"target_lufs": target_i, "target_tp": target_tp,
                    "applied": False,
                    "note": "ffmpeg loudnorm unavailable; kept peak-safe mix"}
    post = measure_loudness(dst, target_i, target_tp, target_lra)
    output_tp_before_trim = _float_or_none((post or {}).get("input_tp"))
    peak_trim_db = 0.0
    # Independent measurement is the acceptance test. If encoder overshoot puts
    # the true peak above the -1.5 dBTP ceiling, trim to the operating target
    # (not merely under the ceiling). This is a last-resort safety net; the
    # -2.0 dBTP default normally makes it unnecessary.
    operating_tp = min(float(target_tp), TRUE_PEAK_CEILING - 0.2)
    if (post and output_tp_before_trim is not None
            and output_tp_before_trim > TRUE_PEAK_CEILING):
        peak_trim_db = round(min(0.0, operating_tp - output_tp_before_trim
                                 - 0.05), 2)
        if peak_trim_db < 0:
            trimmed = dst.with_name(dst.stem + ".tp" + dst.suffix)
            try:
                _run_ffmpeg(["-i", str(dst),
                             "-af", "volume=%.2fdB" % peak_trim_db,
                             "-ar", str(SAMPLE_RATE), "-ac", "1", str(trimmed)])
                trimmed.replace(dst)
                post = measure_loudness(dst, target_i, target_tp, target_lra)
            except Exception:
                try:
                    trimmed.unlink()
                except OSError:
                    pass
                peak_trim_db = 0.0
    return {
        "target_lufs": target_i,
        "target_tp": target_tp,
        "operating_tp": round(operating_tp, 2),
        "input_lufs": _float_or_none((info or {}).get("input_i")),
        "input_tp": _float_or_none((info or {}).get("input_tp")),
        "output_lufs": _float_or_none((post or {}).get("input_i")),
        "output_tp": _float_or_none((post or {}).get("input_tp")),
        "output_tp_before_trim": output_tp_before_trim,
        "peak_trim_db": peak_trim_db,
        "applied": True,
    }


def _float_or_none(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def plan_adaptive_windows(scene_records):
    """Build scene windows from measured speech, not artificial stretching.

    Each scene gets its spoken duration plus a small lead-in and tail. If the
    result would exceed 60s, return None so the caller keeps the fixed 60s
    layout (and the existing tempo/bleed machinery).
    """
    desired = []
    for i, rec in enumerate(scene_records):
        duration = (rec.get("fitted_duration") or rec.get("raw_duration")
                    or 1.0)
        lead = FIRST_START_GAP if i == 0 else START_GAP
        desired.append(max(1.2, lead + float(duration) + SCENE_TAIL))
    total = sum(desired)
    if total > TOTAL_SECONDS:
        return None
    if total < MIN_TOTAL_SECONDS:
        desired[-1] += MIN_TOTAL_SECONDS - total
        total = MIN_TOTAL_SECONDS
    windows, cursor = [], 0.0
    for duration in desired:
        windows.append((round(cursor, 3), round(cursor + duration, 3)))
        cursor += duration
    return windows


def mix_track(scene_audio, windows, out_path, music_path=None, music_gain=0.08,
              total_seconds=None):
    """Place each scene's samples on the master track; music is optional.

    ``total_seconds`` defaults to the legacy 60s so existing callers keep the
    exact same output. Words are never truncated: narration may bleed past a
    scene end, and the bleed is returned as a warning. Silence beyond the
    configured limits is also reported.
    """
    total_seconds = float(total_seconds if total_seconds is not None
                          else TOTAL_SECONDS)
    total = int(total_seconds * SAMPLE_RATE)
    track = [0] * total
    report = []
    placed = []
    for i, (path, (start, end)) in enumerate(zip(scene_audio, windows), 1):
        if not path or not Path(path).exists() or Path(path).stat().st_size == 0:
            raise RuntimeError(f"Scene {i} narration audio missing: {path}")
        samples = wav_samples(path)
        offset = int((start + (START_GAP if start > 0 else FIRST_START_GAP))
                     * SAMPLE_RATE)
        overflow = (offset + len(samples)) / SAMPLE_RATE - end
        if overflow > 0.05:
            report.append(f"scene {i}: narration bleeds {overflow:.2f}s past scene end (words preserved)")
        placed.append((offset, min(total, offset + len(samples))))
        for j, v in enumerate(samples):
            p = offset + j
            if p >= total:
                report.append(f"scene {i}: narration exceeded the master track - TAIL TRIMMED at master track")
                break
            track[p] += v
    if music_path:
        mg, _tmp = _decode_loop_music(music_path, total)
        if mg:
            for p in range(total):
                track[p] += int(mg[p] * music_gain)
    # Silence audit from the actual placement (cheap, before loudnorm).
    silent = 0.0
    cursor = 0
    for start, end in sorted(placed):
        if start > cursor:
            gap = (start - cursor) / float(SAMPLE_RATE)
            silent += gap
            if gap >= MAX_GAP_SECONDS:
                report.append("silence: %.2fs gap at %.2f-%.2fs"
                              % (gap, cursor / float(SAMPLE_RATE),
                                 start / float(SAMPLE_RATE)))
        cursor = max(cursor, end)
    if total > cursor:
        gap = (total - cursor) / float(SAMPLE_RATE)
        silent += gap
        if gap >= MAX_GAP_SECONDS:
            report.append("silence: %.2fs gap at %.2fs-end"
                          % (gap, cursor / float(SAMPLE_RATE)))
    ratio = silent / total_seconds if total_seconds else 1.0
    if ratio > MAX_SILENCE_RATIO:
        report.append("excessive silence: %.1f%% of the track (target <= %.0f%%)"
                      % (ratio * 100.0, MAX_SILENCE_RATIO * 100.0))
    # master saturation + normalization
    peak = max(1, max(abs(x) for x in track))
    scale = 1.0 if peak <= 32700 else 32700 / peak
    with wave.open(str(out_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        frames = bytearray()
        for v in track:
            x = int(v * scale)
            frames += struct.pack("<h", max(-32768, min(32767, x)))
        w.writeframes(bytes(frames))
    return report


def _decode_loop_music(music_path, total_samples):
    tmp = Path(music_path).with_suffix(".loop.wav")
    decode_to_wav(music_path, tmp)
    samples = wav_samples(tmp)
    try:
        tmp.unlink()
    except OSError:
        pass
    if not samples:
        return [0] * total_samples, None
    repeats = math.ceil(total_samples / len(samples))
    return (samples * repeats)[:total_samples], None


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off", "")


def generate_voiceover(pkg, outdir, engine="auto", voice_override=None, rate=None,
                       adaptive=False, normalize=None, target_lufs=None,
                       true_peak=None):
    """Full pipeline: narration text -> one locked voice -> timed mix.

    ``adaptive`` measures the real speech and sizes each scene around it, so a
    sparse script produces a shorter video instead of 20-30s of dead air. It
    never slows speech down; overlong lines still use the safe tempo ceiling.
    ``normalize`` defaults to the environment setting (on) and applies a
    two-pass loudnorm to ``target_lufs`` / ``true_peak``.
    """
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    lines = pkg.get("narration") or build_narration(pkg)
    if not lines or len(lines) != 5:
        raise RuntimeError("narration fields missing/invalid and could not be composed")
    for i, ln in enumerate(lines, 1):
        if not ln or len(ln.split()) < 2:
            raise RuntimeError(f"Scene {i} narration is empty or invalid: {ln!r}")

    voice = resolve_voice(" ".join(lines), voice_override)
    windows = parse_windows(pkg)
    target_lufs = (target_lufs if target_lufs is not None
                   else _env_float("MF_LOUDNESS_LUFS", LOUDNESS_TARGET))
    true_peak = (true_peak if true_peak is not None
                 else _env_float("MF_TRUE_PEAK_DBTP", TRUE_PEAK_TARGET))
    if normalize is None:
        normalize = _env_bool("MF_LOUDNESS_NORMALIZE", True)

    scene_files, report = [], {"engine_order": engine, "voice": voice, "scenes": []}
    for i, (line, (start, end)) in enumerate(zip(lines, windows), 1):
        mp3 = outdir / f"scene_{i}.mp3"
        used = synth_with_fallback(line, voice, mp3, engine, rate)
        if used == "none":
            scene_files.append(None)
            report["scenes"].append({"scene": i, "engine": "none", "audio": None})
            continue
        raw = outdir / f"scene_{i}_raw.wav"
        decode_to_wav(mp3, raw)
        dur = wav_duration(raw)
        max_len = (end - start) - END_GAP
        tempo = 1.0
        if dur > max_len > 0:
            tempo = min(MAX_TEMPO, dur / max_len)
        fitted = raw
        if tempo > 1.001:
            fitted = outdir / f"scene_{i}_fitted.wav"
            decode_to_wav(mp3, fitted, tempo=tempo)
            fitted_dur = wav_duration(fitted)
        else:
            fitted_dur = dur
        scene_files.append(fitted)
        report["scenes"].append({
            "scene": i, "engine": used, "text_words": len(line.split()),
            "raw_duration": round(dur, 2), "tempo": round(tempo, 2),
            "fitted_duration": round(fitted_dur, 2), "window": round(end - start, 2),
        })

    # Voice lock: one engine for the entire video, or fail. This catches an
    # injected/legacy engine that tries to switch voices per scene.
    engines_used = {sc.get("engine") for sc in report["scenes"]
                    if sc.get("engine") not in (None, "none")}
    if len(engines_used) > 1:
        raise RuntimeError(
            "Voice lock violated: multiple TTS engines were used in one video "
            "(%s). Retry the same voice or fail explicitly."
            % ", ".join(sorted(engines_used)))
    engine_used = next(iter(engines_used), "none")
    report["voice_lock"] = {"locked": True, "engine": engine_used,
                            "voice": voice}

    timing_windows = windows
    total_seconds = TOTAL_SECONDS
    adaptive_used = False
    if adaptive:
        planned = plan_adaptive_windows(report["scenes"])
        if planned:
            timing_windows = planned
            total_seconds = planned[-1][1]
            adaptive_used = True
            report["adaptive_fallback"] = False
        else:
            report["adaptive_fallback"] = True

    for rec, (start, end) in zip(report["scenes"], timing_windows):
        rec["start"] = round(start, 2)
        rec["end"] = round(end, 2)
        rec["window"] = round(end - start, 2)
        spoken = rec.get("fitted_duration") or 0.0
        rec["gap_after"] = round(max(0.0, (end - start) - spoken), 2)

    raw_narration = outdir / "narration_raw.wav"
    narration_path = outdir / "narration.wav"
    music = os.environ.get("MF_MUSIC_PATH")
    warnings = mix_track(
        scene_files, timing_windows, raw_narration,
        music_path=music if music else None,
        music_gain=_env_float("MF_MUSIC_GAIN", 0.08),
        total_seconds=total_seconds)

    if normalize:
        loudness = normalize_loudness(
            raw_narration, narration_path, target_lufs, true_peak)
    else:
        import shutil as _shutil
        _shutil.copyfile(raw_narration, narration_path)
        loudness = {"applied": False, "target_lufs": target_lufs,
                    "target_tp": true_peak}

    silence = analyze_wav_silence(narration_path)
    max_ratio = _env_float("MF_MAX_SILENCE_RATIO", MAX_SILENCE_RATIO)
    max_gap = _env_float("MF_MAX_GAP_SECONDS", MAX_GAP_SECONDS)
    already = " ".join(warnings)
    if (silence["silence_ratio"] > max_ratio
            and "excessive silence" not in already):
        warnings.append(
            "excessive silence: %.1f%% of the track (target <= %.0f%%)"
            % (silence["silence_ratio"] * 100.0, max_ratio * 100.0))
    for gap in silence["gaps"]:
        if gap["duration"] >= max_gap and "silence:" not in already:
            warnings.append("silence: %.2fs gap at %.2f-%.2fs"
                            % (gap["duration"], gap["start"], gap["end"]))
    if adaptive and not adaptive_used:
        warnings.append(
            "adaptive timing skipped: speech would exceed 60s; fixed layout kept")

    timing = {
        "mode": "adaptive" if adaptive_used else "fixed",
        "source": "narrator",
        "total_seconds": round(total_seconds, 3),
        "windows": [[round(s, 3), round(e, 3)] for s, e in timing_windows],
        "speech_seconds": silence["speech_seconds"],
        "silence_seconds": silence["silence_seconds"],
        "silence_ratio": silence["silence_ratio"],
        "longest_gap": silence["longest_gap"],
    }
    (outdir / "timing.json").write_text(
        json.dumps(timing, indent=2), encoding="utf-8")
    # Keep package metadata in lockstep with timing.json. The CLI persists the
    # mutated package; library callers see the same updated dict in memory.
    update_package_timing(pkg, timing)
    report["timing"] = timing
    report["silence"] = silence
    report["loudness"] = loudness
    report["warnings"] = warnings
    report["narration_wav"] = str(narration_path)
    (outdir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return narration_path, report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a.split("=", 1)[0] for a in argv[1:] if a.startswith("--")}
    opts = dict(a.split("=", 1) for a in argv[1:] if a.startswith("--") and "=" in a)
    json_path = Path(args[0]) if args else ROOT / "content" / f"{__import__('datetime').datetime.now(__import__('datetime').timezone.utc).strftime('%Y-%m-%d')}.json"
    if not json_path.exists():
        print(f"[error] JSON not found: {json_path}", file=sys.stderr)
        return 1
    pkg = json.loads(json_path.read_text(encoding="utf-8"))
    engine = opts.get("engine", os.environ.get("MF_TTS_ENGINE", "auto"))
    outdir = Path(opts.get("outdir", ROOT / "voice" / pkg.get("date", "out")))
    # Phase 6A defaults: adapt scene length to speech and normalize loudness.
    adaptive = _env_bool("MF_ADAPTIVE_TIMING", True)
    if "--no-adaptive" in flags:
        adaptive = False
    normalize = _env_bool("MF_LOUDNESS_NORMALIZE", True)
    if "--no-normalize" in flags:
        normalize = False
    target_lufs = _env_float(
        "MF_LOUDNESS_LUFS",
        opts.get("lufs", LOUDNESS_TARGET))
    true_peak = _env_float(
        "MF_TRUE_PEAK_DBTP",
        opts.get("true-peak", TRUE_PEAK_TARGET))
    try:
        narration, report = generate_voiceover(
            pkg, outdir, engine=engine,
            voice_override=os.environ.get("MF_TTS_VOICE"),
            adaptive=adaptive, normalize=normalize,
            target_lufs=target_lufs, true_peak=true_peak)
    except Exception as e:  # noqa: BLE001
        print(f"[error] voiceover generation FAILED: {e}", file=sys.stderr)
        print("        A silent video will NOT be produced. Fix TTS access or rerun.", file=sys.stderr)
        return 1
    # Persist the real adaptive timing into the package so its duration, scene
    # times and timing.json cannot disagree.
    try:
        json_path.write_text(json.dumps(pkg, indent=2, ensure_ascii=False),
                             encoding="utf-8")
    except OSError as exc:
        print(f"[warn] could not update package timing metadata: {exc}",
              file=sys.stderr)
    dur = wav_duration(narration)
    lock = report.get("voice_lock") or {}
    print(f"[ok] narration: {narration} ({dur:.2f}s, engine={lock.get('engine', '?')}, "
          f"voice={lock.get('voice', '?')})")
    timing = report.get("timing") or {}
    print(f"[info] timing: {timing.get('mode')} ({timing.get('total_seconds')}s); "
          f"speech {timing.get('speech_seconds')}s, silence "
          f"{timing.get('silence_ratio', 0) * 100:.1f}%")
    loud = report.get("loudness") or {}
    if loud.get("applied"):
        print(f"[info] loudness: {loud.get('output_lufs')} LUFS, "
              f"{loud.get('output_tp')} dBTP (target {loud.get('target_lufs')} / "
              f"{loud.get('target_tp')})")
    for w in report["warnings"]:
        print(f"[warn] {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
