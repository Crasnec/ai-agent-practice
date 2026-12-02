"""OFFLINE deterministic extractive reader (not a language model).

It answers only when a retrieved chunk contains an explicit ``key: value`` statement whose key
is named in the question and every content word of the question appears in that chunk.
Otherwise it abstains. The same rules run for every chunking strategy, so differences in
answer accuracy come from what the chunks preserve (row/header links, chart labels, line
breaks, OCR text), not from the reader. It cannot add, compare or infer values, and it is not
a measure of LLM answer quality (that needs an approved LIVE run).
"""
import re

# Question words only; content words (e.g. colour, phone, manager) must be found in the chunk.
STOPWORDS = {
    "what", "which", "who", "whom", "how", "many", "much", "is", "are", "was", "the", "a", "an", "of", "in", "on",
    "for", "to", "does", "do", "quantity", "number", "value", "s",
    "무엇", "무엇인가", "얼마", "얼마인가", "몇", "건수", "수량", "값", "어떤", "인가", "는가", "나요",
}
PARTICLES = ("에서는", "에서", "으로", "에게", "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도")
SEGMENT = re.compile(r"\s*\|\s*|\n|(?<=[^\d\s])\.\s+|;\s*")
PAIR = re.compile(r"^\s*([^:]{1,60}?)\s*:\s*(.+?)\s*$")


def _squash(text):
    return re.sub(r"\s+", "", text.casefold())


def tokens(text):
    out = []
    for token in re.findall(r"[^\W_]+", text.casefold()):
        for particle in PARTICLES:
            if len(token) > len(particle) and token.endswith(particle) and not token.isascii():
                token = token[: -len(particle)]
                break
        out.append(token)
    return out


def pairs(content):
    found = []
    for segment in SEGMENT.split(content):
        match = PAIR.match(segment)
        if match:
            key = re.sub(r"^[\W_]+", "", match[1]).strip()
            value = re.split(r",\s+", match[2])[0].strip().rstrip(".")
            number_note = re.fullmatch(r"(-?\d[\d,.]*\s*[^\s(]*)\s+\(.*\)", value)
            if number_note:  # "2건 (중복 보고)" -> "2건"; text values keep their parentheses
                value = number_note[1]
            if key and value:
                found.append((key, value))
    return found


def _key_in_question(key, question_tokens, question_squashed):
    key_tokens = tokens(key)
    if not key_tokens:
        return False
    if len(_squash(key)) <= 2:  # short codes (A, B, W2): exact token match only
        return all(token in question_tokens for token in key_tokens)
    return _squash(re.sub(r"[\W_]+", "", key)) in question_squashed or all(t in question_tokens for t in key_tokens)


def read(question, hit):
    """Return the answer string from one hit, or None."""
    question_tokens = tokens(question)
    squashed = _squash(question)
    content = hit.get("content", "")
    chunk = _squash(content)
    content_words = [t for t in question_tokens if t not in STOPWORDS]
    if not content_words or any(token not in chunk for token in content_words):
        return None
    candidates = pairs(content)
    if hit.get("content_type") == "table_row" and candidates:
        # The title has no colon, so pairs[0] is the row's first (entity) column; it must be asked for.
        body = candidates
        _, entity = body[0]
        if not _key_in_question(entity, question_tokens, squashed):
            return None
        fields = [(k, v) for k, v in body[1:] if _key_in_question(k, question_tokens, squashed)]
        if not fields and len(body) == 2:
            fields = body[1:]
        return fields[-1][1] if fields else None
    matched = [(k, v) for k, v in candidates if _key_in_question(k, question_tokens, squashed)]
    if not matched:
        return None
    # The asked-for field is usually named last ("corrective action due date", "보고서 미완료 건수");
    # prefer the key that ends latest in the question, then the longer key.
    def position(key):
        compact = _squash(re.sub(r"[\W_]+", "", key))
        found = squashed.rfind(compact)
        if found < 0:
            found = max((squashed.rfind(t) for t in tokens(key)), default=-1)
        return found + len(compact), len(compact)
    return max(matched, key=lambda kv: position(kv[0]))[1]


def answer(question, hits):
    """Scan hits in rank order; the first readable hit gives the answer and the citation."""
    for rank, hit in enumerate(hits, 1):
        value = read(question, hit)
        if value is not None:
            return value, hit, rank
    return None, None, None


def matches(predicted, expected):
    """Same rule as evaluate.py: case-insensitive, whitespace runs collapsed, otherwise exact.
    OCR spacing errors such as "S T O P" therefore count as wrong."""
    if predicted is None:
        return False
    return " ".join(predicted.casefold().split()) == " ".join(expected.casefold().split())
