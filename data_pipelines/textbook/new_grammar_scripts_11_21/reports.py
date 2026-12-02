"""Reports, rebuilt from new_grammar.db at the end of every stage (or on their own).

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.reports

Writes reports/summary.md plus one CSV per report. Reports are never an input to anything.
"""
import argparse
import csv
import random
import re
from collections import Counter, defaultdict

from .common import MAX_LEVEL, REPORTS_DIR, Run, add_common_args

TAG_SAMPLE_SIZE = 200


def final_tags(db, counting=False) -> dict[int, set[str]]:
    """{sentence id: rule ids}: every source's tags minus hand removals and minus the "wrong"
    pairs of rule_overlaps.json. counting=True (levels, units) also leaves out the general
    rule of "redundant" pairs."""
    from .models import SentenceRule
    from .rule_levels import apply_overlaps
    tags, removed = defaultdict(set), defaultdict(set)
    for sid, rid, source in db.query(SentenceRule.sentence_id, SentenceRule.rule_id, SentenceRule.source):
        (removed if source == "hand_remove" else tags)[sid].add(rid)
    return apply_overlaps({sid: rids - removed[sid] for sid, rids in tags.items()}, counting)


def read_label_review() -> dict:
    """label_review.csv (in the scripts folder): your verdicts on misses.
    Columns: sentence, hanzi, label rule, review (debatable / wrong / accepted), why. A row with a
    review is left out of the accuracy score. Rows are matched by the sentence's text (hanzi), so
    they survive a database rebuild; a row without hanzi is matched by sentence id."""
    from .common import SCRIPT_DIR, sentence_key
    path = SCRIPT_DIR / "label_review.csv"
    out = {}
    if path.exists():
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                verdict = (row.get("review") or "").strip()
                rule = (row.get("label rule") or "").strip()
                if not verdict or not rule:
                    continue
                if (row.get("hanzi") or "").strip():
                    out[(sentence_key(row["hanzi"]), rule)] = verdict
                else:
                    try:
                        out[(int(row.get("sentence") or ""), rule)] = verdict
                    except ValueError:
                        continue
    return out


def shown_example_keys(db) -> set[str]:
    """Sentences shown as examples in the tagging prompt (the AI has seen them; never scored)."""
    from .models import RuleExample, prompt_examples
    exs_by_rule = defaultdict(list)
    for ex in db.query(RuleExample).all():
        exs_by_rule[ex.rule_id].append(ex)
    return {e.key for exs in exs_by_rule.values() for e in prompt_examples(exs)}


def label_scores(db, sentences=None, by_source=None):
    """Per rule: [scored, found, shown in prompt, set aside], plus the misses
    [(sentence id, rule id, AI's rules, review verdict)]. Scored = labelled sentences the AI
    tagged, minus sentences shown as examples in the prompt and misses set aside in
    label_review.csv."""
    from .models import Sentence, SentenceRule
    if sentences is None:
        sentences = {s.id: s for s in db.query(Sentence).all()}
    if by_source is None:
        by_source = defaultdict(lambda: defaultdict(set))
        for sid, rid, source in db.query(SentenceRule.sentence_id, SentenceRule.rule_id, SentenceRule.source):
            by_source[sid][source].add(rid)
    shown = shown_example_keys(db)
    review = read_label_review()
    per_rule = defaultdict(lambda: [0, 0, 0, 0])
    misses = []
    for sid, srcs in by_source.items():
        s = sentences.get(sid)
        if not s or not s.tag_model:
            continue
        for rid in srcs.get("label", ()):
            if s.key in shown:
                per_rule[rid][2] += 1
                continue
            found_it = rid in srcs.get("ai", ())
            verdict = review.get((s.key, rid)) or review.get((sid, rid), "")
            if not found_it and verdict:
                per_rule[rid][3] += 1
            else:
                per_rule[rid][0] += 1
                per_rule[rid][1] += found_it
            if not found_it:
                misses.append((sid, rid, " ".join(sorted(srcs.get("ai", ()))), verdict))
    return per_rule, misses


def _write(name, header, rows):
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    with open(REPORTS_DIR / name, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return len(rows)


def write_reports(db, run=None):
    from .models import Rule, RuleFilter, Sentence, SentenceNote, SentenceRule, SentenceSource
    rules = {r.id: r for r in db.query(Rule).all()}
    filters = {f.rule_id: f for f in db.query(RuleFilter).all()}
    sentences = {s.id: s for s in db.query(Sentence).all()}
    sources = defaultdict(list)
    for sid, src in db.query(SentenceSource.sentence_id, SentenceSource.source):
        sources[sid].append(src)
    by_source = defaultdict(lambda: defaultdict(set))       # sid -> source -> rule ids
    tag_rows = db.query(SentenceRule).all()
    for t in tag_rows:
        by_source[t.sentence_id][t.source].add(t.rule_id)
    tags = final_tags(db)
    counts = {}
    title = lambda rid: rules[rid].title if rid in rules else ""

    # level_disagreements.csv
    rows = []
    for r in rules.values():
        levels = [int(x) for x in re.findall(r"\d+", str(r.hsk_2021))] if r.hsk_2021 is not None else []
        if r.hsk_2021 is not None and (not levels or r.hsk_level not in levels):
            rows.append([r.id, r.title, r.hsk_level, r.hsk_2021])
    counts["level_disagreements.csv"] = _write("level_disagreements.csv",
                                               ["rule", "title", "krmanik level", "hsk_2021"], rows)

    # no_test_rules.csv
    rows = []
    for r in sorted(rules.values(), key=lambda r: (r.hsk_level, r.id)):
        f = filters.get(r.id)
        if f is None or f.kind not in ("test", "comparison") or f.status == "too_loose":
            rows.append([r.id, r.title, r.hsk_level, f.status if f else "not written yet",
                         f.description if f else "", f.needs if f else "",
                         "; ".join(f.problems or []) if f else ""])
    counts["no_test_rules.csv"] = _write("no_test_rules.csv",
                                         ["rule", "title", "level", "status", "description", "needs", "problems"], rows)

    # comparisons.csv
    rows = [[f.rule_id, title(f.rule_id), rules[f.rule_id].hsk_level if f.rule_id in rules else "", f.status,
             "; ".join(f"{c} {title(c)}" for c in (f.compares or [])), f.description]
            for f in filters.values() if f.kind == "comparison"]
    counts["comparisons.csv"] = _write("comparisons.csv", ["rule", "title", "level", "status", "compares",
                                                           "counts when"], rows)

    # krmanik_accuracy.csv + krmanik_misses.csv (labelled sentences the AI has tagged)
    per_rule, raw_misses = label_scores(db, sentences, by_source)
    misses = [[sid, sentences[sid].hanzi, sentences[sid].english, rid, title(rid), ai_rules, verdict]
              for sid, rid, ai_rules, verdict in raw_misses]
    rows = sorted(([rid, title(rid), rules[rid].hsk_level if rid in rules else "", n, got,
                    f"{got / n:.0%}" if n else "", shown_n, aside]
                   for rid, (n, got, shown_n, aside) in per_rule.items()),
                  key=lambda r: ((r[4] / r[3]) if r[3] else 2, r[0]))
    counts["krmanik_accuracy.csv"] = _write(
        "krmanik_accuracy.csv", ["rule", "title", "level", "scored sentences", "AI found the label", "share",
                                 "not scored: shown in prompt", "not scored: set aside in label_review.csv"], rows)
    counts["krmanik_misses.csv"] = _write(
        "krmanik_misses.csv", ["sentence", "hanzi", "english", "label rule", "label title", "AI's rules",
                               "review"], misses)
    total = sum(v[0] for v in per_rule.values())
    found = sum(v[1] for v in per_rule.values())
    below = sum(1 for v in per_rule.values() if v[0] and v[1] / v[0] < 0.9)
    accuracy = (f"{found}/{total} ({found / total:.1%}); rules below 90%: {below}" if total else "not run yet")

    # tag_sample.csv: AI tags that no label confirms, for a hand check
    pool = [t for t in tag_rows if t.source == "ai" and t.rule_id not in by_source[t.sentence_id].get("label", ())]
    sample = random.Random(0).sample(pool, min(TAG_SAMPLE_SIZE, len(pool)))
    rows = [[t.sentence_id, sentences[t.sentence_id].hanzi, sentences[t.sentence_id].english, t.rule_id,
             title(t.rule_id), " ".join(t.words or []), t.model, ""] for t in sample]
    counts["tag_sample.csv"] = _write("tag_sample.csv", ["sentence", "hanzi", "english", "rule", "title", "words",
                                                         "model", "correct? (fill in)"], rows)

    # shortcuts.csv
    rows = []
    for f in filters.values():
        if f.shortcut:
            bad = [sentences[i].hanzi for i in (f.shortcut_disagree or []) if i in sentences]
            rows.append([f.rule_id, title(f.rule_id), str(f.test), f.shortcut, f.shortcut_fires, f.shortcut_agree,
                         " / ".join(bad[:10])])
    counts["shortcuts.csv"] = _write("shortcuts.csv", ["rule", "title", "test", "status", "fired on",
                                                       "AI agreed", "AI disagreed on"], rows)

    # not_in_list.csv
    rows = [[n.sentence_id, sentences[n.sentence_id].hanzi, sentences[n.sentence_id].english, n.kind, n.note]
            for n in db.query(SentenceNote).filter(SentenceNote.kind.in_(["not_in_list", "dropped_tag"]))]
    counts["not_in_list.csv"] = _write("not_in_list.csv", ["sentence", "hanzi", "english", "kind", "note"], rows)

    # dropped_sentences.csv
    rows = [[s.id, s.hanzi, " ".join(sorted(set(sources[s.id]))), s.drop_reason, s.drop_detail]
            for s in sentences.values() if s.status == "dropped"]
    counts["dropped_sentences.csv"] = _write("dropped_sentences.csv",
                                             ["sentence", "hanzi", "sources", "reason", "detail"], rows)

    # rule_coverage.csv
    at_level, at_level_hsa, any_level = Counter(), Counter(), Counter()
    for sid, rids in tags.items():
        s = sentences.get(sid)
        if not s or s.status != "active" or s.tag_status != "tagged":
            continue
        for rid in rids:
            any_level[rid] += 1
            if rid in rules and s.level is not None and s.level <= rules[rid].hsk_level:
                at_level[rid] += 1
                if s.is_hsa:
                    at_level_hsa[rid] += 1
    rows = [[r.id, r.title, r.hsk_level, at_level[r.id], at_level_hsa[r.id], any_level[r.id]]
            for r in sorted(rules.values(), key=lambda r: (at_level[r.id], r.hsk_level, r.id))]
    counts["rule_coverage.csv"] = _write("rule_coverage.csv", [
        "rule", "title", "level", "sentences at its level", "of which hsk-sentences-audio",
        "tagged sentences (any level)"], rows)

    # summary.md
    status = Counter(s.status for s in sentences.values())
    split = Counter(s.split_status for s in sentences.values() if s.status != "dropped")
    tagged = Counter(s.tag_status for s in sentences.values() if s.status == "active")
    src_counts = Counter(src for srcs in sources.values() for src in set(srcs))
    fstatus = Counter(f.status for f in filters.values())
    levels = Counter(s.level for s in sentences.values() if s.status == "active" and s.level)
    lines = [
        "# Part A summary", "",
        f"Rules: {len(rules)} (" + ", ".join(f"HSK {lv}: {n}" for lv, n in sorted(
            Counter(r.hsk_level for r in rules.values()).items())) + ")",
        "Filters: " + (", ".join(f"{k}: {v}" for k, v in sorted(fstatus.items())) or "not written yet")
        + f"; rules with no filter row: {len(set(rules) - set(filters))}",
        "", f"Sentences: {len(sentences)} — " + ", ".join(f"{k}: {v}" for k, v in sorted(status.items())),
        "By source (a merged sentence counts once per source): " + ", ".join(
            f"{k}: {v}" for k, v in sorted(src_counts.items())),
        "Split (not dropped): " + ", ".join(f"{k or 'not split'}: {v}" for k, v in sorted(split.items(), key=str)),
        "Tagging (active): " + ", ".join(f"{k or 'not tagged'}: {v}" for k, v in sorted(tagged.items(), key=str)),
        "Levels (active): " + (", ".join(f"HSK {k}: {v}" for k, v in sorted(levels.items())) or "not set yet"),
        "Drop reasons: " + ", ".join(f"{k}: {v}" for k, v in sorted(Counter(
            s.drop_reason for s in sentences.values() if s.status == "dropped").items())),
        "", f"**krmanik / AllSet accuracy** (AI found each sentence's own rule): {accuracy}", "",
        "## Reports", "",
    ]
    notes = {
        "no_test_rules.csv": "rules with a freeform test, a too-loose test, or none, and why",
        "comparisons.csv": "comparison pages: which rules each compares, and which uses count",
        "krmanik_accuracy.csv": "per rule: how often the AI found the labelled rule (worst first)",
        "krmanik_misses.csv": "each labelled sentence where the AI missed its rule; copy rows you judge "
                              "debatable or wrong into label_review.csv",
        "tag_sample.csv": f"{TAG_SAMPLE_SIZE} random AI tags no label confirms: fill in the last column",
        "shortcuts.csv": "shortcuts kept, dropped or untested, and where the AI disagreed",
        "not_in_list.csv": "the AI saw a rule that wasn't a candidate (not_in_list), or a tag was dropped (dropped_tag)",
        "dropped_sentences.csv": "every dropped sentence and why",
        "rule_coverage.csv": f"per rule: tagged sentences at its level (fewest first; levels 1–{MAX_LEVEL})",
        "level_disagreements.csv": "krmanik file level vs the wiki's hsk_2021",
    }
    for name, note in notes.items():
        lines.append(f"- [{name}]({name}): {counts.get(name, 0)} rows — {note}")
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    (REPORTS_DIR / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if run is not None:
        run.logger.info("reports written to %s", REPORTS_DIR)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.parse_args()
    from .models import results_session
    run = Run("reports")
    with results_session() as db:
        write_reports(db, run)
    print(f"reports written to {REPORTS_DIR}")


if __name__ == "__main__":
    main()
