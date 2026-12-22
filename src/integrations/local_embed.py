"""bge-m3 on this server, for when Cloudflare's daily allowance is used up.

The same model Cloudflare runs (BAAI/bge-m3, an XLM-RoBERTa large), as plain
numpy: the server image is Alpine, where neither torch nor onnxruntime ship
wheels. Only short texts go through it, searches and the tag descriptions;
plots stay on Cloudflare (a few hundred thousand of them would take days here).

The weights are Hugging Face's pytorch_model.bin, read without torch: the file
is a zip of raw arrays and a pickle that says where each one is. The pickle is
read with an unpickler that only knows the few names a state dict uses, and the
arrays are memory-mapped, so the 2.3 GB stay in the page cache, shared by every
process, and nothing is copied into a process's own memory.

The model is downloaded once (download(), run by a background task) into the
catalog folder; until then ready() is False and searches use words alone.
"""

import collections
import json
import logging
import math
import pickle
import re
import struct
import threading
import unicodedata
import zipfile
from pathlib import Path

import numpy as np
from django.conf import settings

logger = logging.getLogger(__name__)

REPO = "https://huggingface.co/BAAI/bge-m3/resolve/5617a9f61b028005a4858fdac845db406aefb181/"
FILES = {"tokenizer.json": 17_098_108, "pytorch_model.bin": 2_271_145_830}
MAX_TOKENS = 512
HEADS = 16
EPS = 1e-5
SPACE = "▁"
BOS, PAD, EOS, UNK = 0, 1, 2, 3
SPARE_BYTES = 1024**3  # left free on the disk after the download

_lock = threading.Lock()  # one text at a time: it uses both cores for a moment
_model = {}


def folder():
    """Where the model files live (next to the catalog, not in plots/, which a plot run clears)."""
    base = Path(
        getattr(settings, "CATALOG_DIR", "") or settings.BASE_DIR / "db" / "catalog"
    )
    return base / "models" / "bge-m3"


def ready():
    """Whether the model files are all here."""
    return all(
        (folder() / name).exists() and (folder() / name).stat().st_size == size
        for name, size in FILES.items()
    )


def download():
    """Fetch the model files once (resumes a broken download); a short summary."""
    return download_files(REPO, FILES, folder())


def download_files(repo, files, target):
    """Fetch {name: size} from repo into target, resuming .part files; a short summary."""
    import shutil

    import requests

    def done():
        return all(
            (target / name).exists() and (target / name).stat().st_size == size
            for name, size in files.items()
        )

    target.mkdir(parents=True, exist_ok=True)
    if done():
        return {"ready": True}
    missing = sum(size for name, size in files.items() if not (target / name).exists())
    if shutil.disk_usage(target).free < missing + SPARE_BYTES:
        return {"skipped": "not enough free disk"}
    for name, size in files.items():
        whole = target / name
        if whole.exists() and whole.stat().st_size == size:
            continue
        part = target / (name + ".part")
        have = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        with requests.get(
            repo + name, stream=True, timeout=60, headers=headers
        ) as response:
            response.raise_for_status()
            mode = "ab" if have and response.status_code == 206 else "wb"
            with part.open(mode) as out:
                for chunk in response.iter_content(1 << 20):
                    out.write(chunk)
        if part.stat().st_size != size:
            return {"failed": f"{name}: {part.stat().st_size} of {size} bytes"}
        part.replace(whole)
    return {"ready": done()}


class Tokenizer:
    """The XLM-R unigram tokenizer: Viterbi over the piece scores."""

    def __init__(self, path):
        with Path(path).open(encoding="utf-8") as handle:
            model = json.load(handle)["model"]
        self.pieces = {}
        self.longest = 0
        low = 0.0
        for index, (piece, score) in enumerate(model["vocab"]):
            if index <= UNK:
                continue
            self.pieces[piece] = (index, score)
            self.longest = max(self.longest, len(piece))
            low = min(low, score)
        self.unknown = low - 10.0

    def word(self, word):
        size = len(word)
        best = [0.0] + [-math.inf] * size
        back = [0] * (size + 1)
        pieces = self.pieces
        for end in range(1, size + 1):
            for start in range(max(0, end - self.longest), end):
                if best[start] == -math.inf:
                    continue
                hit = pieces.get(word[start:end])
                if hit is None:
                    if end - start != 1:
                        continue
                    score = self.unknown
                else:
                    score = hit[1]
                if best[start] + score > best[end]:
                    best[end] = best[start] + score
                    back[end] = start
        ids = []
        end = size
        while end > 0:
            start = back[end]
            hit = pieces.get(word[start:end])
            ids.append(hit[0] if hit else UNK)
            end = start
        ids.reverse()
        # Unknown characters next to each other become one unknown token
        return [
            i for n, i in enumerate(ids) if not (i == UNK and n and ids[n - 1] == UNK)
        ]

    def encode(self, text, limit=MAX_TOKENS):
        text = unicodedata.normalize("NFKC", text)
        text = re.sub(r"\s+", " ", text).strip()
        ids = [BOS]
        for word in text.split(" "):
            if word:
                ids.extend(self.word(SPACE + word))
            if len(ids) >= limit - 1:
                break
        return [*ids[: limit - 1], EOS]


class _Storage:
    def __init__(self, key, dtype):
        self.key, self.dtype = key, dtype


_DTYPES = {
    "FloatStorage": np.float32,
    "LongStorage": np.int64,
    "HalfStorage": np.float16,
}


def _rebuild(storage, offset, size, stride, *_rest):
    return ("tensor", storage, offset, tuple(size), tuple(stride))


class _StateDict(pickle.Unpickler):
    """Reads a torch state dict's pickle, knowing nothing else: no code from the file runs."""

    def find_class(self, module, name):
        if (module, name) in {
            ("torch._utils", "_rebuild_tensor_v2"),
            ("torch._utils", "_rebuild_tensor"),
        }:
            return _rebuild
        if module == "torch" and name in _DTYPES:
            return name
        if (module, name) == ("collections", "OrderedDict"):
            return collections.OrderedDict
        msg = f"unexpected {module}.{name} in the weights"
        raise pickle.UnpicklingError(msg)

    def persistent_load(self, pid):
        _kind, dtype, key, _where, _size = pid
        return _Storage(key, _DTYPES[dtype])


def _tensors(path):
    """Every array in a pytorch_model.bin, memory-mapped."""
    path = Path(path)
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        prefix = names[0].split("/")[0]
        state = _StateDict(archive.open(f"{prefix}/data.pkl")).load()
        places = {}
        with path.open("rb") as raw:
            for info in archive.infolist():
                if "/data/" not in info.filename:
                    continue
                if info.compress_type != zipfile.ZIP_STORED:
                    msg = "compressed weights"
                    raise ValueError(msg)
                raw.seek(info.header_offset)
                head = raw.read(30)
                name_len, extra_len = struct.unpack("<HH", head[26:30])
                places[info.filename.rsplit("/", 1)[1]] = (
                    info.header_offset + 30 + name_len + extra_len,
                    info.file_size,
                )
    data = np.memmap(path, dtype=np.uint8, mode="r")
    out = {}
    for name, (_tag, storage, offset, size, stride) in state.items():
        start, length = places[storage.key]
        flat = data[start : start + length].view(storage.dtype)
        count = math.prod(size)
        expected = tuple(int(math.prod(size[n + 1 :])) for n in range(len(size)))
        if stride != expected:
            msg = f"{name} is not contiguous"
            raise ValueError(msg)
        out[name.removeprefix("roberta.")] = flat[offset : offset + count].reshape(size)
    return out


def _norm(x, weight, bias):
    mean = x.mean(-1, keepdims=True)
    var = ((x - mean) ** 2).mean(-1, keepdims=True)
    return (x - mean) / np.sqrt(var + EPS) * weight + bias


def _gelu(x):
    return 0.5 * x * (1.0 + np.tanh(0.7978845608 * (x + 0.044715 * x * x * x)))


class Encoder:
    """The XLM-RoBERTa forward pass; the [CLS] vector, unit length, as bge-m3 gives it."""

    def __init__(self, path):
        path = Path(path)
        self.tokenizer = Tokenizer(path / "tokenizer.json")
        t = _tensors(path / "pytorch_model.bin")
        self.words = t["embeddings.word_embeddings.weight"]
        self.positions = t["embeddings.position_embeddings.weight"]
        self.types = np.array(t["embeddings.token_type_embeddings.weight"][0])
        self.norm = (
            np.array(t["embeddings.LayerNorm.weight"]),
            np.array(t["embeddings.LayerNorm.bias"]),
        )
        self.layers = []
        index = 0
        while f"encoder.layer.{index}.attention.self.query.weight" in t:
            p = f"encoder.layer.{index}."
            # Weights stay memory-mapped (x @ w.T reads them in place); the small biases are copied
            self.layers.append(
                {
                    name: (
                        t[p + key]
                        if key.endswith("weight") and "LayerNorm" not in key
                        else np.array(t[p + key])
                    )
                    for name, key in (
                        ("q", "attention.self.query.weight"),
                        ("qb", "attention.self.query.bias"),
                        ("k", "attention.self.key.weight"),
                        ("kb", "attention.self.key.bias"),
                        ("v", "attention.self.value.weight"),
                        ("vb", "attention.self.value.bias"),
                        ("o", "attention.output.dense.weight"),
                        ("ob", "attention.output.dense.bias"),
                        ("n1", "attention.output.LayerNorm.weight"),
                        ("n1b", "attention.output.LayerNorm.bias"),
                        ("i", "intermediate.dense.weight"),
                        ("ib", "intermediate.dense.bias"),
                        ("f", "output.dense.weight"),
                        ("fb", "output.dense.bias"),
                        ("n2", "output.LayerNorm.weight"),
                        ("n2b", "output.LayerNorm.bias"),
                    )
                },
            )
            index += 1

    def encode_one(self, text):
        """The vector of one text (no padding needed, so no mask)."""
        ids = np.array(self.tokenizer.encode(text), dtype=np.int64)
        length = len(ids)
        # RoBERTa counts positions from the padding id + 1
        x = (
            self.words[ids].astype(np.float32)
            + self.positions[PAD + 1 : PAD + 1 + length]
            + self.types
        )
        x = _norm(x, *self.norm)
        size = x.shape[-1]
        head = size // HEADS
        for w in self.layers:
            q = (x @ w["q"].T + w["qb"]).reshape(length, HEADS, head).transpose(1, 0, 2)
            k = (x @ w["k"].T + w["kb"]).reshape(length, HEADS, head).transpose(1, 2, 0)
            v = (x @ w["v"].T + w["vb"]).reshape(length, HEADS, head).transpose(1, 0, 2)
            scores = (q @ k) / math.sqrt(head)
            scores = np.exp(scores - scores.max(-1, keepdims=True))
            scores /= scores.sum(-1, keepdims=True)
            context = (scores @ v).transpose(1, 0, 2).reshape(length, size)
            x = _norm(x + context @ w["o"].T + w["ob"], w["n1"], w["n1b"])
            x = _norm(
                x + _gelu(x @ w["i"].T + w["ib"]) @ w["f"].T + w["fb"],
                w["n2"],
                w["n2b"],
            )
        first = x[0]
        return first / np.linalg.norm(first)


def _encoder():
    if "encoder" not in _model:
        _model["encoder"] = Encoder(folder())
    return _model["encoder"]


def embed(texts):
    """bge-m3 vectors of a few short texts, worked out here; [] when the model is not here yet."""
    if not ready():
        return []
    with _lock:
        encoder = _encoder()
        return [[float(n) for n in encoder.encode_one(text)] for text in texts]
