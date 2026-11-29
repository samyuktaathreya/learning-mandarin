"""A3 (filters): have the AI write each rule's "could this sentence use this rule?" test.

For each rule the AI sees the page, its patterns, the highlighted words and the examples
(with their word splits), and answers with a test built from the fixed types in
filters.py — or, if none fit, a freeform test in plain words (which goes to the
no-test report; tag_grammar treats such a rule as a candidate for every sentence).

Code rejects a test that fails any of the rule's correct examples, or that lets through
more than MAX_PASS_SHARE of the pool. A rejected test is asked for once more, saying why.
Hand-written tests in rule_filter_fixes.json win over the AI.

Comparison pages ("Comparing X and Y") get a different prompt: the AI names the rules the page
compares (only sides that have a rule here) and says which uses count. Their filter is the
compared rules' filters together; tag_grammar's AI then decides each sentence.

Then marks "shortcut" candidates: word-only tests whose words no other rule's test uses.
tag_grammar's trial checks them against the AI before they are trusted.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.write_filters [--estimate] [--rule ASG846EA]
Run after split_words. Rerun freely: saved answers are re-checked first (free).
"""
import argparse
import json
import random
import re

from . import ai
from .common import RULE_FILTER_FIXES, Run, add_common_args, has_cjk, load_json
from .filters import TEST_TYPES_DOC, all_words, check_spec, passes, test_words
from .models import (Rule, RuleExample, RuleFilter, Sentence, SentenceWord, cache_session,
                     context_example_keys, results_session)
from .reports import write_reports
from .text import SentView

TASK = "write_filters"
PROMPT_VERSION = 1
MAX_TOKENS_FILTER = 2000
MAX_PASS_SHARE = 0.6          # a test letting through more than this share of sentences is no real test
POOL_SAMPLE = 5000            # pass share is measured on a fixed random sample of the pool
EXAMPLES_SHOWN = 15
PAGE_CHARS = 1500


# ------------------------------------------------------------------- sentence views

def load_views(db):
    """{sentence key: SentView} for every split sentence."""
    pieces = {}
    for sid, text, kind in (db.query(SentenceWord.sentence_id, SentenceWord.text, SentenceWord.kind)
                            .order_by(SentenceWord.sentence_id, SentenceWord.position)):
        pieces.setdefault(sid, []).append((text, kind))
    views, active = {}, []
    for s in db.query(Sentence.id, Sentence.key, Sentence.hanzi, Sentence.status, Sentence.split_status):
        if s.id in pieces:
            v = SentView(s.hanzi, pieces[s.id])
            views[s.key] = v
            if s.status == "active" and s.split_status == "ok":
                active.append(v)
    rng = random.Random(0)
    sample = active if len(active) <= POOL_SAMPLE else rng.sample(active, POOL_SAMPLE)
    return views, sample


def split_text(v: SentView):
    return " ".join(t for t, _k in v.pieces)


# ------------------------------------------------------------------------- prompt

def build_prompt(rule, correct, wrong, problems=None, last=None):
    lines = [
        "You are writing a quick filter for one Chinese grammar point. It runs on every course "
        "sentence BEFORE an AI decides which grammar points each sentence uses. Its only job is to "
        "rule out sentences that definitely can NOT use this grammar point.",
        "Letting through sentences that don't use it is fine. Ruling out a sentence that does use it "
        "is a serious mistake, so keep the filter loose.",
        "",
        f"Grammar point: {rule.title}  (AllSet {rule.id}, HSK {rule.hsk_level})",
    ]
    if rule.patterns:
        lines.append("Patterns: " + " | ".join(rule.patterns))
    if rule.point_words:
        lines.append("Words AllSet highlights in its examples: " + ", ".join(rule.point_words))
    lines.append("Correct examples (words separated by spaces). Every one must pass the filter:")
    lines += [f"  {split_text(v)}" for _ex, v in correct[:EXAMPLES_SHOWN]]
    if wrong:
        lines.append("Wrong-usage examples (only to help you understand the point):")
        lines += [f"  ✗ {ex.hanzi}" for ex in wrong[:3]]
    if rule.page_text:
        lines += ["Page excerpt:", rule.page_text[:PAGE_CHARS]]
    lines += [
        "",
        "Filter types:",
        TEST_TYPES_DOC,
        "Rules:",
        "- Use the fixed types if at all possible; combine them with all_of / any_of when needed.",
        "- Prefer whole words (any_word, all_in_order). Use any_text only for part of a word.",
        "- Keep it loose: every correct example must pass, and so should other sentences that use "
        "this point in ways the examples don't show (other spellings, other words in between).",
        "- Don't write a filter that almost every sentence passes.",
        "- Only if no fixed type can describe it, give a freeform filter: say in plain words what a "
        "sentence must have, and what extra information about the words would make that checkable "
        '(for example "part of speech of each word").',
    ]
    if problems:
        if last is not None:
            lines += ["", f"Your last answer was: {json.dumps(last, ensure_ascii=False)}"]
        lines += ["It was rejected:"] + [f"- {p}" for p in problems] + ["Fix these problems."]
    lines += ["", "Respond with ONLY a JSON object, no other text: "
              '{"test": {"type": "any_word", "words": ["…"]}} or '
              '{"freeform": {"description": "…", "needs": "…"}}']
    return "\n".join(lines)


# ------------------------------------------------------------------------- checks

def check_test(spec, correct, sample):
    """(problems, pass share) for a test against the rule's examples and the pool sample."""
    problems = check_spec(spec)
    if problems:
        return problems, None
    failing = [ex.hanzi for ex, v in correct if not passes(spec, v)]
    if failing:
        problems.append("these correct examples don't pass: " + " / ".join(failing[:8])
                        + (f" (and {len(failing) - 8} more)" if len(failing) > 8 else ""))
    share = (sum(1 for v in sample if passes(spec, v)) / len(sample)) if sample else 0.0
    if share > MAX_PASS_SHARE:
        problems.append(f"it lets through {share:.0%} of all course sentences; make it narrower")
    return problems, share


def check_answer(parsed, correct, sample):
    if not isinstance(parsed, dict):
        return ["not a JSON object"], None, None
    if isinstance(parsed.get("test"), dict):
        problems, share = check_test(parsed["test"], correct, sample)
        return problems, "test", share
    ff = parsed.get("freeform")
    if isinstance(ff, dict) and isinstance(ff.get("description"), str) and ff["description"].strip():
        return [], "freeform", None
    return ['answer must have "test" (an object) or "freeform" with a "description"'], None, None


def _only_too_loose(parsed, correct, sample):
    """The pass share if the answer's test is fine except for letting through too much."""
    if not isinstance(parsed, dict) or not isinstance(parsed.get("test"), dict):
        return None
    spec = parsed["test"]
    if check_spec(spec) or any(not passes(spec, v) for _ex, v in correct):
        return None
    return (sum(1 for v in sample if passes(spec, v)) / len(sample)) if sample else None


# -------------------------------------------------------------------- comparisons

def is_comparison(rule) -> bool:
    """AllSet "Comparing X and Y" pages."""
    return bool(re.match(r"\s*comparing\b", (rule.title or "").replace("_", " "), re.I))


def build_comparison_prompt(rule, shown, others, problems=None, last=None):
    lines = [
        "This Chinese grammar page compares two or more words or patterns. Each of them may already "
        "be a grammar point in our list. Your answer turns the page into a grammar point of its own, "
        "which another AI will tag on sentences.",
        "",
        f"Page: {rule.title}  (AllSet {rule.id}, HSK {rule.hsk_level})",
    ]
    if rule.patterns:
        lines.append("Patterns: " + " | ".join(rule.patterns))
    if shown:
        lines.append("Examples from the page:")
        lines += [f"  {ex.hanzi}" for ex, _v in shown[:EXAMPLES_SHOWN]]
    if rule.page_text:
        lines += ["Page excerpt:", rule.page_text[:PAGE_CHARS]]
    lines += ["", "Grammar points in our list (id: title):"]
    lines += [f"  {r.id}: {r.title}" for r in others]
    lines += [
        "",
        'Give "compares": the ids from the list above of the grammar points this page compares. Use '
        "only ids from the list; if a compared word or pattern has no point of its own in the list, "
        'leave it out. If none of the compared words has a point of its own, answer "compares": [].',
        "Only list points about the words this page compares, not points about other words that "
        "happen to appear in its examples.",
        'Give "description": one or two short sentences saying when a sentence counts as using this '
        "comparison point. A sentence counts when it uses ANY ONE of the compared words in the sense "
        "the page is about; it does not need to use both words or contrast them. Say which senses "
        "those are. A sentence that uses one of the words in a different sense does not count.",
    ]
    if problems:
        if last is not None:
            lines += ["", f"Your last answer was: {json.dumps(last, ensure_ascii=False)}"]
        lines += ["It was rejected:"] + [f"- {p}" for p in problems] + ["Fix these problems."]
    lines += ["", "Respond with ONLY a JSON object, no other text: "
              '{"compares": ["ASG…", "ASG…"], "description": "…"}']
    return "\n".join(lines)


def page_marks(rule) -> list[str]:
    """The Chinese words the comparison page marks in its examples (e.g. 肯定, 确定, 一定)."""
    return [w for w in (rule.point_words or []) if w and has_cjk(w)]


def marks_test(rule):
    """A plain word test from the page's marked words, so sentences with a compared word that has
    no rule of its own (对于, 反而, …) are still candidates."""
    marks = page_marks(rule)
    return {"type": "any_word", "words": marks} if marks else None


def check_comparison(parsed, other_ids, specs, must_pass, marks=()):
    if not isinstance(parsed, dict):
        return ["not a JSON object"]
    problems = []
    comps = parsed.get("compares")
    if not isinstance(comps, list) or not all(isinstance(c, str) for c in comps):
        return ['"compares" must be a list of ids (empty if no compared word has a point of its own)']
    bad = [c for c in comps if c not in other_ids]
    if bad:
        problems.append(f"not ids from the list: {', '.join(bad)}")
    if len(set(comps)) > 6:
        problems.append("list at most 6 ids")
    # a compared point must involve one of the words the page is about
    if marks:
        unrelated = [c for c in comps if c in specs and not any(
            m in w or w in m for w in all_words(specs[c]) for m in marks)]
        if unrelated:
            problems.append(f"these points don't involve any of the words this page is about "
                            f"({', '.join(marks)}): {', '.join(unrelated)}. Leave them out; if no compared "
                            f'word has a point of its own, answer "compares": []')
    desc = parsed.get("description")
    if not isinstance(desc, str) or not desc.strip():
        problems.append('"description" must be a sentence or two')
    if not problems and comps and must_pass and all(c in specs for c in comps):
        # Only sides that have a rule are listed, so examples of the other side can't pass;
        # it's enough that some of the page's examples use a listed point (or a marked word).
        tests = [specs[c] for c in comps] + ([{"type": "any_word", "words": list(marks)}] if marks else [])
        if not any(passes({"type": "any_of", "tests": tests}, v) for _ex, v in must_pass):
            problems.append("none of the page's examples use the points you listed: "
                            + " / ".join(dict.fromkeys(ex.hanzi for ex, _v in must_pass[:6])))
    return problems


def decide_comparisons(db, cache, run, args, rules, fixes, ex_lists):
    """Comparison pages: the AI names the rules a page compares (only sides that have a rule)
    and says which uses count. Their filter is the compared rules' filters together."""
    all_rules = db.query(Rule).order_by(Rule.hsk_level, Rule.id).all()
    others = [r for r in all_rules if not is_comparison(r)]
    other_ids = {r.id for r in others}
    specs = {f.rule_id: f.test for f in db.query(RuleFilter).all() if f.kind == "test" and f.test}
    todo = []
    for rule in rules:
        if not is_comparison(rule) or rule.id in fixes:
            continue
        f = db.get(RuleFilter, rule.id)
        if f and f.kind == "comparison" and f.status == "passed" and not args.redo \
                and not args.redo_comparisons \
                and all(c in other_ids for c in f.compares or []):
            continue
        shown, must_pass, _wrong = ex_lists(rule)
        todo.append({"rule": rule, "shown": shown, "correct": must_pass, "problems": None, "last": None})
    run.stats["comparison rules to decide"] = len(todo)
    for attempt in (1, 2):
        if not todo:
            break
        for item in todo:
            item["req"] = ai.Request(TASK, ai.SONNET_MODEL, PROMPT_VERSION,
                                     build_comparison_prompt(item["rule"], item["shown"], others,
                                                             item["problems"], item["last"]),
                                     MAX_TOKENS_FILTER)
        by_key = {}
        for item in todo:
            by_key.setdefault(item["req"].key, []).append(item)
        retry = []

        def handle(chunk, answers):
            for req in chunk:
                for item in by_key.get(req.key, []):
                    rule, found = item["rule"], answers.get(req.key) or []
                    if not found:
                        if attempt == 1 and not args.estimate and ai.unreadable(cache, req):
                            item["problems"], item["last"] = ["your answer was cut off or empty; answer again"], None
                            retry.append(item)
                        continue
                    chosen, problems = None, None
                    for ans in found:
                        probs = check_comparison(ans.parsed, other_ids, specs, item["correct"],
                                                 page_marks(rule))
                        if not probs:
                            chosen = ans
                            break
                        ai.mark(cache, ans.id, False, probs)
                        problems = problems or probs
                    if chosen:
                        ai.mark(cache, chosen.id, True)
                        comps = list(dict.fromkeys(chosen.parsed["compares"]))
                        set_filter(db, rule.id, kind="comparison", test=marks_test(rule), compares=comps,
                                   description=chosen.parsed["description"].strip(), status="passed",
                                   problems=[], pass_share=None, needs=None,
                                   model=ai.SONNET_MODEL, ai_answer_id=chosen.id)
                        run.decided(f"{rule.id} {rule.title}: compares {', '.join(comps)}: "
                                    f"{chosen.parsed['description'].strip()}")
                        run.stats["filters: comparison"] += 1
                    elif attempt == 1:
                        item["problems"], item["last"] = problems, found[0].parsed
                        retry.append(item)
                    else:
                        set_filter(db, rule.id, kind="none", test=None, compares=None, status="rejected",
                                   problems=problems, pass_share=None, description=None, needs=None,
                                   model=ai.SONNET_MODEL, ai_answer_id=found[0].id)
                        run.logger.warning("%s %s: no acceptable comparison rule: %s", rule.id, rule.title, problems)
                        run.stats["filters: rejected"] += 1
            cache.commit()
            if not args.estimate:
                db.commit()

        unique = list({item["req"].key: item["req"] for item in todo}.values())
        ai.ask_each_chunk(run, cache, unique, handle, batch=args.batch, wait_minutes=args.wait,
                          label=f"comparison rules (attempt {attempt})")
        todo = retry


# --------------------------------------------------------------------------- main

def set_filter(db, rule_id, **fields):
    f = db.get(RuleFilter, rule_id)
    if f is None:
        f = RuleFilter(rule_id=rule_id, kind=fields.get("kind", "none"), status=fields.get("status", "rejected"))
        db.add(f)
    if fields.get("test") != f.test:                 # a new test must be re-verified as a shortcut
        f.shortcut = f.shortcut_fires = f.shortcut_agree = f.shortcut_disagree = None
    for k, v in fields.items():
        setattr(f, k, v)
    return f


def mark_shortcuts(db, run):
    filters = db.query(RuleFilter).all()
    words_of = {f.rule_id: all_words(f.test) for f in filters if f.kind == "test" and f.test}
    for f in filters:
        words = test_words(f.test) if f.kind == "test" else None
        if not words:
            f.shortcut = None
            continue
        others = set().union(*(w for rid, w in words_of.items() if rid != f.rule_id))
        exclusive = not any(w in o or o in w for w in words for o in others)
        if not exclusive:
            f.shortcut = None
        elif f.shortcut is None:
            f.shortcut = "candidate"
        if f.shortcut:
            run.stats[f"shortcuts: {f.shortcut}"] += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--rule", help="only this rule id")
    parser.add_argument("--redo", action="store_true",
                        help="re-decide every rule (saved answers are still re-checked first)")
    parser.add_argument("--redo-comparisons", action="store_true",
                        help="re-decide only the comparison rules")
    args = parser.parse_args()
    ai.require_client(args)
    run = Run("write_filters", estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        views, sample = load_views(db)
        if not sample:
            raise SystemExit("No split sentences yet. Run build_pool and split_words first.")
        rules = db.query(Rule).order_by(Rule.hsk_level, Rule.id).all()
        if args.rule:
            rules = [r for r in rules if r.id == args.rule]
        examples = {}
        for ex in db.query(RuleExample).all():
            examples.setdefault(ex.rule_id, []).append(ex)

        def ex_lists(rule):
            """(shown, must_pass, wrong). The prompt shows every correct example exactly as before
            (so saved answers still match); dialogue setup lines etc. don't have to pass."""
            exs = examples.get(rule.id, [])
            context = context_example_keys(exs)
            correct = [(ex, views[ex.key]) for ex in exs if ex.correct and ex.key in views]
            must_pass = [(ex, v) for ex, v in correct if ex.key not in context]
            missing = sum(1 for ex in exs if ex.correct and ex.key not in views)
            if missing:
                run.stats["correct examples not split (not checked)"] += missing
            return correct, must_pass, [ex for ex in exs if not ex.correct]

        # hand-written tests first
        fixes = load_json(RULE_FILTER_FIXES, {})
        for rid, spec in fixes.items():
            rule = db.get(Rule, rid)
            if rule is None:
                run.logger.warning("rule_filter_fixes.json: unknown rule %s", rid)
                continue
            if isinstance(spec, dict) and "compares" in spec:      # hand-written comparison rule
                set_filter(db, rid, kind="comparison", test=marks_test(rule), compares=list(spec["compares"]),
                           description=spec.get("description"), status="hand", problems=[], pass_share=None,
                           needs=None, model=None, ai_answer_id=None)
                run.stats["hand comparison rules"] += 1
                continue
            spec = spec.get("test", spec) if isinstance(spec, dict) else spec
            problems, share = check_test(spec, ex_lists(rule)[1], sample)
            set_filter(db, rid, kind="test", test=spec, status="hand", problems=problems, pass_share=share,
                       description=None, needs=None, model=None, ai_answer_id=None)
            if problems:
                run.logger.warning("hand test for %s has problems (kept anyway): %s", rid, problems)
            run.stats["hand tests"] += 1

        todo = []
        for rule in rules:
            if rule.id in fixes or is_comparison(rule):
                continue
            f = db.get(RuleFilter, rule.id)
            shown, must_pass, wrong = ex_lists(rule)
            if f and not args.redo:
                if f.status == "freeform":
                    continue
                # "rejected" and "too_loose" are decided again (saved answers are re-checked for free)
                if f.status == "passed":
                    problems, share = check_test(f.test, must_pass, sample)
                    if not problems:
                        f.pass_share = share
                        continue
                    run.logger.warning("%s: its test no longer passes (%s); deciding again", rule.id, problems)
            todo.append({"rule": rule, "shown": shown, "correct": must_pass, "wrong": wrong,
                         "problems": None, "last": None})
        if args.limit:
            todo = todo[:args.limit]
        run.stats["rules to decide"] = len(todo)
        if not args.estimate:
            ai.collect_pending(run, cache, TASK)

        for attempt in (1, 2):
            if not todo:
                break
            for item in todo:
                item["req"] = ai.Request(TASK, ai.SONNET_MODEL, PROMPT_VERSION,
                                         build_prompt(item["rule"], item["shown"], item["wrong"],
                                                      item["problems"], item["last"]),
                                         MAX_TOKENS_FILTER)
            by_key = {}
            for item in todo:
                by_key.setdefault(item["req"].key, []).append(item)
            retry = []

            def handle(chunk, answers):
                for req in chunk:
                    for item in by_key.get(req.key, []):
                        decide(item, answers.get(req.key) or [], attempt, retry)
                cache.commit()
                if not args.estimate:
                    db.commit()

            def decide(item, found, attempt, retry):
                rule = item["rule"]
                if not found:
                    if attempt == 1 and not args.estimate and ai.unreadable(cache, item["req"]):
                        item["problems"] = ["your answer was cut off or empty; answer again with a shorter test"]
                        item["last"] = None
                        retry.append(item)
                    return
                chosen, problems = None, None
                for ans in found:                    # newest first
                    probs, kind, share = check_answer(ans.parsed, item["correct"], sample)
                    if not probs:
                        chosen = (ans, kind, share)
                        break
                    ai.mark(cache, ans.id, False, probs)
                    problems = problems or probs     # the newest answer's problems
                if chosen:
                    ans, kind, share = chosen
                    ai.mark(cache, ans.id, True)
                    if kind == "test":
                        set_filter(db, rule.id, kind="test", test=ans.parsed["test"], status="passed",
                                   problems=[], pass_share=share, description=None, needs=None,
                                   model=ai.SONNET_MODEL, ai_answer_id=ans.id)
                        run.decided(f"{rule.id} {rule.title}: test {json.dumps(ans.parsed['test'], ensure_ascii=False)}")
                    else:
                        ff = ans.parsed["freeform"]
                        set_filter(db, rule.id, kind="freeform", test=None, status="freeform", problems=[],
                                   pass_share=None, description=ff["description"].strip(),
                                   needs=(ff.get("needs") or "").strip() or None,
                                   model=ai.SONNET_MODEL, ai_answer_id=ans.id)
                        run.decided(f"{rule.id} {rule.title}: freeform: {ff['description']}")
                    run.stats[f"filters: {kind}"] += 1
                elif attempt == 1:
                    item["problems"], item["last"] = problems, found[0].parsed
                    retry.append(item)
                else:
                    loose = _only_too_loose(found[0].parsed, item["correct"], sample)
                    if loose is not None:
                        # still better than being a candidate for every sentence
                        set_filter(db, rule.id, kind="test", test=found[0].parsed["test"], status="too_loose",
                                   problems=problems, pass_share=loose, description=None, needs=None,
                                   model=ai.SONNET_MODEL, ai_answer_id=found[0].id)
                        run.logger.warning("%s %s: kept a test that lets through %.0f%% of sentences",
                                           rule.id, rule.title, loose * 100)
                        run.stats["filters: too loose (kept)"] += 1
                        return
                    set_filter(db, rule.id, kind="none", test=None, status="rejected", problems=problems,
                               pass_share=None, description=None, needs=None,
                               model=ai.SONNET_MODEL, ai_answer_id=found[0].id)
                    run.logger.warning("%s %s: no acceptable test after 2 attempts: %s",
                                       rule.id, rule.title, problems)
                    run.stats["filters: rejected"] += 1

            unique = list({item["req"].key: item["req"] for item in todo}.values())
            ai.ask_each_chunk(run, cache, unique, handle, batch=args.batch, wait_minutes=args.wait,
                              label=f"filters (attempt {attempt})")
            todo = retry
            run.stats["filters retried"] += len(retry)

        decide_comparisons(db, cache, run, args, rules, fixes, ex_lists)
        mark_shortcuts(db, run)
        if args.estimate:
            db.rollback()
        else:
            db.commit()
            write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
