"""The levels rules count at, and overlapping tags.

1. A rule's level is raised to the lowest level a sentence with that rule can have, worked out
   from the rule's filter: a sentence is only tagged with a rule if it passes the rule's
   filter, so a filter that needs 怎么样 (HSK 2) means every sentence with the rule is at least
   HSK 2, even if AllSet puts the rule at HSK 1. Never lowered.
     any_word / any_of: the easiest alternative.  all_in_order / all_of: the hardest part.
     after_number with words: the easiest word.  Other tests (any_text, repeat, ends_with): no
     information. Words that aren't in the word list, or have no level, are skipped (a sentence
     with such a word is dropped anyway); a test with only such words says nothing.

2. rule_overlaps.json (hand-edited) lists pairs of a specific rule and a general rule that gets
   tagged with it:
     "redundant": the general tag is right but says nothing more; on a sentence with both, it
                  doesn't count for the level or for units (the tag stays).
     "wrong":     the general tag is a mistake on sentences with the specific rule; it is
                  removed from them (everywhere: levels, units, reports).
"""
from .common import SCRIPT_DIR, load_json

RULE_OVERLAPS_FILE = SCRIPT_DIR / "rule_overlaps.json"


def load_overlaps():
    """[(specific, general, kind)] from rule_overlaps.json."""
    data = load_json(RULE_OVERLAPS_FILE, {})
    out = []
    for p in data.get("pairs", []) if isinstance(data, dict) else []:
        if isinstance(p, dict) and p.get("specific") and p.get("general") and p.get("kind") in ("redundant", "wrong"):
            out.append((p["specific"], p["general"], p["kind"]))
    return out


def apply_overlaps(tags, counting):
    """Tags with the overlap pairs applied: "wrong" pairs always, "redundant" pairs only when
    counting (levels, units)."""
    pairs = [(s, g) for s, g, kind in load_overlaps() if counting or kind == "wrong"]
    if not pairs:
        return tags
    out = {}
    for sid, rids in tags.items():
        drop = {g for s, g in pairs if s in rids and g in rids}
        out[sid] = rids - drop if drop else rids
    return out


def _word_levels(db):
    from .models import VocabEntry
    from .text import Vocab
    entries = [{"id": e.id, "word": e.word, "level": e.level, "pinyin": e.pinyin, "numeric": e.numeric,
                "meanings": e.meanings or []} for e in db.query(VocabEntry)]
    return Vocab(entries) if entries else None


def _word_min(vocab, w):
    """The lowest level of a filter word (a run of up to 4 words: the hardest of its words)."""
    from .text import segment
    lv = vocab.min_level(w)
    if lv is not None:
        return lv if lv < 99 else None
    pieces = segment(w, vocab) or []
    levels = [vocab.min_level(p.text) for p in pieces if p.kind == "word"]
    levels = [x for x in levels if x is not None and x < 99]
    return max(levels) if levels else None


def filter_min_level(spec, vocab):
    """The lowest level a sentence passing this test can have (None = the test doesn't say)."""
    if not isinstance(spec, dict):
        return None
    t = spec.get("type")
    if t in ("any_word", "after_number") and spec.get("words"):
        # a word that isn't on the list can't make a sentence easier (such sentences are dropped)
        levels = [x for x in (_word_min(vocab, w) for w in spec["words"]) if x is not None]
        return min(levels) if levels else None
    if t == "all_in_order":
        levels = [x for x in (_word_min(vocab, w) for w in spec["parts"]) if x is not None]
        return max(levels) if levels else None
    if t == "all_of":
        levels = [x for x in (filter_min_level(s, vocab) for s in spec.get("tests") or []) if x is not None]
        return max(levels) if levels else None
    if t == "any_of":
        levels = [filter_min_level(s, vocab) for s in spec.get("tests") or []]
        return None if None in levels or not levels else min(levels)
    return None


def effective_rule_levels(db):
    """({rule id: level it counts at}, [(rule id, AllSet level, raised level)])."""
    from .models import Rule, RuleFilter
    vocab = _word_levels(db)
    filters = {f.rule_id: f for f in db.query(RuleFilter)}
    levels, raised = {}, []
    for r in db.query(Rule):
        lv = r.hsk_level
        f = filters.get(r.id)
        if vocab is not None and f is not None and f.kind == "test" and f.test \
                and f.status in ("passed", "hand", "too_loose"):
            m = filter_min_level(f.test, vocab)
            if m is not None and lv is not None and m > lv:
                raised.append((r.id, lv, m))
                lv = m
        levels[r.id] = lv
    return levels, raised
