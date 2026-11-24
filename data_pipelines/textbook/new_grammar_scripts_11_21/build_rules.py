"""A1: build the rule list.

Rules are exactly the AllSet points referenced by krmanik hsk1.csv … hsk4.csv. A rule's
level is the lowest file it appears in. Title, page text, highlighted words and the
page's examples come from asg_points.json; krmanik adds its patterns and example rows.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_rules
No AI. Safe to rerun: rules are updated in place, examples rebuilt.
"""
import argparse

from .common import ASG_POINTS_FILE, KRMANIK_DIRNAME, Run, add_common_args, raw_dir, sentence_key
from .models import Rule, RuleExample, RuleFilter, SentenceRule, results_session
from .reports import write_reports
from .sources import load_asg_points, read_all_krmanik


def collect_rules(run, krmanik_dir, asg_path):
    pages = load_asg_points(asg_path, run.logger)
    rules: dict[str, dict] = {}
    rows = read_all_krmanik(krmanik_dir, pages, run.logger, run.errors)
    run.stats["krmanik ids mapped to a page by title"] = len(
        {r["raw_rule_id"] for r in rows if r["raw_rule_id"] != r["rule_id"]})
    for r in rows:
        run.stats[f"krmanik hsk{r['level']} rows"] += 1
        rule = rules.setdefault(r["rule_id"], {
            "id": r["rule_id"], "level": r["level"], "krmanik_title": r["title"], "url": r["url"],
            "patterns": [], "used_for": [], "rows": []})
        rule["level"] = min(rule["level"], r["level"])
        rule["rows"].append(r)
        for p in r["patterns"]:
            if p not in rule["patterns"]:
                rule["patterns"].append(p)
        for u in r["used_for"]:
            if u not in rule["used_for"]:
                rule["used_for"].append(u)
    for rid, rule in rules.items():
        page = pages.get(rid)
        rule["page"] = page
        if page is None:
            run.logger.warning("%s (%s) is not in asg_points.json; using krmanik's title only",
                               rid, rule["krmanik_title"])
            run.stats["rules missing from asg_points.json"] += 1
        else:
            for ex in page["examples"]:   # shows how wrong-usage examples are marked
                run.stats[f"AllSet example section: {ex.get('section')} ({'correct' if ex['correct'] else 'wrong'})"] += 1
    return rules


def save_rules(db, run, rules):
    existing = {r.id: r for r in db.query(Rule).all()}
    for rid in set(existing) - set(rules):
        run.logger.warning("%s is no longer in krmanik; removing it and its tags", rid)
        db.query(SentenceRule).filter_by(rule_id=rid).delete()
        db.query(RuleFilter).filter_by(rule_id=rid).delete()
        db.delete(existing[rid])
        run.stats["rules removed"] += 1
    db.query(RuleExample).delete()
    db.flush()

    for rid, info in rules.items():
        page = info["page"] or {}
        patterns = list(info["patterns"])
        for p in page.get("patterns", []):
            if p not in patterns:
                patterns.append(p)
        point_words = []
        for ex in page.get("examples", []):
            if ex["correct"]:
                for w in ex["point"]:
                    if w not in point_words:
                        point_words.append(w)
        rule = existing.get(rid) or Rule(id=rid)
        rule.title = page.get("title") or info["krmanik_title"] or rid
        rule.hsk_level = info["level"]
        rule.hsk_2021 = page.get("hsk_2021")
        rule.patterns = patterns
        rule.point_words = point_words
        rule.used_for = info["used_for"]
        rule.page_text = page.get("page_text")
        rule.url = info["url"]
        rule.in_asg_points = bool(info["page"])
        db.add(rule)
        run.stats[f"rules at HSK {info['level']}"] += 1

        for r in info["rows"]:
            db.add(RuleExample(rule_id=rid, origin="krmanik", hanzi=r["hanzi"], key=sentence_key(r["hanzi"]),
                               english=r["english"], pinyin=r["pinyin"], word_split=r["split"],
                               point_words=[], correct=True))
        for ex in page.get("examples", []):
            db.add(RuleExample(rule_id=rid, origin="asg", hanzi=ex["hanzi"], key=sentence_key(ex["hanzi"]),
                               english=ex["english"], pinyin=ex["pinyin"] if isinstance(ex["pinyin"], str) else None,
                               word_split=ex["split"], point_words=ex["point"], correct=ex["correct"]))
            run.stats["AllSet examples (correct)" if ex["correct"] else "AllSet examples (wrong usage)"] += 1
    run.stats["rules"] = len(rules)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.parse_args()
    run = Run("build_rules")
    rules = collect_rules(run, raw_dir() / KRMANIK_DIRNAME, ASG_POINTS_FILE)
    with results_session() as db:
        save_rules(db, run, rules)
        db.commit()
        write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
