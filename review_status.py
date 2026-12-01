"""Print changing review queue totals without interrupting production."""

import argparse
import sqlite3
import sys
import time
from collections import deque
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


DEFAULT_QUEUE = Path("/private/tmp/kkot-review-benchmark.sqlite3")
TARGET = 1_000_000
SEOUL = ZoneInfo("Asia/Seoul")


def _snapshot(db, last_decision):
    return db.execute("""
        SELECT
            (SELECT COALESCE(MAX(decision_id), 0) FROM review_decisions),
            (SELECT COUNT(*) FROM review_decisions WHERE decision_id > ? AND outcome = 'accepted'),
            (SELECT COUNT(*) FROM review_batches WHERE candidates IS NULL AND lease_until > unixepoch()),
            (SELECT COUNT(*) FROM review_batches AS b
             WHERE b.candidates IS NOT NULL AND b.source_thread_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM review_decisions AS d WHERE d.batch_id = b.batch_id))
    """, (last_decision,)).fetchone()


def _monitor(db, once):
    last_decision = accepted = 0
    previous = None
    samples = deque()
    print("시각 (한국)            | 누적 채택            | 작성 중 | 검수 대기 | 최근 1분 채택 속도", flush=True)
    while True:
        last_decision, newly_accepted, writing, waiting = _snapshot(db, last_decision)
        accepted += newly_accepted
        now = time.monotonic()
        samples.append((now, accepted))
        while len(samples) > 1 and samples[1][0] <= now - 60:
            samples.popleft()
        started, baseline = samples[0]
        rate = (accepted - baseline) * 60 / (now - started) if now - started >= 60 else None
        current = (accepted, writing, waiting, None if rate is None else rate > 0)
        if current != previous:
            timestamp = datetime.now(SEOUL).strftime("%Y-%m-%d %H:%M:%S")
            rate_text = f"{rate:,.1f}건/분" if rate is not None else "집계 중"
            print(f"{timestamp} | {accepted:>9,}/{TARGET:,} | {writing:>7,} | {waiting:>9,} | {rate_text}", flush=True)
            previous = current
        if once or accepted >= TARGET:
            return
        time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description="채택·작성·검수 현황을 터미널에 표시합니다.")
    parser.add_argument("--queue", type=Path, default=DEFAULT_QUEUE, help="작업 큐 파일 경로")
    parser.add_argument("--once", action="store_true", help="현재 상태를 한 번만 표시")
    args = parser.parse_args()
    uri = args.queue.expanduser().resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            _monitor(db, args.once)
    except sqlite3.Error as error:
        print(f"작업 큐를 읽지 못했습니다 ({error}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
