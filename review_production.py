"""Resume the benchmark queue and publish the final 1,000,000 accepted reviews."""

import argparse
import csv
import json
import os
import sqlite3
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event

from review_batch import BATCH_SIZES, ROOT, load_rules
from review_benchmark import TARGET
from review_embedder import (
    EMBEDDING_DIMENSIONS, EMBEDDING_MODEL, EmbeddingError, EmbeddingUnavailable,
    _read_key, embed_reviews, embedding_lock,
)
from review_queue import ReviewQueue
from review_writer import CodexRateLimitError, CodexRunError, write_batch


COLUMNS = ("id", "rating", "keywords", "content", "visitContext")
DEFAULT_HEADER = (",".join(COLUMNS) + "\n").encode("utf-8")
CHECKPOINTS = (10_000, 100_000)


def _configuration(db):
    study = None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'review_speed_study'").fetchone():
        study = db.execute("SELECT report FROM review_speed_study WHERE singleton = 1").fetchone()
    if study is not None:
        results = json.loads(study[0])
        best = results["bestPilot"]
        if best["acceptedPerMinute"] <= 0:
            raise ValueError("The speed study did not record any accepted reviews")
        report = {
            "selectedBatchSize": best["batchSize"],
            "workers": best["workers"],
            "model": results["model"],
            "threshold": results["threshold"],
            "speedTier": best["speedTier"],
            "reasoningEffort": best["reasoningEffort"],
        }
    else:
        row = db.execute("SELECT comparison FROM review_benchmark").fetchone()
        if row is None or row[0] is None:
            raise ValueError("The batch-size comparison must finish before production")
        report = json.loads(row[0])
    if report["selectedBatchSize"] not in BATCH_SIZES:
        raise ValueError("The comparison did not identify a batch size with accepted reviews")
    return report


def _writer(queue, rules, schema_path, size, model, stop, allow_writes, *, speed_tier, reasoning_effort):
    failures = 0
    while not stop.is_set():
        if not allow_writes.wait(timeout=0.25) or stop.is_set():
            continue
        try:
            write_batch(queue, rules, schema_path, size, model, stop=stop,
                        speed_tier=speed_tier, reasoning_effort=reasoning_effort)
            failures = 0
        except (CodexRunError, ValueError) as error:
            if stop.is_set():
                break
            failures += 1
            delay = 60 if isinstance(error, CodexRateLimitError) else min(2 ** min(failures, 6), 60)
            print(f"Writer retry in {delay}s ({type(error).__name__}) — {error}", file=sys.stderr, flush=True)
            stop.wait(delay)


def _update_writer_capacity(db, workers, allow_writes):
    backlog = db.execute("""
        SELECT COUNT(*) FROM (
            SELECT b.batch_id FROM review_batches AS b
            WHERE b.source_thread_id IS NOT NULL AND b.candidates IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM review_decisions AS d WHERE d.batch_id = b.batch_id)
            LIMIT ?
        )
    """, (2 * workers,)).fetchone()[0]
    if backlog >= 2 * workers:
        allow_writes.clear()
    else:
        allow_writes.set()


def _finish_reviews(db, checker, queue, rules, schema_path, report, *, target=TARGET):
    index, threshold = checker.prepare(report["threshold"])
    workers = report["workers"]
    size = report["selectedBatchSize"]
    model = None if report["model"] == "Codex default" else report["model"]
    speed_tier = report.get("speedTier")
    effort = report.get("reasoningEffort")
    stop = Event()
    allow_writes = Event()
    previous_count, previous_time = index.ntotal, time.monotonic()
    _update_writer_capacity(db, workers, allow_writes)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        writers = [
            pool.submit(_writer, queue, rules, schema_path, size, model, stop, allow_writes,
                        speed_tier=speed_tier, reasoning_effort=None if effort == "default" else effort)
            for _ in range(workers)
        ]
        try:
            while index.ntotal < target:
                for writer in writers:
                    if writer.done():
                        writer.result()
                before = index.ntotal
                try:
                    result = checker.screen_next(index, threshold, accepted_limit=target - before)
                except EmbeddingUnavailable:
                    allow_writes.clear()
                    print("Embedding service unavailable. Retrying in 60s.", file=sys.stderr, flush=True)
                    stop.wait(60)
                    continue
                after = index.ntotal
                if not result:
                    stop.wait(0.25)
                if any(before < checkpoint <= after for checkpoint in CHECKPOINTS):
                    now = time.monotonic()
                    rate = (after - previous_count) / (now - previous_time)
                    remaining_hours = (target - after) / rate / 3600
                    print(f"Accepted {after:,}/{target:,}. Recent rate {rate * 60:.1f}/min. "
                          f"Projected remaining time {remaining_hours:.1f}h.", flush=True)
                    previous_count, previous_time = after, now
                if after < target:
                    _update_writer_capacity(db, workers, allow_writes)
        finally:
            stop.set()


def _accepted_rows(db):
    batch = None
    candidates = {}
    decisions = db.execute("""
        SELECT batch_id, sequence FROM review_decisions WHERE outcome = 'accepted' ORDER BY decision_id
    """)
    for review_id, (batch_id, sequence) in enumerate(decisions, 1):
        if batch_id != batch:
            data = db.execute("SELECT candidates FROM review_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            candidates = {row["sequence"]: row for row in json.loads(data[0])}
            batch = batch_id
        row = candidates[sequence]
        yield [str(review_id), str(row["rating"]), json.dumps(row["keywords"], ensure_ascii=False),
               row["content"], json.dumps(row["visitContext"], ensure_ascii=False)]


def _output_state(path):
    if path.is_symlink():
        raise ValueError("The review output must be a regular file")
    if not path.exists():
        return DEFAULT_HEADER, False
    with path.open("rb") as stream:
        header = stream.readline()
        if tuple(next(csv.reader([header.decode("utf-8-sig")]))) != COLUMNS:
            raise ValueError("The review output header does not match the agreed column order")
        return header, bool(stream.read(1))


def _verify_output(db, path, target):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        if tuple(next(reader)) != COLUMNS:
            raise ValueError("Final review header verification failed")
        count = 0
        for expected, actual in zip(_accepted_rows(db), reader, strict=True):
            if expected != actual:
                raise ValueError(f"Review output differs from the accepted record at row {count + 1}")
            count += 1
        if count != target:
            raise ValueError(f"Expected {target:,} accepted rows; found {count:,}")


def _publish(db, path, *, target=TARGET):
    header, populated = _output_state(path)
    if populated:
        _verify_output(db, path, target)
        return
    newline = "\r\n" if header.endswith(b"\r\n") else "\n"
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    with NamedTemporaryFile(dir=path.parent, prefix="review-export-", suffix=".csv", delete_on_close=False,
                            mode="w", encoding="utf-8", newline="") as temporary:
        temporary.write(header.decode("utf-8"))
        if not header.endswith(b"\n"):
            temporary.write(newline)
        csv.writer(temporary, lineterminator=newline, quoting=csv.QUOTE_ALL).writerows(_accepted_rows(db))
        temporary.flush()
        os.fsync(temporary.fileno())
        temporary_path = Path(temporary.name)
        _verify_output(db, temporary_path, target)
        if _output_state(path) != (header, populated):
            raise ValueError("The review output changed while the final file was being prepared")
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", required=True, type=Path, help="SQLite queue used for the completed comparison")
    parser.add_argument("--output", type=Path, default=ROOT / "review.csv")
    args = parser.parse_args()
    path = args.queue.resolve()

    try:
        from review_dedup import ReviewDeduplicator

        if not path.is_file():
            raise ValueError("The benchmark queue does not exist")
        with embedding_lock(path), closing(sqlite3.connect(path, timeout=30)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            report = _configuration(db)
            current = db.execute("SELECT COUNT(*) FROM review_decisions WHERE outcome = 'accepted'").fetchone()[0]
            if current > TARGET:
                raise ValueError("The accepted queue already exceeds the final target")
            if current < TARGET:
                if _output_state(args.output)[1]:
                    raise ValueError("The review output already contains rows")
                print(f"Resuming from {current:,}/{TARGET:,} accepted with {report['workers']} writers, "
                      f"batch size {report['selectedBatchSize']}, {report.get('speedTier', 'standard')}.", flush=True)
                key = _read_key()
                rules = load_rules()
                queue = ReviewQueue(path, rules)
                checker = ReviewDeduplicator(db, EMBEDDING_MODEL, EMBEDDING_DIMENSIONS,
                                             lambda texts: embed_reviews(key, texts))
                with TemporaryDirectory(prefix="review-production-") as directory:
                    schema_path = Path(directory) / "review-schema.json"
                    schema_path.write_text(json.dumps(rules.output_schema()), encoding="utf-8")
                    _finish_reviews(db, checker, queue, rules, schema_path, report)
            _publish(db, args.output)
            print(f"Verified {TARGET:,} reviews in {args.output.absolute()}.", flush=True)
    except (ImportError, EmbeddingError, OSError, sqlite3.Error, ValueError) as error:
        print(f"Production failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
