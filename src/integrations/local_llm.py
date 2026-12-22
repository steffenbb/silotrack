"""A small language model on this server (IBM Granite 4.0 H Micro, via llama.cpp).

Only for background tag checks when Cloudflare's allowance is used up. It answers the
English yes/no labels well (23 of 24 on a test set) but writes poor Danish, so nothing
users read comes from it. It loads for one run and is let go after, so its ~2 GB do not
stay in memory, and only one process uses it at a time.
"""

import contextlib
import fcntl
import logging

from integrations import local_embed

logger = logging.getLogger(__name__)

REPO = "https://huggingface.co/ibm-granite/granite-4.0-h-micro-GGUF/resolve/4a3531463f3d8d2294ee6f629e2f691f15f8f5c3/"
FILES = {"granite-4.0-h-micro-Q4_K_M.gguf": 1_942_564_512}
MODEL_FILE = next(iter(FILES))
THREADS = 1  # leaves the other core for the website; ~11 s a title
CONTEXT = 2048


def folder():
    """Next to the search model."""
    return local_embed.folder().parent / "granite-micro"


def ready():
    """Whether the model file is here and llama.cpp is installed."""
    try:
        import llama_cpp  # noqa: F401
    except ImportError:
        return False
    path = folder() / MODEL_FILE
    return path.exists() and path.stat().st_size == FILES[MODEL_FILE]


def download():
    """Fetch the model file once (resumes a broken download); a short summary."""
    try:
        import llama_cpp  # noqa: F401
    except ImportError:
        return {"skipped": "llama.cpp is not installed"}
    return local_embed.download_files(REPO, FILES, folder())


@contextlib.contextmanager
def loaded():
    """The model for one run, or None when it is missing or another process has it."""
    if not ready():
        yield None
        return
    folder().mkdir(parents=True, exist_ok=True)
    with (folder() / "in-use.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None
            return
        import llama_cpp

        model = llama_cpp.Llama(
            str(folder() / MODEL_FILE), n_ctx=CONTEXT, n_threads=THREADS, verbose=False
        )
        try:
            yield Chat(model)
        finally:
            del model


class Chat:
    """chat(system, user, max_tokens) like workers_ai.chat."""

    def __init__(self, model):
        self.model = model

    def __call__(self, system, user, max_tokens=80):
        out = self.model.create_chat_completion(
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=max_tokens,
            temperature=0,
        )
        return (out["choices"][0]["message"]["content"] or "").strip()
