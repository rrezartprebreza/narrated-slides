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


def test_audio_duration_of_piped_vbr_mp3(tmp_path):
    """A VBR MP3 written to a pipe has no length header; the quick estimate is far off, the packet count is exact."""
    wav = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=1:a=0.001:r=24000", "-f", "lavfi",
                          "-i", "sine=f=200:d=6:sample_rate=24000", "-filter_complex", "[0][1]concat=n=2:v=0:a=1",
                          "-ac", "1", "-f", "wav", "-"], capture_output=True, check=True).stdout
    mp3 = subprocess.run(["ffmpeg", "-v", "error", "-f", "wav", "-i", "-", "-codec:a", "libmp3lame", "-q:a", "3",
                          "-f", "mp3", "-"], input=wav, capture_output=True, check=True).stdout
    path = tmp_path / "pipe.mp3"
    path.write_bytes(mp3)
    assert abs(video.audio_duration(path) - 7.0) < 0.1


def test_segment_keeps_all_of_the_narration(tmp_path):
    img, aud = tmp_path / "s.png", tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=white:s=640x360", "-frames:v", "1", str(img)], check=True)
    wav = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=1:a=0.001:r=24000", "-f", "lavfi",
                          "-i", "sine=f=200:d=5:sample_rate=24000", "-filter_complex", "[0][1]concat=n=2:v=0:a=1",
                          "-ac", "1", "-f", "wav", "-"], capture_output=True, check=True).stdout
    aud.write_bytes(subprocess.run(["ffmpeg", "-v", "error", "-f", "wav", "-i", "-", "-codec:a", "libmp3lame", "-q:a", "3",
                                    "-f", "mp3", "-"], input=wav, capture_output=True, check=True).stdout)
    length = video.make_segment(img, aud, tmp_path / "seg.mp4", (640, 360), 0.8, 3, video.audio_duration(aud), "fade")
    assert length >= 6.0 + 0.8 - 0.1
