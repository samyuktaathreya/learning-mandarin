"""Optional: load what the old pipeline already decided (data/archived/sense_choices.csv).

For each old sentence: its word split, and the meaning picked for each word (old
resolve_senses). split_words uses the split as a hint and the meanings so it doesn't ask
the AI again. Old choices are only reused for the same sentence, never across sentences.
Every row (part of speech, gloss, …) is kept in old_hints.words for later parts.
Words tagged as proper nouns become known names.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.import_old
No AI. Rerun after the CSV changes, then run split_words --redo.
"""
import argparse
import csv
from collections import defaultdict

from .common import SENSE_CHOICES_FILE, Run, add_common_args, sentence_key
from .models import KnownName, OldHint, recreate_table, results_session


def read_sense_choices(path):
    """{sentence text: [rows in position order]}"""
    by_sentence = defaultdict(list)
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if row.get("sentence"):
                by_sentence[row["sentence"]].append(row)
    for rows in by_sentence.values():
        rows.sort(key=lambda r: int(r.get("position") or 0))
    return by_sentence


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.parse_args()
    run = Run("import_old")
    if not SENSE_CHOICES_FILE.exists():
        raise SystemExit(f"Missing {SENSE_CHOICES_FILE}")

    by_sentence = read_sense_choices(SENSE_CHOICES_FILE)
    names = set()
    with results_session() as db:
        recreate_table(db, OldHint)
        seen_keys = set()
        for hanzi, rows in by_sentence.items():
            key = sentence_key(hanzi)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            uses = defaultdict(list)
            for r in rows:
                uses[r["word"]].append(r)
                if r.get("sense_origin") == "proper_noun" or r.get("pos_tag") == "NR":
                    names.add(r["word"])
            choices = {w: {"pinyin": rs[0].get("sense_pinyin") or rs[0].get("reading"),
                           "english": rs[0].get("sense_english")}
                       for w, rs in uses.items() if len(rs) == 1}
            db.add(OldHint(key=key, hanzi=hanzi, split=[r["word"] for r in rows], choices=choices,
                           words=[{k: v for k, v in r.items() if k != "sentence"} for r in rows]))
        for name in names:
            db.merge(KnownName(name=name, origin="sense_choices.csv"))
        db.commit()
    run.stats["old sentences"] = len(seen_keys)
    run.stats["old word rows"] = sum(len(r) for r in by_sentence.values())
    run.stats["names"] = len(names)
    run.write_summary()


if __name__ == "__main__":
    main()
