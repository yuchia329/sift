import json
import stat
import sys
from pathlib import Path

import pytest

from sift_agent.photos.transcribe import VAD, WHISPER, TranscribeError, Transcriber, read_output


def _output(*texts: bytes, language: str = "zh") -> bytes:
    """whisper-cli's JSON as it writes it: segment text as raw bytes, not escaped."""
    segments = b",".join(b'{"text": "' + text + b'"}' for text in texts)
    head = json.dumps({"result": {"language": language}})[:-1].encode()
    return head + b', "transcription": [' + segments + b"]}"


def test_a_character_cut_between_segments_is_put_back_together() -> None:
    word = "晚餐".encode()  # two characters, three bytes each
    raw = _output(b"We had " + word[:4], word[4:] + b" at seven")
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    language, text = read_output(raw)
    assert language == "zh"
    assert text == "We had 晚\n餐 at seven"


def test_stray_bytes_are_dropped_not_fatal() -> None:
    language, text = read_output(_output(b"ok \x80\xff then", b"en"))
    assert text == "ok then\nen"
    language, text = read_output(_output("湯".encode()[:2]))
    assert text == ""


def test_whole_characters_and_loops_are_unchanged() -> None:
    raw = json.dumps(
        {
            "result": {"language": "en"},
            "transcription": [{"text": t} for t in ["好", "a", "a", "a"]],
        },
        ensure_ascii=False,
    ).encode()
    assert read_output(raw) == ("en", "好\na\na")


def _fake_whisper(tmp_path: Path, payload: bytes) -> Transcriber:
    models = tmp_path / "models"
    models.mkdir()
    (models / WHISPER.name).write_bytes(b"")
    (models / VAD.name).write_bytes(b"")
    (tmp_path / "payload.json").write_bytes(payload)
    binary = tmp_path / "whisper-cli"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import sys, shutil\n"
        "base = sys.argv[sys.argv.index('-of') + 1]\n"
        f"shutil.copy({str(tmp_path / 'payload.json')!r}, base + '.json')\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return Transcriber(folder=models, binary=str(binary))


def test_transcribe_reads_a_file_with_a_cut_character(tmp_path: Path) -> None:
    word = "晚餐".encode()
    transcriber = _fake_whisper(tmp_path, _output(word[:2], word[2:]))
    assert transcriber.transcribe(tmp_path / "audio.wav") == ("zh", "晚餐")


def test_unreadable_output_is_a_transcribe_error(tmp_path: Path) -> None:
    transcriber = _fake_whisper(tmp_path, b"\xff not json")
    with pytest.raises(TranscribeError, match="could not be read"):
        transcriber.transcribe(tmp_path / "audio.wav")
