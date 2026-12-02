"""Group each word's dictionary definitions into its distinct, common meanings (AI, once per word).

For words of HSK 1 to --max-level (default 2). A word with one reading and at most one
definition gets one meaning without the AI. For the rest the AI sees the word's level and every
reading with its definitions (CC-CEDICT), and lists the meanings a learner at that level needs
when the word is used on its own: synonyms merged; surnames, rare, literary and specialized
meanings, meanings well above the word's level, and readings that only occur inside longer
words (了 liǎo, as in 了解) left out.

Two prompt versions: words keep the answer they got, except that a word whose meaning list made
tag_meanings drop a sentence ("rare meaning") is asked again with version 2, which keeps
grammatical uses (到 in 看到, 上 in 桌子上). --version 2 asks every word with version 2.
meaning_fixes.json (hand-edited) changes meanings afterwards, without AI: {"黄色": {"drop":
["porn"]}} drops 黄色's meanings whose gloss contains "porn"; {"姓": {"merge": "all"}} makes 姓's
meanings one; {"场": {"merge": [["classifier for sports", "classifier for events"]]}} joins two.

Results: the word_meanings table and reports/meanings/word_meanings.csv. Then run
tag_meanings.py to tag which meaning each sentence uses.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.group_meanings --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.group_meanings
"""
import argparse
import csv
from collections import defaultdict

from . import ai
from .common import REPORTS_DIR, SCRIPT_DIR, Run, add_common_args, load_json
from .meanings import ask_numbered, er_aliases
from .models import SentenceMeaning, VocabEntry, WordMeaning, cache_session, results_session

MEANING_FIXES_FILE = SCRIPT_DIR / "meaning_fixes.json"
from .text import norm_numeric

TASK = "group_meanings"
WORDS_PER_REQUEST = 20
MAX_TOKENS = 4000
OUTPUT_TOKENS_PER_WORD = 45
MAX_DEFINITIONS_SHOWN = 25
MAX_MEANINGS = 6

SYSTEM_V1 = """You prepare vocabulary for a Mandarin learning app. For each numbered word you get its \
HSK level and its dictionary entries (each reading in pinyin, with its definitions, from \
CC-CEDICT). List the distinct meanings a learner at that HSK level needs for the word when it is \
used on its own, as a word by itself:

- merge definitions that are synonyms or the same idea in other words into one meaning
- leave out surnames and other names; rare, literary, dialect, slang and specialized meanings; \
and meanings well above the word's HSK level
- leave out readings and meanings that only occur inside longer words (for example 了 liǎo only \
occurs in words like 了解, so 了 has no liǎo meaning on its own)
- keep two meanings apart only when a learner has to learn them separately (for example 打: \
"to hit", "to play (a sport)", "to make (a phone call)")
- most words have one meaning; few need more than three

For each meaning give its pinyin exactly as written in the entries and a short English gloss of \
a few words. Reply with one JSON object and nothing else, one entry per numbered word:
{"1": [{"pinyin": "dǎ", "meaning": "to hit"}, {"pinyin": "dǎ", "meaning": "to play (a sport)"}], "2": [...]}"""

# Version 2: grammatical uses kept (v1 left out 到 in 看到, 上 in 桌子上, … so sentences using
# them were dropped as "rare meaning"), no splitting one idea into noun/verb meanings, and
# meanings judged by what an HSK textbook at the word's level teaches.
SYSTEM_V2 = """You prepare vocabulary for an HSK textbook (a Mandarin learning app). For each \
numbered word you get its HSK level and its dictionary entries (each reading in pinyin, with its \
definitions, from CC-CEDICT). List the meanings of the word that an HSK textbook at that level \
teaches, as the word is used on its own:

- include its grammatical uses, which learners meet all the time: after a verb as a result or \
direction (到 in 看到 "(after a verb) to manage to; to reach", 上 in 关上, 住 in 记住, 大 in 长大, \
走 in 拿走, 好 in 洗好), after a noun for place (上 in 桌子上 "on; on top of", 里, 下), and as a \
particle or part of a pattern (是 in 是…的, 了 in 最…了, 点 in 快点儿 "a bit", 就 in 就要…了)
- merge definitions that are synonyms or the same idea in other words into one meaning, and don't \
split one idea into a noun meaning and a verb meaning (姓: "surname; to be surnamed")
- leave out surnames and other names; rare, literary, dialect, slang and specialized meanings; and \
anything an HSK textbook at this level wouldn't teach
- leave out readings and meanings that only occur inside longer words (了 liǎo only occurs in words \
like 了解)
- keep two meanings apart only when a learner has to learn them separately (打: "to hit", "to play \
(a sport)", "to make (a phone call)"); most words have one to three meanings

For each meaning give its pinyin exactly as written in the entries and a short English gloss of \
a few words. Reply with one JSON object and nothing else, one entry per numbered word:
{"1": [{"pinyin": "dǎ", "meaning": "to hit"}, {"pinyin": "dǎ", "meaning": "to play (a sport)"}], "2": [...]}"""
SYSTEMS = {1: SYSTEM_V1, 2: SYSTEM_V2}
CURRENT_VERSION = 2


def item_text(w):
    lines = [f"{w['word']} (HSK {w['level']})"]
    for pinyin, defs in w["forms"]:
        shown = "; ".join(defs[:MAX_DEFINITIONS_SHOWN]) or "(no definition listed)"
        lines.append(f"   {pinyin}: {shown}")
    return "\n".join(lines)


def check(w, answer):
    if not isinstance(answer, list) or not answer:
        return ["give a non-empty list of meanings"]
    if len(answer) > MAX_MEANINGS:
        return [f"at most {MAX_MEANINGS} meanings"]
    allowed = {norm_numeric(p).lower() for p, _d in w["forms"] if p}
    problems = []
    for m in answer:
        if not isinstance(m, dict) or not isinstance(m.get("meaning"), str) or not m["meaning"].strip():
            problems.append('each meaning needs {"pinyin": …, "meaning": …}')
            continue
        if len(m["meaning"]) > 100:
            problems.append(f"gloss too long: {m['meaning'][:40]}…")
        p = m.get("pinyin")
        if not isinstance(p, str) or norm_numeric(p).lower() not in allowed:
            problems.append(f"pinyin {p!r} is not one of the readings given")
    return problems


def _matching(meanings, piece):
    """Indexes of the meanings a gloss piece names: exact matches if any, else glosses containing it."""
    piece = piece.lower()
    exact = [i for i, (_p, m) in enumerate(meanings) if m.lower() == piece]
    return exact or [i for i, (_p, m) in enumerate(meanings) if piece in m.lower()]


def apply_fixes(word, meanings, fixes):
    """meaning_fixes.json: "drop" removes meanings by a piece of their gloss; "merge" joins
    meanings into one ("all", or groups of gloss pieces). A word keeps at least one meaning."""
    fix = fixes.get(word) or {}
    out = list(meanings)
    for piece in fix.get("drop", []):
        hit = set(_matching(out, piece))
        if hit and len(hit) < len(out):
            out = [m for i, m in enumerate(out) if i not in hit]
    merge = fix.get("merge")
    groups = [[m for _p, m in out]] if merge == "all" else (merge or [])
    for group in groups:
        idx = sorted({i for piece in group for i in _matching(out, piece)})
        if len(idx) < 2:
            continue
        gloss = "; ".join(dict.fromkeys(part.strip() for i in idx for part in out[i][1].split(";")))
        joined = (out[idx[0]][0], gloss)
        out = [joined if i == idx[0] else m for i, m in enumerate(out) if i == idx[0] or i not in idx]
    return out or meanings[:1]


def save(db, word, level, meanings, decided_by, answer_id=None, version=None, fixes=None):
    meanings = apply_fixes(word, meanings, fixes or {})
    db.query(WordMeaning).filter_by(word=word).delete()
    for n, (pinyin, meaning) in enumerate(meanings, 1):
        db.add(WordMeaning(word=word, level=level, number=n, pinyin=pinyin, meaning=meaning,
                           decided_by=decided_by, ai_answer_id=answer_id, prompt_version=version))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--max-level", type=int, default=2, help="words of HSK 1 to N (default 2)")
    parser.add_argument("--version", type=int, choices=[1, 2], default=None,
                        help="ask every word with this prompt version (default: keep each word's, "
                             "version 2 for words that caused a rare-meaning drop)")
    args = parser.parse_args()
    ai.require_client(args)
    run = Run(TASK, estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        by_word = defaultdict(list)
        for e in db.query(VocabEntry).filter(VocabEntry.level.isnot(None), VocabEntry.level <= args.max_level):
            if "…" in e.word or "..." in e.word:
                continue
            by_word[e.word].append(e)
        aliases = er_aliases(by_word)          # 玩儿 counts as 玩: its definitions join 玩's
        for alias, base in aliases.items():
            by_word[base] = by_word[base] + by_word.pop(alias)
        if not args.estimate and aliases:
            db.query(WordMeaning).filter(WordMeaning.word.in_(list(aliases))).delete(synchronize_session=False)
        run.stats["words with and without 儿 counted as one"] = len(aliases)
        fixes = {k: v for k, v in load_json(MEANING_FIXES_FILE, {}).items() if not k.startswith("_")}
        had_v2 = {w for (w,) in db.query(WordMeaning.word).filter(WordMeaning.prompt_version == 2)}
        caused_drop = {w for (w,) in db.query(SentenceMeaning.word).filter(SentenceMeaning.meaning == 0)}
        words = []
        for word in sorted(by_word):
            entries = by_word[word]
            forms = list(dict.fromkeys((e.pinyin or "", tuple(e.meanings or [])) for e in entries))
            forms = [(p, list(d)) for p, d in forms]
            level = min(e.level for e in entries)
            if len(forms) == 1 and len(forms[0][1]) <= 1:
                if not args.estimate:
                    save(db, word, level, [(forms[0][0], (forms[0][1] or [""])[0])], "single", fixes=fixes)
                run.stats["words with one meaning (no AI)"] += 1
                continue
            version = args.version or (2 if word in had_v2 or word in caused_drop else 1)
            words.append({"word": word, "level": level, "forms": forms, "version": version})
        if args.limit:
            words = words[:args.limit]
        run.stats["words for the AI"] = len(words)
        if not args.estimate:
            db.commit()
            ai.collect_pending(run, cache, TASK)

        def apply(w, answer, answer_id):
            meanings = [(m["pinyin"], m["meaning"].strip()) for m in answer]
            save(db, w["word"], w["level"], meanings, "ai", answer_id, w["version"], fixes)
            run.stats["words grouped by the AI"] += 1
            run.stats[f"words with {len(meanings)} meaning{'s' if len(meanings) > 1 else ''}"] += 1

        for version in (1, 2):
            mine = [w for w in words if w["version"] == version]
            run.stats[f"words with prompt version {version}"] = len(mine)
            if not mine:
                continue
            # Version 1 requests are built from the whole word list, exactly as before version 2
            # existed, so their saved answers still match (free); only version-1 words are taken
            # from them. Version 2 requests hold only version-2 words.
            items = words if version == 1 else mine
            ask_numbered(run, cache, args, task=TASK, version=version, model=ai.MODELS[args.model],
                         model_key=args.model, system=SYSTEMS[version], items=items,
                         per_request=WORDS_PER_REQUEST, item_text=item_text,
                         check=lambda w, a, v=version: check(w, a) if w["version"] == v else [],
                         apply=lambda w, a, i, v=version: apply(w, a, i) if w["version"] == v else None,
                         max_tokens=MAX_TOKENS, output_tokens_per_item=OUTPUT_TOKENS_PER_WORD,
                         on_chunk=db.commit)

        if not args.estimate:
            db.commit()
            out = REPORTS_DIR / "meanings"
            out.mkdir(parents=True, exist_ok=True)
            with open(out / "word_meanings.csv", "w", encoding="utf-8-sig", newline="") as f:
                wr = csv.writer(f)
                wr.writerow(["word", "level", "meaning", "pinyin", "gloss", "decided by"])
                for m in db.query(WordMeaning).order_by(WordMeaning.level, WordMeaning.word, WordMeaning.number):
                    wr.writerow([m.word, m.level, m.number, m.pinyin, m.meaning, m.decided_by])
            run.stats["report"] = "reports/meanings/word_meanings.csv"
    run.write_summary()


if __name__ == "__main__":
    main()
