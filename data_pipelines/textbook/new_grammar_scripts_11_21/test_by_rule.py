"""Test: check grammar one rule at a time, instead of choosing among all candidates at once.

For each test rule, the AI gets that rule's full description (title, page excerpt, patterns,
examples, wrong-usage examples, and for comparison rules what they compare and when they count)
and a list of sentences. For each sentence it answers yes / unsure / no: does this sentence use
this rule? A sentence that has several candidate rules is checked once per rule, in separate
requests.

Test rules: every rule under 90% in the accuracy report, plus CONTROLS rules at random from those
at 90% or more with at least CONTROL_MIN_SCORED scored sentences. Sentences for a rule: its
labelled trial sentences, plus up to OTHERS_PER_RULE other trial sentences its filter lets through
(chosen at random). Sentences shown as examples in a prompt are left out, as are labels set aside
in label_review.csv.

Results go to the rule_checks table (the real tags in sentence_rules are never changed) and to
reports/by_rule_test/, which compares them with the current method on the same pairs.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.test_by_rule --model sonnet --batch
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.test_by_rule --model haiku --batch
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.test_by_rule --report   # reports only
"""
import argparse
import csv
import random
import re
from collections import Counter, defaultdict

from . import ai
from .common import REPORTS_DIR, Run, add_common_args
from .filters import passes
from .models import (Rule, RuleCheck, Sentence, SentenceRule, cache_session,
                     prompt_examples, results_session)
from .reports import label_scores, read_label_review, shown_example_keys
from .tag_grammar import RuleBook, _in_order, view_of

TASK = "check_rule"
PROMPT_VERSION = 1
MAX_TOKENS_CHECK = 3000
SENTENCES_PER_REQUEST = 40
OTHERS_PER_RULE = 60
CONTROLS = 30
CONTROL_MIN_SCORED = 10
SEED = 0
PAGE_CHARS = 2500
WRONG_EXAMPLES = 5
VERDICTS = ("yes", "unsure", "no")
OUT_DIR = REPORTS_DIR / "by_rule_test"


# ------------------------------------------------------------------------ choosing

def choose_rules(db, explicit=None):
    """(weak rules, control rules)."""
    if explicit:
        return list(explicit), []
    per_rule, _misses = label_scores(db)
    weak = sorted(rid for rid, (n, got, _s, _a) in per_rule.items() if n and got / n < 0.9)
    strong = sorted(rid for rid, (n, got, _s, _a) in per_rule.items()
                    if n >= CONTROL_MIN_SCORED and got / n >= 0.9)
    controls = random.Random(SEED).sample(strong, min(CONTROLS, len(strong)))
    return weak, sorted(controls)


def choose_pairs(db, book, rule_ids):
    """{rule id: [(sentence, labelled?)]}"""
    shown = shown_example_keys(db)
    review = read_label_review()
    labels = defaultdict(set)
    for sid, rid in db.query(SentenceRule.sentence_id, SentenceRule.rule_id).filter_by(source="label"):
        labels[sid].add(rid)
    trial = (db.query(Sentence).filter(Sentence.in_trial.is_(True), Sentence.status == "active",
                                       Sentence.split_status == "ok", Sentence.tag_status == "tagged")
             .order_by(Sentence.id).all())
    views = {}

    def view(s):
        if s.id not in views:
            views[s.id] = view_of(s)
        return views[s.id]

    out = {}
    for rid in rule_ids:
        spec = book.specs.get(rid)              # None: no test, a candidate everywhere
        lab, others = [], []
        for s in trial:
            if s.key in shown:
                continue
            if rid in labels[s.id]:
                if not (review.get((s.key, rid)) or review.get((s.id, rid))):
                    lab.append(s)
            elif spec is None or passes(spec, view(s)):
                others.append(s)
        others = random.Random(f"{SEED}:{rid}").sample(others, min(OTHERS_PER_RULE, len(others)))
        out[rid] = [(s, True) for s in lab] + [(s, False) for s in sorted(others, key=lambda s: s.id)]
    return out


# -------------------------------------------------------------------------- prompt

def rule_detail(db, book, rid):
    r = book.rules[rid]
    exs = book.examples.get(rid, [])
    lines = [f"Grammar point: {r.title}  (HSK {r.hsk_level})"]
    if rid in book.comparisons:
        f = book.filters[rid]
        if book.comparisons[rid]:
            lines.append("This point compares: " + "; ".join(book.rules[c].title for c in book.comparisons[rid]))
        if f.description:
            lines.append(f"It counts when: {f.description}")
    if r.patterns:
        lines.append("Patterns: " + " | ".join(r.patterns))
    good = prompt_examples(exs)
    if good:
        lines.append("Examples: " + " | ".join(e.hanzi for e in good))
    bad = [e.hanzi for e in exs if not e.correct][:WRONG_EXAMPLES]
    if bad:
        lines.append("Wrong usage (✗): " + " | ".join(bad))
    if r.page_text:
        lines += ["From the AllSet page:", r.page_text[:PAGE_CHARS]]
    return "\n".join(lines)


def build_prompt(detail, batch, problems=None):
    lines = [
        "You are checking whether Chinese sentences use ONE grammar point.",
        "",
        detail,
        "",
        "For each sentence below, judge by what the words are doing in that sentence:",
        '- "yes": it uses this grammar point;',
        '- "unsure": it might, but you can\'t tell for certain;',
        '- "no": it doesn\'t.',
        "A sentence can use other grammar points as well; that doesn't matter here.",
        'For "yes" and "unsure", give the word or words in the sentence that carry the point.',
        "",
        "Sentences:",
    ]
    for n, (s, _lab) in enumerate(batch, 1):
        lines.append(f"{n}: {s.hanzi}" + (f"   ({s.english})" if s.english else ""))
    if problems:
        lines += ["", "Your last answer had problems; fix them:"] + [f"- {p}" for p in problems]
    lines += ["", "Respond with ONLY a JSON object, no other text: "
              '{"yes": {"1": ["在"]}, "unsure": {"4": ["了"]}, "no": [2, 3]} '
              "(every sentence number appears exactly once)"]
    return "\n".join(lines)


def read_answer(parsed, batch, strict=True):
    """({sentence number: (verdict, words)}, problems)."""
    if not isinstance(parsed, dict):
        return {}, ["not a JSON object"]
    out, problems = {}, []
    for verdict in VERDICTS:
        part = parsed.get(verdict) or ({} if verdict != "no" else [])
        items = part.items() if isinstance(part, dict) else ((k, []) for k in part) if isinstance(part, list) else None
        if items is None:
            problems.append(f'"{verdict}" has the wrong shape')
            continue
        for k, words in items:
            k = str(k).strip()
            if not k.isdigit() or not 1 <= int(k) <= len(batch):
                problems.append(f"{k} is not a sentence number")
                continue
            n = int(k)
            if n in out:
                problems.append(f"sentence {n} is answered more than once")
                continue
            words = words if isinstance(words, list) and all(isinstance(w, str) for w in words) else []
            plain = re.sub(r"\s", "", batch[n - 1][0].hanzi)
            words = [w for w in words if all(_in_order(b, plain) for b in re.split(r"…+|\.\.\.+|\s+", w) if b)]
            out[n] = (verdict, words)
    missing = [n for n in range(1, len(batch) + 1) if n not in out]
    if missing and strict:
        problems.append("no answer for sentences " + ", ".join(map(str, missing)))
    return out, problems


# ------------------------------------------------------------------------- reports

def write_test_report(db, run, weak, controls):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    group = {r: "weak" for r in weak} | {r: "control" for r in controls}
    test_rules = set(group)
    titles = {r.id: r.title for r in db.query(Rule).all()}
    sentences = {s.id: s for s in db.query(Sentence).all()}
    current = defaultdict(set)
    for sid, rid, source in db.query(SentenceRule.sentence_id, SentenceRule.rule_id, SentenceRule.source):
        if source in ("ai", "shortcut"):
            current[sid].add(rid)
    checks = db.query(RuleCheck).filter(RuleCheck.rule_id.in_(test_rules)).all()
    models = sorted({c.model for c in checks})

    per = defaultdict(Counter)            # (model, rule) -> counts
    label_misses, disagreements = [], []
    for c in checks:
        cur = c.rule_id in current[c.sentence_id]
        k = (c.model, c.rule_id)
        s = sentences[c.sentence_id]
        if c.labelled:
            per[k]["labelled"] += 1
            per[k]["current found"] += cur
            per[k]["yes"] += c.verdict == "yes"
            per[k]["yes or unsure"] += c.verdict in ("yes", "unsure")
            if c.verdict != "yes":
                label_misses.append([c.model, c.rule_id, titles.get(c.rule_id), group[c.rule_id], s.id, s.hanzi,
                                     s.english, c.verdict, " ".join(c.words or []),
                                     "found" if cur else "missed", ""])
        else:
            per[k]["other sentences"] += 1
            per[k]["other: yes"] += c.verdict == "yes"
            per[k]["other: unsure"] += c.verdict == "unsure"
            per[k]["other: current yes"] += cur
            new_yes = c.verdict in ("yes", "unsure")
            if new_yes != cur:
                disagreements.append([c.model, c.rule_id, titles.get(c.rule_id), group[c.rule_id], s.id, s.hanzi,
                                      s.english, c.verdict, " ".join(c.words or []),
                                      "yes" if cur else "no", ""])

    def write(name, header, rows):
        with open(OUT_DIR / name, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)

    rows = []
    for (model, rid), c in sorted(per.items(), key=lambda kv: (kv[0][0], group[kv[0][1]], kv[0][1])):
        n = c["labelled"]
        rows.append([model, rid, titles.get(rid), group[rid], n,
                     f"{c['current found'] / n:.0%}" if n else "", f"{c['yes'] / n:.0%}" if n else "",
                     f"{c['yes or unsure'] / n:.0%}" if n else "", c["other sentences"], c["other: current yes"],
                     c["other: yes"], c["other: unsure"]])
    write("rules.csv", ["model", "rule", "title", "group", "labelled sentences", "current method found",
                        "new: yes", "new: yes or unsure", "other sentences checked",
                        "other: current method yes", "other: new yes", "other: new unsure"], rows)
    write("label_misses.csv", ["model", "rule", "title", "group", "sentence", "hanzi", "english",
                               "new verdict", "new words", "current method", "your verdict"], label_misses)
    write("disagreements.csv", ["model", "rule", "title", "group", "sentence", "hanzi", "english",
                                "new verdict", "new words", "current method", "your verdict (which is right?)"],
          disagreements)

    lines = ["# Test: one rule at a time vs. the current method", "",
             f"Rules tested: {len(weak)} weak (under 90%), {len(controls)} controls.", ""]
    for model in models:
        lines.append(f"## {model}")
        for g in ("weak", "control", None):
            cs = [c for (m, r), c in per.items() if m == model and (g is None or group[r] == g)]
            tot = Counter()
            for c in cs:
                tot.update(c)
            n = tot["labelled"]
            if not n:
                continue
            label = {"weak": "Weak rules", "control": "Control rules", None: "All test rules"}[g]
            lines += [
                f"**{label}** ({n} labelled sentences)",
                f"- labels found — current method: {tot['current found']} ({tot['current found'] / n:.1%}); "
                f"new, yes: {tot['yes']} ({tot['yes'] / n:.1%}); "
                f"new, yes or unsure: {tot['yes or unsure']} ({tot['yes or unsure'] / n:.1%})",
                f"- other sentences checked: {tot['other sentences']} — current method said yes to "
                f"{tot['other: current yes']}; new said yes to {tot['other: yes']} and unsure to "
                f"{tot['other: unsure']}",
                "",
            ]
    lines += ["Files:",
              "- rules.csv: per rule and model",
              "- label_misses.csv: labelled sentences the new method didn't answer yes to",
              "- disagreements.csv: other sentences where the two methods differ; fill in which is right"]
    (OUT_DIR / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    run.logger.info("test report written to %s", OUT_DIR)


# --------------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--rules", nargs="+", metavar="RULE", help="test these rules instead of weak + controls")
    parser.add_argument("--redo", action="store_true", help="check pairs already checked with this model again")
    parser.add_argument("--report", action="store_true", help="only rebuild the test report")
    args = parser.parse_args()
    if not args.report:
        ai.require_client(args)
    model = ai.MODELS[args.model]
    run = Run("test_by_rule", estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        book = RuleBook(db, run)
        weak, controls = choose_rules(db, args.rules)
        run.stats["weak rules"] = len(weak)
        run.stats["control rules"] = len(controls)
        run.logger.info("weak: %s", weak)
        run.logger.info("controls: %s", controls)
        if args.report:
            write_test_report(db, run, weak, controls)
            run.write_summary()
            print(f"report: {OUT_DIR / 'summary.md'}")
            return

        pairs = choose_pairs(db, book, weak + controls)
        done = set() if args.redo else {(c.sentence_id, c.rule_id) for c in db.query(RuleCheck).filter_by(model=model)}
        if args.redo:
            db.query(RuleCheck).filter(RuleCheck.model == model,
                                       RuleCheck.rule_id.in_(list(pairs))).delete(synchronize_session=False)
        requests, batches = [], {}
        for rid, items in pairs.items():
            items = [(s, lab) for s, lab in items if (s.id, rid) not in done]
            run.stats["sentence-rule pairs to check"] += len(items)
            run.stats["labelled pairs"] += sum(1 for _s, lab in items if lab)
            if not items:
                continue
            detail = rule_detail(db, book, rid)
            for k in range(0, len(items), SENTENCES_PER_REQUEST):
                batch = items[k:k + SENTENCES_PER_REQUEST]
                req = ai.Request(TASK, model, PROMPT_VERSION, build_prompt(detail, batch), MAX_TOKENS_CHECK)
                batches.setdefault(req.key, (rid, batch, detail))
                requests.append(req)
        if not args.estimate:
            ai.collect_pending(run, cache, TASK)

        for attempt in (1, 2):
            if not requests:
                break
            retry = []

            def handle(chunk, answers):
                for req in chunk:
                    rid, batch, detail = batches[req.key]
                    found = answers.get(req.key) or []
                    if not found:
                        if attempt == 1 and not args.estimate and ai.unreadable(cache, req):
                            retry.append((rid, batch, detail, ["your answer was cut off or empty; answer again"]))
                        continue
                    verdicts, problems = read_answer(found[0].parsed, batch, strict=(attempt == 1))
                    if problems and attempt == 1:
                        ai.mark(cache, found[0].id, False, problems)
                        retry.append((rid, batch, detail, problems))
                        continue
                    ai.mark(cache, found[0].id, not problems, problems)
                    for n, (s, lab) in enumerate(batch, 1):
                        if n not in verdicts:
                            run.stats["pairs left unanswered"] += 1
                            continue
                        verdict, words = verdicts[n]
                        db.add(RuleCheck(sentence_id=s.id, rule_id=rid, model=model, verdict=verdict,
                                         words=words, labelled=lab, ai_answer_id=found[0].id))
                        run.stats[f"verdict: {verdict}"] += 1
                cache.commit()
                if not args.estimate:
                    db.commit()

            ai.ask_each_chunk(run, cache, requests, handle, batch=args.batch, wait_minutes=args.wait,
                              label=f"checking (attempt {attempt})")
            requests, batches_next = [], {}
            for rid, batch, detail, problems in retry:
                req = ai.Request(TASK, model, PROMPT_VERSION, build_prompt(detail, batch, problems), MAX_TOKENS_CHECK)
                batches_next.setdefault(req.key, (rid, batch, detail))
                requests.append(req)
            batches = batches_next
            run.stats["requests retried"] += len(requests)

        if args.estimate:
            db.rollback()
        else:
            db.commit()
            write_test_report(db, run, weak, controls)
    run.write_summary()
    print(f"report: {OUT_DIR / 'summary.md'}")


if __name__ == "__main__":
    main()
