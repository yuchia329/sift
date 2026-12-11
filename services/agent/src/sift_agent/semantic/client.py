"""The embedding service's client (protocol: service.py)."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import TYPE_CHECKING

from .model import DIMS, Kind

if TYPE_CHECKING:
    import numpy as np

# A cold start loads the model first (several seconds on a small server).
QUERY_TIMEOUT_S = 45.0
DOCUMENT_TIMEOUT_S = 300.0


class EmbedUnavailable(Exception):
    """The service could not be reached or refused the request. Short, fixed messages."""


class EmbedClient:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.model_id: str | None = None  # learned from the first answer

    def embed(self, texts: list[str], kind: Kind = "document") -> np.ndarray:
        import numpy as np

        if not texts:
            return np.zeros((0, DIMS), dtype=np.float32)
        timeout = QUERY_TIMEOUT_S if kind == "query" else DOCUMENT_TIMEOUT_S
        request = json.dumps({"kind": kind, "texts": texts}, ensure_ascii=False).encode()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(str(self.path))
                sock.sendall(request + b"\n")
                reader = sock.makefile("rb")
                header = json.loads(reader.readline(65536) or b"{}")
                if "error" in header or "n" not in header:
                    raise EmbedUnavailable(
                        f"embedding service: {str(header.get('error', 'no answer'))[:80]}"
                    )
                n, dims = int(header["n"]), int(header["dims"])
                if n != len(texts) or dims <= 0:
                    raise EmbedUnavailable("embedding service: unexpected answer")
                data = reader.read(n * dims * 4)
                if len(data) != n * dims * 4:
                    raise EmbedUnavailable("embedding service: answer cut short")
        except (OSError, ValueError) as exc:
            raise EmbedUnavailable(
                f"embedding service unavailable ({type(exc).__name__})"
            ) from None
        self.model_id = str(header.get("model") or "")
        return np.frombuffer(data, dtype="<f4").reshape(n, dims).astype(np.float32)
