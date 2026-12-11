"""`python -m sift_agent embed-serve`: the embedding service (sift-embed.service).

One process holds the model; the sync job and the web service send it text over a Unix
socket and get vectors back. systemd owns the socket (sift-embed.socket, group sift-mail)
and starts this service on the first connection; it exits after SIFT_EMBED_IDLE_S without
requests, so the model's memory is only held while SIFT is being used.

Protocol, one request after another on a connection:
  request:  one JSON line {"kind": "query" | "document", "texts": [str, ...]}
  response: one JSON line {"n": N, "dims": D, "model": ID}, then N*D float32 (little-endian),
            or one JSON line {"error": "..."}.

Searches never wait behind the sync job: documents are embedded one batch at a time on one
thread, and queries run beside them on their own thread. The service never logs text.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from ..logs import log_fields

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 4 * 1024 * 1024
MAX_TEXTS = 64
MAX_TEXT_CHARS = 16_000  # far more than 512 tokens: the model cuts the rest
LISTEN_FDS_START = 3  # sd_listen_fds(3)


class Embedder(Protocol):
    model_id: str

    def embed(self, texts: list[str], kind: Any = "document") -> Any: ...


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, embedder: Embedder, sock: socket.socket | None, path: Path | None):
        self.embedder = embedder
        self.documents = threading.Lock()
        self.last_used = time.monotonic()
        self.active = 0
        self._active_lock = threading.Lock()
        if sock is not None:
            super().__init__("", _Handler, bind_and_activate=False)
            self.socket.close()
            self.socket = sock
        else:
            assert path is not None
            path.unlink(missing_ok=True)
            super().__init__(str(path), _Handler)

    def touch(self, delta: int) -> None:
        with self._active_lock:
            self.active += delta
            self.last_used = time.monotonic()

    def idle_for(self) -> float:
        with self._active_lock:
            return 0.0 if self.active else time.monotonic() - self.last_used


class _Handler(socketserver.StreamRequestHandler):
    server: _Server

    def handle(self) -> None:
        self.server.touch(+1)
        try:
            while True:
                line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
                if not line:
                    return
                if len(line) > MAX_REQUEST_BYTES:
                    self._send({"error": "request too large"})
                    return
                if not self._answer(line):
                    return
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            self.server.touch(-1)

    def _answer(self, line: bytes) -> bool:
        try:
            request = json.loads(line)
            kind = request["kind"]
            texts = request["texts"]
            if kind not in ("query", "document") or not isinstance(texts, list):
                raise ValueError
            if len(texts) > MAX_TEXTS or not all(isinstance(t, str) for t in texts):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            self._send({"error": "bad request"})
            return False
        texts = [t[:MAX_TEXT_CHARS] for t in texts]
        started = time.perf_counter()
        try:
            if kind == "document":
                with self.server.documents:
                    vectors = self.server.embedder.embed(texts, "document")
            else:
                vectors = self.server.embedder.embed(texts, "query")
        except Exception as exc:
            logger.warning("embedding failed", extra=log_fields(error=type(exc).__name__))
            self._send({"error": "embedding failed"})
            return False
        import numpy as np

        data = np.ascontiguousarray(vectors, dtype="<f4")
        self._send(
            {
                "n": int(data.shape[0]),
                "dims": int(data.shape[1]),
                "model": self.server.embedder.model_id,
            }
        )
        self.wfile.write(data.tobytes())
        self.wfile.flush()
        logger.info(
            "embedded",
            extra=log_fields(
                kind=kind, texts=len(texts), ms=round((time.perf_counter() - started) * 1000)
            ),
        )
        return True

    def _send(self, message: dict[str, Any]) -> None:
        self.wfile.write(json.dumps(message).encode() + b"\n")
        self.wfile.flush()


def listen_socket() -> socket.socket | None:
    """The socket systemd passed (socket activation), if any."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    if int(os.environ.get("LISTEN_FDS", "0")) < 1:
        return None
    return socket.socket(fileno=LISTEN_FDS_START)


def serve(
    embedder: Embedder,
    *,
    sock: socket.socket | None = None,
    path: Path | None = None,
    idle_s: float = 1800.0,
) -> None:
    """Answer requests until idle for `idle_s` (0: forever). With socket activation the
    next connection starts the service again."""
    server = _Server(embedder, sock, path)

    def watch() -> None:
        while True:
            time.sleep(min(30.0, idle_s / 4) if idle_s else 3600)
            if idle_s and server.idle_for() >= idle_s:
                logger.info("embedding service idle, stopping")
                server.shutdown()
                return

    threading.Thread(target=watch, daemon=True).start()
    logger.info("embedding service ready", extra=log_fields(model=embedder.model_id))
    try:
        server.serve_forever(poll_interval=1.0)
    finally:
        if sock is None:
            server.server_close()
