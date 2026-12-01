"""Screen completed review batches against one shared cosine index."""

import hashlib
import json
import time
import unicodedata

import faiss
import numpy as np


CALIBRATION_SIZE = 1000
CALIBRATION_PAIRS = 64


def _body_hash(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    significant = "".join(
        char for char in normalized if not char.isspace() and not unicodedata.category(char).startswith("P")
    )
    return hashlib.sha256(significant.encode("utf-8")).digest()


class ReviewDeduplicator:
    def __init__(self, db, model, dimensions, embed):
        self.db = db
        self.model = model
        self.dimensions = dimensions
        self.embed = embed
        self.vector_bytes = dimensions * 4
        faiss.omp_set_num_threads(1)
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_embeddings (
                    batch_id INTEGER PRIMARY KEY REFERENCES review_batches (batch_id),
                    model TEXT NOT NULL,
                    dimensions INTEGER NOT NULL,
                    sequences TEXT NOT NULL,
                    vectors BLOB NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_dedup_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    model TEXT NOT NULL,
                    dimensions INTEGER NOT NULL,
                    threshold REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_decisions (
                    decision_id INTEGER PRIMARY KEY,
                    batch_id INTEGER NOT NULL REFERENCES review_batches (batch_id),
                    sequence INTEGER NOT NULL,
                    body_hash BLOB NOT NULL,
                    outcome TEXT NOT NULL CHECK (outcome IN ('accepted', 'exact_duplicate', 'semantic_duplicate')),
                    similarity REAL,
                    accepted_vector BLOB,
                    CHECK ((outcome = 'accepted') = (accepted_vector IS NOT NULL)),
                    UNIQUE (batch_id, sequence)
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS review_decisions_distinct_body
                ON review_decisions (body_hash) WHERE outcome <> 'exact_duplicate'
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS review_batches_completed
                ON review_batches (batch_id) WHERE candidates IS NOT NULL AND source_thread_id IS NOT NULL
            """)

    def _normalized_vectors(self, raw):
        if len(raw) % self.vector_bytes:
            raise ValueError("Stored embedding length does not match the index dimensions")
        matrix = np.frombuffer(raw, dtype="<f4").reshape(-1, self.dimensions).astype(np.float32, copy=True)
        faiss.normalize_L2(matrix)
        return matrix

    def _vectors_for(self, batch_id, rows, *, cache=False):
        saved = self.db.execute("""
            SELECT model, dimensions, sequences, vectors FROM review_embeddings WHERE batch_id = ?
        """, (batch_id,)).fetchone()
        vectors = {}
        if saved is not None:
            model, dimensions, sequence_data, raw = saved
            sequences = json.loads(sequence_data)
            if (model, dimensions) != (self.model, self.dimensions) or len(raw) != len(sequences) * self.vector_bytes:
                raise ValueError(f"Cached embeddings for batch {batch_id} do not match the embedding configuration")
            vectors = {
                sequence: raw[offset:offset + self.vector_bytes]
                for sequence, offset in zip(sequences, range(0, len(raw), self.vector_bytes), strict=True)
            }

        missing = [row for row in rows if row["sequence"] not in vectors]
        if missing:
            raw = self.embed([row["content"] for row in missing])
            if len(raw) != len(missing) * self.vector_bytes:
                raise ValueError("Embedding results do not match the requested rows")
            for index, row in enumerate(missing):
                offset = index * self.vector_bytes
                vectors[row["sequence"]] = raw[offset:offset + self.vector_bytes]
            if cache:
                with self.db:
                    self.db.execute("""
                        INSERT OR REPLACE INTO review_embeddings (batch_id, model, dimensions, sequences, vectors)
                        VALUES (?, ?, ?, ?, ?)
                    """, (batch_id, self.model, self.dimensions, json.dumps(list(vectors)), b"".join(vectors.values())))
        return vectors

    def calibrate(self):
        """Return nearest review pairs spanning the similarity range for manual labeling."""
        remaining = CALIBRATION_SIZE
        visited = []
        fingerprints = set()
        sample = []
        packed_vectors = []
        while remaining:
            placeholders = ",".join("?" for _ in visited)
            skip_visited = f"AND batch_id NOT IN ({placeholders})" if visited else ""
            pending = self.db.execute(f"""
                SELECT batch_id, candidates FROM review_batches
                WHERE source_thread_id IS NOT NULL AND candidates IS NOT NULL {skip_visited}
                ORDER BY batch_id LIMIT 1
            """, visited).fetchone()
            if pending is None:
                time.sleep(1)
                continue
            batch_id, raw = pending
            visited.append(batch_id)
            rows = json.loads(raw)[:remaining]
            remaining -= len(rows)
            distinct = []
            for row in rows:
                fingerprint = _body_hash(row["content"])
                if fingerprint not in fingerprints:
                    fingerprints.add(fingerprint)
                    distinct.append(row)
            if distinct:
                vectors = self._vectors_for(batch_id, distinct, cache=True)
                for row in distinct:
                    sample.append({"batchId": batch_id, "sequence": row["sequence"], "content": row["content"]})
                    packed_vectors.append(vectors[row["sequence"]])

        if len(sample) < 2:
            raise ValueError("At least two distinct review bodies are needed to calibrate cosine similarity")
        matrix = self._normalized_vectors(b"".join(packed_vectors))
        scores = matrix @ matrix.T
        np.fill_diagonal(scores, -np.inf)
        pairs = {(min(i, int(j)), max(i, int(j))) for i, j in enumerate(scores.argmax(axis=1))}
        ranked = sorted(pairs, key=lambda pair: (scores[pair], pair))
        pick = np.linspace(0, len(ranked) - 1, min(CALIBRATION_PAIRS, len(ranked)), dtype=int)
        comparisons = []
        for position in pick:
            first, second = ranked[position]
            comparisons.append({
                "cosine": float(np.clip(scores[first, second], -1, 1)),
                "first": sample[first], "second": sample[second],
            })
        return {"candidates": CALIBRATION_SIZE, "distinctBodies": len(sample), "pairs": comparisons}

    def _threshold(self, requested):
        saved = self.db.execute("SELECT model, dimensions, threshold FROM review_dedup_settings").fetchone()
        if saved is None:
            if requested is None:
                raise ValueError("Run --calibrate and specify the reviewed cosine cutoff with --threshold")
            with self.db:
                self.db.execute("INSERT INTO review_dedup_settings VALUES (1, ?, ?, ?)",
                                (self.model, self.dimensions, requested))
            return requested
        model, dimensions, active = saved
        if (model, dimensions) != (self.model, self.dimensions) or requested not in (None, active):
            raise ValueError("The embedding configuration or cosine threshold differs from the existing decisions")
        return active

    def _restore_index(self):
        index = faiss.IndexHNSWFlat(self.dimensions, 32, faiss.METRIC_INNER_PRODUCT)
        index.hnsw.efConstruction = 128
        index.hnsw.efSearch = 128
        rows = self.db.execute("""
            SELECT accepted_vector FROM review_decisions WHERE outcome = 'accepted' ORDER BY decision_id
        """)
        while chunk := rows.fetchmany(512):
            index.add(self._normalized_vectors(b"".join(vector for (vector,) in chunk)))
        return index

    def run(self, threshold, batch_limit):
        index, threshold = self.prepare(threshold)
        completed = 0
        while batch_limit is None or completed < batch_limit:
            result = self.screen_next(index, threshold)
            if result is None:
                time.sleep(1)
                continue
            batch_id, accepted, exact, semantic = result
            print(f"Batch {batch_id}: accepted {accepted}, exact duplicates {exact}, semantic duplicates {semantic}",
                  flush=True)
            completed += 1

    def prepare(self, threshold):
        active = self._threshold(threshold)
        return self._restore_index(), active

    def screen_next(self, index, threshold, *, after_batch_id=0, batch_size=None, accepted_limit=None):
        if accepted_limit is not None and accepted_limit < 1:
            raise ValueError("At least one acceptance slot is required")
        pending = self.db.execute("""
            SELECT b.batch_id, b.candidates FROM review_batches AS b
            WHERE b.source_thread_id IS NOT NULL AND b.candidates IS NOT NULL
              AND b.batch_id > ? AND (? IS NULL OR b.batch_size = ?)
              AND NOT EXISTS (SELECT 1 FROM review_decisions AS d WHERE d.batch_id = b.batch_id)
            ORDER BY b.batch_id LIMIT 1
        """, (after_batch_id, batch_size, batch_size)).fetchone()
        if pending is None:
            return None
        batch_id, candidates = pending
        return (batch_id, *self._screen(batch_id, json.loads(candidates), index, threshold, accepted_limit))

    def _screen(self, batch_id, rows, index, threshold, accepted_limit):
        fingerprints = [_body_hash(row["content"]) for row in rows]
        placeholders = ",".join("?" for _ in fingerprints)
        seen = {fingerprint for (fingerprint,) in self.db.execute(f"""
            SELECT body_hash FROM review_decisions
            WHERE body_hash IN ({placeholders}) AND outcome <> 'exact_duplicate'
        """, fingerprints)}
        distinct = []
        exact_duplicates = []
        for row, fingerprint in zip(rows, fingerprints, strict=True):
            if fingerprint in seen:
                exact_duplicates.append((batch_id, row["sequence"], fingerprint, "exact_duplicate", None, None))
            else:
                seen.add(fingerprint)
                distinct.append((row, fingerprint))

        decisions = []
        accepted = 0
        if distinct:
            vectors = self._vectors_for(batch_id, [row for row, _ in distinct])
            ordered = [vectors[row["sequence"]] for row, _ in distinct]
            matrix = self._normalized_vectors(b"".join(ordered))
            for position, (row, fingerprint) in enumerate(distinct):
                vector = matrix[position:position + 1]
                similarity = min(1.0, float(index.search(vector, 1)[0][0, 0])) if index.ntotal else None
                if similarity is not None and similarity >= threshold:
                    decisions.append((batch_id, row["sequence"], fingerprint, "semantic_duplicate", similarity, None))
                else:
                    index.add(vector)
                    accepted += 1
                    decisions.append((batch_id, row["sequence"], fingerprint, "accepted", similarity, ordered[position]))
                    if accepted == accepted_limit:
                        break

        # If this commit fails, stop the verifier. A new run rebuilds the index from committed decisions.
        with self.db:
            self.db.executemany("""
                INSERT INTO review_decisions (batch_id, sequence, body_hash, outcome, similarity, accepted_vector)
                VALUES (?, ?, ?, ?, ?, ?)
            """, decisions + exact_duplicates)
        return accepted, len(exact_duplicates), len(decisions) - accepted
