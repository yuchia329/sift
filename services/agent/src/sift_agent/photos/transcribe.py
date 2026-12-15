"""What is said in a video, written down on the owner's Mac with whisper.cpp (`whisper-cli`
from Homebrew), offline. No LLM, nothing leaves the Mac.

The model (large-v3-turbo, 8-bit) and the voice detector (Silero) are downloaded once at a
pinned revision and checked by SHA-256. Speech is transcribed as Chinese by default, with a
Traditional Chinese hint: tested on mixed speech, that keeps English as English and Chinese
in Traditional characters, where `auto` dropped the Chinese half of a mixed clip
(docs/photos.md). LANGUAGE= picks another (en, ja, auto).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..chats.collect import STATE_DIR

MODELS_DIR = STATE_DIR / "models"
DEFAULT_LANGUAGE = "zh"
DEFAULT_PROMPT = "以下是繁體中文和英文的對話。"
QUIET_RMS = 0.003  # below this the audio is silence or near it: not transcribed
MIN_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class ModelFile:
    name: str
    url: str
    sha256: str
    size: int


WHISPER = ModelFile(
    "ggml-large-v3-turbo-q8_0.bin",
    "https://huggingface.co/ggerganov/whisper.cpp/resolve/"
    "5359861c739e955e79d9a303bcbc70fb988958b1/ggml-large-v3-turbo-q8_0.bin",
    "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1",
    874_188_075,
)
VAD = ModelFile(
    "ggml-silero-v6.2.0.bin",
    "https://huggingface.co/ggml-org/whisper-vad/resolve/"
    "9ffd54a1e1ee413ddf265af9913beaf518d1639b/ggml-silero-v6.2.0.bin",
    "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987",
    885_098,
)


class TranscribeError(RuntimeError):
    """Transcription is not set up or failed. The message holds no speech."""


def fetch_models(
    folder: Path = MODELS_DIR, progress: Callable[[str], None] = lambda line: None
) -> None:
    """Download the models that are missing or wrong; each is checked by SHA-256."""
    folder.mkdir(parents=True, exist_ok=True)
    for model in (WHISPER, VAD):
        path = folder / model.name
        if path.exists() and path.stat().st_size == model.size:
            continue
        progress(f"Downloading {model.name} ({model.size / 2**20:.0f} MB)...")
        part = path.with_suffix(".part")
        digest = hashlib.sha256()
        with urllib.request.urlopen(model.url, timeout=60) as response, part.open("wb") as out:
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != model.sha256:
            part.unlink(missing_ok=True)
            raise TranscribeError(f"{model.name} did not match its SHA-256; not kept")
        part.replace(path)


def find_whisper() -> str | None:
    return shutil.which("whisper-cli")


class Transcriber:
    def __init__(
        self,
        *,
        folder: Path = MODELS_DIR,
        language: str = DEFAULT_LANGUAGE,
        prompt: str | None = None,
        binary: str | None = None,
    ) -> None:
        self.binary = binary or find_whisper()
        self.model = folder / WHISPER.name
        self.vad = folder / VAD.name
        self.language = language
        self.prompt = DEFAULT_PROMPT if prompt is None and language == "zh" else prompt

    def problem(self) -> str | None:
        """Why transcription cannot run, or None when it can."""
        if self.binary is None:
            return "whisper-cli not found (brew install whisper-cpp)"
        if not self.model.exists() or not self.vad.exists():
            return "the speech models are not downloaded yet (make collect-photos fetches them)"
        return None

    def transcribe(self, wav: Path, audio: dict | None = None) -> tuple[str | None, str]:
        """(language, text) of the speech in a 16 kHz WAV; ("", "") for silence."""
        if audio is not None and (
            float(audio.get("rms") or 0) < QUIET_RMS
            or float(audio.get("seconds") or 0) < MIN_SECONDS
        ):
            return None, ""
        problem = self.problem()
        if problem:
            raise TranscribeError(problem)
        assert self.binary is not None
        with tempfile.TemporaryDirectory(prefix="sift-whisper-") as tmp:
            base = Path(tmp) / "out"
            command = [
                self.binary,
                "-m", str(self.model),
                "-f", str(wav),
                "-l", self.language,
                "--vad", "-vm", str(self.vad),
                "-np", "-oj", "-of", str(base),
                "-t", "8",
            ]  # fmt: skip
            if self.prompt:
                command += ["--prompt", self.prompt]
            done = subprocess.run(command, capture_output=True, timeout=3600)
            if done.returncode != 0 or not base.with_suffix(".json").exists():
                raise TranscribeError(f"whisper-cli failed (exit {done.returncode})")
            raw = base.with_suffix(".json").read_bytes()
        try:
            return read_output(raw)
        except (ValueError, AttributeError) as exc:
            raise TranscribeError("whisper-cli wrote output that could not be read") from exc


def read_output(raw: bytes) -> tuple[str | None, str]:
    """(language, text) from whisper-cli's JSON.

    whisper.cpp cuts segments at token boundaries, which can fall inside a character: one
    segment ends with the first bytes of a Chinese character and the next starts with the
    rest, so the file is not valid UTF-8. The bytes are kept as they are, and a character cut
    at the end of a segment is moved to the start of the next one."""
    result = json.loads(raw.decode("utf-8", "surrogateescape"))
    language = (result.get("result") or {}).get("language")
    lines: list[str] = []
    carry = b""
    for seg in result.get("transcription") or []:
        data = carry + str(seg.get("text", "")).encode("utf-8", "surrogateescape")
        data, carry = _cut_tail(data)
        lines.append(_text(data))
    return (language if isinstance(language, str) else None), _tidy(lines)


def _text(data: bytes) -> str:
    """Whole characters only: bytes that do not make one are dropped."""
    return " ".join(data.decode("utf-8", "replace").replace("\ufffd", "").split())


def _cut_tail(data: bytes) -> tuple[bytes, bytes]:
    """(data, tail): the tail is a character whose last bytes are missing."""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:  # a continuation byte: look further back for the lead
            continue
        need = (
            2
            if byte & 0xE0 == 0xC0
            else 3
            if byte & 0xF0 == 0xE0
            else 4
            if byte & 0xF8 == 0xF0
            else 1
        )
        return (data[:-back], data[-back:]) if back < need else (data, b"")
    return data, b""


def _tidy(lines: list[str]) -> str:
    """Drop empty lines and the loops whisper falls into (one line repeated over and over)."""
    kept: list[str] = []
    for line in lines:
        if not line:
            continue
        if len(kept) >= 2 and kept[-1] == line and kept[-2] == line:
            continue
        kept.append(line)
    return "\n".join(kept)
