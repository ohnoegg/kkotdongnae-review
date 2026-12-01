"""Calibrate or screen completed Codex review batches with a terminal-supplied key."""

import argparse
import base64
import binascii
import fcntl
import getpass
import http.client
import json
import math
import sqlite3
import ssl
import struct
import sys
import time
import warnings
from contextlib import closing, contextmanager
from functools import cache
from pathlib import Path

import certifi

from review_batch import load_rules
from review_queue import ReviewQueue


EMBEDDING_HOST = "api.openai.com"
EMBEDDING_PATH = "/v1/embeddings"
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSIONS = 512
VECTOR_FORMAT = struct.Struct(f"<{EMBEDDING_DIMENSIONS}f")
RESPONSE_LIMIT = 1024 * 1024
MAX_ATTEMPTS = 4


class EmbeddingError(RuntimeError):
    pass


class EmbeddingUnavailable(EmbeddingError):
    pass


@cache
def _tls_context():
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    return context


def _read_key():
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = getpass.getpass("OpenAI embedding key: ").strip()
        except (EOFError, getpass.GetPassWarning) as error:
            raise EmbeddingError("Run the embedder in a terminal that supports hidden input") from error
    if not key or not key.isascii() or not key.isprintable() or any(char.isspace() for char in key):
        raise EmbeddingError("Enter a non-empty embedding key without whitespace")
    return key


def _decode_vectors(payload, count):
    response = json.loads(payload)
    if not isinstance(response, dict) or response.get("model") != EMBEDDING_MODEL:
        raise EmbeddingError("Unexpected embedding model in response")
    entries = response.get("data")
    if not isinstance(entries, list) or len(entries) != count:
        raise EmbeddingError("Embedding count does not match the requested reviews")

    vectors = [None] * count
    for entry in entries:
        index = entry.get("index") if isinstance(entry, dict) else None
        if type(index) is not int or not 0 <= index < count or vectors[index] is not None:
            raise EmbeddingError("Unexpected or repeated embedding index")
        encoded = entry.get("embedding")
        try:
            raw = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        except (ValueError, binascii.Error) as error:
            raise EmbeddingError("Invalid embedding encoding") from error
        if len(raw) != VECTOR_FORMAT.size:
            raise EmbeddingError("Unexpected embedding dimensions")
        values = VECTOR_FORMAT.unpack(raw)
        if not all(map(math.isfinite, values)) or not any(values):
            raise EmbeddingError("Embedding must be a finite, nonzero vector")
        vectors[index] = raw
    return b"".join(vectors)


def embed_reviews(key, texts, *, on_rate_wait=None):
    request = json.dumps({
        "model": EMBEDDING_MODEL,
        "dimensions": EMBEDDING_DIMENSIONS,
        "encoding_format": "base64",
        "input": texts,
    }, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for attempt in range(MAX_ATTEMPTS):
        limited = False
        try:
            with closing(http.client.HTTPSConnection(EMBEDDING_HOST, timeout=30, context=_tls_context())) as connection:
                connection.request("POST", EMBEDDING_PATH, request, headers)
                with connection.getresponse() as response:
                    status = response.status
                    if status == 200:
                        payload = response.read(RESPONSE_LIMIT + 1)
                        if len(payload) > RESPONSE_LIMIT:
                            raise EmbeddingError("Embedding response exceeds the size limit")
                        return _decode_vectors(payload, len(texts))
                    if status != 429 and not 500 <= status <= 599:
                        raise EmbeddingError(f"Embedding request rejected with status {status}")
                    limited = status == 429
                    failure = f"Embedding endpoint returned status {status}"
                    retry_after = response.getheader("Retry-After", "")
        except ssl.SSLCertVerificationError as error:
            raise EmbeddingError(f"Embedding server certificate verification failed: {error.verify_message}") from error
        except (OSError, http.client.HTTPException) as error:
            failure = f"Embedding connection failed ({type(error).__name__})"
            retry_after = ""

        if attempt + 1 == MAX_ATTEMPTS:
            raise EmbeddingUnavailable(failure)
        delay = min(int(retry_after), 30) if retry_after.isascii() and retry_after.isdigit() else 2**attempt
        time.sleep(delay)
        if limited and on_rate_wait is not None:
            on_rate_wait(delay)


@contextmanager
def embedding_lock(queue_path):
    lock_path = queue_path.with_name(f"{queue_path.name}.embedding.lock")
    with lock_path.open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise EmbeddingError("An embedder is already running for this queue") from error
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True, help="Path to the SQLite file shared by writers")
    parser.add_argument("--batches", type=int, help="Stop screening after this many batches; otherwise keep polling")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--calibrate", action="store_true", help="Print similar pairs from the first 1,000 candidates")
    mode.add_argument("--threshold", type=float, help="Reviewed cosine cutoff for the first screening run")
    args = parser.parse_args()
    if args.batches is not None and args.batches < 1:
        parser.error("--batches must be at least 1")
    if args.calibrate and args.batches is not None:
        parser.error("--batches applies only to screening")
    if args.threshold is not None and not 0 < args.threshold <= 1:
        parser.error("--threshold must be greater than 0 and at most 1")

    try:
        from review_dedup import ReviewDeduplicator
    except ImportError as error:
        print(f"Embedder failed to load its vector index dependencies: {error}", file=sys.stderr)
        return 1

    try:
        queue_path = args.queue.resolve()
        with embedding_lock(queue_path):
            key = _read_key()
            ReviewQueue(queue_path, load_rules())
            with closing(sqlite3.connect(queue_path, timeout=30)) as db:
                db.execute("PRAGMA foreign_keys = ON")
                deduplicator = ReviewDeduplicator(
                    db, EMBEDDING_MODEL, EMBEDDING_DIMENSIONS, lambda texts: embed_reviews(key, texts),
                )
                if args.calibrate:
                    print(json.dumps(deduplicator.calibrate(), ensure_ascii=False, indent=2))
                else:
                    deduplicator.run(args.threshold, args.batches)
    except (EmbeddingError, OSError, sqlite3.Error, ValueError) as error:
        print(f"Embedder failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
