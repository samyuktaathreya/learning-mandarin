"""A2: build the sentence pool from the five sources.

Sources: hsk-sentences-audio (with topics), krmanik, the AllSet page examples (correct
ones, of rule pages only), Mandarin HQ (HSK 1–2), and Tatoeba (sentences only, no tags).
Sentences that match after removing punctuation and spaces are merged into one sentence
that keeps every source. A merged sentence that includes hsk-sentences-audio still counts
as an hsk-sentences-audio sentence (with its topic) for Part B.

Also writes the krmanik / AllSet page labels as tags (source "label").

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_pool
No AI. Run build_rules first. Safe to rerun: sentences keep their ids.
"""
import argparse

from .common import (ASG_POINTS_FILE, KRMANIK_DIRNAME, MANDARIN_HQ_DIRNAME, SOURCE_PRIORITY, TATOEBA_FILE, TRIAL_SOURCES, Run, add_common_args,
                     has_cjk, raw_dir, sentence_key)
from .models import Rule, Sentence, SentenceRule, SentenceSource, results_session
from .reports import write_reports
from .sources import (ASG_ATTRIBUTION, HSA_ATTRIBUTION, KRMANIK_ATTRIBUTION,
                      MANDARIN_HQ_ATTRIBUTION, load_asg_points, read_all_krmanik, read_hsa,
                      read_mandarin_hq, read_tatoeba)


def collect_items(run, rule_ids: set[str]) -> list[dict]:
    """Every source sentence as {"source", "source_id", "hanzi", …}."""
    items = []

    for c in read_hsa():
        items.append(dict(c, source="hsa", attribution=HSA_ATTRIBUTION))

    pages = load_asg_points(ASG_POINTS_FILE, run.logger)
    # Context lines (e.g. the first line of a dialogue): an AllSet example with nothing marked,
    # on a page whose other examples mark the point. They stay in the pool, without the label.
    # krmanik splits dialogues into one row per line, so a row without any marked word is context too.
    context, marks = {}, {}
    for pid, page in pages.items():
        good = [ex for ex in page["examples"] if ex["correct"]]
        marks[pid] = {w for ex in good for w in ex["point"] if w}
        if marks[pid]:
            marked = {sentence_key(ex["hanzi"]) for ex in good if ex["point"]}
            context[pid] = {sentence_key(ex["hanzi"]) for ex in good if not ex["point"]} - marked

    def label(rid, hanzi):
        key = sentence_key(hanzi)
        if key in context.get(rid, ()) or (marks.get(rid) and not any(m in hanzi for m in marks[rid])):
            run.stats["context lines kept without a label"] += 1
            return None
        return rid

    for r in read_all_krmanik(raw_dir() / KRMANIK_DIRNAME, pages, run.logger, run.errors):
        items.append({"source": "krmanik", "source_id": f"hsk{r['level']}:{r['row']}", "hanzi": r["hanzi"],
                      "english": r["english"], "pinyin": r["pinyin"], "source_level": r["level"],
                      "label_rule_id": label(r["rule_id"], r["hanzi"]), "split_hint": r["split"] or None,
                      "attribution": KRMANIK_ATTRIBUTION,
                      "extra": {"sound": r["sound"], "patterns": r["patterns"], "url": r["url"],
                                "krmanik_id": r["raw_rule_id"]}})

    for pid, page in pages.items():
        if pid not in rule_ids:
            continue
        for i, ex in enumerate(page["examples"]):
            if not ex["correct"]:
                continue
            items.append({"source": "asg", "source_id": f"{pid}:{i}", "hanzi": ex["hanzi"],
                          "english": ex["english"], "pinyin": ex["pinyin"] if isinstance(ex["pinyin"], str) else None,
                          "label_rule_id": label(pid, ex["hanzi"]), "split_hint": ex["split"],
                          "attribution": f"{ASG_ATTRIBUTION}, page {pid}",
                          "extra": {"point_words": ex["point"]}})

    hq_dir = raw_dir() / MANDARIN_HQ_DIRNAME
    for path in sorted(hq_dir.glob("*.csv")):
        try:
            level = int(path.stem)
        except ValueError:
            run.logger.warning("skipping %s: file name is not a level", path.name)
            continue
        for r in read_mandarin_hq(path, level):
            items.append(dict(r, source="mandarin_hq", attribution=MANDARIN_HQ_ATTRIBUTION))

    if TATOEBA_FILE.exists():
        for t in read_tatoeba(TATOEBA_FILE):
            items.append({"source": "tatoeba", "source_id": t["source_id"], "hanzi": t["hanzi"],
                          "english": t["english"], "english_all": t["english_all"],
                          "attribution": t["attribution"], "extra": t["extra"]})
    else:
        run.error(f"missing {TATOEBA_FILE}")

    for it in items:
        run.stats[f"source rows: {it['source']}"] += 1
    return items


def merge(run, items):
    """Group source rows into sentences by key; higher-priority sources set the fields."""
    rank = {s: i for i, s in enumerate(SOURCE_PRIORITY)}
    groups: dict[str, list[dict]] = {}
    for it in items:
        if not it.get("hanzi") or not has_cjk(it["hanzi"]):
            run.stats[f"skipped (no Chinese): {it['source']}"] += 1
            continue
        groups.setdefault(sentence_key(it["hanzi"]), []).append(it)
    merged = {}
    for key, group in groups.items():
        group.sort(key=lambda it: rank[it["source"]])
        english_all = []
        for it in group:
            for e in it.get("english_all") or [it.get("english")]:
                if e and e not in english_all:
                    english_all.append(e)
        first = group[0]
        merged[key] = {
            "hanzi": first["hanzi"],
            "english": english_all[0] if english_all else None,
            "english_alt": english_all[1:],
            "pinyin": next((it["pinyin"] for it in group if it.get("pinyin")), None),
            "topic": next((it["topic"] for it in group if it.get("topic")), None),
            "audio": next((it["audio"] for it in group if it.get("audio")), None),
            "in_trial": any(it["source"] in TRIAL_SOURCES for it in group),
            "is_hsa": any(it["source"] == "hsa" for it in group),
            "items": group,
        }
        if len({it["source"] for it in group}) > 1:
            run.stats["sentences found in more than one source"] += 1
    return merged


def save(db, run, merged, rule_ids):
    existing = {s.key: s for s in db.query(Sentence).all()}
    written = {sid for (sid,) in db.query(SentenceSource.sentence_id).filter_by(source="written")}
    db.query(SentenceSource).filter(SentenceSource.source != "written").delete()   # AI-written stay
    db.query(SentenceRule).filter_by(source="label").delete()
    db.flush()
    for n, (key, m) in enumerate(merged.items(), 1):
        if n % 10000 == 0:
            run.progress(f"saving: {n}/{len(merged)} sentences")
        s = existing.get(key)
        if s is None:
            s = Sentence(key=key, status="active")
            db.add(s)
            run.stats["sentences added"] += 1
        elif s.status == "dropped" and s.drop_reason == "no longer in any source":
            s.status, s.drop_reason, s.drop_detail = "active", None, None
        if s.hanzi and s.hanzi != m["hanzi"]:
            s.split_status = None              # text changed: split again
            s.english_ai = None                # and translate again
        for field in ("hanzi", "english", "english_alt", "pinyin", "topic", "audio", "in_trial", "is_hsa"):
            setattr(s, field, m[field])
        s.english_source = m["english"]
        if s.english_ai:                       # a retranslation (retranslate.py) wins over the source's
            s.english = s.english_ai
            s.english_alt = [e for e in [m["english"], *m["english_alt"]] if e and e != s.english_ai]
        db.flush()
        labels = set()
        for it in m["items"]:
            db.add(SentenceSource(
                sentence_id=s.id, source=it["source"], source_id=it["source_id"], hanzi=it["hanzi"],
                source_level=it.get("source_level"), label_rule_id=it.get("label_rule_id"),
                target_word=it.get("target_word"), split_hint=it.get("split_hint"),
                attribution=it.get("attribution"), extra=it.get("extra")))
            if it.get("label_rule_id") in rule_ids:
                labels.add(it["label_rule_id"])
        for rid in labels:
            db.add(SentenceRule(sentence_id=s.id, rule_id=rid, source="label"))
            run.stats["label tags"] += 1
    for key, s in existing.items():
        if key not in merged and s.status != "dropped" and s.id not in written:
            s.status, s.drop_reason, s.drop_detail = "dropped", "no longer in any source", None
            run.stats["sentences no longer in any source"] += 1
    run.stats["sentences in pool"] = len(merged)
    run.stats["hsk-sentences-audio sentences"] = sum(1 for m in merged.values() if m["is_hsa"])
    run.stats["trial sentences (krmanik/AllSet)"] = sum(1 for m in merged.values() if m["in_trial"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.parse_args()
    run = Run("build_pool")
    with results_session() as db:
        rule_ids = {r.id for r in db.query(Rule.id).all()}
        if not rule_ids:
            raise SystemExit("No rules yet. Run build_rules first.")
        merged = merge(run, collect_items(run, rule_ids))
        save(db, run, merged, rule_ids)
        db.commit()
        write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
