"""The fixed set of filter test types: "could this sentence possibly use this rule?".

A test only rules sentences OUT. Letting a sentence through costs a few tokens; ruling out
a sentence that uses the rule can't be undone, so tests are meant to be loose.
Pure code, so it can be tested on its own.
"""
from .common import has_cjk, is_cjk, is_punct
from .text import NUMBER_WORDS, SentView

# Shown to the AI that writes the tests.
TEST_TYPES_DOC = """\
- {"type": "any_word", "words": ["已经"]}
    The sentence contains any of these words as a whole word (on word boundaries: 怎么
    does not match inside 怎么样; 有点 and 有点儿 count as the same). A "word" may be a
    run of up to 4 dictionary words, e.g. "有一点".
- {"type": "all_in_order", "parts": ["越", "越"]}
    The sentence contains all these words, in this order (a word can repeat), with
    anything in between: ["虽然", "但是"], ["一", "就"], ["是", "的"].
- {"type": "any_text", "texts": ["们"]}
    The characters appear anywhere, even inside a longer word. Use this only when the
    point is part of a word (们 in 我们, 子 in 桌子); otherwise use any_word.
- {"type": "repeat", "shape": "AA"}
    A repeated character shape anywhere: "AA" (看看, 好好), "AABB" (高高兴兴),
    "ABAB" (休息休息), and with a middle word, which must be given:
    {"type": "repeat", "shape": "AXA", "middle": ["一", "了", "不", "没"]} (看一看, 去不去),
    "AXAB" (喜不喜欢), "ABXAB" (喜欢不喜欢).
- {"type": "after_number", "words": ["个", "本"]}
    A word right after a number (三, 二十, 两, 几, 多少 …). Leave out "words" to allow any
    word after a number (e.g. for "Number + Measure word + Noun").
- {"type": "ends_with", "marks": ["？", "?"]}
    The sentence ends with one of these punctuation marks.
- {"type": "all_of", "tests": [ … ]} / {"type": "any_of", "tests": [ … ]}
    Combine tests: all must pass / at least one must pass.
"""

SHAPES = {"AA": False, "AABB": False, "ABAB": False, "AXA": True, "AXAB": True, "ABXAB": True}
TYPES = {"any_word", "all_in_order", "any_text", "repeat", "after_number", "ends_with", "all_of", "any_of"}


def _word_list(x, field, problems, where):
    if not isinstance(x, list) or not x:
        problems.append(f'{where}: "{field}" must be a non-empty list')
        return
    for w in x:
        if not isinstance(w, str) or not w.strip():
            problems.append(f'{where}: "{field}" has an empty or non-text item')
        elif not has_cjk(w):
            problems.append(f'{where}: "{w}" in "{field}" has no Chinese')
        elif any(not (is_cjk(c) or c.isdigit()) for c in w):
            problems.append(f'{where}: "{w}" in "{field}" must be Chinese characters (and digits) only')


def check_spec(spec, where="test") -> list[str]:
    """Problems with the shape of a test (empty list = well formed)."""
    problems = []
    if not isinstance(spec, dict):
        return [f"{where}: must be a JSON object"]
    t = spec.get("type")
    if t not in TYPES:
        return [f'{where}: unknown type {t!r}; use one of {sorted(TYPES)}']
    if t == "any_word":
        _word_list(spec.get("words"), "words", problems, where)
    elif t == "all_in_order":
        _word_list(spec.get("parts"), "parts", problems, where)
    elif t == "any_text":
        _word_list(spec.get("texts"), "texts", problems, where)
    elif t == "repeat":
        shape = spec.get("shape")
        if shape not in SHAPES:
            problems.append(f'{where}: shape must be one of {list(SHAPES)}')
        elif SHAPES[shape]:
            _word_list(spec.get("middle"), "middle", problems, where)
    elif t == "after_number":
        if spec.get("words") is not None:
            _word_list(spec.get("words"), "words", problems, where)
    elif t == "ends_with":
        marks = spec.get("marks")
        if not isinstance(marks, list) or not marks or not all(
                isinstance(m, str) and m and all(is_punct(c) for c in m) for m in marks):
            problems.append(f'{where}: "marks" must be a list of punctuation marks')
    else:  # all_of / any_of
        tests = spec.get("tests")
        if not isinstance(tests, list) or not tests:
            problems.append(f'{where}: "tests" must be a non-empty list')
        else:
            for i, sub in enumerate(tests):
                problems.extend(check_spec(sub, f"{where}.tests[{i}]"))
    return problems


def passes(spec: dict, s: SentView) -> bool:
    t = spec["type"]
    if t == "any_word":
        return any(s.has_word(w) for w in spec["words"])
    if t == "all_in_order":
        return s.find_in_order(spec["parts"])
    if t == "any_text":
        return any(w in s.hanzi for w in spec["texts"])
    if t == "repeat":
        return _has_shape(s.hanzi, spec["shape"], spec.get("middle") or [])
    if t == "after_number":
        words = set(spec.get("words") or [])
        for (text, kind), (nxt, nkind) in zip(s.pieces, s.pieces[1:]):
            if (kind == "number" or text in NUMBER_WORDS) and nkind in ("word", "name", "unknown"):
                if not words or nxt in words or any(nxt.startswith(w) for w in words):
                    return True
        return False
    if t == "ends_with":
        tail = s.hanzi.rstrip(" \t\n\"'”’」』）)")
        return any(tail.endswith(m) for m in spec["marks"])
    if t == "all_of":
        return all(passes(sub, s) for sub in spec["tests"])
    if t == "any_of":
        return any(passes(sub, s) for sub in spec["tests"])
    return True


def _has_shape(text, shape, middles):
    c = [ch for ch in text if not ch.isspace()]
    n = len(c)
    for i in range(n):
        if not is_cjk(c[i]):
            continue
        if shape == "AA" and i + 1 < n and c[i] == c[i + 1]:
            return True
        if shape == "AABB" and i + 3 < n and c[i] == c[i + 1] and c[i + 2] == c[i + 3] \
                and c[i] != c[i + 2] and is_cjk(c[i + 2]):
            return True
        if shape == "ABAB" and i + 3 < n and c[i] != c[i + 1] and c[i:i + 2] == c[i + 2:i + 4] \
                and is_cjk(c[i + 1]):
            return True
        for mid in middles:
            m = len(mid)
            if "".join(c[i + 1:i + 1 + m]) != mid:
                continue
            if shape in ("AXA", "AXAB") and i + 1 + m < n and c[i + 1 + m] == c[i]:
                return True
        if shape == "ABXAB":
            for mid in middles:
                m = len(mid)
                if i + 4 + m <= n and "".join(c[i + 2:i + 2 + m]) == mid \
                        and c[i:i + 2] == c[i + 2 + m:i + 4 + m]:
                    return True
    return False


def test_words(spec) -> set[str] | None:
    """The Chinese a word-only test matches on, or None if it isn't word-only
    (only any_word / all_in_order tests can become skip-the-AI shortcuts)."""
    if not isinstance(spec, dict):
        return None
    if spec.get("type") == "any_word":
        return set(spec["words"])
    if spec.get("type") == "all_in_order":
        return set(spec["parts"])
    return None


def all_words(spec) -> set[str]:
    """Every piece of Chinese anywhere in a test (for the overlap check between rules)."""
    out = set()
    if not isinstance(spec, dict):
        return out
    for field in ("words", "parts", "texts", "middle"):
        for w in spec.get(field) or []:
            if isinstance(w, str):
                out.add(w)
    for sub in spec.get("tests") or []:
        out |= all_words(sub)
    return out
