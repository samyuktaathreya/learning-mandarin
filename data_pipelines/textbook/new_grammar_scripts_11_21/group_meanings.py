"""Group each word's dictionary definitions into its distinct, common meanings (AI, once per word).

For words of HSK 1 to --max-level (default 2). A word with one reading and at most one
definition gets one meaning without the AI. For the rest the AI sees the word's level and every
reading with its definitions (CC-CEDICT), and lists the meanings a learner at that level needs
when the word is used on its own: synonyms merged; surnames, rare, literary and specialized
meanings, meanings well above the word's level, and readings that only occur inside longer
words (了 liǎo, as in 了解) left out.

Results: the word_meanings table and reports/meanings/word_meanings.csv. Then run
tag_meanings.py to tag which meaning each sentence uses.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.group_meanings --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.group_meanings
"""
import argparse
import csv
from collections import defaultdict

from . import ai
from .common import REPORTS_DIR, Run, add_common_args
from .meanings import ask_numbered, er_aliases
from .models import VocabEntry, WordMeaning, cache_session, results_session
from .text import norm_numeric

TASK = "group_meanings"
PROMPT_VERSION = 1
WORDS_PER_REQUEST = 20
MAX_TOKENS = 4000
OUTPUT_TOKENS_PER_WORD = 45
MAX_DEFINITIONS_SHOWN = 25
MAX_MEANINGS = 6

SYSTEM = """You prepare vocabulary for a Mandarin learning app. For each numbered word you get its \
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


def save(db, word, level, meanings, decided_by, answer_id=None):
    db.query(WordMeaning).filter_by(word=word).delete()
    for n, (pinyin, meaning) in enumerate(meanings, 1):
        db.add(WordMeaning(word=word, level=level, number=n, pinyin=pinyin, meaning=meaning,
                           decided_by=decided_by, ai_answer_id=answer_id))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--max-level", type=int, default=2, help="words of HSK 1 to N (default 2)")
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
        words = []
        for word in sorted(by_word):
            entries = by_word[word]
            forms = list(dict.fromkeys((e.pinyin or "", tuple(e.meanings or [])) for e in entries))
            forms = [(p, list(d)) for p, d in forms]
            level = min(e.level for e in entries)
            if len(forms) == 1 and len(forms[0][1]) <= 1:
                if not args.estimate:
                    save(db, word, level, [(forms[0][0], (forms[0][1] or [""])[0])], "single")
                run.stats["words with one meaning (no AI)"] += 1
                continue
            words.append({"word": word, "level": level, "forms": forms})
        if args.limit:
            words = words[:args.limit]
        run.stats["words for the AI"] = len(words)
        if not args.estimate:
            db.commit()
            ai.collect_pending(run, cache, TASK)

        def apply(w, answer, answer_id):
            meanings = [(m["pinyin"], m["meaning"].strip()) for m in answer]
            save(db, w["word"], w["level"], meanings, "ai", answer_id)
            run.stats["words grouped by the AI"] += 1
            run.stats[f"words with {len(meanings)} meaning{'s' if len(meanings) > 1 else ''}"] += 1

        ask_numbered(run, cache, args, task=TASK, version=PROMPT_VERSION, model=ai.MODELS[args.model],
                     model_key=args.model, system=SYSTEM, items=words, per_request=WORDS_PER_REQUEST,
                     item_text=item_text, check=check, apply=apply, max_tokens=MAX_TOKENS,
                     output_tokens_per_item=OUTPUT_TOKENS_PER_WORD, on_chunk=db.commit)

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
