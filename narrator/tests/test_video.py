"""Slide segments: fades and slow zoom keep the timing the subtitles rely on."""
import subprocess

import pytest

from app import video


def _frame_brightness(path, t):
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
                          "-vf", "scale=16:9,format=gray", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return sum(out) / len(out)


@pytest.fixture
def media(tmp_path):
    img, aud = tmp_path / "s.png", tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=white:s=1280x720", "-frames:v", "1", str(img)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", "-c:a", "libmp3lame", str(aud)], check=True)
    return img, aud, video.probe_duration(aud)


@pytest.mark.parametrize("transition,motion", [("cut", "none"), ("fade", "none"), ("fade", "zoom"), ("cut", "zoom")])
def test_segment_length_is_speech_plus_pause(media, tmp_path, transition, motion):
    img, aud, speech = media
    out = tmp_path / f"{transition}-{motion}.mp4"
    length = video.make_segment(img, aud, out, (1280, 720), 0.8, 3, speech, transition, motion)
    assert abs(length - (speech + 0.8)) < 0.15


def test_fade_starts_and_ends_dark(media, tmp_path):
    img, aud, speech = media
    out = tmp_path / "fade.mp4"
    length = video.make_segment(img, aud, out, (1280, 720), 0.8, 3, speech, "fade", "none")
    assert _frame_brightness(out, 0) < 60
    assert _frame_brightness(out, length / 2) > 240
    cut = tmp_path / "cut.mp4"
    video.make_segment(img, aud, cut, (1280, 720), 0.8, 3, speech, "cut", "none")
    assert _frame_brightness(cut, 0) > 240


def test_silent_slide_with_effects(media, tmp_path):
    img, _, _ = media
    out = tmp_path / "silent.mp4"
    assert abs(video.make_segment(img, None, out, (1280, 720), 0.8, 2.5, 0, "fade", "zoom") - 2.5) < 0.15
