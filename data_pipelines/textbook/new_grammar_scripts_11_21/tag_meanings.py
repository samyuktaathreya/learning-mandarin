"""Tag which meaning each sentence uses, for words with more than one meaning (AI).

Run group_meanings.py first. For sentences of HSK 1 to --max-level (default 2) that have a level:
for every word with more than one meaning (word_meanings), the AI sees the sentence, its English
and the word's numbered meanings, and picks the one used, or 0 if the sentence uses a meaning
that group_meanings left out as rare. A sentence with such a word is dropped from the pool
("rare meaning") and listed in reports/meanings/rare_meanings.csv; if a later run finds it no
longer uses a left-out meaning, it comes back.

Answers are kept per sentence and meaning list, so a rerun only asks about new sentences, or
words whose meaning list changed.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_meanings --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_meanings
"""
import argparse
import csv
from collections import Counter

from . import ai
from .common import REPORTS_DIR, Run, add_common_args
from .meanings import PART_OF_LONGER, RARE_DROP_REASON, ask_numbered, er_aliases, load_choices, load_meanings, meanings_hash
from .models import Sentence, SentenceMeaning, VocabEntry, cache_session, results_session

TASK = "tag_meanings"
PROMPT_VERSION = 2            # 2: "P" for a word that is only part of a name or longer word
SENTENCES_PER_REQUEST = 15
MAX_TOKENS = 2500
OUTPUT_TOKENS_PER_SENTENCE = 15

SYSTEM = """You tag word meanings in Chinese sentences for a Mandarin learning app. For each \
numbered sentence (Chinese, with an English translation) some of its words are listed by letter, \
each with its numbered meanings. For every listed word, give the number of the meaning the word \
has in this sentence, or 0 if it is used with a meaning that is not listed. If the word here is \
only part of a name or of a longer word (上 in 上海, 本 in 日本, 生 in 生词), answer "P".

Reply with one JSON object and nothing else, one entry per numbered sentence, with every listed \
letter: {"1": {"a": 2, "b": 1}, "2": {"a": 0, "b": "P"}}"""

ORDINALS = ["first", "second", "third", "fourth", "fifth"]


def item_text(it):
    lines = [f"{it['hanzi']}  ({it['english'] or 'no translation'})"]
    for label, _pos, word, rows, nth in it["words"]:
        which = f" ({ORDINALS[nth] if nth < len(ORDINALS) else str(nth + 1)} {word})" if it["repeats"][word] > 1 else ""
        opts = " | ".join(f"{m.number} {m.meaning}" for m in rows)
        lines.append(f"   {label}. {word}{which}: {opts}")
    return "\n".join(lines)


def check(it, answer):
    if not isinstance(answer, dict):
        return ["give an object with every listed letter"]
    problems = []
    for label, _pos, word, rows, _nth in it["words"]:
        v = answer.get(label)
        if isinstance(v, str) and v.strip().upper() == "P":
            continue
        if isinstance(v, str) and v.strip().isdigit():
            v = int(v)
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= len(rows):
            problems.append(f"{label} ({word}): give a number from 0 to {len(rows)}, or \"P\"")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--max-level", type=int, default=2, help="sentences of HSK 1 to N (default 2)")
    args = parser.parse_args()
    ai.require_client(args)
    run = Run(TASK, estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        meanings = load_meanings(db)
        if not meanings:
            raise SystemExit("No word meanings yet: run group_meanings first.")
        hashes = {w: meanings_hash(rows) for w, rows in meanings.items()}
        entry_word = {e.id: e.word for e in db.query(VocabEntry)}
        aliases = er_aliases(set(entry_word.values()))
        entry_word = {k: aliases.get(w, w) for k, w in entry_word.items()}      # 玩儿 → 玩
        choices = load_choices(db)
        scope = (db.query(Sentence)
                 .filter(Sentence.level.isnot(None), Sentence.level <= args.max_level,
                         (Sentence.status == "active") | (Sentence.drop_reason == RARE_DROP_REASON))
                 .order_by(Sentence.id).all())
        run.stats["sentences in scope"] = len(scope)
        items, ungrouped = [], Counter()
        for s in scope:
            words = []
            for w in sorted(s.words, key=lambda w: w.position):
                if w.kind != "word":
                    continue
                word = entry_word.get(w.entry_id, w.text)
                if word not in meanings:
                    ungrouped[word] += 1
                    continue
                if len(meanings[word]) > 1:
                    words.append((w.position, word))
            if not words:
                run.stats["sentences with no word of several meanings"] += 1
                continue
            count, seen = Counter(word for _p, word in words), Counter()
            listed = []
            for i, (pos, word) in enumerate(words):
                listed.append((chr(ord("a") + i), pos, word, meanings[word], seen[word]))
                seen[word] += 1
            item = {"sid": s.id, "hanzi": s.hanzi, "english": s.english, "words": listed, "repeats": count}
            # a "not listed" (0) answer from prompt version 1 is asked again: version 2 can say "P"
            done = all((c := choices.get((s.id, pos))) is not None and c.word == word
                       and c.meanings_hash == hashes[word]
                       and not (c.meaning == 0 and (c.prompt_version or 1) < PROMPT_VERSION)
                       for _l, pos, word, _r, _n in listed)
            if not done:
                items.append(item)
        if ungrouped:
            run.logger.warning("%d words in scope have no meanings yet (run group_meanings with a higher "
                               "--max-level?): %s", len(ungrouped), ", ".join(w for w, _n in ungrouped.most_common(20)))
            run.stats["word uses not grouped yet (skipped)"] = sum(ungrouped.values())
        if args.limit:
            items = items[:args.limit]
        run.stats["sentences for the AI"] = len(items)
        if not args.estimate:
            ai.collect_pending(run, cache, TASK)

        def apply(it, answer, answer_id):
            for label, pos, word, rows, _nth in it["words"]:
                raw = answer[label]
                v = PART_OF_LONGER if isinstance(raw, str) and raw.strip().upper() == "P" else int(raw)
                c = choices.get((it["sid"], pos))
                if c is None:
                    c = SentenceMeaning(sentence_id=it["sid"], position=pos)
                    db.add(c)
                    choices[(it["sid"], pos)] = c
                c.word, c.meaning, c.meanings_hash = word, v, hashes[word]
                c.model, c.ai_answer_id, c.prompt_version = args.model, answer_id, PROMPT_VERSION
            run.stats["sentences tagged"] += 1

        ask_numbered(run, cache, args, task=TASK, version=PROMPT_VERSION, model=ai.MODELS[args.model],
                     model_key=args.model, system=SYSTEM, items=items, per_request=SENTENCES_PER_REQUEST,
                     item_text=item_text, check=check, apply=apply, max_tokens=MAX_TOKENS,
                     output_tokens_per_item=OUTPUT_TOKENS_PER_SENTENCE, on_chunk=db.commit)

        if args.estimate:
            run.write_summary()
            return
        db.commit()
        # Drop sentences that use a left-out (rare) meaning; bring back ones that no longer do.
        rows = []
        for s in scope:
            rare = []
            for w in s.words:
                c = choices.get((s.id, w.position))
                word = entry_word.get(w.entry_id, w.text)
                if c is not None and c.word == word and c.meanings_hash == hashes.get(word) and c.meaning == 0:
                    rare.append(word)
            if rare:
                rows.append([s.id, s.level, s.hanzi, s.english, " ".join(rare),
                             " || ".join(" | ".join(f"{m.number} {m.meaning}" for m in meanings[w]) for w in rare)])
                if s.status == "active":
                    s.status, s.drop_reason, s.drop_detail = "dropped", RARE_DROP_REASON, " ".join(rare)
                    run.stats["sentences dropped: they use a rare meaning"] += 1
                else:
                    run.stats["sentences still dropped for a rare meaning"] += 1
            elif s.drop_reason == RARE_DROP_REASON:
                s.status, s.drop_reason, s.drop_detail = "active", None, None
                run.stats["sentences back in the pool (no rare meaning any more)"] += 1
        db.commit()
        out = REPORTS_DIR / "meanings"
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "rare_meanings.csv", "w", encoding="utf-8-sig", newline="") as f:
            wr = csv.writer(f)
            wr.writerow(["sentence", "level", "hanzi", "english", "word(s) with a rare meaning", "meanings kept"])
            wr.writerows(rows)
        run.stats["rare-meaning sentences listed in reports/meanings/rare_meanings.csv"] = len(rows)
        parts = []
        for s in scope:
            for w in s.words:
                c = choices.get((s.id, w.position))
                if c is not None and c.meaning == PART_OF_LONGER:
                    parts.append([s.id, s.level, s.hanzi, c.word])
        with open(out / "part_of_longer_words.csv", "w", encoding="utf-8-sig", newline="") as f:
            wr = csv.writer(f)
            wr.writerow(["sentence", "level", "hanzi", "word that is only part of a name or longer word"])
            wr.writerows(parts)
        run.stats["words that are only part of a name or longer word (not counted; "
                  "reports/meanings/part_of_longer_words.csv)"] = len(parts)
    run.write_summary()


if __name__ == "__main__":
    main()
