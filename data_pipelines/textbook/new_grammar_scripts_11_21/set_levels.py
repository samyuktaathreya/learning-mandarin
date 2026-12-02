"""A4: set each sentence's level to the HSK level of its highest rule or word.

- rules: every tag (label, shortcut, AI, hand), minus hand removals, except the rules listed in
  level_exempt_rules.json (still tagged, but they don't set the level) and the general rule of
  the pairs in rule_overlaps.json. A rule counts at its AllSet level, raised to the lowest level
  its filter allows (rule_levels.py: a rule whose filter needs 怎么样 counts as HSK 2).
- words: the level of the meaning used in this sentence ("new-" levels); names, numbers and
  punctuation don't count. A word whose meaning is still undecided counts at its lowest level.
A sentence above HSK 4 is dropped ("above HSK 4"). Only tagged sentences get a level.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.set_levels
No AI. Safe to rerun.
"""
import argparse

from .common import MAX_LEVEL, SCRIPT_DIR, Run, add_common_args, load_json
from .models import Rule, Sentence, VocabEntry, results_session
from .rule_levels import effective_rule_levels, raised_words
from .meanings import display, er_aliases, load_choices, load_meanings, meanings_hash, word_token
from .reports import final_tags, write_reports
from .text import UNLEVELED

ABOVE = f"above HSK {MAX_LEVEL}"
LEVEL_EXEMPT_FILE = SCRIPT_DIR / "level_exempt_rules.json"   # rules tagged but not counted for level


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.parse_args()
    run = Run("set_levels")
    with results_session() as db:
        entry_level = {e.id: e.level for e in db.query(VocabEntry).all()}
        rule_level, raised = effective_rule_levels(db)
        titles = {r.id: r.title for r in db.query(Rule).all()}
        for rid, old, new in raised:
            run.progress(f"rule level raised by its filter: {titles[rid]} ({rid}): HSK {old} -> {new}")
        run.stats["rules raised to their filter's word level (listed above)"] = len(raised)
        exempt = {rid for rid in load_json(LEVEL_EXEMPT_FILE, {}) if not rid.startswith("_")}
        unknown = exempt - set(rule_level)
        if unknown:
            run.logger.warning("level_exempt_rules.json: unknown rules %s", sorted(unknown))
        run.stats["rules that don't count toward level"] = len(exempt & set(rule_level))
        tags = final_tags(db, counting=True)
        raised_w = raised_words(db, tags, rule_level, exempt)
        meanings = load_meanings(db)
        for item, (lv, rid, share, n) in sorted(raised_w.items()):
            run.progress(f"word level raised by its rule: {display(item, meanings)} -> HSK {lv} ({share:.0%} of "
                         f"its {n} sentences carry {titles.get(rid, rid)})")
        run.stats["words or meanings raised to their rule's level (listed above)"] = len(raised_w)
        entries = db.query(VocabEntry).all()
        aliases = er_aliases({e.word for e in entries})
        entry_word = {e.id: aliases.get(e.word, e.word) for e in entries}
        mean = (meanings, {w: meanings_hash(r) for w, r in meanings.items()}, load_choices(db))
        sentences = (db.query(Sentence)
                     .filter((Sentence.status == "active") | (Sentence.drop_reason == ABOVE)).all())
        for s in sentences:
            if s.tag_status != "tagged":
                s.level = None
                run.stats["not tagged yet (no level)"] += 1
                continue
            levels = [rule_level[r] for r in tags.get(s.id, ()) if r in rule_level and r not in exempt]
            with_exempt = max([rule_level[r] for r in tags.get(s.id, ()) if r in rule_level] or [0])
            for w in s.words:
                if w.kind != "word":
                    continue
                if w.entry_id in entry_level:
                    lv = entry_level[w.entry_id] or UNLEVELED
                    tok, _k = word_token(entry_word.get(w.entry_id, w.text), s.id, w.position, *mean)
                    if tok in raised_w:                      # 过#3, 一下儿: raised by its rule
                        lv = max(lv, raised_w[tok][0])
                    levels.append(lv)
                elif w.options:
                    levels.append(min((entry_level[e] or UNLEVELED) for ids in w.options.values()
                                      for e in ids if e in entry_level))
                    run.stats["words with undecided meaning (lowest level used)"] += 1
            level = max(levels, default=1)
            if with_exempt > level:
                run.stats["sentences given a lower level because of exempt rules"] += 1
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
