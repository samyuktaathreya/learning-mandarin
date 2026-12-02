"""Part B: units for each HSK level. No AI: step 12 only writes a plan of the sentences the AI
would have to write (reports/units/ai_plan.csv, with an estimated cost).

Levels are built in order (1, then 2, …); each level assumes everything from lower levels is
taught. Settings are in constants.py. A rule counts at its AllSet level, raised to the lowest
level its filter allows (rule_levels.py); tags are read with rule_overlaps.json applied. For
one level L:

 6. One unit per hsk-sentences-audio topic, holding that level's hsk-sentences-audio sentences,
    in random order (RANDOM_SEED).
 8. Each level-L rule is introduced by the first unit it appears in. Exempt rules
    (level_exempt_rules.json) are ignored: no unit introduces them and they never hold a
    sentence back.
 9. A unit introducing more than GRAMMAR_THRESHOLD rules moves one to an earlier unit (the move
    adding the fewest new words; its sentences go with it, fewest new words first, until there
    are SENTENCES_PER_RULE), or is split in two if no move is possible.
10. Rules that no hsk-sentences-audio sentence uses get a unit from the rest of the pool,
    lowest floor first (a rule's floor: the first unit where SENTENCES_PER_RULE of its sentences
    could sit; a rule with fewer sentences than that needs all it has). Rules whose sentences
    need each other are placed together. From the floor on, the rule joins the first unit where
    its sentences add fewer than VOCAB_BUDGET new words and that has room for it under
    GRAMMAR_THRESHOLD; if there is none, it gets a new unit right after the first unit within
    VOCAB_BUDGET. Rules with no floor go at the end.
    Then every other tagged sentence of level L goes into its minimum unit: the latest unit
    introducing one of its rules or one of its words (words not seen yet don't hold it back).
    UNIT_MINIMUM: a unit introducing fewer than UNIT_MINIMUM new rules + new words pulls in
    rules from later units; if none can come, it is merged into the next unit (or the
    previous one) when the two together stay within GRAMMAR_THRESHOLD and VOCAB_LIMIT.
14. A unit introducing more than VOCAB_LIMIT new words is split in two (its sentences with the
    fewest new words first), again until it fits or is down to one sentence.
11–12. Shortfalls: a rule with fewer than SENTENCES_PER_RULE sentences in the unit that
    introduces it (the halves of a vocab split count as one unit); a level-L word with fewer
    than SENTENCES_PER_WORD sentences in the whole level (it always has one in the unit that
    introduces it). Words never used go to the unit with the fewest new words. A rule whose
    sentences always come with a harder rule (so a sentence written for it would come out
    above level L) is left out. These are the AI plan; nothing is sent.
15. Checks (reports/units/checks.md).

Words: a word with several meanings (group_meanings.py, tag_meanings.py) counts per meaning
("打#2"); before meanings are tagged it counts as the plain word. New words: words of level L
or above, names, and the characters of numbers (三十五 → 三 十 五, 35 → 三 十 五). Only a
word used as a word counts for SENTENCES_PER_WORD.

    python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_units
    python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_units --max-level 1
"""
import argparse
import csv
import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from . import constants as C
from .common import REPORTS_DIR, Run, add_common_args, load_json
from .models import (Rule, Sentence, Unit, UnitGap, UnitRule, UnitSentence, UnitWord, VocabEntry, WrittenSentence,
                     recreate_table, results_session)
from .meanings import display, er_aliases, load_choices, load_meanings, meanings_hash, targets_for, word_token
from .reports import final_tags
from .rule_levels import effective_rule_levels, item_level, word_levels
from .set_levels import LEVEL_EXEMPT_FILE
from .tag_by_rule import BATCH, PRICES, TOKENS_PER_CHAR
from .text import number_chars

UNITS_DIR = REPORTS_DIR / "units"

# Rough cost of step 12, for the plan only (Sonnet, batch). One request per unit.
PLAN_MODEL = "sonnet"
PLAN_PROMPT_CHARS = 1500             # instructions
PLAN_CHARS_PER_ALLOWED_WORD = 3      # the allowed word list sent with each request
PLAN_CHARS_PER_TARGET = 80           # one rule (with a short description) or one word to write for
PLAN_OUTPUT_TOKENS_PER_SENTENCE = 45  # Chinese + English in JSON
TAG_DOLLARS_PER_SENTENCE = 1.20 / 866  # measured: tag_by_rule on the hsk-sentences-audio run


@dataclass
class Info:
    id: int
    hanzi: str
    english: str | None
    topic: str | None
    is_hsa: bool
    tokens: frozenset          # what can be new: words of level >= L, names, number characters
    level_words: frozenset     # words of exactly level L used as words (for SENTENCES_PER_WORD)
    rules: frozenset           # level-L rules, exempt ones left out
    sources: str


@dataclass(eq=False)
class U:
    topic: str | None
    origin: str
    sentences: set = field(default_factory=set)
    split_group: int | None = None

    def label(self):
        return self.topic or "—"


class LevelBuilder:
    def __init__(self, run, level, info, base_known, level_rules, level_words, impossible=None):
        self.run, self.L = run, level
        self.impossible = impossible or {}
        self.no_floor = []
        self.info = info
        self.base_known = base_known
        self.level_rules = level_rules
        self.level_words = level_words
        self.units: list[U] = []
        self.intro: dict[str, U] = {}
        self.where: dict[int, U] = {}
        self.by_rule = defaultdict(set)
        for sid, it in info.items():
            for r in it.rules:
                self.by_rule[r].add(sid)
        self._pos = {}
        self._tok = None
        self._groups = 0

    # ------------------------------------------------------------------ bookkeeping

    def changed(self):
        self.units = [u for u in self.units if u.sentences or any(x is u for x in self.intro.values())]
        self._pos = {u: i for i, u in enumerate(self.units)}
        self._tok = None

    def pos(self, u):
        return self._pos[u]

    def tok_intro(self):
        """{token: index of the first unit using it}."""
        if self._tok is None:
            t = {}
            for i, u in enumerate(self.units):
                for sid in u.sentences:
                    for tok in self.info[sid].tokens:
                        t.setdefault(tok, i)
            self._tok = t
        return self._tok

    def new_tokens(self, sid, k):
        ti = self.tok_intro()
        return {t for t in self.info[sid].tokens if ti.get(t, k + 1) > k}

    def n_new_rules(self, u):
        return sum(1 for x in self.intro.values() if x is u)

    def rules_of(self, u):
        return sorted(r for r, x in self.intro.items() if x is u)

    def place(self, sid, u):
        old = self.where.get(sid)
        if old is not None:
            old.sentences.discard(sid)
        u.sentences.add(sid)
        self.where[sid] = u

    def floor(self, sid, extra=(), at=None):
        """Index of the latest unit introducing one of the sentence's rules. Rules in `extra`
        count as introduced at `at`. None if a rule has no unit yet."""
        f = 0
        for r in self.info[sid].rules:
            if r in extra:
                f = max(f, at)
            elif r in self.intro:
                f = max(f, self.pos(self.intro[r]))
            else:
                return None
        return f

    # ---------------------------------------------------------------- step 6 and 8

    def start(self, hsa_ids):
        groups = defaultdict(set)
        for sid in hsa_ids:
            groups[self.info[sid].topic or "(no topic)"].add(sid)
        topics = sorted(groups)
        random.Random(C.RANDOM_SEED * 1000 + self.L).shuffle(topics)
        for t in topics:
            u = U(t, "topic")
            self.units.append(u)
            for sid in groups[t]:
                self.place(sid, u)
        for u in self.units:
            for sid in sorted(u.sentences):
                for r in self.info[sid].rules:
                    self.intro.setdefault(r, u)
        self.changed()
        self.run.stats[f"L{self.L} step 6: topic units"] = len(self.units)

    # --------------------------------------------------------------------- step 9

    def pick_sentences(self, r, k, pool=None):
        """The SENTENCES_PER_RULE sentences of rule r (fewest new words at unit k first) that
        could sit at unit k if r were introduced there; None if there aren't enough. Placed
        sentences by default, or the given pool."""
        cands = [sid for sid in self.by_rule[r] if (sid in self.where) == (pool is None)
                 and (pool is None or sid in pool)]
        if not cands:
            return None
        need = min(C.SENTENCES_PER_RULE, len(cands))
        ok = [sid for sid in cands if (f := self.floor(sid, extra={r}, at=k)) is not None and f <= k]
        if len(ok) < need:
            return None
        ok.sort(key=lambda sid: (len(self.new_tokens(sid, k)), sid))
        return ok[:need]

    def move_rule(self, r, k, chosen, why, step="step 9"):
        self.intro[r] = self.units[k]
        for sid in chosen:
            self.place(sid, self.units[k])
        self.changed()
        self.run.stats[f"L{self.L} {step}: rules moved ({why})"] += 1

    def best_move(self, rules, targets):
        best = None
        for r in rules:
            for k in targets:
                chosen = self.pick_sentences(r, k)
                if not chosen:
                    continue
                cost = len(set().union(*(self.new_tokens(s, k) for s in chosen)))
                key = (cost, k, r)
                if best is None or key < best[0]:
                    best = (key, r, k, chosen)
        return best

    def split_by_rules(self, i):
        """Split a unit with too many rules: the first half gets about half of its rules (those
        with the most sentences using no other new rule), and the sentences that need only
        those. A first-half rule that would get fewer than SENTENCES_PER_RULE sentences there
        goes to the second half; if that leaves nothing, the split only asks for one sentence
        per first-half rule (step 12 writes the rest)."""
        u = self.units[i]
        rules = self.rules_of(u)
        new_of = {sid: self.info[sid].rules & set(rules) for sid in u.sentences}
        solo = Counter(next(iter(v)) for v in new_of.values() if len(v) == 1)
        uses = Counter(r for v in new_of.values() for r in v)
        order = sorted(rules, key=lambda r: (-solo[r], -uses[r], r))
        for strict in (True, False):
            first = set(order[:math.ceil(len(rules) / 2)])
            while first:
                a = {sid for sid, v in new_of.items() if v <= first}
                need = (lambda r: min(C.SENTENCES_PER_RULE, uses[r])) if strict else (lambda r: 1)
                short = {r for r in first if sum(r in new_of[s] for s in a) < need(r)}
                if not short:
                    break
                first -= short
            if first and first != set(rules):
                break
            if strict:
                continue
            return False
        if not strict:
            self.run.stats[f"L{self.L} step 9: rule splits that leave rules short (step 12 fills)"] += 1
        b = U(u.topic, "rule split")
        self.units.insert(i + 1, b)
        for sid in [s for s, v in new_of.items() if not v <= first]:
            self.place(sid, b)
        for r in set(rules) - first:
            self.intro[r] = b
        self.changed()
        self.run.stats[f"L{self.L} step 9: units split for too many rules"] += 1
        return True

    def balance(self):
        i, guard = 0, 0
        while i < len(self.units):
            guard += 1
            if guard > 100 * (len(self.units) + 10):
                self.run.error(f"L{self.L}: balancing stopped (no progress)")
                break
            u = self.units[i]
            n = self.n_new_rules(u)
            if n > C.GRAMMAR_THRESHOLD:
                move = self.best_move(self.rules_of(u), [k for k in range(i)
                                      if self.n_new_rules(self.units[k]) < C.GRAMMAR_THRESHOLD])
                if move:
                    _key, r, k, chosen = move
                    self.move_rule(r, k, chosen, "too many rules")
                    continue
                if self.split_by_rules(i):
                    continue
            i += 1
        self.fix_floors()

    def fix_floors(self):
        moved = 0
        for sid, u in list(self.where.items()):
            f = self.floor(sid)
            if f is not None and self.pos(u) < f:
                self.place(sid, self.units[f])
                moved += 1
        if moved:
            self.changed()
            self.run.stats[f"L{self.L}: sentences moved up to their floor"] += moved

    # -------------------------------------------------------------------- step 10

    def rule_floor(self, r, block, pool):
        floors = sorted(f for sid in self.by_rule[r] if sid in pool
                        if (f := self._floor_outside(sid, block)) is not None)
        if not floors:
            return None
        return floors[min(C.SENTENCES_PER_RULE, len(floors)) - 1]

    def _floor_outside(self, sid, block):
        f = 0
        for r in self.info[sid].rules:
            if r in block:
                continue
            if r not in self.intro:
                return None
            f = max(f, self.pos(self.intro[r]))
        return f

    def place_block(self, block, floor, pool):
        if not self.units:                       # a level with no hsk-sentences-audio sentences
            self.units.append(U(None, "leftover rule"))
            self._pos = {u: i for i, u in enumerate(self.units)}
            self._tok = None
        best = first_in_budget = joined = None
        for k in range(floor, len(self.units)):
            chosen = set()
            for r in block:
                cands = [sid for sid in self.by_rule[r] if sid in pool
                         and (f := self._floor_outside(sid, block)) is not None and f <= k]
                cands.sort(key=lambda sid: (len(self.new_tokens(sid, k)), sid))
                chosen.update(cands[:min(C.SENTENCES_PER_RULE, len(cands))])
            cost = len(set().union(*(self.new_tokens(s, k) for s in chosen))) if chosen else 0
            if best is None or cost < best[0]:
                best = (cost, k, chosen)
            if cost < C.VOCAB_BUDGET:
                first_in_budget = first_in_budget or (cost, k, chosen)
                if self.n_new_rules(self.units[k]) + len(block) <= C.GRAMMAR_THRESHOLD:
                    joined = (cost, k, chosen)       # room for both the words and the rules
                    break
        _cost, k, chosen = joined or first_in_budget or best
        u = self.units[k]
        if self.n_new_rules(u) + len(block) > C.GRAMMAR_THRESHOLD:
            u = U(None, "leftover rule")
            self.units.insert(k + 1, u)
            self.run.stats[f"L{self.L} step 10: new units for leftover rules"] += 1
        for r in block:
            self.intro[r] = u
        for sid in chosen:
            self.place(sid, u)
            pool.discard(sid)
        self.changed()
        self.run.stats[f"L{self.L} step 10: leftover rules placed"] += len(block)

    def place_leftover_rules(self, pool):
        remaining = set(self.level_rules) - set(self.intro)
        self.run.stats[f"L{self.L} step 10: rules no hsk-sentences-audio sentence uses"] = len(remaining)
        while remaining:
            singles = [(f, r) for r in sorted(remaining)
                       if (f := self.rule_floor(r, {r}, pool)) is not None]
            if singles:
                f, r = min(singles)
                self.place_block([r], f, pool)
                remaining.discard(r)
                continue
            blocks = []
            for comp in self._linked(remaining, pool):
                floors = [self.rule_floor(r, comp, pool) for r in comp]
                if len(comp) > 1 and None not in floors:
                    blocks.append((max(floors), sorted(comp)))
            if not blocks:
                break
            f, comp = min(blocks)
            self.place_block(comp, f, pool)
            remaining -= set(comp)
            self.run.stats[f"L{self.L} step 10: rules placed together (their sentences need each other)"] += len(comp)
        for r in sorted(remaining):
            last = self.units[-1] if self.units else None
            if last is None or self.n_new_rules(last) >= C.GRAMMAR_THRESHOLD:
                last = U(None, "end")
                self.units.append(last)
            self.intro[r] = last
            self.changed()
        self.run.stats[f"L{self.L} step 10: rules with no floor (end of level)"] = len(remaining)
        return sorted(remaining)

    def _linked(self, remaining, pool):
        parent = {r: r for r in remaining}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for sid in pool:
            rs = self.info[sid].rules
            if any(r not in self.intro and r not in remaining for r in rs):
                continue
            left = sorted(r for r in rs if r in remaining)
            for a, b in zip(left, left[1:]):
                parent[find(a)] = find(b)
        comps = defaultdict(set)
        for r in remaining:
            comps[find(r)].add(r)
        return list(comps.values())

    def place_pool(self, pool):
        ti = dict(self.tok_intro())
        rows = []
        for sid in pool:
            f = self.floor(sid)
            if f is None:
                self.run.stats[f"L{self.L} step 10: pool sentences with a rule no unit introduces"] += 1
                continue
            rows.append((f, len(self.info[sid].tokens), sid))
        if rows and not self.units:
            self.units.append(U(None, "end"))
            self.changed()
        for f, _n, sid in sorted(rows):
            k = max([f] + [ti[t] for t in self.info[sid].tokens if t in ti])
            self.place(sid, self.units[k])
            for t in self.info[sid].tokens:
                ti.setdefault(t, k)
        pool.clear()
        self.changed()
        self.run.stats[f"L{self.L} step 10: pool sentences placed at their minimum unit"] = len(rows)

    # ------------------------------------------------------------- UNIT_MINIMUM

    def unit_size(self, i):
        return self.n_new_rules(self.units[i]) + len(self.unit_new_tokens(i))

    def merge(self, i):
        """Merge unit i into the next unit (or the previous one) if the result stays within
        GRAMMAR_THRESHOLD and VOCAB_LIMIT; returns the merged unit's index, or None."""
        u = self.units[i]
        for j in (i + 1, i - 1):
            if not 0 <= j < len(self.units):
                continue
            t = self.units[j]
            if self.n_new_rules(u) + self.n_new_rules(t) > C.GRAMMAR_THRESHOLD:
                continue
            if len(self.unit_new_tokens(i)) + len(self.unit_new_tokens(j)) > C.VOCAB_LIMIT:
                continue
            for sid in list(u.sentences):
                self.place(sid, t)
            for r in self.rules_of(u):
                self.intro[r] = t
            names = [x.topic for x in ((t, u) if j < i else (u, t)) if x.topic]
            t.topic = " + ".join(dict.fromkeys(names)) or None
            t.origin = "merged"
            self.changed()
            self.run.stats[f"L{self.L} minimum: units merged"] += 1
            return self.pos(t)
        return None

    def minimum_pass(self):
        """A unit introducing fewer than UNIT_MINIMUM rules + words pulls in rules from later
        units; if none can come, it is merged into the next (or previous) unit."""
        i, guard = 0, 0
        while i < len(self.units):
            guard += 1
            if guard > 100 * (len(self.units) + 10):
                self.run.error(f"L{self.L}: UNIT_MINIMUM pass stopped (no progress)")
                break
            if self.unit_size(i) >= C.UNIT_MINIMUM:
                i += 1
                continue
            if self.n_new_rules(self.units[i]) < C.GRAMMAR_THRESHOLD:
                later = sorted(r for r, x in self.intro.items() if self.pos(x) > i)
                move = self.best_move(later, [i])
                if move:
                    _key, r, k, chosen = move
                    self.move_rule(r, k, chosen, "unit below UNIT_MINIMUM", step="minimum")
                    continue
            j = self.merge(i)
            if j is not None:
                i = j
                continue
            self.run.stats[f"L{self.L} minimum: units left below UNIT_MINIMUM (nothing to pull or merge)"] += 1
            i += 1

    # ------------------------------------------------------ AI-written word sentences

    def place_written_words(self, by_target):
        """Sentences the AI wrote for a word: all of a word's sentences go together into the unit
        with the fewest new rules + new words, at or after the latest of their minimum units."""
        for target in sorted(by_target):
            sids = [s for s in sorted(by_target[target]) if s in self.info and s not in self.where]
            lows = []
            for sid in sids:
                f = self.floor(sid)
                if f is None:
                    continue
                ti = self.tok_intro()
                lows.append(max([f] + [ti[t] for t in self.info[sid].tokens if t in ti]))
            if not lows or not self.units:
                continue
            k = min(range(max(lows), len(self.units)), key=lambda i: (self.unit_size(i), i))
            for sid in sids:
                self.place(sid, self.units[k])
            self.changed()
            self.run.stats[f"L{self.L}: AI-written word sentences placed"] += len(sids)

    # -------------------------------------------------------------------- step 14

    def unit_new_tokens(self, i):
        ti = self.tok_intro()
        return {t for sid in self.units[i].sentences for t in self.info[sid].tokens if ti[t] == i}

    def vocab_splits(self):
        i = 0
        while i < len(self.units):
            u = self.units[i]
            new = self.unit_new_tokens(i)
            if len(new) <= C.VOCAB_LIMIT or len(u.sentences) < 2:
                if len(new) > C.VOCAB_LIMIT:
                    self.run.stats[f"L{self.L} step 14: one-sentence units over VOCAB_LIMIT"] += 1
                i += 1
                continue
            ti = self.tok_intro()
            new_of = {sid: {t for t in self.info[sid].tokens if ti[t] == i} for sid in u.sentences}
            half = math.ceil(len(new) / 2)
            a, a_tok = [], set()
            for sid in sorted(u.sentences, key=lambda s: (len(new_of[s]), s)):
                if not a or len(a_tok | new_of[sid]) <= half:
                    a.append(sid)
                    a_tok |= new_of[sid]
            rest = u.sentences - set(a)
            if not rest:
                i += 1
                continue
            if u.split_group is None:
                self._groups += 1
                u.split_group = self._groups
            b = U(u.topic, "vocab split", split_group=u.split_group)
            self.units.insert(i + 1, b)
            for sid in rest:
                self.place(sid, b)
            for r in self.rules_of(u):
                if not any(r in self.info[s].rules for s in u.sentences) and \
                        any(r in self.info[s].rules for s in b.sentences):
                    self.intro[r] = b
            self.changed()
            self.run.stats[f"L{self.L} step 14: vocab splits"] += 1
            # same index again: the first half may still be over the limit

    # ------------------------------------------------------------ steps 11, 12, 15

    def group(self, u):
        if u.split_group is None:
            return [u]
        return [x for x in self.units if x.split_group == u.split_group]

    def gaps(self):
        out = []
        self.skipped = {}
        for r in sorted(self.level_rules):
            u = self.intro.get(r)
            if u is None:
                continue
            if r in self.no_floor and r in self.impossible:
                self.skipped[r] = self.impossible[r]
                continue
            have = sum(r in self.info[s].rules for x in self.group(u) for s in x.sentences)
            if have < C.SENTENCES_PER_RULE:
                out.append(("rule", r, u, have, C.SENTENCES_PER_RULE - have))
        ti = self.tok_intro()
        uses = Counter(t for sid in self.where for t in self.info[sid].level_words)
        unused = []
        for w in sorted(self.level_words):
            if w not in ti:
                unused.append(w)
                continue
            # it has a sentence in its first unit by definition; count the whole level
            u = self.units[ti[w]]
            have = uses[w]
            if have < C.SENTENCES_PER_WORD:
                out.append(("word", w, u, have, C.SENTENCES_PER_WORD - have))
        load = [self.unit_size(i) for i in range(len(self.units))]     # new rules + new words
        for w in unused:
            if not self.units:
                break
            k = min(range(len(self.units)), key=lambda i: (load[i], i))
            load[k] += 1
            out.append(("word", w, self.units[k], 0, C.SENTENCES_PER_WORD))
        self.planned_words = {w for w in unused}
        return out

    def checks(self, gaps, rule_titles):
        lines = []
        bad_floor = [sid for sid, u in self.where.items()
                     if (f := self.floor(sid)) is not None and self.pos(u) < f]
        over_rules = [u for u in self.units if self.n_new_rules(u) > C.GRAMMAR_THRESHOLD]
        over_vocab = [i for i in range(len(self.units)) if len(self.unit_new_tokens(i)) > C.VOCAB_LIMIT]
        no_unit = sorted(set(self.level_rules) - set(self.intro))
        rule_gaps = [g for g in gaps if g[0] == "rule"]
        word_gaps = [g for g in gaps if g[0] == "word"]
        lines += [
            f"- sentences below their floor: **{len(bad_floor)}** (must be 0)",
            f"- level rules with no unit: **{len(no_unit)}**" + (f" ({', '.join(no_unit)})" if no_unit else ""),
            f"- rules with fewer than {C.SENTENCES_PER_RULE} sentences in their unit: **{len(rule_gaps)}**"
            f" of {len(self.level_rules)}",
            f"- level words (one per meaning) with fewer than {C.SENTENCES_PER_WORD} sentences in the level: "
            f"**{len(word_gaps)}** of {len(self.level_words)} ({len(self.planned_words)} never used)",
            f"- units below UNIT_MINIMUM ({C.UNIT_MINIMUM} new rules + new words; vocab-split units not "
            f"counted): **{sum(self.unit_size(i) < C.UNIT_MINIMUM for i, u in enumerate(self.units) if u.split_group is None)}**",
            f"- units introducing more than {C.GRAMMAR_THRESHOLD} rules: **{len(over_rules)}**",
            f"- units introducing no rules: {sum(self.n_new_rules(u) == 0 for u in self.units)} (fine; listed for info)",
            f"- units introducing more than {C.VOCAB_LIMIT} words (one sentence, can't split): "
            f"**{len(over_vocab)}**",
        ]
        for sid in bad_floor[:20]:
            lines.append(f"  - below floor: {self.info[sid].hanzi}")
        self.run.stats[f"L{self.L} check: sentences below their floor"] = len(bad_floor)
        return lines


# ------------------------------------------------------------------------- loading

def load_level(db, run, L, tags, rule_level, exempt, entry_level, entry_word, known_below, mean, canon_level,
               raised_w):
    rows = (db.query(Sentence).filter(Sentence.status == "active", Sentence.tag_status == "tagged",
                                      Sentence.level == L).order_by(Sentence.id).all())
    info = {}
    for s in rows:
        tokens, level_words = set(), set()
        for w in s.words:
            if w.kind == "word":
                word = entry_word.get(w.entry_id, w.text)    # the list's spelling (有点儿, not 有点); 玩儿 → 玩
                tok, known = word_token(word, s.id, w.position, *mean)   # 打#2: meaning 2 of 打
                if tok is None:          # only part of a name or a longer word here (上 in 上海)
                    continue
                if word in canon_level:
                    lv = item_level(tok, canon_level, raised_w)          # 过#3 can be raised, 过#1 not
                elif w.entry_id in entry_level:
                    lv = entry_level[w.entry_id]
                elif w.options:
                    lv = min((entry_level.get(e) or 99) for ids in w.options.values() for e in ids)
                else:
                    lv = None
                if lv is not None and lv < L:
                    continue
                if not known:
                    run.stats[f"L{L}: word uses whose meaning isn't tagged yet (counted as the plain word)"] += 1
                tokens.add(tok)
                if lv == L:
                    level_words.add(tok)
            elif w.kind == "name":
                tokens.add(w.text)
            elif w.kind == "number":
                tokens.update(number_chars(w.text))
        tokens -= known_below
        rules = {r for r in tags.get(s.id, ()) if rule_level.get(r) == L and r not in exempt}
        info[s.id] = Info(s.id, s.hanzi, s.english, s.topic, bool(s.is_hsa), frozenset(tokens),
                          frozenset(level_words), frozenset(rules),
                          " ".join(sorted({x.source for x in s.sources})))
    return info


def build_level(run, L, info, known_below, level_rules, level_words, impossible, written_words):
    b = LevelBuilder(run, L, info, known_below, level_rules, level_words, impossible)
    hsa = sorted(sid for sid, it in info.items() if it.is_hsa)
    by_target = defaultdict(set)
    for sid, target in written_words.items():
        if sid in info:
            by_target[target].add(sid)
    held = set().union(*by_target.values()) if by_target else set()
    pool = {sid for sid, it in info.items() if not it.is_hsa and sid not in held}
    run.stats[f"L{L}: hsk-sentences-audio sentences"] = len(hsa)
    run.stats[f"L{L}: other tagged sentences (pool)"] = len(pool)
    b.start(hsa)
    b.balance()
    b.no_floor = b.place_leftover_rules(pool)
    b.place_pool(pool)
    b.place_written_words(by_target)
    b.fix_floors()
    b.minimum_pass()
    b.vocab_splits()
    b.gap_list = b.gaps()
    run.stats[f"L{L}: units"] = len(b.units)
    return b


def unreachable_rules(L, level_rules, tags, rule_level, exempt, sentence_level):
    """{rule: (harder rule, its level, share)} for level-L rules with no level-L sentence where at
    least half of their sentences also carry the same harder rule: a sentence written for them
    would most likely get that tag too and come out above level L."""
    by_rule = defaultdict(list)
    for sid, rids in tags.items():
        if sid in sentence_level:
            for r in rids:
                by_rule[r].append(sid)
    out = {}
    for r in level_rules:
        sids = by_rule.get(r, [])
        if not sids or any(sentence_level[s] == L for s in sids):
            continue
        harder = Counter(g for s in sids for g in tags[s]
                         if g != r and g not in exempt and (rule_level.get(g) or 0) > L)
        if harder:
            g, n = harder.most_common(1)[0]
            if n / len(sids) >= 0.5:
                out[r] = (g, rule_level[g], n / len(sids))
    return out


# ------------------------------------------------------------------------- saving

def save(db, builders):
    for model in (UnitGap, UnitWord, UnitRule, UnitSentence, Unit):
        recreate_table(db, model)
    for L, b in builders.items():
        ids = {}
        for i, u in enumerate(b.units, 1):
            row = Unit(level=L, position=i, topic=u.topic, origin=u.origin, split_group=u.split_group)
            db.add(row)
            db.flush()
            ids[u] = row.id
        ti = b.tok_intro()
        for sid, u in b.where.items():
            k = b.pos(u)
            db.add(UnitSentence(unit_id=ids[u], sentence_id=sid,
                                new_words=sorted(t for t in b.info[sid].tokens if ti[t] == k)))
        for r, u in b.intro.items():
            db.add(UnitRule(rule_id=r, unit_id=ids[u],
                            sentences=sum(r in b.info[s].rules for x in b.group(u) for s in x.sentences)))
        uses = Counter(t for sid in b.where for t in b.info[sid].level_words)
        for t, k in ti.items():
            db.add(UnitWord(level=L, word=t, unit_id=ids[b.units[k]], of_level=t in b.level_words,
                            sentences=uses[t]))
        for kind, target, u, have, needed in b.gap_list:
            db.add(UnitGap(level=L, unit_id=ids[u], kind=kind, target=target, have=have, needed=needed))


# ------------------------------------------------------------------------ reports

def plan_cost(b, L, known_below_words):
    p_in, p_out = PRICES[PLAN_MODEL]
    by_unit = defaultdict(list)
    for g in b.gap_list:
        by_unit[b.pos(g[2])].append(g)
    ti = b.tok_intro()
    tokens_in = tokens_out = 0
    sentences = 0
    for k, gs in by_unit.items():
        allowed = len(known_below_words) + sum(1 for v in ti.values() if v <= k)
        chars = PLAN_PROMPT_CHARS + allowed * PLAN_CHARS_PER_ALLOWED_WORD + len(gs) * PLAN_CHARS_PER_TARGET
        tokens_in += chars * TOKENS_PER_CHAR
        n = sum(g[4] for g in gs)
        sentences += n
        tokens_out += n * PLAN_OUTPUT_TOKENS_PER_SENTENCE
    write = (tokens_in * p_in + tokens_out * p_out) / 1e6 * BATCH
    tag = sentences * TAG_DOLLARS_PER_SENTENCE
    return {"requests": len(by_unit), "sentences": sentences, "write": write, "tag": tag}


def write_reports(builders, rule_titles, known_words_by_level, run, meanings):
    show = lambda tok: display(tok, meanings)
    UNITS_DIR.mkdir(parents=True, exist_ok=True)
    md = ["# Units", "",
          f"Settings (constants.py): SENTENCES_PER_RULE {C.SENTENCES_PER_RULE}, SENTENCES_PER_WORD "
          f"{C.SENTENCES_PER_WORD}, GRAMMAR_THRESHOLD {C.GRAMMAR_THRESHOLD}, "
          f"VOCAB_BUDGET {C.VOCAB_BUDGET}, VOCAB_LIMIT {C.VOCAB_LIMIT}, "
          f"RANDOM_SEED {C.RANDOM_SEED}", ""]
    checks = ["# Checks (step 15) and the AI plan (step 12)", ""]
    unit_rows, sent_rows, plan_rows = [], [], []
    for L, b in builders.items():
        ti = b.tok_intro()
        gaps_by_unit = defaultdict(list)
        for g in b.gap_list:
            gaps_by_unit[g[2]].append(g)
        md += [f"## HSK {L}: {len(b.units)} units, {len(b.where)} sentences", "",
               "| # | topic | origin | sentences (audio + other) | new rules | new words | short of sentences |",
               "|---|---|---|---|---|---|---|"]
        for i, u in enumerate(b.units):
            n_hsa = sum(b.info[s].is_hsa for s in u.sentences)
            new = sorted(b.unit_new_tokens(i))
            rules = [rule_titles.get(r, r) for r in b.rules_of(u)]
            short = gaps_by_unit.get(u, [])
            short_txt = (f"{sum(g[0] == 'rule' for g in short)} rules, "
                         f"{sum(g[0] == 'word' for g in short)} words") if short else ""
            origin = u.origin + (f" (group {u.split_group})" if u.split_group else "")
            md.append(f"| {i + 1} | {u.label()} | {origin} | {len(u.sentences)} ({n_hsa} + "
                      f"{len(u.sentences) - n_hsa}) | {'; '.join(rules)} | {len(new)} | {short_txt} |")
            unit_rows.append([L, i + 1, u.topic, u.origin, u.split_group, len(u.sentences), n_hsa,
                              " | ".join(rules), len(new), " ".join(show(x) for x in new)])
            for sid in sorted(u.sentences, key=lambda s: (not b.info[s].is_hsa, s)):
                it = b.info[sid]
                sent_rows.append([L, i + 1, sid, it.hanzi, it.english, it.sources,
                                  " | ".join(rule_titles.get(r, r) for r in sorted(it.rules)),
                                  " ".join(show(t) for t in sorted(it.tokens) if ti[t] == i)])
        md.append("")
        for kind, target, u, have, needed in b.gap_list:
            plan_rows.append([L, b.pos(u) + 1, u.label(), kind,
                              f"{target} ({rule_titles.get(target, '')})" if kind == "rule" else show(target),
                              have, needed, "yes" if kind == "word" and target in b.planned_words else ""])
        cost = plan_cost(b, L, known_words_by_level[L])
        checks += [f"## HSK {L}", ""] + b.checks(b.gap_list, rule_titles) + [
            "", f"AI plan (nothing sent): **{cost['requests']} requests** (one per unit with gaps), "
            f"**{cost['sentences']} sentences** to write. Rough cost: writing ${cost['write']:.2f} "
            f"(Sonnet, batch) + tagging the new sentences ${cost['tag']:.2f}.", ""]
        if b.no_floor:
            checks.append(f"Rules with no floor (placed at the end; their sentences mostly come from "
                          f"step 12): {', '.join(rule_titles.get(r, r) for r in b.no_floor)}")
            checks.append("")
        if b.skipped:
            checks.append("Left out of the AI plan (a sentence written for them would come out above this "
                          "level, because it would also get a harder rule's tag):")
            checks += [f"- {rule_titles.get(r, r)}: {share:.0%} of its sentences are also tagged "
                       f"{rule_titles.get(g, g)} (HSK {lv})" for r, (g, lv, share) in sorted(b.skipped.items())]
            checks.append("")
        run.stats[f"L{L} plan: sentences to write"] = cost["sentences"]
        run.stats[f"L{L} plan: requests"] = cost["requests"]
        run.stats[f"L{L} plan: rough cost in $"] = round(cost["write"] + cost["tag"], 2)

    (UNITS_DIR / "units.md").write_text("\n".join(md), encoding="utf-8")
    (UNITS_DIR / "checks.md").write_text("\n".join(checks), encoding="utf-8")
    _csv("units.csv", ["level", "unit", "topic", "origin", "split group", "sentences", "audio sentences",
                       "new rules", "new words (count)", "new words"], unit_rows)
    _csv("sentences.csv", ["level", "unit", "sentence", "hanzi", "english", "sources", "level rules",
                           "new words"], sent_rows)
    _csv("ai_plan.csv", ["level", "unit", "unit topic", "kind", "target", "have", "to write",
                         "never used"], plan_rows)


def _csv(name, header, rows):
    with open(UNITS_DIR / name, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


# --------------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.add_argument("--max-level", type=int, default=2, help="build levels 1 to N (default 2)")
    args = parser.parse_args()
    run = Run("build_units")
    with results_session() as db:
        rules = {r.id: r for r in db.query(Rule).all()}
        rule_level, raised = effective_rule_levels(db)      # filter words can raise a rule's level
        rule_titles = {rid: r.title for rid, r in rules.items()}
        exempt = {rid for rid in load_json(LEVEL_EXEMPT_FILE, {}) if not rid.startswith("_")}
        entries = db.query(VocabEntry).all()
        entry_level = {e.id: e.level for e in entries}
        tags = final_tags(db, counting=True)                # overlap pairs applied
        # 玩儿 and 玩 count as one word; a word whose sentences nearly all carry a harder rule
        # counts at that rule's level (rule_levels.raised_words)
        canon_level, aliases, raised_w = word_levels(db, tags, rule_level, exempt)
        entry_word = {e.id: aliases.get(e.word, e.word) for e in entries}
        run.stats["words with and without 儿 counted as one"] = len(aliases)
        run.stats["words raised to their rule's level"] = len(raised_w)
        meanings = load_meanings(db)
        mean = (meanings, {w: meanings_hash(r) for w, r in meanings.items()}, load_choices(db))
        sentence_level = dict(db.query(Sentence.id, Sentence.level).filter(
            Sentence.level.isnot(None), Sentence.status == "active"))
        written_words = {w.sentence_id: w.target for w in db.query(WrittenSentence).filter(
            WrittenSentence.kind == "word", WrittenSentence.sentence_id.isnot(None))}
        builders, known_words_by_level = {}, {}
        carried = set()                                   # tokens used by lower levels' units
        for L in range(1, args.max_level + 1):
            known_below = {w for w, lv in canon_level.items() if lv < L} | carried
            known_words_by_level[L] = known_below
            level_rules = sorted(r for r, lv in rule_level.items() if lv == L and r not in exempt)
            level_words = {x for w in canon_level for x in targets_for(w, meanings)
                           if item_level(x, canon_level, raised_w) == L}
            info = load_level(db, run, L, tags, rule_level, exempt, entry_level, entry_word, known_below, mean,
                              canon_level, raised_w)
            impossible = unreachable_rules(L, level_rules, tags, rule_level, exempt, sentence_level)
            run.progress(f"HSK {L}: {len(info)} sentences, {len(level_rules)} rules, "
                         f"{len(level_words)} words (one per meaning)")
            b = build_level(run, L, info, known_below, level_rules, level_words, impossible, written_words)
            builders[L] = b
            carried |= set(b.tok_intro())
        save(db, builders)
        db.commit()
        write_reports(builders, rule_titles, known_words_by_level, run, meanings)
    run.stats["reports"] = str(UNITS_DIR)
    run.write_summary()


if __name__ == "__main__":
    main()
