"""A3 (grammar), one rule at a time: the tagging method chosen after test_by_rule.

1. Code runs every rule's filter on each sentence in scope; the rules that pass are its
   candidates (rules of every level, so a sentence's level comes out right).
2. Shortcuts that were verified in the trial tag directly, without the AI.
3. For each candidate rule, the AI gets that rule's full description and the sentences that
   have it as a candidate, and answers yes or no for each sentence.
4. Once every candidate of a sentence has a verdict, the sentence's tags are rebuilt from the
   yes verdicts (any tags from the older all-at-once method are replaced).

Budget controls (experimental phase):
- Scope: by default only hsk-sentences-audio sentences whose words are all HSK 1–2
  (--sources, --max-word-level change that).
- --estimate: counts checks and requests and estimates the cost, without calling the AI.
- 80 sentences per request; each rule's description is a cached system prompt, so a rule with
  several requests pays full price for it once.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_by_rule --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_by_rule
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.set_levels

Saved verdicts are kept, so a rerun only checks pairs it hasn't seen (--redo checks the scope again).

--refresh (no AI): rebuild the tags of every tagged sentence from its saved verdicts and the
current filters, e.g. after tightening a filter in rule_filter_fixes.json (and rerunning
write_filters). Tags of rules whose filter no longer lets the sentence through are removed. A
sentence that now has a candidate without a verdict keeps its tags as they are.
"""
import argparse
from collections import defaultdict

from . import ai
from .common import Run, add_common_args
from .filters import test_words
from .models import (SentenceRule, Sentence, TagCheck, VocabEntry, cache_session, results_session)
from .reports import write_reports
from .tag_grammar import RuleBook, view_of
from .test_by_rule import read_answer, rule_detail
from .text import UNLEVELED

TASK = "tag_by_rule"
PROMPT_VERSION = 1
MAX_TOKENS = 3000
SENTENCES_PER_REQUEST = 80
METHOD = "by_rule"

# For --estimate only: $ per million tokens (input, output). Sonnet is your price ($2 / $10);
# Haiku is a guess. Cached reads cost CACHE_READ x input, cache writes CACHE_WRITE x input;
# batch mode (the default) halves everything.
PRICES = {"sonnet": (2.0, 10.0), "haiku": (1.0, 5.0)}
CACHE_READ, CACHE_WRITE, BATCH = 0.1, 1.25, 0.5
TOKENS_PER_CHAR = 0.52          # measured on this pipeline's prompts (Chinese + English)
OUTPUT_TOKENS_PER_PAIR = 15        # measured: about 14–16 per sentence-rule check


# ------------------------------------------------------------------------- prompt

def build_system(detail):
    text = "\n".join([
        "You are checking whether Chinese sentences use ONE grammar point.",
        "",
        detail,
        "",
        "For each sentence you get, judge by what the words are doing in that sentence:",
        '- "yes": it uses this grammar point;',
        '- "no": it doesn\'t.',
        "A sentence can use other grammar points as well; that doesn't matter here.",
        'For "yes", give the word or words in the sentence that carry the point.',
    ])
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def build_prompt(batch, problems=None):
    lines = ["Sentences:"]
    for n, s in enumerate(batch, 1):
        lines.append(f"{n}: {s.hanzi}" + (f"   ({s.english})" if s.english else ""))
    if problems:
        lines += ["", "Your last answer had problems; fix them:"] + [f"- {p}" for p in problems]
    lines += ["", "Respond with ONLY a JSON object, no other text: "
              '{"yes": {"1": ["在"]}, "no": [2, 3]} (every sentence number appears exactly once)']
    return "\n".join(lines)


# -------------------------------------------------------------------------- scope

def in_scope(db, args, entry_level):
    q = db.query(Sentence).filter(Sentence.status == "active", Sentence.split_status == "ok")
    sentences = q.order_by(Sentence.id).all()
    out = []
    for s in sentences:
        if "all" not in args.sources:
            if not (("hsa" in args.sources and s.is_hsa) or ("trial" in args.sources and s.in_trial)
                    or ("written" in args.sources and any(x.source == "written" for x in s.sources))):
                continue
        if args.max_word_level:
            levels = [entry_level.get(w.entry_id) or UNLEVELED for w in s.words if w.kind == "word"]
            if levels and max(levels) > args.max_word_level:
                continue
        out.append(s)
    return out[:args.limit] if args.limit else out


def estimate_cost(run, model_key, by_rule_requests, batch):
    p_in, p_out = PRICES[model_key]
    tokens_in = tokens_out = 0.0
    dollars = 0.0
    for system_chars, prompts in by_rule_requests.values():
        sys_tok = system_chars * TOKENS_PER_CHAR
        n = len(prompts)
        # first request writes the cached description, the rest read it
        dollars += sys_tok * (CACHE_WRITE + CACHE_READ * (n - 1)) * p_in / 1e6
        for prompt_chars, pairs in prompts:
            t_in = prompt_chars * TOKENS_PER_CHAR
            t_out = pairs * OUTPUT_TOKENS_PER_PAIR
            tokens_in += t_in
            tokens_out += t_out
            dollars += t_in * p_in / 1e6 + t_out * p_out / 1e6
    if batch:
        dollars *= BATCH
    run.stats["estimate: input tokens (not counting cached descriptions)"] = int(tokens_in)
    run.stats["estimate: output tokens"] = int(tokens_out)
    run.stats[f"estimate: cost in $ ({model_key}{', batch' if batch else ''}; prices in tag_by_rule.py)"] = \
        round(dollars, 2)


# --------------------------------------------------------------------------- main

def finalize(db, run, scope, cands_of, model):
    """Rebuild tags for sentences whose candidates all have verdicts."""
    checks = defaultdict(dict)
    sids = [s.id for s in scope]
    for c in db.query(TagCheck).filter(TagCheck.sentence_id.in_(sids)) if sids else []:
        checks[c.sentence_id][c.rule_id] = c
    for s in scope:
        cands = cands_of[s.id]
        have = checks.get(s.id, {})
        if any(r not in have for r in cands):
            run.stats["sentences still waiting for verdicts"] += 1
            continue
        for r in list(s.rules):
            if r.source in ("ai", "shortcut"):
                s.rules.remove(r)
        s.notes.clear()
        for rid in cands:
            c = have[rid]
            if c.verdict == "yes":
                s.rules.append(SentenceRule(rule_id=rid, source="shortcut" if c.model == "shortcut" else "ai",
                                            words=c.words or [], model=c.model, ai_answer_id=c.ai_answer_id))
                run.stats["tags"] += 1
        s.tag_status, s.tag_model = "tagged", f"{METHOD}:{model}"
        run.stats["sentences tagged"] += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--sources", nargs="+", choices=["hsa", "trial", "written", "all"], default=["hsa"],
                        help="which sentences: hsk-sentences-audio (default), krmanik/AllSet trial, or all")
    parser.add_argument("--max-word-level", type=int, default=2,
                        help="only sentences whose words are all at or below this HSK level (default 2; 0 = no limit)")
    parser.add_argument("--redo", action="store_true", help="check the scope again (drops its saved verdicts)")
    parser.add_argument("--refresh", action="store_true",
                        help="no AI: rebuild every tagged sentence's tags from saved verdicts and current filters")
    args = parser.parse_args()
    if args.refresh:
        args.estimate, args.redo = False, False
    else:
        ai.require_client(args)
    model = ai.MODELS[args.model]
    run = Run("tag_by_rule", estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        book = RuleBook(db, run)
        entry_level = {e.id: e.level for e in db.query(VocabEntry).all()}
        if args.refresh:
            scope = (db.query(Sentence).filter(Sentence.tag_status == "tagged", Sentence.split_status == "ok")
                     .order_by(Sentence.id).all())
        else:
            scope = in_scope(db, args, entry_level)
        run.stats["sentences in scope"] = len(scope)
        if args.redo and scope:
            db.query(TagCheck).filter(TagCheck.sentence_id.in_([s.id for s in scope])).delete(
                synchronize_session=False)
        done = {(c.sentence_id, c.rule_id) for c in db.query(TagCheck).filter(
            TagCheck.sentence_id.in_([s.id for s in scope]))} if scope else set()

        kept = {rid: f for rid, f in book.filters.items() if f.shortcut == "kept"}
        cands_of, todo = {}, defaultdict(list)
        for n, s in enumerate(scope, 1):
            if n % 2000 == 0:
                run.progress(f"finding candidates: {n}/{len(scope)} sentences")
            view = view_of(s)
            cands = book.candidates(view)
            cands_of[s.id] = cands
            run.stats["candidate pairs"] += len(cands)
            for rid in cands:
                if (s.id, rid) in done:
                    continue
                if rid in kept:
                    words = [w for w in (test_words(kept[rid].test) or []) if view.has_word(w)]
                    db.add(TagCheck(sentence_id=s.id, rule_id=rid, verdict="yes", words=words, model="shortcut"))
                    run.stats["pairs tagged by a shortcut (no AI)"] += 1
                    continue
                todo[rid].append(s)
        db.flush()
        if args.refresh:
            run.stats["pairs without a verdict (left alone: --refresh asks no AI)"] = sum(len(v) for v in todo.values())
            todo = {}
        run.stats["pairs to check with the AI"] = sum(len(v) for v in todo.values())

        requests, batches, sizes = [], {}, {}
        for rid, sents in todo.items():
            system = build_system(rule_detail(db, book, rid))
            prompts = []
            for k in range(0, len(sents), SENTENCES_PER_REQUEST):
                batch = sents[k:k + SENTENCES_PER_REQUEST]
                req = ai.Request(TASK, model, PROMPT_VERSION, build_prompt(batch), MAX_TOKENS, system=system)
                batches.setdefault(req.key, (rid, batch, system))
                requests.append(req)
                prompts.append((len(req.prompt), len(batch)))
            sizes[rid] = (len(system[0]["text"]), prompts)
        run.stats["requests"] = len(requests)
        estimate_cost(run, args.model, sizes, args.batch)
        if not args.estimate:
            ai.collect_pending(run, cache, TASK)

        for attempt in (1, 2):
            if not requests:
                break
            retry = []

            def handle(chunk, answers):
                for req in chunk:
                    rid, batch, system = batches[req.key]
                    found = answers.get(req.key) or []
                    if not found:
                        if attempt == 1 and not args.estimate and ai.unreadable(cache, req):
                            retry.append((rid, batch, system, ["your answer was cut off or empty; answer again"]))
                        continue
                    pairs = [(s, False) for s in batch]
                    verdicts, problems = read_answer(found[0].parsed, pairs, strict=(attempt == 1))
                    if problems and attempt == 1:
                        ai.mark(cache, found[0].id, False, problems)
                        retry.append((rid, batch, system, problems))
                        continue
                    ai.mark(cache, found[0].id, not problems, problems)
                    for n, s in enumerate(batch, 1):
                        if n not in verdicts:
                            run.stats["pairs left unanswered"] += 1
                            continue
                        verdict, words = verdicts[n]
                        verdict = "yes" if verdict == "yes" else "no"     # an "unsure" counts as no
                        db.add(TagCheck(sentence_id=s.id, rule_id=rid, verdict=verdict, words=words,
                                        model=model, ai_answer_id=found[0].id))
                        run.stats[f"verdicts: {verdict}"] += 1
                cache.commit()
                if not args.estimate:
                    db.commit()

            ai.ask_each_chunk(run, cache, requests, handle, batch=args.batch, wait_minutes=args.wait,
                              label=f"checking (attempt {attempt})")
            requests, batches = [], {}
            for rid, batch, system, problems in retry:
                req = ai.Request(TASK, model, PROMPT_VERSION, build_prompt(batch, problems), MAX_TOKENS,
                                 system=system)
                batches.setdefault(req.key, (rid, batch, system))
                requests.append(req)
            run.stats["requests retried"] += len(requests)

        db.flush()
        finalize(db, run, scope, cands_of, model)
        if args.estimate:
            db.rollback()
        else:
            db.commit()
            write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
