"""Fix poor English translations with the AI.

Checks the English of sentences whose English comes from one source (default: krmanik, i.e.
sentences with a krmanik source and no hsk-sentences-audio source). For each sentence the AI
sees the Chinese, the source's English and the grammar point the sentence is an example of,
and either keeps the English or writes a better one.

A new translation is stored in `english_ai` and shown as `english`; the source's version
moves to `english_alt`. build_pool keeps `english_ai`, so a rebuild doesn't undo the fixes
(and rerunning this script after a rebuild costs nothing: the answers are cached).

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.retranslate --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.retranslate

Every change is listed in reports/retranslations.csv for spot checks.
"""
import argparse
import csv

from . import ai
from .common import REPORTS_DIR, SOURCE_PRIORITY, Run, add_common_args, chunked, has_cjk
from sqlalchemy.orm import selectinload

from .models import Rule, Sentence, cache_session, results_session
from .tag_by_rule import BATCH, PRICES, TOKENS_PER_CHAR

TASK = "retranslate"
PROMPT_VERSION = 1
SENTENCES_PER_REQUEST = 20
MAX_TOKENS = 2500
OUTPUT_TOKENS_PER_SENTENCE = 15     # rough: most answers are {"ok": true}

SYSTEM = """You check English translations of Chinese example sentences for a Mandarin learning app \
(learners up to HSK 4, who read the English to understand the Chinese).

For each numbered sentence you get the Chinese, its current English, and the grammar point it was \
written to show. Answer {"ok": true} if the English is accurate and natural. Otherwise answer \
{"english": "<a better translation>"}.

A good translation:
- says what the Chinese says: nothing missing, nothing added, no misreadings
- reads as natural English
- keeps the meaning the grammar point is about visible where English can show it (for example \
a change of state with 了, an experience with 过, a result or a possibility)
- gives the translation only: no notes, no brackets with explanations, no pinyin
- writes names in pinyin as the usual English spelling

Only replace translations that are wrong, misleading or clearly unnatural. A different but \
equally good wording is not a reason to change one.

Reply with one JSON object and nothing else: {"1": {...}, "2": {...}, ...}, one entry per \
numbered sentence."""


def english_source(s):
    """The source's own English (what this script judges). Databases built before the
    english_source column only have `english`, which is the source's until a fix is applied."""
    if s.english_source is not None:
        return s.english_source
    return None if s.english_ai else s.english


def in_scope(db, args):
    out = []
    rank = {src: i for i, src in enumerate(SOURCE_PRIORITY)}
    q = (db.query(Sentence).options(selectinload(Sentence.sources))
         .filter(Sentence.status != "dropped").order_by(Sentence.id))
    for s in q:
        srcs = {x.source for x in s.sources}
        if srcs and min(srcs, key=rank.get) == args.source:
            out.append(s)
    return out[:args.limit] if args.limit else out


def label_titles(s, titles):
    names = []
    for x in s.sources:
        t = titles.get(x.label_rule_id)
        if t and t not in names:
            names.append(t)
    return names


def make_prompt(group, titles_of):
    lines = []
    for n, s in group.items():
        lines.append(f"{n}. Chinese: {s.hanzi}")
        lines.append(f"   English: {english_source(s) or '(none)'}")
        if titles_of[s.id]:
            lines.append(f"   Grammar point: {'; '.join(titles_of[s.id])}")
    return "\n".join(lines)


def check(item):
    """Problems with one sentence's answer (empty list = usable)."""
    if not isinstance(item, dict):
        return ["missing or not an object"]
    if item.get("ok") is True and "english" not in item:
        return []
    e = item.get("english")
    if not isinstance(e, str) or not e.strip():
        return ['give {"ok": true} or {"english": "..."}']
    if has_cjk(e):
        return ["the English contains Chinese characters"]
    if len(e) > 400:
        return ["the English is too long"]
    return []


def estimate(run, requests, model_key, batch):
    p_in, p_out = PRICES[model_key]
    t_in = sum(len(r.prompt) + len(SYSTEM) for r in requests) * TOKENS_PER_CHAR
    t_out = sum(len(r.meta["group"]) for r in requests) * OUTPUT_TOKENS_PER_SENTENCE
    dollars = (t_in * p_in + t_out * p_out) / 1e6 * (BATCH if batch else 1)
    run.stats["estimate: input tokens"] = int(t_in)
    run.stats["estimate: output tokens"] = int(t_out)
    run.stats[f"estimate: cost in $ ({model_key}{', batch' if batch else ''})"] = round(dollars, 2)


def apply(run, s, item, changes):
    if "english" in item:
        new = item["english"].strip()
        old = english_source(s)
        if new == (old or "").strip():
            s.english_ai = None
            run.stats["translations kept"] += 1
            return
        if s.english_ai != new:
            changes.append([s.id, s.hanzi, old, new])
        s.english_source = old
        s.english_ai = new
        s.english = new
        s.english_alt = [e for e in [old, *(s.english_alt or [])] if e and e != new]
        s.english_alt = list(dict.fromkeys(s.english_alt))
        run.stats["translations replaced"] += 1
    else:
        if s.english_ai:                                 # an earlier fix is no longer suggested
            s.english = english_source(s)
            s.english_alt = [e for e in (s.english_alt or []) if e != s.english]
            s.english_ai = None
        run.stats["translations kept"] += 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--source", choices=SOURCE_PRIORITY, default="krmanik",
                        help="check sentences whose English comes from this source (default krmanik)")
    args = parser.parse_args()
    ai.require_client(args)
    model = ai.MODELS[args.model]
    run = Run("retranslate", estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        titles = {r.id: r.title for r in db.query(Rule)}
        scope = in_scope(db, args)
        run.stats["sentences in scope"] = len(scope)
        titles_of = {s.id: label_titles(s, titles) for s in scope}
        if not args.estimate:
            ai.collect_pending(run, cache, TASK)

        changes = []
        todo = [(s, None) for s in scope]
        for attempt in (1, 2):
            if not todo:
                break
            size = SENTENCES_PER_REQUEST if attempt == 1 else 1
            requests = []
            for chunk in chunked(todo, size):
                group = {str(i + 1): s for i, (s, _p) in enumerate(chunk)}
                prompt = make_prompt(group, titles_of)
                if attempt == 2 and chunk[0][1]:
                    prompt += "\n\nYour last answer for this sentence had a problem: " + "; ".join(chunk[0][1])
                requests.append(ai.Request(TASK, model, PROMPT_VERSION, prompt, MAX_TOKENS, system=SYSTEM,
                                           meta={"group": group}))
            if args.estimate:
                estimate(run, requests, args.model, args.batch)
            retry = []

            def handle(chunk, answers):
                for req in chunk:
                    found = answers.get(req.key) or []
                    for n, s in req.meta["group"].items():
                        chosen, problems = None, ["no answer"]
                        for ans in found:
                            problems = check((ans.parsed or {}).get(n))
                            if not problems:
                                chosen = ans
                                break
                        if chosen is None:
                            if found or (not args.estimate and ai.unreadable(cache, req)):
                                if attempt == 1:
                                    retry.append((s, problems))
                                else:
                                    run.error(f"sentence {s.id} {s.hanzi}: no usable answer ({problems})")
                            continue
                        ai.mark(cache, chosen.id, True)
                        apply(run, s, chosen.parsed[n], changes)
                cache.commit()
                if not args.estimate:
                    db.commit()

            unique = list({r.key: r for r in requests}.values())
            ai.ask_each_chunk(run, cache, unique, handle, batch=args.batch, wait_minutes=args.wait,
                              label=f"translations (attempt {attempt})")
            todo = retry
            run.stats["sentences asked again"] += len(retry)

        if not args.estimate:
            db.commit()
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            with open(REPORTS_DIR / "retranslations.csv", "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["sentence", "hanzi", "old english", "new english"])
                w.writerows(changes)
            run.stats["changes listed in reports/retranslations.csv"] = len(changes)
    run.write_summary()


if __name__ == "__main__":
    main()
