"""The levels rules count at, and overlapping tags.

1. A rule's level is raised to the lowest level a sentence with that rule can have, worked out
   from the rule's filter: a sentence is only tagged with a rule if it passes the rule's
   filter, so a filter that needs 怎么样 (HSK 2) means every sentence with the rule is at least
   HSK 2, even if AllSet puts the rule at HSK 1. Never lowered.
     any_word / any_of: the easiest alternative.  all_in_order / all_of: the hardest part.
     after_number with words: the easiest word.  Other tests (any_text, repeat, ends_with): no
     information. Words that aren't in the word list, or have no level, are skipped (a sentence
     with such a word is dropped anyway); a test with only such words says nothing.

3. A word, or one meaning of a word, counts at a rule's level when the rule's filter names the
   word and at least 80% of the sentences using it carry the rule (raised_words), e.g. 一下儿 with
   "Verbing briefly", or 过 as the experience marker (not 过 "to cross") with "experiences with guo".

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


# ------------------------------------------------------------------ words raised by their rule

WORD_RULE_SHARE = 0.8          # share of a word's sentences that must carry the rule
WORD_RULE_MIN_SENTENCES = 3    # fewer sentences than this: no decision


def raised_words(db, tags, rule_level, exempt):
    """{item: (level, rule id, share, sentences)}: a vocabulary item counts at a rule's level when
    the rule's filter names its word and at least WORD_RULE_SHARE of the (tagged, active)
    sentences using it carry the rule, e.g. 一下儿 (HSK 1) and "Verbing briefly with yixia"
    (HSK 2). An item is a word, or one meaning of a word with several ("过#3": 过 as the
    experience marker is raised with "Expressing experiences with guo", while 过 "to cross"
    stays HSK 1). Words are the list's spelling, with 玩儿/玩 counted as one."""
    from sqlalchemy.orm import selectinload
    from collections import Counter
    from .common import strip_er
    from .filters import all_words
    from .meanings import er_aliases, load_choices, load_meanings, meanings_hash, word_token
    from .models import RuleFilter, Sentence, VocabEntry
    entries = db.query(VocabEntry).all()
    aliases = er_aliases({e.word for e in entries})
    canon = {e.id: aliases.get(e.word, e.word) for e in entries}
    word_level = {}
    for e in entries:
        if e.level is not None:
            w = canon[e.id]
            word_level[w] = min(word_level.get(w, e.level), e.level)
    meanings = load_meanings(db)
    mean = (meanings, {w: meanings_hash(r) for w, r in meanings.items()}, load_choices(db))
    rule_words = {}
    for f in db.query(RuleFilter):
        if f.rule_id in exempt or f.kind != "test" or not f.test \
                or f.status not in ("passed", "hand", "too_loose"):
            continue
        ws = {strip_er(w) for w in all_words(f.test)}
        if ws:
            rule_words[f.rule_id] = ws
    n_item, n_pair = Counter(), Counter()
    q = (db.query(Sentence).options(selectinload(Sentence.words))
         .filter(Sentence.status == "active", Sentence.tag_status == "tagged"))
    for s in q:
        items = set()
        for w in s.words:
            if w.kind != "word":
                continue
            word = canon.get(w.entry_id, w.text)
            tok, _known = word_token(word, s.id, w.position, *mean)
            if tok is not None:
                items.add((tok, word))
        rids = [r for r in tags.get(s.id, ()) if r in rule_words]
        for tok, word in items:
            n_item[tok] += 1
            sw = strip_er(word)
            for r in rids:
                if sw in rule_words[r]:
                    n_pair[(tok, word, r)] += 1
    out = {}
    for (tok, word, r), n in n_pair.items():
        lw, lr = word_level.get(word), rule_level.get(r)
        if lw is None or lr is None or lr <= lw or n_item[tok] < WORD_RULE_MIN_SENTENCES:
            continue
        share = n / n_item[tok]
        if share >= WORD_RULE_SHARE and (tok not in out or lr > out[tok][0]):
            out[tok] = (lr, r, share, n_item[tok])
    return out


def item_level(item, levels, raised):
    """The level of a vocabulary item ("过#3" or "过"): its word's level, or higher if raised."""
    base = levels.get(item.split("#")[0])
    r = raised.get(item)
    if base is None:
        return r[0] if r else None
    return max(base, r[0]) if r else base


def word_levels(db, tags, rule_level, exempt):
    """({word: level}, {list spelling: word}, raised): every list word's level (玩儿 and 玩 as
    one), and the items raised_words raises (use item_level for an item's level)."""
    from .meanings import er_aliases
    from .models import VocabEntry
    entries = db.query(VocabEntry).all()
    aliases = er_aliases({e.word for e in entries})
    levels = {}
    for e in entries:
        if e.level is not None and "…" not in e.word:
            w = aliases.get(e.word, e.word)
            levels[w] = min(levels.get(w, e.level), e.level)
    return levels, aliases, raised_words(db, tags, rule_level, exempt)
