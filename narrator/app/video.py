"""FFmpeg helpers: one MP4 segment per slide, concatenation, and SRT subtitles."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

FPS = 15


class VideoError(Exception):
    pass


def _run(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise VideoError(f"ffmpeg failed: {proc.stderr.strip()[-500:]}")


def probe_duration(path: Path) -> float:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True,
        text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError as exc:
        raise VideoError(f"Could not read the duration of {path.name}") from exc


def audio_duration(path: Path) -> float:
    """Exact length of an audio file, read from its packets.

    The quick header-based estimate is wrong for MP3s encoded to a pipe with a variable bitrate (no length header):
    it can report half the real length, which would cut the narration off."""
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "packet=pts_time,duration_time",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    end = 0.0
    for line in proc.stdout.splitlines():
        try:
            pts, dur = (float(x) for x in line.split(",")[:2])
        except ValueError:
            continue
        end = max(end, pts + dur)
    return end if end > 0 else probe_duration(path)


def make_segment(
    image: Path,
    audio: Path | None,
    out: Path,
    size: tuple[int, int],
    pause: float,
    silent_seconds: float,
    speech_len: float = 0.0,
    transition: str = "cut",
    motion: str = "none",
) -> float:
    """Still image + (narration | silence) -> MP4. Returns the segment duration.

    transition "fade": the slide fades in from black and out again during the pause after the narration.
    motion "zoom": a slow push-in (4%) so the picture isn't frozen while someone talks.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    total = (speech_len + pause) if audio is not None else silent_seconds
    fit = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black"
    filters = [fit]
    if motion == "zoom" and total > 0:
        frames = max(1, round(total * FPS))
        # draw at twice the size first so the slow zoom moves smoothly instead of in whole-pixel steps
        filters = [
            f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=decrease,pad={w * 2}:{h * 2}:(ow-iw)/2:(oh-ih)/2:color=black",
            f"zoompan=z='1+0.04*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={w}x{h}:fps={FPS}",
        ]
    if transition == "fade" and total > 0:
        f_in = round(min(0.5, total / 4), 2)
        # fade out only inside the pause after the narration, so the last words are never over a darkening slide
        f_out = round(min(0.7, pause if audio is not None else total / 4), 2)
        filters.append(f"fade=t=in:st=0:d={f_in}")
        if f_out > 0:
            filters.append(f"fade=t=out:st={max(0.0, total - f_out):.2f}:d={f_out}")
    filters.append("format=yuv420p")
    still = motion != "zoom"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-framerate", str(5 if still else FPS), "-i", str(image)]
    if audio is not None:
        cmd += ["-i", str(audio), "-af", f"apad=pad_dur={pause:.2f},afade=t=in:d=0.02"]
        tail = ["-t", f"{total:.3f}"] if speech_len > 0 else ["-shortest"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
        tail = ["-t", f"{silent_seconds:.2f}"]
    cmd += [
        "-vf", ",".join(filters),
        "-c:v", "libx264", *(["-tune", "stillimage"] if still else []), "-preset", "veryfast", "-crf", "23", "-r", str(FPS),
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
        *tail,
        "-movflags", "+faststart",
        str(out),
    ]
    _run(cmd)
    return probe_duration(out)


def concat(segments: list[Path], out: Path) -> None:
    listing = out.parent / "segments.txt"
    listing.write_text("".join(f"file '{p.resolve()}'\n" for p in segments), encoding="utf-8")
    _run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
          "-c", "copy", "-movflags", "+faststart", str(out)])
    listing.unlink(missing_ok=True)


# ---------- subtitles ----------

def split_cues(text: str, max_chars: int = 84) -> list[str]:
    """Break narration into subtitle-sized pieces, preferring sentence ends."""
    pieces: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        sentence = sentence.strip()
        while len(sentence) > int(max_chars * 1.4):
            cut = max(sentence.rfind(", ", 0, max_chars), sentence.rfind("; ", 0, max_chars))
            if cut < max_chars // 2:
                cut = sentence.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
            pieces.append(sentence[: cut + 1].strip())
            sentence = sentence[cut + 1:].strip()
        if sentence:
            pieces.append(sentence)
    cues: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + 1 + len(piece) > max_chars:
            cues.append(current)
            current = piece
        else:
            current = f"{current} {piece}".strip()
    if current:
        cues.append(current)
    return cues


def _ts(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_cues(entries: list[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    """entries: (start_seconds, speech_duration_seconds, text) per slide -> timed subtitle cues."""
    out: list[tuple[float, float, str]] = []
    for start, duration, text in entries:
        cues = split_cues(text)
        total_chars = sum(len(c) for c in cues) or 1
        t = start
        for cue in cues:
            span = duration * len(cue) / total_chars
            out.append((t, t + span, cue))
            t += span
    return out


def srt_from_cues(cues: list[tuple[float, float, str]], texts: list[str] | None = None) -> str:
    lines: list[str] = []
    for i, (start, end, text) in enumerate(cues):
        lines += [str(i + 1), f"{_ts(start)} --> {_ts(end)}", (texts[i] if texts else text), ""]
    return "\n".join(lines)


def build_srt(entries: list[tuple[float, float, str]]) -> str:
    return srt_from_cues(build_cues(entries))


def srt_to_vtt(srt: str) -> str:
    body = re.sub(r"(\d\d:\d\d:\d\d),(\d\d\d)", r"\1.\2", srt.replace("\r\n", "\n"))
    return "WEBVTT\n\n" + body


def embed_subtitles(src: Path, tracks: list[tuple[Path, str, str]], dst: Path) -> None:
    """Add soft subtitle tracks to an MP4. tracks: (srt_path, iso639_2_code, title)."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
    for path, _, _ in tracks:
        cmd += ["-i", str(path)]
    cmd += ["-map", "0:v", "-map", "0:a?"]
    for i in range(len(tracks)):
        cmd += ["-map", str(i + 1)]
    cmd += ["-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text"]
    for i, (_, code, title) in enumerate(tracks):
        cmd += [f"-metadata:s:s:{i}", f"language={code}", f"-metadata:s:s:{i}", f"title={title}"]
    cmd += [f"-disposition:s:0", "default", "-movflags", "+faststart", str(dst)]
    _run(cmd)
