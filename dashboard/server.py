"""Serve the local review dashboard. Run with python3 -B dashboard/server.py."""

import argparse
import json
import sqlite3
import sys
import threading
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


DIRECTORY = Path(__file__).resolve().parent
sys.path.insert(0, str(DIRECTORY.parent))
from review_batch import load_rules
from review_status import DEFAULT_QUEUE, SEOUL, TARGET


STATIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


class ReviewStore:
    def __init__(self, queue_path):
        self.path = queue_path.resolve()
        self.uri = self.path.as_uri() + "?mode=ro"
        self.lock = threading.Lock()
        self.identity = None
        self.keywords = load_rules().keywords
        self.reset()

    def reset(self):
        self.last_decision = 0
        self.outcomes = Counter()
        self.ratings = Counter()
        self.tags = Counter()

    def connect(self):
        return sqlite3.connect(self.uri, uri=True, timeout=5)

    def _advance(self, db, cutoff):
        # Decisions and completed candidate batches are immutable. Bound every read
        # to keep the production writer free between chunks, even on first load.
        while self.last_decision < cutoff:
            decisions = db.execute("""
                SELECT decision_id, batch_id, sequence, outcome FROM review_decisions
                WHERE decision_id > ? AND decision_id <= ? ORDER BY decision_id LIMIT 5000
            """, (self.last_decision, cutoff)).fetchall()
            if not decisions:
                raise ValueError("검수 기록을 다시 읽어야 합니다.")
            outcomes, ratings, tags = Counter(), Counter(), Counter()
            accepted = defaultdict(set)
            for _, batch_id, sequence, outcome in decisions:
                outcomes[outcome] += 1
                if outcome == "accepted":
                    accepted[batch_id].add(sequence)
            for batch_id, sequences in accepted.items():
                record = db.execute("SELECT candidates FROM review_batches WHERE batch_id=?", (batch_id,)).fetchone()
                if not record or not record[0]:
                    raise ValueError("채택된 리뷰의 본문을 찾을 수 없습니다.")
                for review in json.loads(record[0]):
                    if review["sequence"] in sequences:
                        ratings[review["rating"]] += 1
                        tags.update(review["keywords"])
            if sum(ratings.values()) != outcomes["accepted"]:
                raise ValueError("채택 기록과 리뷰 수가 일치하지 않습니다.")
            self.outcomes.update(outcomes)
            self.ratings.update(ratings)
            self.tags.update(tags)
            self.last_decision = decisions[-1][0]

    @staticmethod
    def _tokens(db):
        completed = db.execute("""
            SELECT COUNT(*) FROM review_batches WHERE source_thread_id IS NOT NULL AND candidates IS NOT NULL
        """).fetchone()[0]
        usage = dict(input=None, output=None, cachedInput=None, reasoningOutput=None,
                     measuredRuns=0, coveredBatches=0, completedBatches=completed)
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='review_token_usage'").fetchone():
            return usage
        totals = db.execute("""
            SELECT SUM(u.input_tokens), SUM(u.output_tokens),
                   CASE WHEN COUNT(u.cached_input_tokens)=COUNT(*) THEN SUM(u.cached_input_tokens) END,
                   CASE WHEN COUNT(u.reasoning_output_tokens)=COUNT(*) THEN SUM(u.reasoning_output_tokens) END,
                   COUNT(*),
                   COUNT(CASE WHEN b.candidates IS NOT NULL AND b.attempt=u.attempt THEN 1 END)
            FROM review_token_usage u JOIN review_batches b USING (batch_id)
            WHERE u.input_tokens IS NOT NULL AND u.output_tokens IS NOT NULL
        """).fetchone()
        usage.update(zip(("input", "output", "cachedInput", "reasoningOutput", "measuredRuns", "coveredBatches"),
                         totals, strict=True))
        return usage

    def overview(self):
        with self.lock, closing(self.connect()) as db:
            info = self.path.stat()
            identity = (info.st_dev, info.st_ino)
            cutoff = db.execute("SELECT COALESCE(MAX(decision_id),0) FROM review_decisions").fetchone()[0]
            if self.identity != identity or cutoff < self.last_decision:
                self.reset()
                self.identity = identity
            self._advance(db, cutoff)
            with db:
                db.execute("BEGIN")
                tokens = self._tokens(db)
                writing = db.execute("""
                    SELECT COUNT(*) FROM review_batches WHERE candidates IS NULL AND lease_until > unixepoch()
                """).fetchone()[0]
                pending = db.execute("""
                    SELECT COUNT(*) FROM review_batches AS b
                    WHERE b.candidates IS NOT NULL AND b.source_thread_id IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM review_decisions d WHERE d.batch_id=b.batch_id)
                """).fetchone()[0]
            return {
                "asOf": cutoff, "updatedAt": datetime.now(SEOUL).isoformat(timespec="seconds"),
                "target": TARGET, "accepted": self.outcomes["accepted"],
                "exactDuplicates": self.outcomes["exact_duplicate"],
                "semanticDuplicates": self.outcomes["semantic_duplicate"],
                "writingBatches": writing, "pendingBatches": pending,
                "ratings": [{"rating": i, "count": self.ratings[i]} for i in range(1, 6)],
                "keywords": [{"keyword": tag, "count": self.tags[tag]} for tag in
                             sorted(dict.fromkeys((*self.keywords, *self.tags)), key=lambda t: -self.tags[t])],
                "tokens": tokens,
            }

    def reviews(self, as_of, before, rating, limit):
        boundary = min(as_of, before - 1) if before is not None else as_of
        rating_clause = "AND json_extract(r.value, '$.rating')=?" if rating is not None else ""
        params = [boundary] + ([rating] if rating is not None else []) + [limit + 1]
        with closing(self.connect()) as db:
            results = db.execute(f"""
                SELECT d.decision_id, r.value FROM review_decisions d
                JOIN review_batches b USING (batch_id)
                JOIN json_each(b.candidates) r ON json_extract(r.value, '$.sequence')=d.sequence
                WHERE d.decision_id <= ? AND d.outcome='accepted' {rating_clause}
                ORDER BY d.decision_id DESC LIMIT ?
            """, params).fetchall()
        rows = []
        for decision_id, payload in results[:limit]:
            review = json.loads(payload)
            rows.append({"decisionId": decision_id, **{field: review[field] for field in
                                                       ("rating", "keywords", "content", "visitContext")}})
        return {"rows": rows, "nextCursor": rows[-1]["decisionId"] if len(results) > limit else None}


def number(query, name, minimum, maximum, default=None):
    if name not in query:
        if default is None and name == "asOf":
            raise ValueError("asOf 값이 필요합니다.")
        return default
    values = query[name]
    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit() or len(values[0]) > 19:
        raise ValueError(f"{name} 값을 확인해 주세요.")
    value = int(values[0])
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 값이 허용 범위를 벗어났습니다.")
    return value


class Handler(BaseHTTPRequestHandler):
    def send_body(self, status, mime, body):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data):
        self.send_body(status, "application/json", json.dumps(data, ensure_ascii=False).encode())

    def do_GET(self):
        url = urlsplit(self.path)
        port = self.server.server_port
        if self.headers.get("Host", "") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.send_error(403)
            return
        try:
            if url.path in STATIC:
                filename, mime = STATIC[url.path]
                self.send_body(200, mime, (DIRECTORY / filename).read_bytes())
            elif url.path == "/api/overview":
                self.send_json(200, self.server.store.overview())
            elif url.path == "/api/reviews":
                query = parse_qs(url.query, keep_blank_values=True)
                try:
                    as_of = number(query, "asOf", 0, 2**63 - 1)
                    before = number(query, "before", 1, 2**63 - 1)
                    rating = number(query, "rating", 1, 5)
                    limit = number(query, "limit", 1, 50, 5)
                except ValueError as error:
                    self.send_json(400, {"error": str(error)})
                    return
                self.send_json(200, self.server.store.reviews(as_of, before, rating, limit))
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (sqlite3.Error, OSError, ValueError, KeyError) as error:
            self.log_error("Dashboard read error: %s", error)
            self.send_json(503, {"error": "작업 큐를 읽을 수 없습니다. 큐 경로와 생성 상태를 확인해 주세요."})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, default=DEFAULT_QUEUE)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.store = ReviewStore(args.queue)
        print(f"리뷰 대시보드  http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
