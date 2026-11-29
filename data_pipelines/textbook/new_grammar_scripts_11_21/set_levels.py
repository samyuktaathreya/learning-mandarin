"""A4: set each sentence's level to the HSK level of its highest rule or word.

- rules: every tag (label, shortcut, AI, hand), minus hand removals
- words: the level of the meaning used in this sentence ("new-" levels); names, numbers and
  punctuation don't count. A word whose meaning is still undecided counts at its lowest level.
A sentence above HSK 4 is dropped ("above HSK 4"). Only tagged sentences get a level.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.set_levels
No AI. Safe to rerun.
"""
import argparse

from .common import MAX_LEVEL, Run, add_common_args
from .models import Rule, Sentence, VocabEntry, results_session
from .reports import final_tags, write_reports
from .text import UNLEVELED

ABOVE = f"above HSK {MAX_LEVEL}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.parse_args()
    run = Run("set_levels")
    with results_session() as db:
        entry_level = {e.id: e.level for e in db.query(VocabEntry).all()}
        rule_level = {r.id: r.hsk_level for r in db.query(Rule).all()}
        tags = final_tags(db)
        sentences = (db.query(Sentence)
                     .filter((Sentence.status == "active") | (Sentence.drop_reason == ABOVE)).all())
        for s in sentences:
            if s.tag_status != "tagged":
                s.level = None
                run.stats["not tagged yet (no level)"] += 1
                continue
            levels = [rule_level[r] for r in tags.get(s.id, ()) if r in rule_level]
            for w in s.words:
                if w.kind != "word":
                    continue
                if w.entry_id in entry_level:
                    levels.append(entry_level[w.entry_id] or UNLEVELED)
                elif w.options:
                    levels.append(min((entry_level[e] or UNLEVELED) for ids in w.options.values()
                                      for e in ids if e in entry_level))
                    run.stats["words with undecided meaning (lowest level used)"] += 1
            level = max(levels, default=1)
            if level > MAX_LEVEL:
                s.status, s.drop_reason, s.drop_detail, s.level = "dropped", ABOVE, f"level {level}", None
                run.stats[f"dropped: {ABOVE}"] += 1
            else:
                if s.drop_reason == ABOVE:
                    s.status, s.drop_reason, s.drop_detail = "active", None, None
                s.level = level
                run.stats[f"level {level}"] += 1
        db.commit()
        write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
