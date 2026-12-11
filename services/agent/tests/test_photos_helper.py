"""The real photokit-helper (Swift), on files made here: text in an image and a video's key
frames and audio. It never touches the Photos library (no PhotoKit command is called).
Runs on a Mac with swiftc; the video test also needs ffmpeg."""

from __future__ import annotations

import shutil
import subprocess
import sys
import wave
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from sift_agent.photos.helper import BINARY, HelperError, PhotoHelper, build

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None, reason="needs macOS and swiftc"
)
FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"


@pytest.fixture(scope="module")
def helper() -> PhotoHelper:
    built = build()
    assert built == BINARY
    with PhotoHelper(built) as running:
        yield running


@pytest.mark.timeout(300)
def test_text_in_an_image_is_read_in_order(helper: PhotoHelper, tmp_path: Path) -> None:
    if not Path(FONT).exists():
        pytest.skip("no CJK font")
    image = Image.new("RGB", (1200, 420), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(FONT, 48)
    draw.text((40, 40), "DRIVER LICENSE  No. D1234567", fill="black", font=font)
    draw.text((40, 160), "拉麵店收據 總計 NT$ 320", fill="black", font=font)
    draw.text((40, 280), "Expires 2031-05-04", fill="black", font=font)
    path = tmp_path / "card.png"
    image.save(path)
    lines = helper.call("ocr", path=str(path))["text"].splitlines()
    assert len(lines) == 3
    assert "D1234567" in lines[0] and "收據" in lines[1] and "2031-05-04" in lines[2]


@pytest.mark.timeout(300)
def test_a_video_gives_a_frame_per_scene_and_its_audio(helper: PhotoHelper, tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("needs ffmpeg to make the test video")
    video = tmp_path / "scenes.mp4"
    subprocess.run(
        [
            ffmpeg, "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=red:s=640x360:d=8:r=30",
            "-f", "lavfi", "-i", "color=c=blue:s=640x360:d=8:r=30",
            "-f", "lavfi", "-i", "testsrc=s=640x360:d=8:r=30",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=24",
            "-filter_complex", "[0][1][2]concat=n=3:v=1:a=0[v]",
            "-map", "[v]", "-map", "3:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(video),
        ],
        check=True,
    )  # fmt: skip
    got = helper.call("frames", file=str(video), dir=str(tmp_path / "out"))
    assert abs(got["duration"] - 24) < 0.5
    times = [frame["t"] for frame in got["frames"]]
    assert len(times) == 3  # one per 8 s
    assert times[0] <= 1.0 and any(7 <= t <= 9 for t in times) and any(15 <= t <= 17 for t in times)
    colours = [Image.open(frame["path"]).convert("RGB").getpixel((5, 5)) for frame in got["frames"]]
    assert colours[0][0] > 200 and colours[1][2] > 200  # red, then blue
    audio = got["audio"]
    with wave.open(audio["path"]) as sound:
        assert sound.getframerate() == 16000 and sound.getnchannels() == 1
    assert abs(audio["seconds"] - 24) < 0.5 and audio["rms"] > 0.05


def test_bad_commands_are_answered_not_fatal(helper: PhotoHelper, tmp_path: Path) -> None:
    with pytest.raises(HelperError, match="unknown command"):
        helper.call("format-disk")
    with pytest.raises(HelperError, match="missing path"):
        helper.call("ocr")
    with pytest.raises(HelperError):
        helper.call("frames", file=str(tmp_path / "missing.mp4"), dir=str(tmp_path / "o"))
    assert helper.call("ping") == {"ok": True}
