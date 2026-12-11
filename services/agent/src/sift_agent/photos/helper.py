"""Talking to photokit-helper (apps/mac/photokit-helper), the Swift tool that uses Apple's
frameworks for `make collect-photos`: PhotoKit (the library, iCloud downloads), Vision (text
in images) and AVFoundation (video frames and audio).

The helper reads one JSON command per line and answers with JSON lines. It is built from
source the first time (swiftc, which comes with Xcode) and again when its source changes.
Only the owner's Mac runs it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

REPO = Path(__file__).resolve().parents[5]
SOURCE_DIR = REPO / "apps" / "mac" / "photokit-helper"
BINARY = SOURCE_DIR / ".build" / "photokit-helper"


class HelperError(RuntimeError):
    """The helper failed or answered with an error. Messages never carry photo content."""


def build(source: Path = SOURCE_DIR, binary: Path = BINARY) -> Path:
    """Compile the helper when it is missing or older than its source; returns its path."""
    main, plist = source / "main.swift", source / "Info.plist"
    if binary.exists() and binary.stat().st_mtime >= max(
        main.stat().st_mtime, plist.stat().st_mtime
    ):
        return binary
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        raise HelperError("swiftc not found: install Xcode or its command line tools")
    binary.parent.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(
        [
            swiftc,
            "-swift-version",
            "5",
            "-O",
            "-o",
            str(binary),
            str(main),
            # Photos asks for a usage description, which a command-line tool keeps here.
            "-Xlinker",
            "-sectcreate",
            "-Xlinker",
            "__TEXT",
            "-Xlinker",
            "__info_plist",
            "-Xlinker",
            str(plist),
        ],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise HelperError("building the photo helper failed:\n" + done.stderr[-2000:])
    return binary


class PhotoHelper:
    """One running helper. Not thread-safe: give each worker its own."""

    def __init__(self, binary: Path) -> None:
        self._process = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._lock = threading.Lock()

    @property
    def _pipes(self) -> tuple[IO[str], IO[str]]:
        assert self._process.stdin is not None and self._process.stdout is not None
        return self._process.stdin, self._process.stdout

    def _send(self, command: dict[str, Any]) -> None:
        stdin, _ = self._pipes
        try:
            stdin.write(json.dumps(command) + "\n")
            stdin.flush()
        except (BrokenPipeError, OSError):
            raise HelperError("the photo helper stopped") from None

    def _answer(self) -> dict[str, Any]:
        _, stdout = self._pipes
        line = stdout.readline()
        if not line:
            raise HelperError("the photo helper stopped")
        try:
            answer = json.loads(line)
        except ValueError:
            raise HelperError("the photo helper gave an unreadable answer") from None
        if not isinstance(answer, dict):
            raise HelperError("the photo helper gave an unreadable answer")
        return answer

    def call(self, cmd: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            self._send({"cmd": cmd, **fields})
            answer = self._answer()
        if "error" in answer:
            raise HelperError(str(answer["error"]))
        return answer

    def items(self) -> Iterator[dict[str, Any]]:
        """Every item of the library the helper may list (see main.swift's `list`)."""
        with self._lock:
            self._send({"cmd": "list"})
            while True:
                answer = self._answer()
                if "error" in answer:
                    raise HelperError(str(answer["error"]))
                if answer.get("done"):
                    return
                item = answer.get("item")
                if isinstance(item, dict):
                    yield item

    def close(self) -> None:
        try:
            if self._process.stdin is not None:
                self._process.stdin.close()
            self._process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self._process.kill()

    def __enter__(self) -> PhotoHelper:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
