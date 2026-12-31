"""Keyword search over the policy sections (BM25, the classic search-engine formula).

Try it: python -m opsledger.search "how long does a refund take"
"""
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass

from opsledger.db import ROOT

K1, B = 1.5, 0.75  # usual BM25 values: weight of repeated words, and of section length
STOP_WORDS = frozenset(
    ["a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "get", "has", "have", "how",
     "i", "if", "in", "is", "it", "its", "me", "my", "not", "of", "on", "or", "that", "the", "their", "this", "to",
     "was", "what", "when", "which", "will", "with", "you", "your"])

# Everyday words of customers, and the words that the policies use for them
SYNONYMS = {"broken": "defective", "damaged": "defective", "faulty": "defective", "cracked": "defective",
            "shipped": "transit dispatch", "sent": "transit dispatch", "arrive": "delivered", "arrived": "delivered",
            "money": "refund", "back": "refund", "approves": "supervisor", "swap": "exchange", "package": "parcel"}


@dataclass(frozen=True)
class Section:
    id: str
    document: str
    heading: str
    text: str
    effective: str
    internal: bool

    def for_customer(self) -> dict[str, str]:
        return {"id": self.id, "document": self.document, "section": self.heading,
                "effective": self.effective, "text": self.text}


def load_sections() -> dict[str, Section]:
    sections: dict[str, Section] = {}
    for path in sorted((ROOT / "policies").glob("*.md")):
        _, header, body = path.read_text(encoding="utf-8").split("---\n", 2)
        info = dict(line.split(": ", 1) for line in header.strip().splitlines())
        for sid, heading, text in re.findall(r"^## (\S+) (.+)\n(.+(?:\n(?!## ).*)*)", body, re.M):
            sections[sid] = Section(sid, info["title"], heading, text.strip(), info["effective"],
                                    info.get("audience") == "internal")
    return sections


def words(text: str) -> list[str]:
    """Lower-case words, with simple endings removed so that 'refunds' finds 'refunded'."""
    found = re.findall(r"[a-z0-9]+", text.lower())
    return [re.sub(r"(?<=[a-z]{3})(ing|ed|es|e|s)$", "", w) for w in found if w not in STOP_WORDS]


SECTIONS = load_sections()
# Internal sections are left out of the index, so the AI cannot find or repeat them.
_INDEX = {s.id: Counter(words(f"{s.document} {s.heading} {s.heading} {s.text}"))
          for s in SECTIONS.values() if not s.internal}
_AVERAGE = sum(sum(c.values()) for c in _INDEX.values()) / len(_INDEX)
_FOUND_IN = Counter(word for counts in _INDEX.values() for word in counts)


def search(query: str, limit: int = 5) -> list[tuple[Section, float]]:
    """Best sections first, as (section, score). Empty when no word matches."""
    extra = " ".join(SYNONYMS.get(w, "") for w in re.findall(r"[a-z]+", query.lower()))
    wanted = set(words(f"{query} {extra}"))
    scores: dict[str, float] = {}
    for sid, counts in _INDEX.items():
        length = sum(counts.values()) / _AVERAGE
        score = 0.0
        for word in wanted:
            n = counts[word]
            if n:
                rarity = math.log(1 + (len(_INDEX) - _FOUND_IN[word] + 0.5) / (_FOUND_IN[word] + 0.5))
                score += rarity * n * (K1 + 1) / (n + K1 * (1 - B + B * length))
        if score:
            matched = sum(word in counts for word in wanted) / len(wanted)
            scores[sid] = score * (0.5 + matched)  # prefer sections that match more of the question
    best = sorted(scores, key=lambda sid: scores[sid], reverse=True)[:limit]
    return [(SECTIONS[sid], round(scores[sid], 2)) for sid in best]


if __name__ == "__main__":
    for section, score in search(" ".join(sys.argv[1:])):
        print(f"{score:6.2f}  {section.id}  {section.document}: {section.heading}\n        {section.text}")
