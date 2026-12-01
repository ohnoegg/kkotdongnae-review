"""Assign review batches to concurrent writers and record each result once."""

import argparse
import json
import math
import random
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

from review_batch import BATCH_SIZES, load_rules


PURCHASE_SCENARIOS = {
    "BIRTHDAY": (("PARTNER", "PARENTS", "FRIEND_OR_ACQUAINTANCE"), ("BOUQUET", "FLOWER_BASKET")),
    "ANNIVERSARY": (("PARTNER", "PARENTS"), ("BOUQUET", "FLOWER_BASKET", "VASE_ARRANGEMENT")),
    "GRADUATION_OR_ADMISSION": (
        ("SELF", "FAMILY_OR_RELATIVE", "FRIEND_OR_ACQUAINTANCE"), ("BOUQUET", "FLOWER_BASKET"),
    ),
    "GRATITUDE": (("PARENTS", "TEACHER_OR_COWORKER", "CLIENT_OR_ORGANIZATION"), ("BOUQUET", "FLOWER_BASKET")),
    "CONGRATULATIONS_OR_ENCOURAGEMENT": (
        ("FRIEND_OR_ACQUAINTANCE", "TEACHER_OR_COWORKER", "CLIENT_OR_ORGANIZATION"),
        ("BOUQUET", "FLOWER_BASKET", "POTTED_PLANT", "WREATH"),
    ),
    "CONFESSION_OR_PROPOSAL": (("PARTNER",), ("BOUQUET", "FLOWER_BASKET")),
    "COMFORT_OR_MEMORIAL": (
        ("FAMILY_OR_RELATIVE", "FRIEND_OR_ACQUAINTANCE", "OTHER"), ("BOUQUET", "FLOWER_BASKET", "WREATH"),
    ),
    "HOUSEWARMING_OR_BUSINESS_OPENING": (
        ("FAMILY_OR_RELATIVE", "FRIEND_OR_ACQUAINTANCE", "CLIENT_OR_ORGANIZATION"),
        ("POTTED_PLANT", "VASE_ARRANGEMENT", "WREATH"),
    ),
    "DECOR_OR_PERSONAL_COLLECTION": (("SELF",), ("VASE_ARRANGEMENT", "POTTED_PLANT", "OTHER")),
    "OTHER": (("SELF", "FRIEND_OR_ACQUAINTANCE", "OTHER"), ("BOUQUET", "VASE_ARRANGEMENT", "OTHER")),
}

PRODUCT_TOPICS = {
    "BOUQUET": ("사진에서 보이는 색감", "꽃다발 앞면과 뒷면의 배치", "안고 이동할 때의 크기"),
    "FLOWER_BASKET": ("바구니 손잡이와 무게", "바구니의 빈 공간", "놓았을 때 보이는 꽃 높이"),
    "VASE_ARRANGEMENT": ("화병과 줄기의 비율", "진열 공간의 조명", "물을 갈기 쉬운 정도"),
    "POTTED_PLANT": ("잎이 상한 곳이 있는지", "화분과 받침의 크기", "실내에 둘 때의 관리 안내"),
    "WREATH": ("멀리서 본 전체 배치", "리본 문구의 가독성", "행사 장소에 놓였을 때의 크기"),
    "OTHER": ("제품의 마감", "상품을 놓을 자리와 크기", "받아 본 구성과 고른 구성의 차이"),
}

FULFILLMENT_TOPICS = {
    "PICKUP": ("매장에서 상품을 기다린 시간", "받아 들고 이동할 때의 포장", "수령할 때 제공된 안내"),
    "DELIVERY": ("도착 시 상품 상태", "도착 시간 안내", "배송 중 포장의 고정 상태"),
}

GENERAL_TOPICS = ("예산과 구성의 균형", "상담에서 받은 추천", "받는 사람이 처음 보았을 때의 반응")
CUSTOM_TOPICS = ("요청한 색상 조합 반영", "제작 중 대체 소재 안내", "요청한 형태의 구현")

TOPIC_KEYWORDS = {
    "사진에서 보이는 색감": ("색감이 예뻐요", "꽃 조합이 예뻐요"),
    "꽃다발 앞면과 뒷면의 배치": ("꽃 조합이 예뻐요", "디자인이 감각적이에요"),
    "바구니의 빈 공간": ("꽃 조합이 예뻐요",),
    "놓았을 때 보이는 꽃 높이": ("디자인이 감각적이에요",),
    "화병과 줄기의 비율": ("디자인이 감각적이에요",),
    "잎이 상한 곳이 있는지": ("꽃 상태가 좋아요",),
    "멀리서 본 전체 배치": ("꽃 조합이 예뻐요", "디자인이 감각적이에요"),
    "받아 본 구성과 고른 구성의 차이": ("요청한 스타일과 잘 맞아요",),
    "매장에서 상품을 기다린 시간": ("제작이 빨라요",),
    "받아 들고 이동할 때의 포장": ("포장이 정성스러워요",),
    "도착 시 상품 상태": ("꽃 상태가 좋아요", "상품을 안전하게 전달해요"),
    "도착 시간 안내": ("배송이 정확해요",),
    "배송 중 포장의 고정 상태": ("포장이 정성스러워요", "상품을 안전하게 전달해요"),
    "예산과 구성의 균형": ("가격이 합리적이에요", "가격 대비 풍성해요"),
    "상담에서 받은 추천": ("추천을 잘해줘요", "상담이 자세해요"),
    "요청한 색상 조합 반영": ("원하는 대로 제작해줘요", "요청한 스타일과 잘 맞아요"),
    "제작 중 대체 소재 안내": ("상담이 자세해요",),
    "요청한 형태의 구현": ("원하는 대로 제작해줘요", "요청한 스타일과 잘 맞아요"),
}
DELIVERY_KEYWORDS = frozenset({"배송이 정확해요", "상품을 안전하게 전달해요"})
CUSTOM_KEYWORDS = frozenset({"원하는 대로 제작해줘요", "요청한 스타일과 잘 맞아요", "제작이 빨라요"})


def assign_keywords(assignment, allowed_keywords):
    rating = assignment["rating"]
    if rating <= 2:
        return []

    context = assignment["visitContext"]
    candidates = [tag for tag in TOPIC_KEYWORDS.get(assignment["experience"], ()) if tag in allowed_keywords]
    if context["fulfillmentMethod"] != "DELIVERY":
        candidates = [tag for tag in candidates if tag not in DELIVERY_KEYWORDS]
    if not context["customMade"]:
        candidates = [tag for tag in candidates if tag not in CUSTOM_KEYWORDS]
    if not candidates:
        return []

    count = random.randint(0, 1) if rating == 3 else random.randint(1, min(2, len(candidates)))
    return random.sample(candidates, count)


def assign_batch(size, allowed_keywords):
    """Return the numbered metadata used to ask Codex for review bodies."""
    if type(size) is not int or size not in BATCH_SIZES:
        raise ValueError("Batch size must be 50 or 100")
    assignments = _assign_batch(size)
    for assignment in assignments:
        assignment["keywords"] = assign_keywords(assignment, allowed_keywords)
    return assignments


def _assign_batch(size):
    assignments = []
    used_subjects = set()
    while len(assignments) < size:
        purpose = random.choice(tuple(PURCHASE_SCENARIOS))
        recipients, products = PURCHASE_SCENARIOS[purpose]
        product = random.choice(products)
        fulfillment = random.choice(tuple(FULFILLMENT_TOPICS))
        context = {
            "purpose": purpose,
            "recipient": random.choice(recipients),
            "productType": product,
            "orderMethod": random.choice(("WALK_IN", "RESERVATION")),
            "fulfillmentMethod": fulfillment,
            "customMade": random.choice((False, True)),
        }
        topics = GENERAL_TOPICS + PRODUCT_TOPICS[product] + FULFILLMENT_TOPICS[fulfillment]
        if context["customMade"]:
            topics += CUSTOM_TOPICS
        experience = random.choice(topics)
        subject = (tuple(context.values()), experience)
        if subject in used_subjects:
            continue
        used_subjects.add(subject)
        assignments.append({
            "sequence": len(assignments) + 1,
            "rating": random.randint(1, 5),
            "visitContext": context,
            "experience": experience,
        })
    return assignments


@dataclass(frozen=True)
class BatchLease:
    batch_id: int
    attempt: int
    assignments: list[dict]


class ReviewQueue:
    def __init__(self, path, rules):
        self.path = path
        self.rules = rules
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS queue_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    rules_version TEXT NOT NULL
                )
            """)
            db.execute("INSERT OR IGNORE INTO queue_settings VALUES (1, ?)", (rules.version,))
            stored_version = db.execute("SELECT rules_version FROM queue_settings").fetchone()[0]
            if stored_version not in (rules.version, rules.legacy_version):
                raise ValueError("Queue was initialized with a different version of the writing rules")
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_batches (
                    batch_id INTEGER PRIMARY KEY,
                    batch_size INTEGER NOT NULL,
                    assignments TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    lease_until REAL NOT NULL,
                    candidates TEXT,
                    source_thread_id TEXT
                )
            """)
            columns = {column[1] for column in db.execute("PRAGMA table_info(review_batches)")}
            if "source_thread_id" not in columns:
                db.execute("ALTER TABLE review_batches ADD COLUMN source_thread_id TEXT")
            if stored_version == rules.legacy_version:
                active = db.execute("""
                    SELECT 1 FROM review_batches
                    WHERE candidates IS NULL AND lease_until > ? LIMIT 1
                """, (time.time(),)).fetchone()
                if active:
                    raise ValueError("Stop existing writers and release active batches before upgrading the queue")
                db.execute("UPDATE queue_settings SET rules_version = ? WHERE singleton = 1", (rules.version,))
            db.execute("""
                CREATE INDEX IF NOT EXISTS review_batches_available
                ON review_batches (batch_size, lease_until, batch_id) WHERE candidates IS NULL
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS review_token_usage (
                    batch_id INTEGER NOT NULL REFERENCES review_batches (batch_id),
                    attempt INTEGER NOT NULL,
                    started_at REAL NOT NULL,
                    recorded_at REAL,
                    input_tokens INTEGER,
                    cached_input_tokens INTEGER,
                    output_tokens INTEGER,
                    reasoning_output_tokens INTEGER,
                    PRIMARY KEY (batch_id, attempt)
                ) WITHOUT ROWID
            """)

    def claim(self, batch_size, *, lease_seconds=600, after_batch_id=0):
        """Get an expired or released batch first, creating one when necessary."""
        if type(batch_size) is not int or batch_size not in BATCH_SIZES:
            raise ValueError("Batch size must be 50 or 100")
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("Lease duration must be positive and finite")

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            pending = db.execute("""
                SELECT batch_id, attempt, assignments FROM review_batches
                WHERE batch_size = ? AND candidates IS NULL AND lease_until <= ? AND batch_id > ?
                ORDER BY lease_until, batch_id LIMIT 1
            """, (batch_size, now, after_batch_id)).fetchone()
            if pending is not None:
                batch_id, previous_attempt, assignment_data = pending
                attempt = previous_attempt + 1
                assignments = json.loads(assignment_data)
                for assignment in assignments:
                    if "keywords" not in assignment:
                        assignment["keywords"] = assign_keywords(assignment, self.rules.keywords)
                db.execute("""
                    UPDATE review_batches SET attempt = ?, lease_until = ?, assignments = ? WHERE batch_id = ?
                """, (attempt, now + lease_seconds, self._encode(assignments), batch_id))
            else:
                assignments = assign_batch(batch_size, self.rules.keywords)
                attempt = 1
                row = db.execute("""
                    INSERT INTO review_batches (batch_size, assignments, attempt, lease_until)
                    VALUES (?, ?, ?, ?)
                """, (batch_size, self._encode(assignments), attempt, time.time() + lease_seconds))
                batch_id = row.lastrowid

            db.execute("INSERT INTO review_token_usage (batch_id, attempt, started_at) VALUES (?, ?, ?)",
                       (batch_id, attempt, now))
            return BatchLease(batch_id, attempt, assignments)

    def record_usage(self, lease, usage):
        # A rejected or superseded attempt can still consume tokens.
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE review_token_usage
                SET recorded_at = ?, input_tokens = ?, cached_input_tokens = ?,
                    output_tokens = ?, reasoning_output_tokens = ?
                WHERE batch_id = ? AND attempt = ? AND recorded_at IS NULL
            """, (time.time(), usage["input_tokens"], usage["cached_input_tokens"],
                  usage["output_tokens"], usage["reasoning_output_tokens"], lease.batch_id, lease.attempt))

    def complete(self, lease, raw_response, *, source_thread_id=None):
        """Validate against the stored assignment and commit only the active attempt."""
        with closing(self._connect()) as db:
            stored = db.execute("""
                SELECT assignments FROM review_batches
                WHERE batch_id = ? AND attempt = ? AND candidates IS NULL AND lease_until > ?
            """, (lease.batch_id, lease.attempt, time.time())).fetchone()
            if stored is None:
                return False
            candidates = self.rules.validate_response(json.loads(stored[0]), raw_response)
            return self._finish_attempt(db, lease, self._encode(candidates), source_thread_id)

    def release(self, lease):
        """Make a failed attempt immediately assignable again."""
        with closing(self._connect()) as db:
            return self._finish_attempt(db, lease, None, None)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=30)

    @staticmethod
    def _encode(data):
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _finish_attempt(db, lease, candidates, source_thread_id):
        with db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute("""
                UPDATE review_batches SET candidates = ?, source_thread_id = ?, lease_until = 0
                WHERE batch_id = ? AND attempt = ? AND candidates IS NULL AND lease_until > ?
            """, (candidates, source_thread_id, lease.batch_id, lease.attempt, time.time()))
            return result.rowcount == 1


def main():
    parser = argparse.ArgumentParser(description="Print a batch of numbered review assignments.")
    parser.add_argument("--batch-size", type=int, choices=BATCH_SIZES, default=50)
    args = parser.parse_args()
    assignments = assign_batch(args.batch_size, load_rules().keywords)
    print(json.dumps({"assignments": assignments}, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
