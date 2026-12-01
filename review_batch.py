"""Build Codex batch prompts and match accepted responses to their assignments."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parent
BATCH_SIZES = (50, 100)

# The previous production prompt is part of the stored queue fingerprint.
LEGACY_WRITER_INSTRUCTIONS = """# 리뷰 묶음 작성

입력에 포함된 `AGENTS.md`의 필드별 작성 규칙과 번호가 붙은 키워드 목록을 사용한다. 각 배정에는 `sequence`, `rating`, `visitContext`, `experience`가 들어 있다.

- 각 `sequence`의 구매 상황과 평점에 맞춰 고객의 경험을 일상적인 한국어로 직접 쓴다. `experience`는 본문에 담을 관찰이나 평가 이유다. 같은 묶음에서도 문장 길이와 말투를 자연스럽게 바꾼다.
- 배정마다 정확히 한 건을 반환한다. `sequence`를 그대로 복사하고, 직접 쓴 본문은 `content`에 넣는다. `keywordNumbers`에는 실제 경험에 해당하는 번호를 중복 없이 넣는다. 해당하는 키워드가 없으면 빈 배열을 사용한다.
- 최종 응답은 `reviews` 배열만 가진 객체로 작성한다. 배열의 각 항목에는 `sequence`, `content`, `keywordNumbers`만 넣는다. 본문과 키워드는 이 응답에서 직접 작성한다."""


def _table_rows(section):
    rows = [line.split("|")[1:-1] for line in section.splitlines() if line.startswith("|")]
    if len(rows) < 3:
        raise ValueError("Expected a populated table in AGENTS.md")
    return [[cell.strip() for cell in row] for row in rows[2:]]


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Response contains a repeated object field")
    return result


@dataclass(frozen=True)
class ReviewRules:
    instructions: str
    keywords: tuple[str, ...]
    context_values: dict[str, tuple[str, ...]]
    version: str
    legacy_version: str

    def build_prompt(self, assignments):
        ordered = self._ordered_assignments(assignments)
        topics = tuple(dict.fromkeys(row["experience"] for row in ordered))
        codes = {**self.context_values, "experience": topics, "keywords": self.keywords}
        context_fields = tuple(self.context_values)
        items = [
            [row["rating"],
             *(codes[field].index(row["visitContext"][field]) for field in context_fields),
             int(row["visitContext"]["customMade"]), topics.index(row["experience"]),
             [self.keywords.index(tag) for tag in row["keywords"]]]
            for row in ordered
        ]
        payload = {"fields": ("rating", *context_fields, "customMade", "experience", "keywords"),
                   "codes": codes, "items": items}
        assignment_data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return f"{self.instructions}\n\n## 배정된 구매 상황\n{assignment_data}"

    def output_schema(self):
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["reviews"],
            "properties": {"reviews": {"type": "array", "items": {"type": "string"}}},
        }

    def validate_response(self, assignments, raw_response):
        """Return rows in assignment order, preserving the model's text verbatim."""
        ordered = self._ordered_assignments(assignments)
        response = json.loads(raw_response, object_pairs_hook=_unique_object)
        if not isinstance(response, dict) or response.keys() != {"reviews"}:
            raise ValueError("Response must contain only the reviews array")
        bodies = response["reviews"]
        if not isinstance(bodies, list):
            raise ValueError("The reviews field must be an array of review bodies")
        if len(bodies) != len(ordered):
            raise ValueError(f"Expected {len(ordered)} review bodies, received {len(bodies)}")

        reviewed = []
        for assignment, content in zip(ordered, bodies, strict=True):
            sequence = assignment["sequence"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError(f"Review {sequence} must have non-empty text")
            reviewed.append({
                "sequence": sequence,
                "rating": assignment["rating"],
                "keywords": list(assignment["keywords"]),
                "content": content,
                "visitContext": dict(assignment["visitContext"]),
            })
        return reviewed

    def _ordered_assignments(self, assignments):
        if len(assignments) not in BATCH_SIZES:
            raise ValueError("A batch must contain 50 or 100 assignments")
        indexed = {}
        for item in assignments:
            if not isinstance(item, dict) or item.keys() != {"sequence", "rating", "visitContext", "experience", "keywords"}:
                raise ValueError("Each assignment must contain sequence, rating, visitContext, experience and keywords")
            sequence = item["sequence"]
            if type(sequence) is not int or not 1 <= sequence <= len(assignments) or sequence in indexed:
                raise ValueError(f"Invalid or repeated assignment sequence: {sequence!r}")
            if type(item["rating"]) is not int or not 1 <= item["rating"] <= 5:
                raise ValueError(f"Assignment {sequence} must have an integer rating between 1 and 5")
            if not isinstance(item["experience"], str) or not item["experience"].strip():
                raise ValueError(f"Assignment {sequence} must have an experience topic")
            context = item["visitContext"]
            if not isinstance(context, dict) or context.keys() != self.context_values.keys() | {"customMade"}:
                raise ValueError(f"Assignment {sequence} must have all six visitContext fields")
            for field, values in self.context_values.items():
                if context[field] not in values:
                    raise ValueError(f"Assignment {sequence} has an invalid visitContext.{field}")
            if type(context["customMade"]) is not bool:
                raise ValueError(f"Assignment {sequence} must have a boolean customMade")
            tags = item["keywords"]
            if not isinstance(tags, list) or any(tag not in self.keywords for tag in tags):
                raise ValueError(f"Assignment {sequence} contains an invalid keyword")
            if len(tags) != len(set(tags)):
                raise ValueError(f"Assignment {sequence} contains a repeated keyword")
            indexed[sequence] = item
        return [indexed[sequence] for sequence in range(1, len(assignments) + 1)]


def load_rules():
    source = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    skill = ROOT / "skills" / "review-batch-writer" / "SKILL.md"
    skill_body = skill.read_text(encoding="utf-8").split("---", 2)[2]
    # Only the body-writing directions belong in the isolated writer prompt and queue fingerprint.
    writing_instructions = skill_body.partition("\n## 작업 실행\n")[0].strip()
    field_rules = source.split("## 필드별 작성 규칙\n", 1)[1].strip()
    sections = {}
    for block in re.split(r"^#{3,4} ", field_rules, flags=re.MULTILINE)[1:]:
        heading, _, section = block.partition("\n")
        field = re.search(r"`(\w+)`$", heading)
        sections[field.group(1) if field else heading] = section

    tags = tuple(
        tag.strip() for _, category in _table_rows(sections["keywords"]) for tag in category.split(",")
    )
    if not all(tags) or len(set(tags)) != len(tags):
        raise ValueError("Keyword tags in AGENTS.md must be non-empty and distinct")
    choices = {
        field: tuple(row[1].strip("`") for row in _table_rows(sections[field]))
        for field in ("purpose", "recipient", "productType")
    }
    order_rules = {key.strip("`"): rule for key, rule in _table_rows(sections["주문·수령 방식"])}
    for field in ("orderMethod", "fulfillmentMethod"):
        choices[field] = tuple(re.findall(r"`([A-Z_]+)`", order_rules[field]))
        if not choices[field]:
            raise ValueError(f"No allowed visitContext.{field} values in AGENTS.md")
    version = hashlib.sha256(f"{writing_instructions}\n\n{field_rules}".encode("utf-8")).hexdigest()
    legacy_version = hashlib.sha256(f"{LEGACY_WRITER_INSTRUCTIONS}\n\n{field_rules}".encode("utf-8")).hexdigest()
    instructions = f"{writing_instructions}\n\n## 본문 작성 규칙\n{sections['content'].strip()}"
    return ReviewRules(instructions, tags, choices, version, legacy_version)
