"""Calibrate, compare batch sizes, or measure the compact review workflow."""

import argparse
import json
import math
import sqlite3
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from review_batch import BATCH_SIZES, load_rules
from review_embedder import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL, EmbeddingError, _read_key, embed_reviews, embedding_lock
from review_queue import ReviewQueue
from review_writer import (
    RUN_TIMEOUT, CodexIncompleteError, CodexRateLimitError, CodexRunError, available_codex_models, write_batch,
)


WINDOW_SECONDS = 600
TARGET = 1_000_000
TARGET_SECONDS = 4 * 3600
SPEED_TARGET_MINUTES = 600
SUSTAINED_WINDOW_SECONDS = 3600


def _calibrate(db, checker, queue, rules, schema_path, workers, model, sample_size):
    available = db.execute("""
        SELECT COALESCE(SUM(batch_size), 0) FROM review_batches
        WHERE candidates IS NOT NULL AND source_thread_id IS NOT NULL
    """).fetchone()[0]
    required = math.ceil(max(0, sample_size - available) / BATCH_SIZES[0])
    if required:
        print(f"Writing {required} calibration batches with up to {workers} Codex workers", file=sys.stderr)
        stop = Event()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = [pool.submit(write_batch, queue, rules, schema_path, BATCH_SIZES[0], model, stop=stop)
                    for _ in range(required)]
            try:
                for job in jobs:
                    job.result()
            finally:
                stop.set()
                for job in jobs:
                    job.cancel()
    return checker.calibrate()


def _write_during_window(queue, rules, schema_path, size, model, baseline, deadline, stop,
                         speed_tier, reasoning_effort):
    stats = Counter(completedBatches=0, rateLimitedBatches=0, incompleteBatches=0, invalidResponses=0,
                    failedBatches=0, codexWorkerSeconds=0, writerRetryWaitSeconds=0, writerRateWaitSeconds=0)
    while not stop.is_set() and (remaining := deadline - time.monotonic()) > 0:
        attempt_started = time.monotonic()
        delay = 0
        try:
            write_batch(queue, rules, schema_path, size, model, after_batch_id=baseline,
                        timeout=min(RUN_TIMEOUT, remaining), stop=stop, speed_tier=speed_tier,
                        reasoning_effort=reasoning_effort)
            stats["completedBatches"] += 1
        except CodexRateLimitError:
            stats["rateLimitedBatches"] += 1
            delay = 15
        except CodexIncompleteError:
            stats["incompleteBatches"] += 1
            delay = 1
        except ValueError:
            stats["invalidResponses"] += 1
            delay = 1
        except CodexRunError:
            stats["failedBatches"] += 1
            delay = 1
        stats["codexWorkerSeconds"] += time.monotonic() - attempt_started
        if delay:
            before_wait = time.monotonic()
            stop.wait(min(delay, max(0, deadline - before_wait)))
            stats["writerRetryWaitSeconds"] += time.monotonic() - before_wait
            if delay == 15:
                stats["writerRateWaitSeconds"] += time.monotonic() - before_wait
    return stats


def _measure(db, checker, index, threshold, queue, rules, schema_path, size, workers, model, rate_waits,
             *, duration=WINDOW_SECONDS, speed_tier=None, reasoning_effort=None):
    baseline = db.execute("SELECT COALESCE(MAX(batch_id), 0) FROM review_batches").fetchone()[0]
    stop = Event()
    writer_stats = Counter()
    started_at = time.monotonic()
    deadline = started_at + duration
    next_report = started_at + 60
    accepted = exact = semantic = late_accepted = late_candidates = 0
    window_screening = idle_wait = 0.0
    rate_waits.clear()
    print(f"Measuring {size} reviews per batch with {workers} writers, "
          f"{speed_tier or 'standard'}, for {duration:g} seconds", file=sys.stderr, flush=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        writers = [pool.submit(_write_during_window, queue, rules, schema_path, size, model, baseline, deadline, stop,
                               speed_tier, reasoning_effort)
                   for _ in range(workers)]
        try:
            while time.monotonic() < deadline:
                for writer in writers:
                    if writer.done() and writer.exception() is not None:
                        writer.result()
                started = time.monotonic()
                if started >= next_report:
                    print(f"  {started - started_at:.0f}/{duration:g}s: {accepted:,} accepted",
                          file=sys.stderr, flush=True)
                    next_report = started + 60
                result = checker.screen_next(index, threshold, after_batch_id=baseline, batch_size=size)
                if result is None:
                    time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                    idle_wait += min(deadline, time.monotonic()) - started
                    continue
                finished = time.monotonic()
                window_screening += min(deadline, finished) - started
                _, kept, exact_count, semantic_count = result
                exact += exact_count
                semantic += semantic_count
                if finished <= deadline:
                    accepted += kept
                else:
                    late_accepted += kept
                    late_candidates += kept + exact_count + semantic_count
        finally:
            stop.set()
        for writer in writers:
            writer_stats.update(writer.result())

    while result := checker.screen_next(index, threshold, after_batch_id=baseline, batch_size=size):
        _, kept, exact_count, semantic_count = result
        late_accepted += kept
        late_candidates += kept + exact_count + semantic_count
        exact += exact_count
        semantic += semantic_count

    if idle_wait > duration / 2:
        bottleneck = "waiting_for_codex_candidates"
    elif late_candidates and window_screening > duration / 2:
        bottleneck = "embedding_and_screening"
    else:
        bottleneck = "no_clear_single_bottleneck"
    return {
        "batchSize": size,
        "workers": workers,
        "speedTier": speed_tier or "standard",
        "reasoningEffort": reasoning_effort or "default",
        "windowSeconds": duration,
        "acceptedInWindow": accepted,
        "acceptedPerMinute": accepted * 60 / duration,
        "acceptedAfterWindow": late_accepted,
        "candidatesScreenedAfterWindow": late_candidates,
        "exactDuplicates": exact,
        "semanticDuplicates": semantic,
        "screeningSecondsInWindow": window_screening,
        "waitingForCandidatesSecondsInWindow": idle_wait,
        "embeddingRateWaitSecondsIncludingDrain": sum(rate_waits),
        "observedBottleneck": bottleneck,
        "writer": dict(writer_stats),
    }


def _compare(db, checker, queue, rules, schema_path, args, rate_waits, started_at):
    index, threshold = checker.prepare(args.threshold)
    while checker.screen_next(index, threshold):
        pass
    phases = [_measure(db, checker, index, threshold, queue, rules, schema_path, size, args.workers,
                       args.model, rate_waits) for size in BATCH_SIZES]
    best = max(phases, key=lambda phase: phase["acceptedPerMinute"])
    accepted = index.ntotal
    elapsed = time.time() - started_at
    rate = best["acceptedPerMinute"]
    remaining_seconds = max(0, TARGET - accepted) * 60 / rate if rate else None
    total_seconds = elapsed + remaining_seconds if remaining_seconds is not None else None
    return {
        "workers": args.workers,
        "model": args.model or "Codex default",
        "threshold": threshold,
        "phases": phases,
        "selectedBatchSize": best["batchSize"] if rate else None,
        "acceptedTotal": accepted,
        "elapsedSecondsSinceBenchmarkCalibrationOrFirstRun": elapsed,
        "projectedRemainingSeconds": remaining_seconds,
        "projectedTotalHours": total_seconds / 3600 if total_seconds is not None else None,
        "projectsCompletionWithinFourHours": total_seconds <= TARGET_SECONDS if total_seconds is not None else None,
    }


def _study_settings(directory, requested_model, requested_tier):
    models = available_codex_models(directory)
    preferred = requested_model or "gpt-6.2-sol"
    model = next((entry for entry in models if entry["slug"] == preferred), None)
    if model is None and requested_model is None and models:
        model = models[0]
    if model is None:
        raise ValueError("The requested Codex model is unavailable in the ChatGPT model catalog")
    tier_ids = {entry["id"] for entry in model.get("service_tiers", [])}
    available = {"standard"}
    if tier_ids & {"priority", "fast"}:
        available.add("fast")
    if "ultrafast" in tier_ids:
        available.add("ultrafast")
    tier = requested_tier or ("ultrafast" if "ultrafast" in available else "standard")
    if tier not in available:
        raise ValueError(f"The ChatGPT model catalog does not advertise {tier} for {model['slug']}")
    low = any(option["effort"] == "low" for option in model.get("supported_reasoning_levels", []))
    return model["slug"], tier, "low" if low else None, sorted(available)


def _speed_study(db, checker, queue, rules, schema_path, settings, rate_waits):
    model, tier, effort, available_tiers = settings
    index, threshold = checker.prepare(0.87)
    while checker.screen_next(index, threshold):
        pass
    accepted_at_start = index.ntotal
    needed = max(0, TARGET - accepted_at_start) / SPEED_TARGET_MINUTES

    def measure(workers, mode, duration=WINDOW_SECONDS):
        phase = _measure(db, checker, index, threshold, queue, rules, schema_path, 50, workers, model, rate_waits,
                         duration=duration, speed_tier=mode, reasoning_effort=effort)
        print(f"  Finished: {phase['acceptedPerMinute']:.1f} accepted/min, "
              f"{phase['exactDuplicates'] + phase['semanticDuplicates']:,} duplicates, "
              f"{phase['writer']['rateLimitedBatches']:,} rate-limited batches", file=sys.stderr, flush=True)
        return phase

    phases = [measure(8, "standard")]
    for workers in (16, 24, 32):
        previous = phases[-1]["acceptedPerMinute"]
        if previous == 0 or previous >= needed:
            break
        phases.append(measure(workers, tier))
        if phases[-1]["acceptedPerMinute"] <= previous:
            break

    best = max(phases, key=lambda phase: phase["acceptedPerMinute"])
    sustained = None
    if best["acceptedPerMinute"] > 0 and best["acceptedPerMinute"] >= needed:
        sustained = measure(best["workers"], best["speedTier"], SUSTAINED_WINDOW_SECONDS)
    reference = (sustained or best)["acceptedPerMinute"]
    return {
        "model": model,
        "availableSpeedTiers": available_tiers,
        "threshold": threshold,
        "acceptedAtStart": accepted_at_start,
        "acceptedTotal": index.ntotal,
        "requiredAcceptedPerMinuteForTenHours": needed,
        "phases": phases,
        "bestPilot": best,
        "sustainedCheck": sustained,
        "sustainedTenHourRate": sustained["acceptedPerMinute"] >= needed if sustained else None,
        "projectedRemainingHours": max(0, TARGET - index.ntotal) / reference / 60 if reference else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Run the benchmark with standalone writers stopped.")
    parser.add_argument("--queue", required=True, type=Path, help="SQLite queue to keep between both modes")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--model", help="Use this same Codex model for all batches")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--calibrate", action="store_true", help="Fill the first 1,000 candidates and print review pairs")
    mode.add_argument("--threshold", type=float, help="Reviewed cosine cutoff for the two 10-minute windows")
    mode.add_argument("--speed-study", action="store_true", help="Compare throughput using only 50-review batches")
    parser.add_argument("--speed-tier", choices=("standard", "fast", "ultrafast"),
                        help="Optional tier for scaled speed-study runs; auto uses Ultrafast only if available")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.threshold is not None and not 0 < args.threshold <= 1:
        parser.error("--threshold must be greater than 0 and at most 1")
    if args.speed_tier is not None and not args.speed_study:
        parser.error("--speed-tier applies only to --speed-study")
    if args.speed_study and args.workers != 8:
        parser.error("--speed-study starts with eight writers and scales automatically")

    try:
        from review_dedup import CALIBRATION_SIZE, ReviewDeduplicator

        path = args.queue.resolve()
        with embedding_lock(path), TemporaryDirectory(prefix="review-benchmark-") as directory:
            settings = _study_settings(directory, args.model, args.speed_tier) if args.speed_study else None
            if settings:
                model, tier, _, available = settings
                print(f"Codex model: {model}; available tiers: {', '.join(available)}; scaling tier: {tier}",
                      file=sys.stderr, flush=True)
            key = _read_key()
            rules = load_rules()
            queue = ReviewQueue(path, rules)
            schema_path = Path(directory) / "review-schema.json"
            schema_path.write_text(json.dumps(rules.output_schema()), encoding="utf-8")
            rate_waits = []
            with closing(sqlite3.connect(path, timeout=30)) as db:
                db.execute("PRAGMA foreign_keys = ON")
                with db:
                    db.execute("""
                        CREATE TABLE IF NOT EXISTS review_benchmark (
                            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                            started_at REAL NOT NULL,
                            comparison TEXT
                        )
                    """)
                    db.execute("INSERT OR IGNORE INTO review_benchmark (singleton, started_at) VALUES (1, ?)",
                               (time.time(),))
                started_at = db.execute("SELECT started_at FROM review_benchmark").fetchone()[0]
                checker = ReviewDeduplicator(db, EMBEDDING_MODEL, EMBEDDING_DIMENSIONS,
                    lambda texts: embed_reviews(key, texts, on_rate_wait=rate_waits.append))
                if args.calibrate:
                    report = _calibrate(db, checker, queue, rules, schema_path, args.workers, args.model, CALIBRATION_SIZE)
                elif args.speed_study:
                    report = _speed_study(db, checker, queue, rules, schema_path, settings, rate_waits)
                    with db:
                        db.execute("""
                            CREATE TABLE IF NOT EXISTS review_speed_study (
                                singleton INTEGER PRIMARY KEY CHECK (singleton = 1), report TEXT NOT NULL
                            )
                        """)
                        db.execute("INSERT OR REPLACE INTO review_speed_study VALUES (1, ?)", (json.dumps(report),))
                else:
                    report = _compare(db, checker, queue, rules, schema_path, args, rate_waits, started_at)
                    with db:
                        db.execute("UPDATE review_benchmark SET comparison = ? WHERE singleton = 1",
                                   (json.dumps(report),))
                print(json.dumps(report, ensure_ascii=False, indent=2))
    except (ImportError, EmbeddingError, CodexRunError, OSError, sqlite3.Error, ValueError) as error:
        print(f"Benchmark failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
