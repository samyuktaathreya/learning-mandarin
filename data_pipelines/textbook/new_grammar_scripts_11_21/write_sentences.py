"""Step 12: the AI writes sentences for the gaps build_units found (reports/units/ai_plan.csv).

For each selected unit with gaps, one request: the unit's targets (each rule with a short
description and examples, each word with its pinyin and meaning, and how many sentences each
needs), the words allowed there (everything taught by that unit, plus the targets) and the
grammar allowed there (lower levels, plus this level's rules introduced so far). The AI writes
each sentence with an English translation.

Written sentences join the pool as an ordinary source ("written") and go through the same steps
as every other sentence. A full round:

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.write_sentences --level 2 --units 1-5 --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.write_sentences --level 2 --units 1-5
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.split_words
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_by_rule --sources written --max-word-level 0 --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_by_rule --sources written --max-word-level 0
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.set_levels
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_meanings --estimate
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_meanings
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_units
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.write_sentences --level 2 --units 1-5 --report

Every run first checks what became of the sentences written so far and writes the debugging
report (reports/written/: written.csv, one row per sentence; summary.md). A sentence is kept if
it came out at the level it was written for, with its target (the rule, or the word in the
right meaning); otherwise the report says why it failed. Running write_sentences again (without
--report) writes a second round for the gaps that are left: the one retry. A target still short
after two rounds is listed as given up.
"""
import argparse
import csv
from collections import Counter, defaultdict

from . import ai
from .common import REPORTS_DIR, Run, add_common_args, clean_hanzi, has_cjk, load_json, sentence_key
from .meanings import load_choices, load_meanings, meanings_hash, word_token
from .models import (KnownName, Rule, Sentence, SentenceSource, Unit, UnitGap, UnitRule, UnitSentence, UnitWord,
                     VocabEntry, WordMeaning, WrittenSentence, cache_session, prompt_examples, results_session)
from .reports import final_tags
from .rule_levels import effective_rule_levels, word_levels
from .set_levels import LEVEL_EXEMPT_FILE
from .tag_by_rule import BATCH, PRICES, TOKENS_PER_CHAR

TASK = "write_sentences"
PROMPT_VERSION = 2
MAX_TOKENS = 8000
MAX_ROUNDS = 2                       # the first round and one retry
WORDS_PER_SENTENCE = {1: 12, 2: 15, 3: 18, 4: 20}
OUTPUT_TOKENS_PER_SENTENCE = 45
WRITTEN_DIR = REPORTS_DIR / "written"

SYSTEM = """You write example sentences for an HSK textbook (a Mandarin learning app). Each request is \
for one unit of one HSK level and lists targets: grammar points (r1, r2, …) and words (w1, w2, …), each with how \
many sentences to write for it.

Rules for every sentence:
- Use only words from the allowed word list, plus the target words. Numbers are fine.
- Use no names of people or places that aren't in the word list; use pronouns, family words or \
job words instead.
- Use only grammar from the allowed grammar list (simple statements, questions and other basic \
patterns of lower levels are fine). Avoid every grammar point listed as not taught yet.
- A sentence for a grammar target must clearly use that grammar point. A sentence for a word \
target must use that word with the meaning given.
- Every sentence must suit an HSK textbook at that level: the kind of sentence a learner at that \
level would meet in class.
- Write natural, everyday sentences, one sentence each, of at most the given number of words. \
Vary them: statements, questions, things people say; don't copy the examples or repeat one \
pattern.
- Give each sentence a natural English translation.

Reply with one JSON object and nothing else, with exactly the requested number of sentences for \
every target:
{"sentences": [{"target": "r1", "chinese": "…", "english": "…"}, {"target": "w1", "chinese": "…", "english": "…"}]}"""


# ------------------------------------------------------------------------ helpers

def parse_units(text):
    out = set()
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return out


def canon_levels(db):
    """({word: level}, aliases, entries), with words raised by their rule (rule_levels.word_levels)."""
    entries = db.query(VocabEntry).all()
    rule_level, _ = effective_rule_levels(db)
    exempt = {r for r in load_json(LEVEL_EXEMPT_FILE, {}) if not r.startswith("_")}
    levels, aliases, _raised = word_levels(db, final_tags(db, counting=True), rule_level, exempt)
    return levels, aliases, entries


def sentence_tokens(s, entry_word, mean):
    """The sentence's words as vocabulary items (打#2 for a word with several meanings)."""
    out, untagged = set(), set()
    for w in s.words:
        if w.kind != "word":
            continue
        word = entry_word.get(w.entry_id, w.text)
        tok, known = word_token(word, s.id, w.position, *mean)
        if tok is None:                 # part of a name or a longer word here (上 in 上海)
            continue
        out.add(tok)
        if not known:
            untagged.add(word)
    return out, untagged


# ------------------------------------------------------------- what became of them

def update_statuses(db, run, level):
    """Check every written sentence of this level; returns the rows for the report."""
    rows = db.query(WrittenSentence).filter_by(level=level).order_by(WrittenSentence.id).all()
    if not rows:
        return rows
    tags = final_tags(db, counting=True)
    rule_level, _raised = effective_rule_levels(db)
    titles = {r.id: r.title for r in db.query(Rule)}
    exempt = {r for r in load_json(LEVEL_EXEMPT_FILE, {}) if not r.startswith("_")}
    levels, aliases, entries = canon_levels(db)
    entry_word = {e.id: aliases.get(e.word, e.word) for e in entries}
    entry_level = {e.id: e.level for e in entries}
    meanings = load_meanings(db)
    mean = (meanings, {w: meanings_hash(r) for w, r in meanings.items()}, load_choices(db))
    placed = {us.sentence_id: us.unit_id for us in db.query(UnitSentence)}
    unit_pos = {u.id: u.position for u in db.query(Unit)}
    rule_unit = {ur.rule_id: unit_pos.get(ur.unit_id) for ur in db.query(UnitRule)}
    for ws in rows:
        s = db.get(Sentence, ws.sentence_id) if ws.sentence_id else None
        status, reason = "kept", None
        if s is None:
            status, reason = (ws.status, ws.reason) if ws.status == "failed" else ("failed", "not saved")
        elif s.status == "dropped":
            status, reason = "failed", f"dropped: {s.drop_reason}" + (f" ({s.drop_detail})" if s.drop_detail else "")
        elif s.split_status == "unknown" or s.status == "pending":
            unknown = [w.text for w in s.words if w.kind == "unknown"]
            status, reason = "failed", "uses something that isn't on the HSK word list" + (
                f": {' '.join(unknown)}" if unknown else "")
        elif s.split_status != "ok":
            status, reason = "pending", "not split yet (run split_words)"
        elif s.tag_status != "tagged":
            status, reason = "pending", "not tagged yet (run tag_by_rule --sources written --max-word-level 0)"
        elif s.level is None:
            status, reason = "pending", "no level yet (run set_levels)"
        elif s.level != level:
            why = [w.text for w in s.words if w.kind == "word" and entry_level.get(w.entry_id) == s.level]
            why += [titles.get(r, r) for r in tags.get(s.id, ())
                    if r not in exempt and rule_level.get(r) == s.level]
            status, reason = "failed", f"came out HSK {s.level}" + (f" because of: {'; '.join(why)}" if why else "")
        elif ws.kind == "rule" and ws.target not in tags.get(s.id, set()):
            status, reason = "failed", "the tagger didn't find the target rule in it"
        elif ws.kind == "word":
            toks, untagged = sentence_tokens(s, entry_word, mean)
            word = ws.target.split("#")[0]
            if ws.target in toks:
                pass
            elif word in untagged:
                status, reason = "pending", "word meaning not tagged yet (run tag_meanings)"
            elif any(t.split("#")[0] == word for t in toks):
                status, reason = "failed", "uses the word with a different meaning"
            else:
                status, reason = "failed", "doesn't use the target word"
        ws.placed_unit = unit_pos.get(placed.get(ws.sentence_id)) if ws.sentence_id else None
        if status == "kept" and ws.kind == "rule" and ws.placed_unit and rule_unit.get(ws.target) \
                and ws.placed_unit != rule_unit[ws.target]:
            reason = (f"kept, but placed in unit {ws.placed_unit}, after unit {rule_unit[ws.target]} that "
                      "introduces the rule (it uses a word taught later), so it doesn't fill that gap")
            run.stats["written sentences: kept but placed after their rule's unit"] += 1
        ws.status, ws.reason = status, reason
        run.stats[f"written sentences: {status}"] += 1
    db.commit()
    return rows


def write_report(db, run, level, rows, gaps_left):
    WRITTEN_DIR.mkdir(parents=True, exist_ok=True)
    titles = {r.id: r.title for r in db.query(Rule)}
    meanings = load_meanings(db)

    def label(kind, target):
        if kind == "rule":
            return f"{titles.get(target, target)} ({target})"
        word, _, n = target.partition("#")
        for m in meanings.get(word, []):
            if n and str(m.number) == n:
                return f"{word} ({m.meaning})"
        return word

    with open(WRITTEN_DIR / f"written_hsk{level}.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["round", "unit written for", "placed in unit", "kind", "target", "hanzi", "english",
                    "status", "reason"])
        for ws in rows:
            w.writerow([ws.round, ws.unit_position, getattr(ws, "placed_unit", None) or "", ws.kind,
                        label(ws.kind, ws.target), ws.hanzi, ws.english, ws.status, ws.reason or ""])
    by_target = defaultdict(list)
    for ws in rows:
        by_target[(ws.kind, ws.target)].append(ws)
    reasons = Counter((ws.reason or "").split(":")[0].split(" because")[0] for ws in rows if ws.status == "failed")
    md = [f"# Written sentences, HSK {level}", "",
          f"- written: {len(rows)}; kept {sum(ws.status == 'kept' for ws in rows)}, failed "
          f"{sum(ws.status == 'failed' for ws in rows)}, pending {sum(ws.status == 'pending' for ws in rows)}",
          f"- targets: {len(by_target)}", "", "## Why sentences failed", ""]
    md += [f"- {n} × {r}" for r, n in reasons.most_common()] or ["- none"]
    md += ["", "## Targets still short (from the last build_units)", "",
           "| unit | target | still needed | rounds written | gave up |", "|---|---|---|---|---|"]
    for g, rounds in gaps_left:
        md.append(f"| {g.unit_position} | {label(g.kind, g.target)} | {g.needed} | {rounds} | "
                  f"{'yes' if rounds >= MAX_ROUNDS else ''} |")
    (WRITTEN_DIR / f"summary_hsk{level}.md").write_text("\n".join(md), encoding="utf-8")


# ------------------------------------------------------------------------ writing

def unit_context(db, level, position, rule_level, exempt, titles, levels, names):
    """(allowed words, allowed grammar titles, not-yet grammar titles) for a unit."""
    units = {u.id: u.position for u in db.query(Unit).filter_by(level=level)}
    words = {w for w, lv in levels.items() if lv < level}
    for uw in db.query(UnitWord).filter_by(level=level):
        if units.get(uw.unit_id, 10 ** 6) <= position:
            words.add(uw.word.split("#")[0])
    words -= names
    intro = {ur.rule_id: units.get(ur.unit_id) for ur in db.query(UnitRule) if ur.unit_id in units}
    lower = sorted(titles[r] for r, lv in rule_level.items() if lv is not None and lv < level and r not in exempt)
    now = sorted(titles[r] for r, p in intro.items() if p is not None and p <= position)
    later = sorted(titles[r] for r, p in intro.items() if p is not None and p > position)
    return sorted(words), lower + now, later


def target_text(db, label, kind, target, needed, meanings, levels):
    if kind == "rule":
        r = db.get(Rule, target)
        lines = [f"{label} (write {needed}): grammar point \"{r.title}\""]
        if r.patterns:
            lines.append("   pattern: " + " | ".join(r.patterns[:3]))
        for e in prompt_examples(r.examples, 2):
            lines.append(f"   example: {e.hanzi}" + (f" ({e.english})" if e.english else ""))
        return "\n".join(lines)
    word, _, n = target.partition("#")
    gloss = pinyin = ""
    for m in meanings.get(word, []):
        if not n or str(m.number) == n:
            gloss, pinyin = m.meaning, m.pinyin
            break
    if not gloss:
        e = db.query(VocabEntry).filter_by(word=word).first()
        if e:
            pinyin, gloss = e.pinyin, "; ".join((e.meanings or [])[:3])
    return f"{label} (write {needed}): word {word} ({pinyin}) meaning \"{gloss}\""


def check_answer(parsed, targets):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("sentences"), list):
        return ['reply with {"sentences": [...]}'], {}
    got = defaultdict(list)
    problems = []
    for item in parsed["sentences"]:
        if not isinstance(item, dict):
            continue
        t, zh, en = item.get("target"), item.get("chinese"), item.get("english")
        if t not in targets:
            continue
        if not isinstance(zh, str) or not has_cjk(zh) or len(zh) > 60:
            problems.append(f"{t}: a sentence is missing or too long")
            continue
        if not isinstance(en, str) or not en.strip() or has_cjk(en):
            problems.append(f"{t}: a sentence needs an English translation")
            continue
        got[t].append((clean_hanzi(zh), en.strip()))
    for t, (_kind, _target, needed) in targets.items():
        if len(got[t]) < needed:
            problems.append(f"{t}: wrote {len(got[t])} of {needed}")
    return problems, got


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True)
    parser.add_argument("--model", choices=sorted(ai.MODELS), default="sonnet")
    parser.add_argument("--level", type=int, default=2)
    parser.add_argument("--units", default="", help="unit positions, e.g. 1-5 or 1,3,7 (default: all)")
    parser.add_argument("--report", action="store_true", help="only check what became of written sentences")
    args = parser.parse_args()
    if not args.report:
        ai.require_client(args)
    run = Run(TASK, estimate=args.estimate)
    L = args.level

    with results_session() as db, cache_session() as cache:
        rows = update_statuses(db, run, L)
        unit_of = {u.id: u for u in db.query(Unit).filter_by(level=L)}
        if not unit_of:
            raise SystemExit(f"No HSK {L} units yet: run build_units first.")
        wanted = parse_units(args.units) or {u.position for u in unit_of.values()}
        rounds = defaultdict(int)
        pending = defaultdict(int)
        for ws in rows:
            rounds[(ws.kind, ws.target)] = max(rounds[(ws.kind, ws.target)], ws.round)
            if ws.status == "pending":
                pending[(ws.kind, ws.target)] += 1
        gaps = []
        for g in db.query(UnitGap).filter_by(level=L):
            u = unit_of.get(g.unit_id)
            if u is not None and u.position in wanted:
                g.unit_position, g.unit_topic = u.position, u.topic
                gaps.append(g)
        gaps.sort(key=lambda g: (g.unit_position, g.kind, g.target))
        gaps_left = [(g, rounds[(g.kind, g.target)]) for g in gaps if rounds[(g.kind, g.target)]]
        write_report(db, run, L, rows, gaps_left)
        run.stats["debugging report"] = f"reports/written/written_hsk{L}.csv, summary_hsk{L}.md"
        if args.report:
            run.write_summary()
            return

        if any(pending.values()):
            raise SystemExit(f"{sum(pending.values())} written sentences haven't been through the pipeline "
                             "yet (see the report). Finish the round (split_words … build_units) first.")
        todo = defaultdict(list)                  # unit position → [(kind, target, needed, round)]
        for g in gaps:
            done = rounds[(g.kind, g.target)]
            if done >= MAX_ROUNDS:
                run.stats["targets given up (already written twice)"] += 1
                continue
            todo[g.unit_position].append((g.kind, g.target, g.needed, done + 1))
        run.stats["units with gaps"] = len(todo)
        run.stats["targets"] = sum(len(v) for v in todo.values())
        run.stats["sentences to write"] = sum(n for v in todo.values() for _k, _t, n, _r in v)

        rule_level, _ = effective_rule_levels(db)
        titles = {r.id: r.title for r in db.query(Rule)}
        exempt = {r for r in load_json(LEVEL_EXEMPT_FILE, {}) if not r.startswith("_")}
        levels, _aliases, _entries = canon_levels(db)
        names = {n.name for n in db.query(KnownName)}
        meanings = load_meanings(db)
        topic_of = {u.position: u.topic for u in unit_of.values()}

        requests, meta = [], {}
        for pos in sorted(todo):
            words, grammar, later = unit_context(db, L, pos, rule_level, exempt, titles, levels, names)
            targets, lines = {}, []
            n_r = n_w = 0
            for kind, target, needed, rnd in todo[pos]:
                if kind == "rule":
                    n_r += 1
                    label = f"r{n_r}"
                else:
                    n_w += 1
                    label = f"w{n_w}"
                    words.append(target.split("#")[0])
                targets[label] = (kind, target, needed)
                lines.append(target_text(db, label, kind, target, needed, meanings, levels))
            prompt = "\n".join([
                f"An HSK {L} textbook, unit {pos}. At most {WORDS_PER_SENTENCE.get(L, 15)} words per sentence.", "",
                "Targets:", *lines, "",
                "Allowed words: " + " ".join(sorted(set(words))), "",
                "Allowed grammar: " + "; ".join(grammar), "",
                "Not taught yet (avoid): " + ("; ".join(later) if later else "nothing listed"),
            ])
            req = ai.Request(TASK, ai.MODELS[args.model], PROMPT_VERSION, prompt, MAX_TOKENS, system=SYSTEM)
            meta[req.key] = (pos, targets, {t: r for _k, t, _n, r in todo[pos]})
            requests.append(req)
        run.stats["requests"] = len(requests)
        if args.estimate:
            p_in, p_out = PRICES[args.model]
            t_in = sum(len(r.prompt) + len(SYSTEM) for r in requests) * TOKENS_PER_CHAR
            t_out = run.stats["sentences to write"] * OUTPUT_TOKENS_PER_SENTENCE
            run.stats["estimate: input tokens"] = int(t_in)
            run.stats["estimate: output tokens"] = int(t_out)
            run.stats[f"estimate: cost in $ ({args.model}{', batch' if args.batch else ''})"] = round(
                (t_in * p_in + t_out * p_out) / 1e6 * (BATCH if args.batch else 1), 2)
            run.write_summary()
            return
        ai.collect_pending(run, cache, TASK)
        existing = {k for (k,) in db.query(Sentence.key)}

        def save(pos, targets, round_of, got, answer_id):
            for label, (kind, target, needed) in targets.items():
                for i, (zh, en) in enumerate(got.get(label, [])[:needed]):
                    ws = WrittenSentence(level=L, unit_position=pos, unit_topic=topic_of.get(pos), kind=kind,
                                         target=target, round=round_of[target], hanzi=zh, english=en,
                                         ai_answer_id=answer_id)
                    key = sentence_key(zh)
                    if key in existing:
                        ws.status, ws.reason = "failed", "same as a sentence already in the pool"
                    else:
                        s = Sentence(key=key, hanzi=zh, english=en, english_source=en, status="active",
                                     in_trial=False, is_hsa=False)
                        db.add(s)
                        db.flush()
                        db.add(SentenceSource(sentence_id=s.id, source="written", hanzi=zh,
                                              source_id=f"{L}:{pos}:{target}:{round_of[target]}:{i}:{s.id}",
                                              target_word=target if kind == "word" else None,
                                              label_rule_id=None))
                        ws.sentence_id = s.id
                        existing.add(key)
                        run.stats["sentences saved"] += 1
                    db.add(ws)
            db.commit()

        for attempt in (1, 2):
            if not requests:
                break
            retry = []

            def handle(chunk, answers):
                for req in chunk:
                    pos, targets, round_of = meta[req.key]
                    found = answers.get(req.key) or []
                    if not found:
                        if not args.estimate and ai.unreadable(cache, req):
                            if attempt == 1:
                                retry.append((req, ["your answer was cut off or empty"]))
                            else:
                                run.error(f"unit {pos}: no usable answer")
                        continue
                    problems, got = check_answer(found[0].parsed, targets)
                    if problems and attempt == 1 and not any(got.values()):
                        ai.mark(cache, found[0].id, False, problems)
                        retry.append((req, problems))
                        continue
                    ai.mark(cache, found[0].id, not problems, problems)
                    if problems:
                        run.logger.warning("unit %s: %s", pos, "; ".join(problems))
                        run.stats["targets written short (the rebuild will show the gap)"] += sum(
                            1 for p in problems if "wrote" in p)
                    save(pos, targets, round_of, got, found[0].id)
                cache.commit()

            ai.ask_each_chunk(run, cache, requests, handle, batch=args.batch, wait_minutes=args.wait,
                              label=f"writing (attempt {attempt})")
            requests = []
            for req, problems in retry:
                again = ai.Request(TASK, req.model, PROMPT_VERSION,
                                   req.prompt + "\n\nYour last answer had a problem: " + "; ".join(problems),
                                   MAX_TOKENS, system=SYSTEM)
                meta[again.key] = meta[req.key]
                requests.append(again)
        run.stats["next"] = "split_words → tag_by_rule --sources written → set_levels → tag_meanings → build_units → write_sentences --report"
    run.write_summary()


if __name__ == "__main__":
    main()
