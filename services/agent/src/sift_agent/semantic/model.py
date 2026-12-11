"""The embedding model: bge-m3, int8 ONNX export, run with onnxruntime on the CPU.

The files are downloaded by deploy (`python -m sift_agent embed-fetch DIR`) into
SIFT_EMBED_MODEL_DIR and checked against the hashes below. MODEL_ID changes whenever the
vectors would: the store drops vectors made by another model.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import numpy as np

MODEL_ID = "bge-m3-int8-4de1325"
REPO = "Xenova/bge-m3"
REVISION = "4de13258303883538bd53b696b452bf8099f0858"
# (served path in the repo, file name in the model folder, SHA-256)
FILES = (
    (
        "onnx/sentence_transformers_int8.onnx",
        "model.onnx",
        "e5b42096865cef734247dd8c7a44e35d305b70ba0c3736758065e1cad50f6453",
    ),
    (
        "tokenizer.json",
        "tokenizer.json",
        "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790",
    ),
)
DIMS = 1024
MAX_TOKENS = 512  # longer text is cut; callers split long documents first
PAD_ID = 1  # XLM-RoBERTa's <pad>

Kind = Literal["query", "document"]


class ModelUnavailable(Exception):
    """The model files are missing or cannot be loaded."""


class OnnxEmbedder:
    """Thread-safe: onnxruntime sessions may run concurrently. Each call uses one thread,
    so a batch of documents never takes the core a search needs.

    Texts run through the model one at a time, with onnxruntime's memory arena off: on one
    thread a padded batch is no faster, and a batch of 16 long texts needs about 700 MB more
    (which got the service killed at its memory limit on the server)."""

    def __init__(self, model_dir: Path, *, threads: int = 1) -> None:
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:  # pragma: no cover - installed with the app
            raise ModelUnavailable(f"missing package ({exc.name})") from None
        model, tokenizer = model_dir / "model.onnx", model_dir / "tokenizer.json"
        if not model.is_file() or not tokenizer.is_file():
            raise ModelUnavailable(f"no model in {model_dir} (deploy fetches it)")
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False  # give memory back after each text
        options.enable_mem_pattern = False
        try:
            self._session = ort.InferenceSession(
                str(model), options, providers=["CPUExecutionProvider"]
            )
            self._tokenizer = Tokenizer.from_file(str(tokenizer))
        except Exception as exc:
            raise ModelUnavailable(f"cannot load the model ({type(exc).__name__})") from None
        self._tokenizer.enable_truncation(MAX_TOKENS)
        self._tokenize_lock = threading.Lock()  # a Tokenizer's settings are shared state
        self.model_id = MODEL_ID

    def embed(self, texts: list[str], kind: Kind = "document") -> np.ndarray:
        """Unit-length float32 vectors, one row per text. bge-m3 needs no query prefix."""
        import numpy as np

        del kind  # the same encoding for queries and documents
        if not texts:
            return np.zeros((0, DIMS), dtype=np.float32)
        with self._tokenize_lock:
            encoded = self._tokenizer.encode_batch([t or " " for t in texts])
        vectors = np.empty((len(texts), DIMS), dtype=np.float32)
        for i, e in enumerate(encoded):  # one at a time: no padding, little memory
            ids = np.array([e.ids], dtype=np.int64)
            mask = np.array([e.attention_mask], dtype=np.int64)
            (row,) = self._session.run(
                ["sentence_embedding"], {"input_ids": ids, "attention_mask": mask}
            )
            vectors[i] = np.asarray(row, dtype=np.float32)[0]
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.maximum(norms, 1e-12)


def fetch(model_dir: Path, *, progress: Callable[[str], None] = lambda line: None) -> bool:
    """Download the model files into `model_dir` unless they are there already, each checked
    against its SHA-256 before it is moved into place. Returns True when anything changed.
    The files come from Hugging Face (huggingface.co, which redirects to its download
    servers) at a fixed revision; nothing about the user is sent."""
    import hashlib
    import os

    import httpx

    changed = False
    model_dir.mkdir(parents=True, exist_ok=True)
    for remote, name, sha256 in FILES:
        target = model_dir / name
        if target.is_file() and _sha256(target) == sha256:
            continue
        url = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{remote}"
        part = target.with_suffix(target.suffix + ".part")
        digest = hashlib.sha256()
        progress(f"downloading {name}")
        with httpx.stream("GET", url, follow_redirects=True, timeout=60) as response:
            response.raise_for_status()
            with part.open("wb") as out:
                for chunk in response.iter_bytes(1 << 20):
                    digest.update(chunk)
                    out.write(chunk)
        if digest.hexdigest() != sha256:
            part.unlink(missing_ok=True)
            raise ModelUnavailable(f"{name}: the download does not match its SHA-256")
        os.chmod(part, 0o644)
        part.replace(target)
        changed = True
    return changed


def _sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()
