"""Word meanings: shared helpers for group_meanings.py, tag_meanings.py and build_units.py.

Words written with and without a final 儿 (玩儿 / 玩) count as one word, the one without 儿
(er_aliases): one meaning list, one vocabulary item.

A word with more than one meaning (word_meanings) is counted per meaning: in a sentence, the
word 打 used as meaning 2 is the vocabulary item "打#2". Words with one meaning, words not
grouped yet, and words whose meaning in a sentence isn't tagged yet are plain "打".
"""
from collections import defaultdict

from .common import stable_hash

RARE_DROP_REASON = "rare meaning"
PART_OF_LONGER = -1        # sentence_meanings.meaning: the word is only part of a name or longer word

# Words where 儿 makes a different word (here/there/where from this/that/which): never merged.
ER_KEEP_APART = {"这儿", "那儿", "哪儿"}


def er_aliases(words):
    """{X儿: X} for list words ending in 儿 whose form without it is also on the list (玩儿 → 玩,
    一下儿 → 一下): they count as one word, written without 儿. 这儿, 那儿 and 哪儿 stay apart."""
    ws = set(words)
    return {w: w[:-1] for w in ws
            if len(w) > 1 and w.endswith("儿") and w[:-1] in ws and w not in ER_KEEP_APART}


def load_meanings(db):
    """{word: [WordMeaning rows, by number]}."""
    from .models import WordMeaning
    out = defaultdict(list)
    for m in db.query(WordMeaning).order_by(WordMeaning.word, WordMeaning.number):
        out[m.word].append(m)
    return dict(out)


def meanings_hash(rows) -> str:
    return stable_hash([[m.pinyin, m.meaning] for m in rows])[:16]


def load_choices(db):
    """{(sentence id, position): SentenceMeaning row}."""
    from .models import SentenceMeaning
    return {(c.sentence_id, c.position): c for c in db.query(SentenceMeaning)}


def word_token(word, sid, position, meanings, hashes, choices):
    """("打#2", True) when the meaning is known, ("打", False) when the word has several
    meanings but this one isn't tagged (yet), ("打", True) when the word has one meaning,
    (None, True) when it is only part of a name or a longer word here (上 in 上海)."""
    rows = meanings.get(word)
    if not rows or len(rows) == 1:
        return word, True
    c = choices.get((sid, position))
    if c is None or c.word != word or c.meanings_hash != hashes[word] or not c.meaning:
        return word, False
    if c.meaning == PART_OF_LONGER:     # 上 in 上海: not a use of the word at all
        return None, True
    return f"{word}#{c.meaning}", True


def targets_for(word, meanings):
    """The vocabulary items a word stands for: one per meaning, or the word itself."""
    rows = meanings.get(word)
    if not rows or len(rows) == 1:
        return [word]
    return [f"{word}#{m.number}" for m in rows]


def display(token, meanings):
    """'打#2' → '打 (to play (a sport))'."""
    if "#" not in token:
        return token
    word, n = token.rsplit("#", 1)
    for m in meanings.get(word, []):
        if str(m.number) == n:
            return f"{word} ({m.meaning})"
    return token


# ----------------------------------------------------------- asking about numbered items

def ask_numbered(run, cache, args, *, task, version, model, model_key, system, items, per_request,
                 item_text, check, apply, max_tokens, output_tokens_per_item, on_chunk=None):
    """Ask about items, `per_request` per request, numbered 1, 2, …; the reply is one JSON object
    {"1": …, "2": …}. check(item, answer) → problems (empty = usable); apply(item, answer,
    answer_id). Items without a usable answer are asked once more, one per request, with the
    problem quoted. In --estimate mode nothing is sent and the cost is added to run.stats."""
    from . import ai
    from .common import chunked
    from .tag_by_rule import BATCH, PRICES, TOKENS_PER_CHAR

    todo = [(it, None) for it in items]
    for attempt in (1, 2):
        if not todo:
            break
        size = per_request if attempt == 1 else 1
        requests = []
        for chunk in chunked(todo, size):
            group = {str(i + 1): it for i, (it, _p) in enumerate(chunk)}
            prompt = "\n\n".join(f"{n}. {item_text(it)}" for n, it in group.items())
            if attempt == 2 and chunk[0][1]:
                prompt += "\n\nYour last answer for this item had a problem: " + "; ".join(chunk[0][1])
            requests.append(ai.Request(task, model, version, prompt, max_tokens, system=system,
                                       meta={"group": group}))
        if args.estimate and attempt == 1:
            p_in, p_out = PRICES[model_key]
            new = [r for r in requests if not ai._cached(cache, r)]          # saved answers are free
            t_in = sum(len(r.prompt) + len(system) for r in new) * TOKENS_PER_CHAR
            t_out = sum(len(r.meta["group"]) for r in new) * output_tokens_per_item
            run.stats["estimate: requests to send (not counting a possible retry)"] += len(new)
            run.stats["estimate: input tokens"] += int(t_in)
            run.stats["estimate: output tokens"] += int(t_out)
            dollars = (t_in * p_in + t_out * p_out) / 1e6 * (BATCH if args.batch else 1)
            run.stats[f"estimate: cost in $ ({model_key}{', batch' if args.batch else ''})"] = round(dollars, 2)
        retry = []

        def handle(chunk, answers, attempt=attempt):
            for req in chunk:
                found = answers.get(req.key) or []
                for n, it in req.meta["group"].items():
                    chosen, problems = None, ["no answer"]
                    for ans in found:
                        problems = check(it, (ans.parsed or {}).get(n))
                        if not problems:
                            chosen = ans
                            break
                    if chosen is None:
                        if found or (not args.estimate and ai.unreadable(cache, req)):
                            if attempt == 1:
                                retry.append((it, problems))
                            else:
                                run.error(f"{task}: no usable answer for {item_text(it)[:60]!r} ({problems})")
                        continue
                    ai.mark(cache, chosen.id, True)
                    apply(it, chosen.parsed[n], chosen.id)
            cache.commit()
            if on_chunk and not args.estimate:
                on_chunk()

        unique = list({r.key: r for r in requests}.values())
        ai.ask_each_chunk(run, cache, unique, handle, batch=args.batch, wait_minutes=args.wait,
                          label=f"{task} (attempt {attempt})")
        todo = retry
        run.stats[f"{task}: items asked again"] += len(retry)
