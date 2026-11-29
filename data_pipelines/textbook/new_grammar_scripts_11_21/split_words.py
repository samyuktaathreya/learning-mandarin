"""A3 (words): split every sentence into words, pick readings where code can, and drop
sentences with rare words.

1. Split against the HSK list (code). A source's own split, or the old textbook.db split,
   is used as a hint when it rebuilds the sentence.
2. Word levels come from the "new-" levels of the word list (hsk_vocab_source's file, with
   hsk_level_overrides.json). When a word's meanings sit at different levels, the meaning
   the old pipeline picked for this sentence is used; otherwise tag_grammar's AI call picks
   it. When they're all at one level nothing needs deciding.
3. A word whose lowest level is above HSK 4 (or has no "new-" level) drops the sentence.
4. Pieces that aren't in the list at all go to the AI, in context: a name, a number, an
   ordinary word (→ rare, dropped), or several list words written together (→ split).
   Only sentences in --scope are sent (default: trial = krmanik/AllSet sentences).

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.split_words [--scope all] [--estimate]
"""
import argparse

from . import ai
from .common import (COMMIT_EVERY, LEVEL_PREFIX, MAX_LEVEL, SOURCE_PRIORITY, Run, add_common_args,
                     chunked, overrides_file, vocab_file)
from .models import (KnownName, OldHint, Sentence, SentenceWord, VocabEntry, cache_session,
                     recreate_table, results_session)
from .reports import write_reports
from .text import UNLEVELED, Piece, Vocab, load_hsk_list, norm_numeric, segment

TASK = "unknown_words"
PROMPT_VERSION = 1
MAX_TOKENS_UNKNOWN = 1500
SENTENCES_PER_REQUEST = 20
KINDS = ("name", "number", "word", "split")


# ------------------------------------------------------------------ vocab + split

def refresh_vocab(db, run) -> Vocab:
    entries = load_hsk_list(vocab_file(), overrides_file(), LEVEL_PREFIX)
    if not entries:
        raise SystemExit(f"No entries read from {vocab_file()}")
    recreate_table(db, VocabEntry)
    db.bulk_insert_mappings(VocabEntry, [
        {"id": e["id"], "word": e["word"], "level": e["level"], "pinyin": e["pinyin"],
         "numeric": e["numeric"], "meanings": e["meanings"]} for e in entries])
    db.flush()
    words = {}
    for e in entries:
        lv = e["level"] if e["level"] is not None else UNLEVELED
        words[e["word"]] = min(words.get(e["word"], lv), lv)
    run.stats["words in the list"] = len(words)
    for lv in sorted(set(words.values())):
        label = f"HSK {lv}" if lv != UNLEVELED else f"no {LEVEL_PREFIX} level (counts as rare)"
        run.stats[f"words at {label}"] = sum(1 for v in words.values() if v == lv)
    return Vocab(entries)


def _old_choice(vocab, choices, old):
    """Which choice the old pipeline's meaning for this word falls in, if it can be told."""
    if not old:
        return None
    english = (old.get("english") or "").strip().lower()
    pinyin = norm_numeric(old.get("pinyin") or "")
    # the old pipeline may have grouped several meanings into one ("can; be able to"), so
    # match whole meanings either way round, and each ";"-part of the old meaning exactly
    parts = {x.strip() for x in english.split(";") if x.strip()}

    def same(m):
        m = m.strip().lower()
        return bool(m) and (m == english or m in parts or (len(m) > 3 and (m in english or english in m)))

    by_meaning = [k for k, ids in choices.items()
                  if english and any(same(m) for i in ids for m in vocab.entries[i]["meanings"])]
    if len(by_meaning) == 1:
        return by_meaning[0]
    by_pinyin = [k for k, ids in choices.items() if pinyin and any(vocab.entries[i]["numeric"] == pinyin for i in ids)]
    return by_pinyin[0] if len(by_pinyin) == 1 else None


def _hint(sentence, old_hint):
    """The old pipeline's split first (it matches its saved meanings), else the best source's."""
    if old_hint and old_hint.split:
        return old_hint.split
    rank = {s: i for i, s in enumerate(SOURCE_PRIORITY)}
    for src in sorted(sentence.sources, key=lambda s: rank.get(s.source, 99)):
        if src.split_hint:
            return src.split_hint
    return None


def store_pieces(db, run, sentence, pieces, vocab, old_choices):
    """Write the pieces as SentenceWord rows and set the sentence's split status.
    A piece of kind "rare" (the AI said: an ordinary word not in the list) drops the sentence."""
    sentence.words.clear()
    db.flush()
    rare, unknown = [], False
    for pos, p in enumerate(pieces):
        w = SentenceWord(position=pos, text=p.text, kind=p.kind)
        if p.kind == "rare":
            rare.append(p.text)
        elif p.kind == "word":
            if vocab.min_level(p.text) > MAX_LEVEL:
                rare.append(p.text)
            choices = vocab.choices(p.text)
            if not choices:
                w.entry_id, w.decided_by = vocab.default_entry(p.text), "single"
            else:
                w.options = choices
                run.stats["words whose meanings sit at different levels"] += 1
                key = _old_choice(vocab, choices, old_choices.get(p.text))
                if key:
                    w.entry_id, w.decided_by = choices[key][0], "old"
                    run.stats["  → meaning taken from the old pipeline"] += 1
                else:
                    run.stats["  → left for tag_grammar's AI call"] += 1
        elif p.kind == "unknown":
            unknown = True
        sentence.words.append(w)
    if rare:
        sentence.status, sentence.drop_reason, sentence.drop_detail = "dropped", "rare word", " ".join(rare)
        sentence.split_status = "ok"
        run.stats["dropped: rare word"] += 1
        for src in {x.source for x in sentence.sources}:
            run.stats[f"  dropped: rare word, has source {src}"] += 1
    elif unknown:
        sentence.status, sentence.split_status = "pending", "unknown"
        sentence.drop_reason = sentence.drop_detail = None
        run.stats["waiting for AI: pieces not in the list"] += 1
    else:
        if sentence.status == "pending" or sentence.drop_reason == "rare word":
            sentence.status, sentence.drop_reason, sentence.drop_detail = "active", None, None
        sentence.split_status = "ok"
        run.stats["split: ok"] += 1


# --------------------------------------------------------------------- AI: unknowns

def _unknown_prompt(group, problems=None):
    lines = [
        "Each Chinese sentence below has pieces that are not in the HSK word list. For each "
        "piece, say what it is in THIS sentence:",
        '- "name": the name of a person, place, brand, pet, etc.',
        '- "number": a number or a number written with digits',
        '- "split": several ordinary words written together; give them in order in "words" '
        "(they must rebuild the piece exactly)",
        '- "word": one ordinary word that can\'t be split further',
        "",
    ]
    for sid, (s, pieces) in group.items():
        lines.append(f"{sid}: {s.hanzi}")
        if s.english:
            lines.append(f"  English: {s.english}")
        lines.append("  Pieces: " + ", ".join(f'{pid} "{text}"' for pid, text in pieces.items()))
    if problems:
        lines += ["", "Your last answer had problems; fix them:"] + [f"- {p}" for p in problems]
    lines += ["", "Respond with ONLY a JSON object, no other text: "
              '{"s1": {"p1": {"kind": "name"}, "p2": {"kind": "split", "words": ["工伤", "事故"]}}}']
    return "\n".join(lines)


def _check(answer, pieces, vocab):
    """Problems with one sentence's part of an answer."""
    if not isinstance(answer, dict):
        return ["missing"]
    problems = []
    for pid, text in pieces.items():
        a = answer.get(pid)
        if not isinstance(a, dict) or a.get("kind") not in KINDS:
            problems.append(f'piece {pid} "{text}": kind must be one of {list(KINDS)}')
            continue
        if a["kind"] == "split":
            words = a.get("words")
            if not isinstance(words, list) or not all(isinstance(x, str) for x in words) or "".join(words) != text:
                problems.append(f'piece {pid} "{text}": the words must rebuild "{text}" exactly')
            else:
                bad = [x for x in words if x not in vocab]
                if bad:
                    problems.append(f'piece {pid} "{text}": {", ".join(bad)} not in the HSK list; '
                                    'if it is one ordinary word, use "word"')
    return problems


def resolve_unknowns(db, cache, run, args, vocab, old_choices_for):
    q = db.query(Sentence).filter(Sentence.split_status == "unknown")
    if args.scope == "trial":
        q = q.filter(Sentence.in_trial.is_(True))
    sentences = q.order_by(Sentence.id).all()
    if args.limit:
        sentences = sentences[:args.limit]
    run.stats["sentences with pieces not in the list (in scope)"] = len(sentences)
    if not args.estimate:
        ai.collect_pending(run, cache, TASK)

    # todo: (sentence, {piece id: text}, problems from the last attempt or None)
    todo = []
    for s in sentences:
        pieces = {f"p{i + 1}": w.text for i, w in enumerate(x for x in s.words if x.kind == "unknown")}
        todo.append((s, pieces, None))

    for attempt in (1, 2):
        if not todo:
            break
        requests, groups = [], []
        # first attempt: many sentences per request; retry: one sentence, told what was wrong
        size = SENTENCES_PER_REQUEST if attempt == 1 else 1
        for chunk in chunked(todo, size):
            group = {f"s{i + 1}": (s, pieces) for i, (s, pieces, _p) in enumerate(chunk)}
            problems = chunk[0][2] if attempt == 2 else None
            req = ai.Request(TASK, ai.HAIKU_MODEL, PROMPT_VERSION, _unknown_prompt(group, problems),
                             MAX_TOKENS_UNKNOWN)
            requests.append(req)
            groups.append((req, group))
        by_key = {req.key: group for req, group in groups}
        retry = []

        def handle(chunk, answers):
            for req in chunk:
                group = by_key[req.key]
                found = answers.get(req.key) or []
                if not found and attempt == 1 and not args.estimate and ai.unreadable(cache, req):
                    for s, pieces in group.values():      # cut off: ask again, one sentence at a time
                        retry.append((s, pieces, ["your answer was cut off or empty; answer again"]))
                    continue
                for sid, (s, pieces) in group.items():
                    chosen, last_problems = None, ["no answer"]
                    for ans in found:
                        probs = _check(ans.parsed.get(sid), pieces, vocab)
                        if not probs:
                            chosen = ans
                            break
                        last_problems = probs
                    if chosen is None:
                        if found:
                            ai.mark(cache, found[0].id, False, last_problems)
                            if attempt == 1:
                                retry.append((s, pieces, last_problems))
                            else:
                                s.split_status = "failed"
                                run.error(f"sentence {s.id} {s.hanzi}: unknown pieces unresolved: {last_problems}")
                        continue
                    ai.mark(cache, chosen.id, True)
                    try:
                        with db.begin_nested():
                            apply_answer(db, run, s, pieces, chosen.parsed[sid], vocab, old_choices_for(s))
                    except Exception as e:
                        run.error(f"sentence {s.id}: {e!r}")
            cache.commit()
            if not args.estimate:
                db.commit()                               # results saved as each chunk finishes

        unique = list({req.key: req for req, _g in groups}.values())
        ai.ask_each_chunk(run, cache, unique, handle, batch=args.batch, wait_minutes=args.wait,
                          label=f"pieces not in the list (attempt {attempt})")
        todo = retry
        run.stats["unknown-piece answers retried"] += len(retry)
    cache.commit()


def apply_answer(db, run, s, pieces, answer, vocab, old_choices):
    by_text = {}
    for pid, text in pieces.items():
        by_text.setdefault(text, answer[pid])
    new = []
    for w in s.words:
        if w.kind != "unknown":
            new.append(Piece(w.text, w.kind))
            continue
        a = by_text[w.text]
        run.decided(f'sentence {s.id} {s.hanzi}: "{w.text}" → {a["kind"]}'
                    + (f' {" ".join(a["words"])}' if a["kind"] == "split" else ""))
        if a["kind"] == "split":
            new.extend(Piece(x, "word") for x in a["words"])
        elif a["kind"] == "word":
            new.append(Piece(w.text, "rare"))
        else:
            new.append(Piece(w.text, a["kind"]))
    store_pieces(db, run, s, new, vocab, old_choices)


# --------------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser, ai=True, scope=True)
    parser.add_argument("--redo", action="store_true", help="split every sentence again")
    args = parser.parse_args()
    ai.require_client(args)
    run = Run("split_words", estimate=args.estimate)

    with results_session() as db, cache_session() as cache:
        vocab = refresh_vocab(db, run)
        names = {n.name for n in db.query(KnownName).all()}
        old = {h.key: h for h in db.query(OldHint).all()}
        old_choices_for = lambda s: (old[s.key].choices or {}) if s.key in old else {}

        if args.redo:   # also re-check sentences dropped for a rare word (the list may have changed)
            q = db.query(Sentence).filter((Sentence.status != "dropped") | (Sentence.drop_reason == "rare word"))
        else:
            q = db.query(Sentence).filter(Sentence.status != "dropped", Sentence.split_status.is_(None))
        sentences = q.order_by(Sentence.id).all()
        for i, s in enumerate(sentences, 1):
            try:
                with db.begin_nested():
                    pieces = segment(s.hanzi, vocab, names, _hint(s, old.get(s.key)))
                    store_pieces(db, run, s, pieces, vocab, old_choices_for(s))
            except Exception as e:
                run.error(f"sentence {s.id}: {e!r}")
            if i % COMMIT_EVERY == 0 and not args.estimate:
                db.commit()
            if i % 5000 == 0:
                run.progress(f"splitting: {i}/{len(sentences)} sentences")
        run.stats["sentences split"] = len(sentences)

        resolve_unknowns(db, cache, run, args, vocab, old_choices_for)

        if args.estimate:
            db.rollback()
        else:
            db.commit()
            write_reports(db, run)
    run.write_summary()


if __name__ == "__main__":
    main()
