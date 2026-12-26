"""Local all-MiniLM-L6-v2 (int8) sentence embeddings on CPU (a few ms, no network, no per-call cost)."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import numpy as np

from .config import settings

MAX_TOKENS = 256
_pool = ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 2) - 1), thread_name_prefix="embed")


@lru_cache(maxsize=1)
def _load():
    import onnxruntime as ort
    from tokenizers import Tokenizer, Truncation

    tok = Tokenizer.from_file(f"{settings.embed_model_dir}/tokenizer.json")
    tok.truncation, tok.padding = Truncation(max_length=MAX_TOKENS), None
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.enable_cpu_mem_arena = False
    return tok.compile(), ort.InferenceSession(
        f"{settings.embed_model_dir}/model.int8.onnx", opts, providers=["CPUExecutionProvider"]
    )


@lru_cache(maxsize=2048)
def embed_sync(text: str) -> np.ndarray:
    tok, sess = _load()
    ids = np.array([tok.encode(text).ids], dtype=np.int64)
    out = sess.run(None, {"input_ids": ids, "attention_mask": np.ones_like(ids), "token_type_ids": np.zeros_like(ids)})[0][0]
    v = out.mean(axis=0)
    return v / np.linalg.norm(v)


async def embed(text: str) -> np.ndarray:
    return await asyncio.get_running_loop().run_in_executor(_pool, embed_sync, text)


def similarity(a: str, b: str) -> float:
    return float(embed_sync(a) @ embed_sync(b))
