"""A3 (grammar): tag each sentence with the rules it uses, judged by what the words are
doing in that sentence.

1. Code runs every rule's filter; the rules that pass are the sentence's candidates.
   Rules with no runnable test (freeform / rejected) are candidates for every sentence.
2. The AI picks which candidates the sentence actually uses, naming the words that do the
   work. Code checks the answer: every picked rule was a candidate, the named words are in
   the sentence, every meaning question got one of its options. A sentence whose answer
   fails is asked again once on its own, saying why.
   A word whose meanings sit at different HSK levels gets its meaning picked in the same
   call (only when split_words couldn't take it from the old pipeline).
3. Shortcuts: with --scope trial (the default), shortcut candidates are still sent to the AI,
   and afterwards a shortcut is kept only if the AI agreed on every trial sentence where it
   fired. With --scope all, kept shortcuts tag directly and skip the AI.
4. Hand fixes from tag_fixes.json are applied last.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_grammar [--scope all] [--model sonnet] [--estimate]
Run after write_filters. Sentences already tagged are skipped (use --redo to tag again).
"""
import argparse
import re

from . import ai
from .common import TAG_FIXES, Run, add_common_args, load_json, sentence_key
from .filters import passes, test_words
from .models import (Rule, RuleExample, RuleFilter, Sentence, SentenceNote, SentenceRule, VocabEntry,
                     cache_session, prompt_examples, results_session)
from .reports import write_reports
from .text import SentView

TASK = "tag_grammar"
PROMPT_VERSION = 7
MAX_TOKENS_TAG = 4000
SENTENCES_PER_REQUEST = 8
# The full rule list is the same at the top of every request, sent as a cached system prompt:
# after the first request it is read from the prompt cache at a fraction of the price.


# -------------------------------------------------------------------------- setup

SUMMARY_CHARS = 200


def summary_line(page_text):
    """The page's first explanatory English sentence (skips headings, patterns and examples)."""
    for line in (page_text or "").splitlines():
        line = line.strip()
        letters = sum(c.isascii() and c.isalpha() for c in line)
        if len(line) >= 40 and letters >= 0.6 * len(line) and " " in line and "+" not in line:
            return line[:SUMMARY_CHARS] + ("…" if len(line) > SUMMARY_CHARS else "")
    return None


class RuleBook:
    def __init__(self, db, run):
        self.rules = {r.id: r for r in db.query(Rule).all()}
        self.filters = {f.rule_id: f for f in db.query(RuleFilter).all()}
        self.specs, self.always, self.comparisons = {}, [], {}
        for rid in self.rules:
            f = self.filters.get(rid)
            if f and f.kind == "test" and f.test:
                self.specs[rid] = f.test
        for rid in self.rules:
            f = self.filters.get(rid)
            if rid in self.specs:
                continue
            if f and f.kind == "comparison":
                comps = [c for c in (f.compares or []) if c in self.rules]
                self.comparisons[rid] = comps
                if all(c in self.specs for c in comps) and (comps or f.test):
                    # a candidate wherever any compared rule is, or a word the page marks appears
                    tests = [self.specs[c] for c in comps] + ([f.test] if f.test else [])
                    self.specs[rid] = {"type": "any_of", "tests": tests}
                    continue
            self.always.append(rid)
            if f is None:
                run.stats["rules with no filter yet (candidates everywhere)"] += 1
        run.stats["comparison rules"] = len(self.comparisons)
        run.stats["rules with a test"] = len(self.specs)
        run.stats["rules that are candidates everywhere"] = len(self.always)
        exs = {}
        for ex in db.query(RuleExample).all():
            exs.setdefault(ex.rule_id, []).append(ex)
        self.examples = exs

    def candidates(self, view):
        return sorted([rid for rid, spec in self.specs.items() if passes(spec, view)] + self.always)

    def describe(self, rid):
        r = self.rules[rid]
        exs = self.examples.get(rid, [])
        good = prompt_examples(exs)
        bad = [e for e in exs if not e.correct][:1]
        lines = [f"[{rid}] {r.title}"]
        about = summary_line(r.page_text)
        if about:
            lines.append(f"  about: {about}")
        if rid in self.comparisons:
            f = self.filters[rid]
            if self.comparisons[rid]:
                lines.append("  compares: " + "; ".join(f"[{c}] {self.rules[c].title}" for c in self.comparisons[rid]))
            if f.description:
                lines.append(f"  counts when: {f.description}")
        if r.patterns:
            lines.append("  pattern: " + " | ".join(r.patterns[:3]))
        if good:
            lines.append("  e.g. " + " | ".join(e.hanzi for e in good))
        if bad:
            lines.append("  wrong: ✗ " + bad[0].hanzi)
        return "\n".join(lines)


def view_of(s):
    return SentView(s.hanzi, [(w.text, w.kind) for w in s.words])


def meaning_questions(s):
    """{position: {"a": [entry ids], "b": [...]}} for words whose meaning (and so level) isn't decided."""
    return {w.position: w.options for w in s.words
            if w.kind == "word" and w.entry_id is None and w.options and len(w.options) > 1}


def describe_choice(entries, ids, max_meanings=4):
    parts = []
    for eid in ids:
        e = entries.get(eid)
        if e:
            parts.append(f"{e.numeric or '?'} {'; '.join((e.meanings or [])[:max_meanings]) or '(no meaning listed)'}")
    return " / ".join(dict.fromkeys(parts))


# ------------------------------------------------------------------------- prompt

INSTRUCTIONS = (
    "You are tagging Chinese sentences with the grammar points they use. Below is the list of "
    "grammar points. Each sentence you get lists the grammar points it MIGHT use; pick the ones it "
    "actually uses. Judge by what the words are doing in that sentence, not by whether a word "
    "appears (了 for a finished action is not 了 for a change; 在 as \"at\" is not 在 for an action "
    "in progress).\n"
    "Pick EVERY point the sentence fits. Many points below are close relatives: the basic and the "
    "advanced version of a point, a specific use and an overview page of the same word, several uses "
    "of one word (要 for 'want' and 要 for 'going to'), or a \"Comparing …\" point. When a sentence "
    "fits more than one of them, pick each one it fits. Never drop a specific point in favour of a "
    "broader or more advanced one; a sentence that fits the basic version gets the basic version.\n"
    "If a sentence uses one of the points a \"Comparing …\" point compares, in the sense its description "
    "gives, tag the \"Comparing …\" point too. One of the compared words is enough; it does not need both.\n"
    "Answer for EVERY point in a sentence's \"Might use\" list, by its number in that list: put it "
    "under \"yes\" (as the number and its id, with the word or words in the sentence that carry it) or "
    "under \"no\" (the number). Don't skip any.\n"
    "If a sentence clearly uses a grammar point from the list below that is NOT among its "
    "candidates, name it in a few words in \"missing\"; otherwise leave \"missing\" out."
)


def build_system(book):
    """The fixed part of every request: instructions + every rule. Cached by the API."""
    text = INSTRUCTIONS + "\n\nGrammar points:\n" + "\n".join(
        book.describe(rid) for rid in sorted(book.rules))
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def build_prompt(group, book, entries, problems=None):
    lines = ["Sentences:"]
    for sid, item in group.items():
        s = item["s"]
        lines.append(f"{sid}: {s.hanzi}")
        if s.english:
            lines.append(f"  English: {s.english}")
        lines.append("  Words: " + " | ".join(f"{w.position}:{w.text}" for w in s.words if w.kind != "punct"))
        lines.append("  Might use: " + (", ".join(f"{n} {rid}" for n, rid in enumerate(item["cands"], 1))
                                        or "(none)"))
        for pos, opts in item["readings"].items():
            word = next(w.text for w in s.words if w.position == pos)
            lines.append(f"  Which meaning of #{pos} {word}: "
                         + " | ".join(f"{k}) {describe_choice(entries, ids)}" for k, ids in opts.items()))
    if problems:
        lines += ["", "Your last answer had problems; fix them:"] + [f"- {p}" for p in problems]
    lines += ["", "Respond with ONLY a JSON object, no other text: "
              '{"s1": {"yes": {"2 ASG846EA": ["在"]}, "no": [1, 3, 4], "meanings": {"3": "a"}, "missing": "…"}}'
              ' (use the numbers from each sentence\'s "Might use" list; in "yes" write the number AND its id; '
              'every number goes in "yes" or "no"; "meanings" only for the words asked about: '
              'word number → option letter)']
    return "\n".join(lines)


def _norm_readings(readings):
    return {str(k).strip().lstrip("#"): v for k, v in readings.items()}


def _in_order(bit, plain):
    """The characters of bit appear in the sentence in this order (so 打电话 is found in 打过电话)."""
    i = 0
    for ch in bit:
        i = plain.find(ch, i)
        if i < 0:
            return False
        i += 1
    return True


SLIPS = {"checked": 0, "slipped": 0}       # "yes" answers whose number and id disagree (this run)


def _to_id(key, cands, count=False):
    """A "Might use" answer → rule id. Accepts "2 ASGxxxx" (number + echoed id), "2", or an id.
    When the number and the echoed id disagree, the id wins (it names the rule meant) and the
    disagreement is counted as a numbering slip."""
    k = str(key).strip()
    m = re.match(r"^(\d+)\s*[:.=\- ]?\s*(ASG\w+)$", k, re.I)
    if m:
        n, rid = int(m.group(1)), m.group(2).upper()
        by_number = cands[n - 1] if 1 <= n <= len(cands) else None
        if count:
            SLIPS["checked"] += 1
            SLIPS["slipped"] += by_number != rid
        if by_number != rid:
            return rid if rid in cands else (by_number or rid)
        return rid
    k = re.sub(r"\s", "", k)
    if k.isdigit() and 1 <= int(k) <= len(cands):
        return cands[int(k) - 1]
    return k


def _yes_no(part, cands, count=False):
    """(yes: {rule id: words}, no: [rule ids]) from an answer that uses candidate numbers (or ids).
    count: tally numbering slips (only when the tags are being saved)."""
    yes = part.get("yes")
    if isinstance(yes, dict):
        yes = {_to_id(k, cands, count): v for k, v in yes.items()}
    elif isinstance(part.get("rules"), list):
        yes = {_to_id(r.get("id"), cands): r.get("words", []) for r in part["rules"] if isinstance(r, dict)}
    else:
        yes = None
    no = part.get("no")
    no = [_to_id(x, cands) for x in no] if isinstance(no, list) else None
    return yes, no


def tag_problems(part, item, strict=True):
    """(problems with the whole answer, {rule id: problem} for bad "yes" tags) for one sentence.
    strict: every candidate must be answered (yes or no)."""
    s = item["s"]
    if not isinstance(part, dict):
        return ["missing"], {}
    yes, no = _yes_no(part, item["cands"])
    if yes is None:
        return ['"yes" must be an object: {"ASG…": ["word", …]}'], {}
    fatal = []
    if no is None:
        if strict:
            fatal.append('"no" must be a list of ids')
        no = []
    plain = re.sub(r"\s", "", s.hanzi)
    bad = {}
    for rid, words in yes.items():
        if rid not in item["cands"]:
            bad[rid] = f'{rid} is not in this sentence\'s "Might use" list'
            continue
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            bad[rid] = f'{rid}: the words must be a list of text'
            continue
        missing = [bit for w in words for bit in re.split(r"…+|\.\.\.+|\s+", w)
                   if bit and not _in_order(bit, plain)]
        if missing:
            bad[rid] = f'{rid}: "{missing[0]}" is not in the sentence'
    if strict:
        unanswered = [c for c in item["cands"] if c not in yes and c not in no]
        if unanswered:
            fatal.append("no yes/no answer for: " + ", ".join(unanswered))
        both = [c for c in yes if c in no]
        if both:
            fatal.append("both yes and no for: " + ", ".join(both))
    readings = part.get("meanings") or {}
    if not isinstance(readings, dict):
        return fatal + ['"meanings" must be an object'], bad
    readings = _norm_readings(readings)
    for pos, opts in item["readings"].items():
        val = readings.get(str(pos))
        if not isinstance(val, str) or val.replace(" ", "").lower() not in opts:
            fatal.append(f"word #{pos}: meaning must be one of the letters {list(opts)}")
    if "missing" in part and part["missing"] is not None and not isinstance(part["missing"], str):
        fatal.append('"missing" must be text')
    return fatal, bad


def check_part(part, item):
    fatal, bad = tag_problems(part, item)
    return fatal + list(bad.values())


def apply_part(db, run, item, part, model, answer_id):
    s = item["s"]
    yes, _no = _yes_no(part, item["cands"], count=True)
    for rid, words in (yes or {}).items():
        s.rules.append(SentenceRule(rule_id=rid, source="ai", words=list(words or []),
                                    model=model, ai_answer_id=answer_id))
        run.decided(f"sentence {s.id} {s.hanzi}: uses {rid} ({' '.join(words or [])})")
    readings = _norm_readings(part.get("meanings") or {})
    for w in s.words:
        if w.position in item["readings"]:
            val = readings[str(w.position)].replace(" ", "").lower()
            w.entry_id, w.decided_by = w.options[val][0], "ai"
            run.decided(f"sentence {s.id} {s.hanzi}: {w.text} meaning {val} ({w.entry_id})")
    if isinstance(part.get("missing"), str) and part["missing"].strip():
        s.notes.append(SentenceNote(kind="not_in_list", note=part["missing"].strip(),
                                    ai_answer_id=answer_id))
        run.stats["sentences where the AI saw a rule not in its list"] += 1
    s.tag_status, s.tag_model = "tagged", model
    run.stats["sentences tagged by AI"] += 1


# ----------------------------------------------------------------------- grouping

def make_groups(items):
    """SENTENCES_PER_REQUEST sentences per request, in sentence order (stable across reruns)."""
    items = sorted(items, key=lambda it: it["s"].id)
    return [{f"s{i + 1}": it for i, it in enumerate(items[k:k + SENTENCES_PER_REQUEST])}
            for k in range(0, len(items), SENTENCES_PER_REQUEST)]


# ---------------------------------------------------------------------- shortcuts

def verify_shortcuts(db, run, book):
    """Trial: a shortcut is kept only if the AI agreed on every trial sentence where it fired."""
    shortcut_filters = [f for f in book.filters.values() if f.shortcut in ("candidate", "kept", "dropped", "untested")]
    if not shortcut_filters:
        return
    trial = (db.query(Sentence).filter(Sentence.in_trial.is_(True), Sentence.tag_status == "tagged",
                                       Sentence.tag_model.isnot(None)).all())
    ai_tags = {}
    for sid, rid in db.query(SentenceRule.sentence_id, SentenceRule.rule_id).filter_by(source="ai"):
        ai_tags.setdefault(sid, set()).add(rid)
    views = [(s, view_of(s), ai_tags.get(s.id, set())) for s in trial]
    for f in shortcut_filters:
        fired = [(s, ai_rules) for s, v, ai_rules in views if passes(f.test, v)]
        disagree = [s.id for s, ai_rules in fired if f.rule_id not in ai_rules]
        f.shortcut_fires, f.shortcut_agree = len(fired), len(fired) - len(disagree)
        f.shortcut_disagree = disagree[:20]
        f.shortcut = "untested" if not fired else ("dropped" if disagree else "kept")
        run.stats[f"shortcuts {f.shortcut}"] += 1


def shortcut_rows(db, s, view, book):
    """--scope all: tag kept shortcuts directly. Returns the rule ids tagged."""
    done = []
    for rid, f in book.filters.items():
        if f.shortcut == "kept" and passes(f.test, view):
            words = [w for w in (test_words(f.test) or []) if view.has_word(w)]
            s.rules.append(SentenceRule(rule_id=rid, source="shortcut", words=words))
            done.append(rid)
    return done


# ---------------------------------------------------------------------- hand fixes

def apply_tag_fixes(db, run, rule_ids):
    """tag_fixes.json: {"<sentence text or id>": {"add": ["ASG…"], "remove": ["ASG…"]}}"""
    fixes = load_json(TAG_FIXES, {})
    db.query(SentenceRule).filter(SentenceRule.source.in_(["hand", "hand_remove"])).delete(synchronize_session=False)
    for ref, fix in fixes.items():
        s = (db.get(Sentence, int(ref)) if str(ref).isdigit()
             else db.query(Sentence).filter_by(key=sentence_key(ref)).first())
        if s is None:
            run.logger.warning("tag_fixes.json: no sentence %r", ref)
            continue
        for source, field in (("hand", "add"), ("hand_remove", "remove")):
            for rid in fix.get(field, []):
                if rid not in rule_ids:
                    run.logger.warning("tag_fixes.json: unknown rule %s", rid)
                    continue
                db.add(SentenceRule(sentence_id=s.id, rule_id=rid, source=source))
                run.stats[f"hand fixes: {field}"] += 1


# --------------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True, scope=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--redo", action="store_true", help="tag the sentences in scope again")
    parser.add_argument("--label", nargs="+", metavar="RULE",
                        help="only sentences labelled with these rules (a cheap check of a prompt change)")
    args = parser.parse_args()
    ai.require_client(args)
    model = ai.MODELS[args.model]
    run = Run("tag_grammar", estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        book = RuleBook(db, run)
        entries = {e.id: e for e in db.query(VocabEntry).all()}
        q = db.query(Sentence).filter(Sentence.status == "active", Sentence.split_status == "ok")
        if args.scope == "trial":
            q = q.filter(Sentence.in_trial.is_(True))
        if not args.redo:
            q = q.filter((Sentence.tag_status.is_(None)) | (Sentence.tag_status == "failed"))
        sentences = q.order_by(Sentence.id).all()
        if args.label:
            wanted = set(args.label)
            labelled = {sid for sid, rid in db.query(SentenceRule.sentence_id, SentenceRule.rule_id)
                        .filter_by(source="label") if rid in wanted}
            sentences = [s for s in sentences if s.id in labelled]
        if args.limit:
            sentences = sentences[:args.limit]
        run.stats["sentences in scope"] = len(sentences)

        items = []
        for n, s in enumerate(sentences, 1):
            if n % 2000 == 0:
                run.progress(f"finding candidates: {n}/{len(sentences)} sentences")
            if args.redo or s.tag_status == "failed":
                for r in list(s.rules):
                    if r.source in ("ai", "shortcut"):
                        s.rules.remove(r)
                s.notes.clear()
                for w in s.words:
                    if w.decided_by == "ai":
                        w.entry_id = w.decided_by = None
                s.tag_status = s.tag_model = None
            view = view_of(s)
            cands = book.candidates(view)
            if args.scope == "all":
                done = shortcut_rows(db, s, view, book)
                if done:
                    run.stats["sentences with shortcut tags"] += 1
                    cands = [c for c in cands if c not in done]
            readings = meaning_questions(s)
            if not cands and not readings:
                s.tag_status = "tagged"
                run.stats["sentences tagged without AI"] += 1
                continue
            run.stats["candidates per sentence (total)"] += len(cands)
            items.append({"s": s, "cands": cands, "readings": readings})
        db.flush()
        run.stats["sentences sent to the AI"] = len(items)
        if not args.estimate:
            ai.collect_pending(run, cache, TASK)

        system = build_system(book)
        run.stats["rule list characters (cached, sent with every request)"] = len(system[0]["text"])
        todo = make_groups(items)
        for attempt in (1, 2):
            if not todo:
                break
            groups = {}
            for group in todo:
                problems = next(iter(group.values())).get("problems") if attempt == 2 else None
                req = ai.Request(TASK, model, PROMPT_VERSION, build_prompt(group, book, entries, problems),
                                 MAX_TOKENS_TAG, system=system)
                groups.setdefault(req.key, (req, group))
            retry = []

            def handle(chunk, answers):
                for req in chunk:
                    _req, group = groups[req.key]
                    found = answers.get(req.key) or []
                    if not found:
                        if attempt == 1 and not args.estimate and ai.unreadable(cache, req):
                            for item in group.values():   # cut off: ask again, one sentence at a time
                                item["problems"] = ["your answer was cut off or empty; answer again"]
                                retry.append({"s1": item})
                        continue
                    for sid, item in group.items():
                        chosen, problems = None, None
                        for ans in found:
                            probs = check_part((ans.parsed or {}).get(sid), item)
                            if not probs:
                                chosen = ans
                                break
                            problems = problems or probs
                        if chosen is None:
                            ai.mark(cache, found[0].id, False, problems)
                            if attempt == 1:
                                item["problems"] = problems
                                retry.append({"s1": item})
                                continue
                            # second attempt: keep the good tags, drop only the bad ones
                            part = (found[0].parsed or {}).get(sid)
                            fatal, bad = tag_problems(part, item, strict=False)   # unanswered → no
                            if fatal:
                                item["s"].tag_status = "failed"
                                run.error(f"sentence {item['s'].id} {item['s'].hanzi}: no usable answer: {fatal}")
                                continue
                            yes, _no = _yes_no(part, item["cands"])
                            kept = dict(part, yes={k: v for k, v in yes.items() if k not in bad})
                            for msg in bad.values():
                                run.decided(f"sentence {item['s'].id} {item['s'].hanzi}: dropped tag: {msg}")
                                item["s"].notes.append(SentenceNote(kind="dropped_tag", note=msg,
                                                                    ai_answer_id=found[0].id))
                            run.stats["tags dropped (rest of the answer kept)"] += len(bad)
                            try:
                                with db.begin_nested():
                                    apply_part(db, run, item, kept, model, found[0].id)
                            except Exception as e:
                                run.error(f"sentence {item['s'].id}: {e!r}")
                            continue
                        ai.mark(cache, chosen.id, True)
                        try:
                            with db.begin_nested():
                                apply_part(db, run, item, chosen.parsed[sid], model, chosen.id)
                        except Exception as e:
                            run.error(f"sentence {item['s'].id}: {e!r}")
                cache.commit()
                if not args.estimate:
                    db.commit()                       # tags saved as each chunk finishes

            ai.ask_each_chunk(run, cache, [req for req, _g in groups.values()], handle, batch=args.batch,
                              wait_minutes=args.wait, label=f"tagging (attempt {attempt})")
            todo = retry
            run.stats["sentences retried"] += len(retry)

        if SLIPS["checked"]:
            run.stats["saved yes answers with an id echo"] = SLIPS["checked"]
            run.stats["numbering slips (number and id disagreed; id used)"] = SLIPS["slipped"]
        if args.scope == "trial" and not args.estimate:
            db.flush()
            verify_shortcuts(db, run, book)
        if args.estimate:
            db.rollback()
        else:
            apply_tag_fixes(db, run, set(book.rules))
            db.commit()
            write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
