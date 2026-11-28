"""Soundtrack v2: voice-first mix with matched music, a curated sound kit and studio processing.

Reads out/<ep>/dialogue.wav and timeline.json, episodes/<ep>/script.json, and the audio library from AUDIO_DIR:
  AUDIO_DIR/music/generated.json + files   original tracks made with ACE-Step (preferred, matched by series)
  AUDIO_DIR/catalog/catalog.json            licensed library music (fallback)
  AUDIO_DIR/sfx-kit/kit.json + files        curated CC0 sound kit (roles -> files)
Writes:
  out/<ep>/mix.wav       voice + ducked, EQ'd music + sound effects, limited and normalised to -14 LUFS
  out/<ep>/credits.txt   credit lines for the description
Without music it still mixes voice and effects, so a render never fails for lack of a track.

Usage: python scripts/soundtrack.py <episode> [audio_dir]
"""

import hashlib
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import numpy as np
from pedalboard import Compressor, HighpassFilter, HighShelfFilter, Limiter, PeakFilter, Pedalboard

ROOT = Path(__file__).resolve().parent.parent
SR = 48000
UA = {"User-Agent": "video-factory/1.0"}
MOOD = {  # library fallback moods
    "how-it-works": "tech-corporate", "anime-explained": "uplifting-happy", "why-is-it-like-that": "calm-ambient",
    "games-and-gadgets": "action-epic", "myth-or-fact": "comedy-quirky", "versus": "action-epic",
    "sunday-teaser": "tension-suspense", "kiko-tales": "cinematic",
}
MUSIC_DB = -15.0        # music level in pauses (story formats use a steadier bed below) (relative to full scale before normalisation)
DUCK_DB = -10.0         # extra reduction while someone speaks
SWOOSH_GAIN = 0.35

# Sound for each visual beat (script.beats): (kit role, seconds after the beat appears, gain).
# Timing matches scripts/compose3d.mjs / compose_story3d.mjs: a beat appears 0.2 s into its line
# (hook/title at the line start, photo at line start + "at"; any beat may override with "at").
BEAT_SFX = {
    "hook": [("riser", 0.0, 0.45), ("impact", 1.0, 0.7)],
    "lowerthird": [("swoosh", 0.0, 0.4)],
    "filmreels": [("tick", 0.0, 0.5), ("tick", 0.18, 0.4)],
    "stage": [("curtain", 0.0, 0.7), ("chime", 0.5, 0.35)],
    "photo": [("shutter", 0.0, 0.6), ("swoosh", 0.05, 0.25)],
    "tv": [("tv-on", 0.0, 0.5)],
    "sparkles": [("sparkle", 0.5, 0.55)],
    "punch": [("impact", 0.0, 0.6)],
    "meter": [("tick", 0.4, 0.5), ("tick", 1.0, 0.5), ("chime", 2.4, 0.45)],
    "hearts": [("pop", 0.0, 0.6), ("pop", 0.3, 0.5), ("pop", 0.6, 0.5)],
    "bignumber": [("impact", 0.0, 0.6), ("chime", 0.15, 0.4)],
    # story beats
    "title": [("sting-open", 0.0, 0.6)],
    "magic": [("magic", 0.0, 0.55)],
    "footsteps": [("footstep", 0.0, 0.45), ("footstep", 0.42, 0.4), ("footstep", 0.84, 0.45)],
    "page": [("page", 0.0, 0.6)],
    "creak": [("creak", 0.0, 0.5)],
    "glow": [("sparkle", 0.0, 0.5)],
    # long-form tale events
    "lanterns-glow": [("chime", 0.2, 0.35)], "star-borrow": [("sparkle", 0.4, 0.45)], "light-lantern": [("magic", 0.0, 0.45)],
    "lanterns-rise": [("riser", 0.0, 0.45), ("sparkle", 1.2, 0.5)], "lanterns-sky": [("chime", 0.5, 0.35)],
    "stars-vanish": [("magic", 0.2, 0.5), ("magic", 1.6, 0.4)], "kiko-scan": [("tv-on", 0.0, 0.4)], "lanterns-fall": [("swoosh", 0.0, 0.5), ("swoosh", 1.5, 0.35)],
    "trail-appears": [("sparkle", 0.0, 0.5)], "give-lantern": [("chime", 0.6, 0.45)],
    "walk": [("footstep", 0.0, 0.35), ("footstep", 0.45, 0.3), ("footstep", 0.9, 0.35), ("footstep", 1.35, 0.3)],
    "pip-appears": [("sparkle", 0.3, 0.5)], "pip-guides": [("pop", 0.0, 0.4), ("pop", 0.4, 0.35)], "paths-split": [("chime", 0.3, 0.3)],
    "kiko-flash": [("magic", 0.0, 0.6)], "path-chosen": [("sparkle", 0.5, 0.4)],
    "stones-light": [("chime", 0.5, 0.35), ("chime", 0.85, 0.3), ("chime", 1.2, 0.3)], "stones-path": [("sparkle", 0.2, 0.35)],
    "crossing": [("footstep", 0.2, 0.4), ("footstep", 0.8, 0.4), ("footstep", 1.4, 0.4)], "slip": [("impact", 0.1, 0.55)], "catch": [("swoosh", 0.0, 0.5)],
    "shore": [("footstep", 0.0, 0.4), ("pop", 0.6, 0.35)], "murals-glow": [("magic", 0.0, 0.5)],
    "mural-1": [("page", 0.0, 0.4)], "mural-2": [("page", 0.0, 0.4)], "mural-3": [("page", 0.0, 0.4)],
    "crystals-hum": [("chime", 0.0, 0.4), ("chime", 0.5, 0.3)], "vera-appears": [("magic", 0.0, 0.45)], "door-glow": [("magic", 0.0, 0.4)],
    "door-opens": [("creak", 0.0, 0.6), ("riser", 0.4, 0.35)], "lantern-reveal": [("sting-open", 0.4, 0.45)], "lantern-wakes": [("chime", 0.0, 0.45)],
    "lantern-dim": [("magic", 0.0, 0.3)], "share-light": [("sparkle", 0.3, 0.5)], "glow-touch": [("magic", 0.0, 0.5)], "lantern-warm": [("sparkle", 0.0, 0.55)],
    "lantern-rise": [("riser", 0.0, 0.5)], "stars-release": [("sparkle", 0.0, 0.6), ("sparkle", 1.0, 0.5), ("sparkle", 2.0, 0.5)],
    "village-relight": [("chime", 0.0, 0.45), ("chime", 0.8, 0.35)], "festival": [("chime", 0.2, 0.35)],
}


def stable_pick(options, key):
    return options[int(hashlib.sha1(key.encode()).hexdigest(), 16) % len(options)] if options else None


def decode(path, sr=SR):
    """Any audio file -> float32 stereo array (n, 2)."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()


def place(bus, clip, t, gain=1.0):
    i = int(max(0, t) * SR)
    if i >= len(bus):
        return
    n = min(len(clip), len(bus) - i)
    bus[i:i + n] += clip[:n] * gain


def envelope(x, attack=0.03, release=0.4, win=0.02):
    """Smoothed speech envelope 0..1 from a mono signal."""
    hop = int(win * SR)
    frames = np.sqrt(np.mean(x[: len(x) // hop * hop].reshape(-1, hop) ** 2, axis=1))
    frames = np.clip(frames / (np.percentile(frames, 95) + 1e-9), 0, 1)
    out = np.zeros_like(frames)
    a, r, v = np.exp(-win / attack), np.exp(-win / release), 0.0
    for k, f in enumerate(frames):
        v = a * v + (1 - a) * f if f > v else r * v + (1 - r) * f
        out[k] = v
    env = np.repeat(out, hop)
    return np.pad(env, (0, max(0, len(x) - len(env))), mode="edge")[: len(x)]


SERIES_SFX = {   # 2D series: sounds from each line's effect and shot
    "fx:beam": [("riser", 0.0, 0.5), ("magic", 0.4, 0.45)], "fx:flashin": [("impact", 0.0, 0.6)], "fx:sparkle": [("sparkle", 0.1, 0.5)],
    "fx:crack": [("impact", 0.0, 0.65)], "fx:speed": [("swoosh", 0.0, 0.55)], "fx:circuit": [("tv-on", 0.1, 0.45)], "fx:cardglow": [("magic", 0.0, 0.5)],
    "fx:drones": [("tv-on", 0.0, 0.35)], "fx:sparks": [("impact", 0.1, 0.5)], "fx:beams": [("sparkle", 0.0, 0.55), ("sparkle", 0.8, 0.45)],
    "fx:greenglow": [("riser", 0.2, 0.4)], "fx:redsky": [("riser", 0.0, 0.45)],
    "shot:reveal": [("sting-open", 0.0, 0.55)], "shot:power": [("impact", 0.05, 0.55)],
    "insert:button": [("tick", 0.15, 0.6)], "insert:cardmachine": [("tick", 0.0, 0.4), ("chime", 0.5, 0.5)], "insert:card": [("sparkle", 0.1, 0.5)],
    "insert:phone": [("pop", 0.0, 0.45)], "insert:chat": [("pop", 0.1, 0.45), ("pop", 0.6, 0.4), ("pop", 1.1, 0.4)], "insert:cctv": [("tv-on", 0.0, 0.35)],
    "insert:hologram": [("magic", 0.0, 0.45)], "insert:bigscreen": [("tv-on", 0.0, 0.45)], "insert:news": [("chime", 0.0, 0.4)],
    "insert:tablet": [("tick", 0.0, 0.4)], "insert:phones": [("pop", 0.0, 0.4), ("pop", 0.25, 0.35)], "insert:hologramzeph": [("magic", 0.0, 0.45)],
    "insert:diagram": [("page", 0.0, 0.45)],
}


def beat_events(script, lines):
    by_index = {l["index"]: l for l in lines}
    events = []
    if script.get("format") == "series":
        for l in lines:
            src = script["lines"][l["index"] - 1]
            keys = [f"fx:{src['fx']}"] if src.get("fx") else []
            shot = src.get("shot", "")
            keys += [shot if shot.startswith("insert:") else f"shot:{shot}"]
            for k in keys:
                events += [(round(l["start"] - 0.1 + dt, 3), role, gain) for role, dt, gain in SERIES_SFX.get(k, [])]
        return sorted(events)
    for b in script.get("beats", []):
        line = by_index.get(b.get("line"))
        if not line or b.get("type") not in BEAT_SFX:
            continue
        default = 0 if b["type"] in ("hook", "title") else 0.6 if b["type"] == "photo" else 0.3 if script.get("format") == "tale" else 0.2
        t0 = line["start"] + b.get("at", default)
        events += [(round(t0 + dt, 3), role, gain) for role, dt, gain in BEAT_SFX[b["type"]]]
    return sorted(events)


def music_choice(audio, series, ep, dur):
    gen = audio / "music" / "generated.json"
    if gen.exists():
        tracks = [t for t in json.loads(gen.read_text()) if t.get("series") == series and t.get("approved", True)]
        t = stable_pick(sorted(tracks, key=lambda x: x["file"]), ep)
        if t:
            return audio / "music" / t["file"], t.get("credit") or f'Music: original track "{t["id"]}", made for this channel with ACE-Step 1.5 (MIT)'
    cat = audio / "catalog" / "catalog.json"
    if cat.exists():
        rows = [r for r in json.loads(cat.read_text()).get(MOOD.get(series, "uplifting-happy"), []) if (r.get("seconds") or 0) >= dur + 3]
        rows = sorted(rows, key=lambda r: (not (r.get("source") == "incompetech" or r.get("license") == "CC0"), r["download"]))
        for r in (([stable_pick(rows, ep)] + rows)[:5] if rows else []):
            dest = ROOT / "out" / ep / ("music" + (Path(r["download"].split("?")[0]).suffix or ".mp3"))
            try:
                with urllib.request.urlopen(urllib.request.Request(r["download"], headers=UA), timeout=60) as resp, open(dest, "wb") as f:
                    shutil.copyfileobj(resp, f)
                credit = f'Music: {r["attribution"]}' if r.get("license") != "CC0" else f'Music: "{r["title"]}" by {r.get("creator")} (CC0)'
                return dest, credit
            except Exception:
                continue
    return None, None


def main():
    ep = sys.argv[1]
    audio = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "audio-library"
    out = ROOT / "out" / ep
    timeline = json.loads((out / "timeline.json").read_text())
    script = json.loads((ROOT / "episodes" / ep / "script.json").read_text())
    lines = timeline["lines"]
    dur = round(timeline["duration"] + 0.5, 2)
    series = script.get("format") == "series"
    card_at = round(timeline["duration"] + 0.3, 2)
    if series:   # question / THE END card after the story: music keeps playing under it
        dur = round(card_at + (4.2 if not script.get("question") else 4.6), 2)
    n = int(dur * SR)
    credits = []

    # Voice: clean low end, gentle compression, a little presence.
    voice = decode(out / "dialogue.wav")[:n]
    voice = np.pad(voice, ((0, n - len(voice)), (0, 0)))
    voice = Pedalboard([HighpassFilter(85), Compressor(threshold_db=-20, ratio=3, attack_ms=8, release_ms=120),
                        PeakFilter(3200, gain_db=2.0, q=0.8)])(voice.T.copy(), SR).T

    # Music: matched track, EQ dip where the voice lives, ducked under speech, faded in/out.
    music_bus = np.zeros((n, 2), np.float32)
    def looped(path, length):
        m = decode(path)
        # strip silent head/tail (generated tracks end with a few silent seconds) so loops never drop out
        level = np.abs(m).max(axis=1)
        loud = np.where(level > 0.01)[0]
        if len(loud):
            m = m[loud[0]: loud[-1] + 1]
        xf = SR
        while len(m) < length:   # loop with a 1 s crossfade
            fade = np.linspace(0, 1, xf, dtype=np.float32)[:, None]
            m = np.concatenate([m[:-xf], m[-xf:] * (1 - fade) + m[:xf] * fade, m[xf:]])
        return m[:length]

    cues = script.get("music") or []
    gen_index = {t["id"]: t for t in json.loads((audio / "music" / "generated.json").read_text())} if (audio / "music" / "generated.json").exists() else {}
    cues = [c for c in cues if c.get("track") in gen_index]
    mpath = None
    if cues:   # music follows the story: one track per cue, 2.5 s crossfades at the hand-overs
        by_index = {l["index"]: l for l in lines}
        starts = [0.0 if k == 0 else by_index[c["line"]]["start"] - 1.0 for k, c in enumerate(cues)]
        m = np.zeros((n, 2), np.float32)
        xf = int(2.5 * SR)
        for k, c in enumerate(cues):
            a0 = int(starts[k] * SR); a1 = n if k + 1 == len(cues) else int(starts[k + 1] * SR) + xf
            seg = looped(audio / "music" / gen_index[c["track"]]["file"], a1 - a0)
            env_ = np.ones(len(seg), np.float32)
            if k: env_[:xf] = np.linspace(0, 1, xf)
            if k + 1 < len(cues): env_[-xf:] = np.linspace(1, 0, xf)
            m[a0:a1] += seg * env_[:, None]
        mpath = True
        names = sorted({c["track"] for c in cues})
        mcredit = "Music: original tracks " + ", ".join(f'"{x}"' for x in names) + ", made for this channel with ACE-Step 1.5 (MIT)"
    else:
        mpath, mcredit = music_choice(audio, script.get("series"), ep, dur)
        if mpath:
            m = looped(mpath, n)
    if mpath:
        m = Pedalboard([HighpassFilter(40), PeakFilter(2500, gain_db=-4.0, q=0.7), HighShelfFilter(9000, gain_db=-2.0)])(m.T.copy(), SR).T
        env = envelope(voice.mean(axis=1))
        # Shorts/series keep a continuous music bed under the voices (like the reference channels): lighter ducking
        steady = script.get("format") in ("series", "tale")
        gain_db = (MUSIC_DB - 2.5 + -5.5 * env) if steady else (MUSIC_DB + DUCK_DB * env)
        ramp = np.ones(n, np.float32)
        ramp[: int(0.4 * SR)] = np.linspace(0, 1, int(0.4 * SR))
        tail = int(1.8 * SR)
        ramp[-tail:] = np.linspace(1, 0, tail)
        music_bus = m * (10 ** (gain_db / 20) * ramp)[:, None]
        credits.append(mcredit)

    # Sound kit: one file per role for this episode, so the video sounds like one family.
    sfx_bus = np.zeros((n, 2), np.float32)
    kit_path = audio / "sfx-kit" / "kit.json"
    kit = json.loads(kit_path.read_text()) if kit_path.exists() else {}
    cache = {}

    def clip(role):
        if role not in cache:
            f = stable_pick(kit.get(role, []), ep + role)
            c = decode(audio / "sfx-kit" / f)[: int(1.6 * SR)] if f else None
            if c is not None:
                k = min(len(c), int(0.25 * SR))
                c[-k:] *= np.linspace(1, 0, k, dtype=np.float32)[:, None]
            cache[role] = c
        return cache[role]

    events = beat_events(script, lines)
    if script.get("format") == "tale":   # films: a soft swoosh only where the scene changes
        scene_of = {i + 1: l.get("scene") for i, l in enumerate(script["lines"])}
        switches = [max(0, l["start"] - 0.4) for i, l in enumerate(lines) if i and scene_of.get(l["index"]) != scene_of.get(lines[i - 1]["index"])]
    else:
        switches = [max(0, l["start"] - 0.1) for i, l in enumerate(lines) if i and l["speaker"] != lines[i - 1]["speaker"]]
    busy = [t for t, _, _ in events]
    for t in switches:
        if not any(abs(t - b) < 0.35 for b in busy) and clip("swoosh") is not None:
            place(sfx_bus, clip("swoosh"), t, SWOOSH_GAIN * (0.55 if series else 1))
    for t, role, gain in events:
        c = clip(role)
        if c is not None:
            place(sfx_bus, c, t, gain)
    if series:
        if clip("impact") is not None: place(sfx_bus, clip("impact"), card_at, 0.6)
        if clip("sting-end") is not None: place(sfx_bus, clip("sting-end"), card_at + 0.3, 0.5)
    elif clip("sting-end") is not None:
        place(sfx_bus, clip("sting-end"), dur - 1.7, 0.45)
    if kit:
        credits.append("Sound effects: Kenney.nl (CC0)")

    # Master: sum, soft limit, then loudness-normalise to -14 LUFS (two-pass ffmpeg loudnorm).
    mix = (voice + music_bus + sfx_bus * 0.9).astype(np.float32)
    mix = Pedalboard([Limiter(threshold_db=-2.0, release_ms=120)])(mix.T.copy(), SR).T
    tmp = out / "mix-pre.wav"
    raw = (np.clip(mix, -1, 1) * 32767).astype("<i2").tobytes()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "2", "-i", "-", str(tmp)], input=raw, check=True)
    probe = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(tmp), "-af", "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True).stderr
    j = json.loads(probe[probe.rindex("{"): probe.rindex("}") + 1])
    ln = (f"loudnorm=I=-14:TP=-1.5:LRA=11:measured_I={j['input_i']}:measured_TP={j['input_tp']}:measured_LRA={j['input_lra']}"
          f":measured_thresh={j['input_thresh']}:offset={j['target_offset']}:linear=true")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-af", ln, "-ar", str(SR), str(out / "mix.wav")], check=True)
    tmp.unlink()
    (out / "credits.txt").write_text("\n".join(c for c in credits if c) + "\n")
    print(f"mix: {'music' if mpath else 'no music'} + {len(events)} beat sounds + {len(switches)} speaker swooshes, {dur}s")


if __name__ == "__main__":
    main()
