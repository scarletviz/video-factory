"""Generate voice audio for episodes with Kokoro.

For each episode folder (episodes/<name>/script.json) this writes:
  out/<name>/lines/NN-<speaker>.wav   one file per line
  out/<name>/dialogue.wav             all lines joined with a short gap
  out/<name>/timeline.json            start/end time of every line (used later for lip sync and captions)

Usage:
  python scripts/tts.py                      # every episode
  python scripts/tts.py episodes/ep000-voice-test
"""

import json
import os
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from kokoro import KPipeline

ROOT = Path(__file__).resolve().parent.parent
# Optional overrides for a tighter edit: TTS_SPEED_SCALE multiplies every voice speed, TTS_GAP replaces the pause between lines.
SPEED_SCALE = float(os.environ.get("TTS_SPEED_SCALE", "1"))
GAP_OVERRIDE = os.environ.get("TTS_GAP")
SAMPLE_RATE = 24000

_pipelines = {}


def pipeline_for(voice):
    lang = voice[0]  # "a" = American English, "b" = British English
    if lang not in _pipelines:
        _pipelines[lang] = KPipeline(lang_code=lang)
    return _pipelines[lang]


def synthesize(text, voice, speed):
    chunks = []
    for result in pipeline_for(voice)(text, voice=voice, speed=speed):
        audio = result.audio if hasattr(result, "audio") else result[2]
        if audio is None:
            continue
        chunks.append(audio.numpy() if hasattr(audio, "numpy") else np.asarray(audio))
    return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)


# Expressive engine (script "voice_engine": "chatterbox"): Chatterbox speaks each line in the character's own
# timbre (a Kokoro sample of that character is the voice reference) with an emotion level from the line's expression.
EXAGGERATION = {"neutral": 0.5, "happy": 0.65, "smug": 0.58, "shocked": 0.85, "angry": 0.8, "worried": 0.62,
                "scared": 0.88, "sad": 0.55, "evil": 0.78, "annoyed": 0.6, "surprised": 0.8}
SPEAKER_BOOST = {"zeph": 0.1, "dev": 0.05, "narrator": -0.08, "lantern": -0.05}
REF_TEXT = ("Hello there. This is how I sound when I'm talking normally, telling you a story. "
            "Sometimes I get excited, sometimes I whisper, but this is my everyday voice.")
_cb = {}


def chatterbox_model():
    if "m" not in _cb:
        from chatterbox.tts import ChatterboxTTS
        _cb["m"] = ChatterboxTTS.from_pretrained(device="cpu")
    return _cb["m"]


def voice_reference(speaker, cfg, ref_dir):
    path = ref_dir / f"{speaker}.wav"
    if not path.exists():
        sf.write(path, synthesize(REF_TEXT, cfg["voice"], cfg.get("speed", 1.0)), SAMPLE_RATE)
    return path


def mood_of(line):
    if line.get("expr"):
        return line["expr"]
    t = line["text"]
    if t.rstrip().endswith("!"):
        return "shocked"
    if any(w in t.lower() for w in ("lonely", "alone", "sad", "forgotten", "empty")):
        return "sad"
    return "neutral"


def synthesize_expressive(line, cfg, ref_dir):
    model = chatterbox_model()
    ex = min(1.0, max(0.25, EXAGGERATION.get(mood_of(line), 0.5) + SPEAKER_BOOST.get(line["speaker"], 0)))
    wav = model.generate(line["text"], audio_prompt_path=str(voice_reference(line["speaker"], cfg, ref_dir)),
                         exaggeration=ex, cfg_weight=0.3 if ex >= 0.75 else 0.5)
    audio = wav.squeeze(0).cpu().numpy().astype(np.float32)
    if model.sr != SAMPLE_RATE:   # keep one sample rate for the whole pipeline
        idx = np.linspace(0, len(audio) - 1, int(len(audio) * SAMPLE_RATE / model.sr))
        audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
    # trim the silence Chatterbox leaves at both ends so the edit stays tight
    loud = np.where(np.abs(audio) > 0.01)[0]
    if len(loud):
        audio = audio[max(0, loud[0] - 1200): loud[-1] + 2400]
    return audio


def render_episode(episode_dir, voices):
    script = json.loads((episode_dir / "script.json").read_text())
    expressive = script.get("voice_engine") == "chatterbox"
    ref_dir = ROOT / "out" / episode_dir.name / "voice-refs"
    if expressive:
        ref_dir.mkdir(parents=True, exist_ok=True)
    out_dir = ROOT / "out" / episode_dir.name
    lines_dir = out_dir / "lines"
    lines_dir.mkdir(parents=True, exist_ok=True)

    gap_s = float(GAP_OVERRIDE) if GAP_OVERRIDE else script.get("gap_seconds", 0.25)
    gap = np.zeros(int(gap_s * SAMPLE_RATE), dtype=np.float32)
    parts, timeline, cursor = [], [], 0.0

    for i, line in enumerate(script["lines"], start=1):
        speaker = line["speaker"]
        if speaker not in voices:
            raise SystemExit(f"{episode_dir.name}: no voice set for '{speaker}' in voices.json")
        cfg = voices[speaker]
        audio = synthesize_expressive(line, cfg, ref_dir) if expressive else synthesize(line["text"], cfg["voice"], cfg.get("speed", 1.0) * SPEED_SCALE)

        wav_name = f"{i:02d}-{speaker}.wav"
        sf.write(lines_dir / wav_name, audio, SAMPLE_RATE)

        duration = len(audio) / SAMPLE_RATE
        timeline.append({
            "index": i,
            "speaker": speaker,
            "text": line["text"],
            "file": f"lines/{wav_name}",
            "start": round(cursor, 3),
            "end": round(cursor + duration, 3),
        })
        # "pause_after": extra silence so a visual moment can play (story episodes)
        extra = np.zeros(int(float(line.get("pause_after", 0)) * SAMPLE_RATE), dtype=np.float32)
        parts += [audio, gap, extra]
        cursor += duration + (len(gap) + len(extra)) / SAMPLE_RATE
        print(f"  {wav_name}  {duration:5.2f}s  {line['text'][:60]}")

    sf.write(out_dir / "dialogue.wav", np.concatenate(parts), SAMPLE_RATE)
    (out_dir / "timeline.json").write_text(json.dumps({
        "title": script.get("title", episode_dir.name),
        "sample_rate": SAMPLE_RATE,
        "duration": round(cursor, 3),
        "lines": timeline,
    }, indent=2))
    print(f"{episode_dir.name}: {len(timeline)} lines, {cursor:.1f}s total")


def main():
    voices = {k: v for k, v in json.loads((ROOT / "voices.json").read_text()).items() if not k.startswith("_")}
    targets = [Path(a).resolve() for a in sys.argv[1:]] or sorted((ROOT / "episodes").glob("*/"))
    for episode_dir in targets:
        if (episode_dir / "script.json").exists():
            render_episode(episode_dir, voices)


if __name__ == "__main__":
    main()
