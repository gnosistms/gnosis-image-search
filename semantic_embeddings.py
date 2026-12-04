"""Optional SigLIP 2 embeddings shared by ranking and image comparison."""

from __future__ import annotations

import io
from contextlib import closing
import os
import sqlite3
import threading
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
from PIL import Image
from search_runtime import check_work, count, network_timeout, submit


MODEL_KIND = os.environ.get("SEARCH_MODEL_KIND", "siglip").strip().lower()
MODEL_NAME = os.environ.get("SEARCH_MODEL_NAME", "google/siglip2-base-patch16-256")
MODEL_SOURCE = os.environ.get("SEARCH_MODEL_SOURCE") or MODEL_NAME
MODEL_CACHE_DIR = os.environ.get("SEARCH_MODEL_CACHE_DIR") or None
MODEL_ALLOW_DOWNLOAD = os.environ.get("SEARCH_MODEL_ALLOW_DOWNLOAD", "0") == "1"
MODEL_CACHE_KEY = f"{MODEL_KIND}:{MODEL_NAME}"
# The desktop app restarts and downloads the model again when the backend exits
# with this code. Keep it in sync with electron/backend-runtime.js.
MODEL_MISSING_EXIT_CODE = 78
REQUIRED_MODEL_FILES = (
    "config.json",
    "model.safetensors",
    "preprocessor_config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
)
HERE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("SEARCH_DATA_DIR") or HERE / "data").expanduser()
CACHE_PATH = DATA_DIR / "image-embeddings.sqlite3"
MAX_IMAGE_BYTES = 12 * 1024 * 1024
# SigLIP 2 was trained on text padded to 64 tokens. Its tokenizer config has no
# usable model_max_length, so transformers 4.x (Intel Mac build) silently skips
# padding unless the length is explicit. CLIP's config already specifies 77.
TEXT_MAX_LENGTH = 64 if MODEL_KIND == "siglip" else None
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 Chrome/126.0 Safari/537.36")
WIKIMEDIA_IMAGE_USER_AGENT = (
    "Gnosis Image Search (https://github.com/gnosistms/gnosis-image-search, sirhans@gmail.com)"
)

_MODEL = None
_PROCESSOR = None
_TORCH = None
_DEVICE = "cpu"
_MODEL_UNAVAILABLE = False
_MODEL_LOCK = threading.RLock()
_CACHE_LOCK = threading.RLock()
_MEMORY_CACHE: OrderedDict[str, np.ndarray] = OrderedDict()
_TEXT_CACHE: OrderedDict[str, np.ndarray] = OrderedDict()
_MAX_MEMORY_VECTORS = 512
_DOWNLOAD_LOCK = threading.Lock()
_DOWNLOAD_INFLIGHT = {}


def _feature_tensor(value):
    """Normalize the different feature return types used by CLIP and SigLIP."""
    return value.pooler_output if hasattr(value, "pooler_output") else value


def _image_urls(item: dict) -> list[str]:
    """Return usable image candidates, preferring the smaller preview."""
    urls = []
    for field in ("thumb_url", "image_url"):
        url = str(item.get(field) or "")
        if url and url not in urls:
            urls.append(url)
    return urls


def _cached_item_vector(item: dict) -> np.ndarray | None:
    for url in _image_urls(item):
        vector = _database_vector(url)
        if vector is not None:
            return vector
    return None


def _missing_model_files() -> list[str]:
    """Required files absent from the app-installed model folder."""
    if not os.path.isabs(MODEL_SOURCE):
        return []
    folder = Path(MODEL_SOURCE)
    return [name for name in REQUIRED_MODEL_FILES if not (folder / name).is_file()]


def _load_model() -> bool:
    global _MODEL, _PROCESSOR, _TORCH, _DEVICE, _MODEL_UNAVAILABLE
    if _MODEL is not None:
        return True
    if _MODEL_UNAVAILABLE:
        return False
    with _MODEL_LOCK:
        if _MODEL is not None:
            return True
        missing = _missing_model_files()
        if missing:
            # Searching without the model would silently drop relevance ranking.
            print(
                f"Image ranking model is missing {', '.join(missing)} in {MODEL_SOURCE}",
                file=__import__("sys").stderr,
                flush=True,
            )
            os._exit(MODEL_MISSING_EXIT_CODE)
        try:
            import torch
            import transformers
            from transformers.utils import logging as transformers_logging
            if MODEL_KIND == "siglip":
                from transformers.models.siglip.modeling_siglip import SiglipModel
                from transformers.models.siglip.processing_siglip import SiglipProcessor
                model_class, processor_class = SiglipModel, SiglipProcessor
            elif MODEL_KIND == "clip":
                from transformers.models.clip.modeling_clip import CLIPModel
                from transformers.models.clip.processing_clip import CLIPProcessor
                model_class, processor_class = CLIPModel, CLIPProcessor
            else:
                raise ValueError(
                    f"Unsupported model kind {MODEL_KIND!r}; expected 'siglip' or 'clip'."
                )
            transformers_logging.set_verbosity_error()
            transformers_logging.disable_progress_bar()
            load_options = {"local_files_only": not MODEL_ALLOW_DOWNLOAD}
            if MODEL_CACHE_DIR:
                load_options["cache_dir"] = MODEL_CACHE_DIR
            processor = processor_class.from_pretrained(MODEL_SOURCE, **load_options)
            device = "mps" if torch.backends.mps.is_available() else "cpu"
            dtype = torch.float16 if device == "mps" else torch.float32
            dtype_option = "dtype" if int(transformers.__version__.split(".", 1)[0]) >= 5 else "torch_dtype"
            model = model_class.from_pretrained(
                MODEL_SOURCE, **{dtype_option: dtype}, **load_options,
            ).to(device)
            model.eval()
            _MODEL, _PROCESSOR, _TORCH, _DEVICE = model, processor, torch, device
            return True
        except Exception as exc:
            __import__("traceback").print_exc()
            print(
                f"{MODEL_KIND.upper()} model unavailable ({type(exc).__name__}): {exc}",
                file=__import__("sys").stderr,
                flush=True,
            )
            _MODEL_UNAVAILABLE = True
            return False


def available() -> bool:
    return _load_model()


def _remember(url: str, vector: np.ndarray) -> np.ndarray:
    vector = np.asarray(vector, dtype="float32")
    with _CACHE_LOCK:
        _MEMORY_CACHE[url] = vector
        _MEMORY_CACHE.move_to_end(url)
        while len(_MEMORY_CACHE) > _MAX_MEMORY_VECTORS:
            _MEMORY_CACHE.popitem(last=False)
    return vector


def _database_vector(url: str) -> np.ndarray | None:
    with _CACHE_LOCK:
        cached = _MEMORY_CACHE.get(url)
        if cached is not None:
            _MEMORY_CACHE.move_to_end(url)
            return cached
        try:
            connection = sqlite3.connect(CACHE_PATH)
            try:
                row = connection.execute(
                    "SELECT vector FROM embeddings WHERE url = ? AND model = ?",
                    (url, MODEL_CACHE_KEY),
                ).fetchone()
            finally:
                connection.close()
        except (OSError, sqlite3.Error):
            row = None
    if not row:
        return None
    return _remember(url, np.frombuffer(row[0], dtype="float32").copy())


def cached_image_vectors(items: list[dict]) -> dict[str, np.ndarray]:
    """Read all cached vectors once; misses live only for this call."""
    urls = {url for item in items for url in _image_urls(item)}
    with _CACHE_LOCK:
        found = {url: _MEMORY_CACHE[url] for url in urls if url in _MEMORY_CACHE}
    missing = list(urls - found.keys())
    if missing and CACHE_PATH.is_file():
        try:
            count("sqlite_connections")
            with closing(sqlite3.connect(CACHE_PATH)) as connection:
                for offset in range(0, len(missing), 400):
                    chunk = missing[offset:offset+400]
                    rows = connection.execute(
                        "SELECT url, vector FROM embeddings WHERE model = ? AND url IN ("
                        + ",".join("?" for _ in chunk) + ")",
                        [MODEL_CACHE_KEY, *chunk],
                    ).fetchall()
                    for url, blob in rows:
                        found[url] = _remember(url, np.frombuffer(blob, dtype="float32").copy())
        except (OSError, sqlite3.Error):
            pass
    return {item["id"]: next(found[url] for url in _image_urls(item) if url in found)
            for item in items if item.get("id") and any(url in found for url in _image_urls(item))}


def _store_vectors(vectors: dict[str, np.ndarray]) -> None:
    if not vectors:
        return
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _CACHE_LOCK:
        connection = sqlite3.connect(CACHE_PATH)
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS embeddings ("
                "url TEXT NOT NULL, model TEXT NOT NULL, vector BLOB NOT NULL, "
                "PRIMARY KEY (url, model))"
            )
            connection.executemany(
                "INSERT OR REPLACE INTO embeddings (url, model, vector) VALUES (?, ?, ?)",
                [(url, MODEL_CACHE_KEY, vector.astype("float32").tobytes())
                 for url, vector in vectors.items()],
            )
            connection.commit()
        finally:
            connection.close()
    for url, vector in vectors.items():
        _remember(url, vector)


def _download_image(url: str) -> Image.Image | None:
    """Share overlapping downloads; each caller owns its image copy."""
    check_work()
    with _DOWNLOAD_LOCK:
        flight = _DOWNLOAD_INFLIGHT.get(url)
        owner = flight is None
        if owner:
            flight = _DOWNLOAD_INFLIGHT[url] = [Future(), 0]
        flight[1] += 1
    try:
        if owner:
            try:
                flight[0].set_result(_download_image_once(url))
            except BaseException as exc:
                flight[0].set_exception(exc)
        else:
            count("image_downloads_coalesced")
        while not flight[0].done():
            check_work()
            try:
                flight[0].result(timeout=.1)
            except TimeoutError:
                pass
        image = flight[0].result()
        return image.copy() if image is not None else None
    finally:
        with _DOWNLOAD_LOCK:
            flight[1] -= 1
            if not flight[1]:
                _DOWNLOAD_INFLIGHT.pop(url, None)
                if flight[0].done() and flight[0].exception() is None:
                    image = flight[0].result()
                    if image is not None:
                        image.close()


def _download_image_once(url: str) -> Image.Image | None:
    if not url or url.endswith(".test") or ".test/" in url:
        return None
    try:
        host = urllib.parse.urlsplit(url).hostname
        agent = WIKIMEDIA_IMAGE_USER_AGENT if host in ("commons.wikimedia.org", "upload.wikimedia.org") else UA
        request = urllib.request.Request(url, headers={"User-Agent": agent})
        count("image_downloads")
        with urllib.request.urlopen(request, timeout=network_timeout(8)) as response:
            data = response.read(MAX_IMAGE_BYTES + 1)
        count("image_bytes", len(data))
        check_work()
        if len(data) > MAX_IMAGE_BYTES:
            return None
        image = Image.open(io.BytesIO(data)).convert("RGB")
        image.load()
        return image
    except Exception:
        return None


def _download_item_image(item: dict) -> Image.Image | None:
    if item.get("source") == "harvard":
        from harvard_images import fetch_harvard_preview
        try:
            data, _mime = fetch_harvard_preview(item, attempts=2)
            image = Image.open(io.BytesIO(data)).convert("RGB")
            image.load()
            from visual_similarity import remember_image_feature
            remember_image_feature(item, image)
            return image
        except Exception:
            check_work()
            return None
    # Jetpack/i0 thumbnails are occasionally unavailable even though the
    # corresponding first-party WordPress upload works normally.
    for url in _image_urls(item):
        check_work()
        image = _download_image(url)
        if image is not None:
            from visual_similarity import remember_image_feature
            remember_image_feature(item, image)
            return image
    return None


def prepare_image_vectors(items: list[dict]):
    """Bounded download preparation, independent of the inference worker."""
    keyed_items = {item["id"]: item for item in items if item.get("id")}
    vectors = cached_image_vectors(items)
    missing = [item for item_id, item in keyed_items.items() if item_id not in vectors]
    downloaded = {}
    futures = {}
    try:
        if missing and _load_model():
            with ThreadPoolExecutor(max_workers=min(8, len(missing))) as pool:
                futures = {
                    submit(pool, _download_item_image, item): item["id"]
                    for item in missing
                }
                for future in as_completed(futures):
                    image = future.result()
                    if image is not None:
                        downloaded[futures[future]] = image
    except BaseException:
        # The pool has joined; also close successful results that arrived after
        # another download raised cancellation/deadline expiry.
        for future in futures:
            if not future.cancelled() and future.exception() is None:
                image = future.result()
                if image is not None:
                    image.close()
        raise
    return keyed_items, vectors, downloaded


def encode_prepared_images(prepared) -> dict[str, np.ndarray]:
    keyed_items, vectors, downloaded = prepared
    try:
        # Limit device memory even for callers outside the ten-image scheduler.
        for offset in range(0, len(downloaded), 10):
            check_work()
            ordered = list(downloaded)[offset:offset+10]
            with _MODEL_LOCK, _TORCH.inference_mode():
                inputs = _PROCESSOR(
                    images=[downloaded[url] for url in ordered], return_tensors="pt",
                )
                inputs = {name: value.to(_DEVICE) for name, value in inputs.items()}
                encoded = _feature_tensor(_MODEL.get_image_features(**inputs)).float()
                encoded /= encoded.norm(dim=-1, keepdim=True).clamp_min(1e-12)
                arrays = encoded.cpu().numpy().astype("float32")
            fresh = dict(zip(ordered, arrays))
            aliases = {
                url: fresh[item_id]
                for item_id in ordered for url in _image_urls(keyed_items[item_id])
            }
            _store_vectors(aliases)
            vectors.update(fresh)
        return vectors
    finally:
        for image in downloaded.values():
            image.close()


def image_vectors(items: list[dict]) -> dict[str, np.ndarray]:
    """Return available normalized image vectors keyed by result id."""
    return encode_prepared_images(prepare_image_vectors(items))


def text_vector(query: str) -> np.ndarray | None:
    query = " ".join(str(query or "").split())
    if not query or not _load_model():
        return None
    with _CACHE_LOCK:
        cached = _TEXT_CACHE.get(query)
        if cached is not None:
            _TEXT_CACHE.move_to_end(query)
            return cached
    with _MODEL_LOCK, _TORCH.inference_mode():
        inputs = _PROCESSOR(
            text=[query], padding="max_length", truncation=True,
            max_length=TEXT_MAX_LENGTH, return_tensors="pt",
        )
        inputs = {name: value.to(_DEVICE) for name, value in inputs.items()}
        encoded = _feature_tensor(_MODEL.get_text_features(**inputs)).float()
        encoded /= encoded.norm(dim=-1, keepdim=True).clamp_min(1e-12)
        vector = encoded[0].cpu().numpy().astype("float32")
    with _CACHE_LOCK:
        _TEXT_CACHE[query] = vector
        while len(_TEXT_CACHE) > 64:
            _TEXT_CACHE.popitem(last=False)
    return vector


def add_semantic_scores(query: str, items: list[dict], vectors=None) -> None:
    """Attach normalized CLIP relevance to items in place when available."""
    if not items:
        return
    query_embedding = text_vector(query)
    if query_embedding is None:
        return
    if vectors is None:
        vectors = image_vectors(items)
    for item in items:
        vector = vectors.get(item.get("id"))
        if vector is None:
            continue
        cosine = float(query_embedding @ vector)
        item["semantic_similarity"] = round(cosine, 5)
        # SigLIP 2 Base cosine values are centered lower than original CLIP's.
        # The -0.05..0.22 calibration preserves the Large model's average
        # relevance scale on the held-out 512-query benchmark.
        item["semantic_score"] = round(max(0.0, min(1.0, (cosine + 0.05) / 0.27)), 5)


def image_similarity(first: dict, second: dict) -> float | None:
    """Cosine similarity for images already encoded during this search."""
    first_vector = _cached_item_vector(first)
    second_vector = _cached_item_vector(second)
    if first_vector is None or second_vector is None:
        return None
    return float(first_vector @ second_vector)
