"""Word splitting against the HSK list, numbers, and the word spans filters match on.

Pure code (no database, no AI, no `app`), so it can be tested on its own.
"""
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .common import is_cjk, is_punct, strip_er

NUMERAL_CHARS = set("零〇一二三四五六七八九十百千万亿")
DIGITS = set("0123456789０１２３４５６７８９")
# Words that count as "a number" for the after_number filter, besides number pieces.
NUMBER_WORDS = set("一二两三四五六七八九十百千万亿几半") | {"多少"}



# --------------------------------------------------------------------- vocabulary

UNLEVELED = 99      # in the word list but with no level in the chosen version: counts as rare


def load_hsk_list(path, overrides_path=None, prefix: str = "new-") -> list[dict]:
    """The word list (disorganized_hsk_vocab_with_radicals.json): one entry per word
    entry and form (reading), with the entry's level under `prefix` ("new-3" → 3).

    Each raw entry is [{"simplified", "level": ["new-3", "old-2", …], "forms": [{"transcriptions":
    {"pinyin", "numeric"}, "meanings": […]}]}]. The same word can have several entries at
    different levels (different meanings). hsk_level_overrides.json sets a word's level for all
    its entries, or adds a word the list leaves out ({"儿": {"level": 1, "pinyin": "er2", …}})."""
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    overrides = {}
    if overrides_path and Path(overrides_path).exists():
        with open(overrides_path, encoding="utf-8") as f:
            for w, v in json.load(f).items():
                if not str(w).startswith("_"):
                    overrides[w] = dict(v) if isinstance(v, dict) else {"level": v}
    level_re = re.compile(rf"^{re.escape(prefix)}(\d+)")
    out, seen = [], set()
    for i, e in enumerate(raw):
        word = (e.get("simplified") or "").strip()
        if not word:
            continue
        levels = [int(m.group(1)) for tag in e.get("level") or [] if (m := level_re.match(str(tag)))]
        level = min(levels) if levels else None
        if word in overrides and "level" in overrides[word]:
            level = int(overrides[word]["level"])
        for j, form in enumerate(e.get("forms") or [{}]):
            tr = form.get("transcriptions") or {}
            out.append({"id": f"v{i}.{j}", "word": word, "level": level, "pinyin": tr.get("pinyin"),
                        "numeric": norm_numeric(tr.get("numeric") or tr.get("pinyin") or ""),
                        "meanings": [m for m in form.get("meanings") or [] if isinstance(m, str)]})
        seen.add(word)
    for word, o in overrides.items():
        if word not in seen and "level" in o:
            out.append({"id": f"override.{word}", "word": word, "level": int(o["level"]),
                        "pinyin": o.get("pinyin"), "numeric": norm_numeric(o.get("pinyin") or ""),
                        "meanings": list(o.get("meanings") or [])})
    return out


_TONE_MARKS = {}
for _base, _marked in {"a": "āáǎà", "e": "ēéěè", "i": "īíǐì", "o": "ōóǒò", "u": "ūúǔù", "ü": "ǖǘǚǜ"}.items():
    for _tone, _ch in enumerate(_marked, 1):
        _TONE_MARKS[_ch] = (_base, _tone)


def to_numeric(pinyin: str) -> str:
    """'bà ba' → 'ba4ba5' (neutral tone = 5)."""
    out = []
    for syl in unicodedata.normalize("NFC", pinyin).split():
        tone, base = 5, ""
        for ch in syl:
            if ch in _TONE_MARKS:
                b, tone = _TONE_MARKS[ch]
                base += b
            else:
                base += ch
        out.append(base.lower() + str(tone))
    return "".join(out)


def norm_numeric(pinyin: str) -> str:
    """Compact numeric pinyin: 'A1 la1 bo2 yu3' → 'a1la1bo2yu3'; tone marks are converted."""
    if any(c in _TONE_MARKS for c in unicodedata.normalize("NFC", pinyin)):
        return to_numeric(pinyin)
    return re.sub(r"\s+", "", pinyin).lower()


class Vocab:
    def __init__(self, entries: list[dict]):
        self.entries = {e["id"]: e for e in entries}
        by_surface: dict[str, list[str]] = defaultdict(list)
        for e in entries:
            if "…" in e["word"] or "..." in e["word"]:   # split patterns (越…越) can't match as one word
                continue
            by_surface[e["word"]].append(e["id"])
        # 有点儿 written as 有点: add the 儿-less spelling when it isn't a word of its own
        for surface, ids in list(by_surface.items()):
            base = strip_er(surface)
            if base != surface and base not in by_surface:
                by_surface[base] = list(ids)
        self.by_surface = dict(by_surface)
        self.max_len = max((len(s) for s in self.by_surface), default=1)

    def __contains__(self, surface):
        return surface in self.by_surface

    def level(self, eid: str) -> int:
        lv = self.entries[eid]["level"]
        return UNLEVELED if lv is None else lv

    def min_level(self, surface: str) -> int | None:
        levels = [self.level(i) for i in self.by_surface.get(surface, [])]
        return min(levels) if levels else None

    def default_entry(self, surface: str) -> str:
        """The lowest-level entry (used when every meaning is at the same level)."""
        return min(self.by_surface[surface], key=lambda i: (self.level(i), i))

    def choices(self, surface: str) -> dict[str, list[str]] | None:
        """{"a": [entry ids at the lowest level], "b": [entry ids at the next level], …}, or None
        when every meaning is at the same level (then the level doesn't depend on the meaning)."""
        groups = defaultdict(list)
        for eid in self.by_surface.get(surface, []):
            groups[self.level(eid)].append(eid)
        if len(groups) < 2:
            return None
        return {chr(ord("a") + n): ids for n, (_lv, ids) in enumerate(sorted(groups.items()))}

    def describe(self, ids: list[str], max_meanings: int = 4) -> str:
        """'hui4: can; be able to' for a choice, for the AI prompt."""
        parts = []
        for eid in ids:
            e = self.entries[eid]
            meanings = "; ".join(e["meanings"][:max_meanings]) or "(no meaning listed)"
            parts.append(f"{e['numeric'] or '?'}: {meanings}")
        return " / ".join(dict.fromkeys(parts))


# ---------------------------------------------------------------------- splitting

@dataclass
class Piece:
    text: str
    kind: str          # word | name | number | punct | unknown


def segment(text: str, vocab: Vocab, names=frozenset(), hint: list[str] | None = None) -> list[Piece]:
    """Split a sentence into pieces. A source's own split (or the old pipeline's) is used when
    its words, in order, rebuild the sentence apart from punctuation and spaces; pieces of it
    that aren't words are split again."""
    if hint:
        pieces = _align_hint(text, [h.strip() for h in hint if h and h.strip()], vocab, names)
        if pieces is not None:
            return _merge_unknown(pieces)
    return _merge_unknown(_dp(text, vocab, names))


def _align_hint(text, hint, vocab, names):
    pieces, i, n = [], 0, len(text)

    def skip_gap():
        nonlocal i
        while i < n and (text[i].isspace() or is_punct(text[i])):
            if not text[i].isspace():
                pieces.append(Piece(text[i], "punct"))
            i += 1

    for h in hint:
        if not text.startswith(h, i):
            skip_gap()
            if not text.startswith(h, i):
                return None
        kind = _whole_kind(h, vocab, names)
        pieces.extend([Piece(h, kind)] if kind else _dp(h, vocab, names))
        i += len(h)
    skip_gap()
    return pieces if i == n else None


def _whole_kind(h, vocab, names):
    if all(is_punct(c) for c in h):
        return "punct"
    if h in vocab:
        return "word"
    if h in names:
        return "name"
    if _is_number(h):
        return "number"
    return None


def _is_number(s):
    if not s:
        return False
    if all(c in DIGITS for c in s):
        return True
    return len(s) >= 2 and all(c in NUMERAL_CHARS or c in DIGITS for c in s)


# cost = (unknown characters, pieces, tie-break): fewest unknowns, then fewest pieces;
# on a tie a list word beats a number, and a number beats a name.
_TIE = {"word": 0, "number": 1, "name": 2, "punct": 0, "unknown": 0}


def _dp(text, vocab, names):
    n = len(text)
    best = [None] * (n + 1)
    best[0] = ((0, 0, 0), None, None)
    for i in range(n):
        if best[i] is None:
            continue
        cost = best[i][0]
        ch = text[i]
        cands = []
        if ch.isspace():
            cands.append((i + 1, None))
        elif is_punct(ch):
            cands.append((i + 1, "punct"))
        elif ch.isascii() and ch.isalpha():
            j = i
            while j < n and text[j].isascii() and text[j].isalnum():
                j += 1
            cands.append((j, "unknown"))      # Latin word: name or not, the AI decides
        else:
            if ch in DIGITS:
                j = i
                while j < n and (text[j] in DIGITS or text[j] in ".．"):
                    j += 1
                cands.append((j, "number"))
            elif ch in NUMERAL_CHARS:
                j = i
                while j < n and text[j] in NUMERAL_CHARS:
                    j += 1
                cands.extend((k, "number") for k in range(i + 2, j + 1))
            for L in range(1, min(vocab.max_len, n - i) + 1):
                s = text[i:i + L]
                if s in vocab:
                    cands.append((i + L, "word"))
                if s in names:
                    cands.append((i + L, "name"))
            cands.append((i + 1, "unknown"))
        for j, kind in cands:
            unk = cost[0] + (1 if kind == "unknown" else 0)
            pieces = cost[1] + (0 if kind is None else 1)
            tie = cost[2] + _TIE.get(kind, 0)
            new = ((unk, pieces, tie), i, kind)
            if best[j] is None or new[0] < best[j][0]:
                best[j] = new
    out = []
    j = n
    while j > 0:
        _cost, i, kind = best[j]
        if kind is not None:
            out.append(Piece(text[i:j], kind))
        j = i
    return out[::-1]


def _merge_unknown(pieces):
    out = []
    for p in pieces:
        if p.kind == "unknown" and out and out[-1].kind == "unknown" and has_only_cjk(p.text + out[-1].text):
            out[-1] = Piece(out[-1].text + p.text, "unknown")
        else:
            out.append(p)
    return out


def has_only_cjk(s):
    return all(is_cjk(c) for c in s)


# ------------------------------------------------------------------- sentence view

class SentView:
    """A split sentence, as the filters see it."""

    def __init__(self, hanzi: str, pieces: list[tuple[str, str]]):
        self.hanzi = hanzi
        self.pieces = pieces                     # [(text, kind)] in order
        self._spans = None

    @property
    def spans(self):
        """(start, end, word) for every run of 1–4 pieces that doesn't cross punctuation,
        plus each character of a number piece (一千 matches a 千 test). Words are compared
        without a final 儿."""
        if self._spans is None:
            spans = set()
            n = len(self.pieces)
            for i in range(n):
                if self.pieces[i][1] == "punct":
                    continue
                text = ""
                for j in range(i, min(n, i + 4)):
                    if self.pieces[j][1] == "punct":
                        break
                    text += self.pieces[j][0]
                    spans.add((i, j + 1, strip_er(text)))
                if self.pieces[i][1] == "number":
                    for ch in self.pieces[i][0]:
                        spans.add((i, i + 1, ch))
            self._spans = sorted(spans)
        return self._spans

    @property
    def word_set(self):
        if not hasattr(self, "_word_set"):
            self._word_set = {s[2] for s in self.spans}
        return self._word_set

    def has_word(self, word: str) -> bool:
        return strip_er(word) in self.word_set

    def find_in_order(self, parts: list[str]) -> bool:
        pos = 0
        for part in parts:
            w = strip_er(part)
            ends = [e for (s, e, t) in self.spans if t == w and s >= pos]
            if not ends:
                return False
            pos = min(ends)
        return True


# ------------------------------------------------------------------ number readings

_CN_DIGITS = "零一二三四五六七八九"


def _read_under_10000(n: int, leading: bool) -> str:
    out, zero = "", False
    for value, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        d = n // value % 10
        if d == 0:
            zero = bool(out)
            continue
        if zero:
            out += "零"
            zero = False
        if not (unit == "十" and d == 1 and not out and leading):
            out += _CN_DIGITS[d]
        out += unit
    return out


def read_integer(n: int) -> str:
    """35 → 三十五, 105 → 一百零五, 10000 → 一万 (the usual spoken reading)."""
    if n == 0:
        return "零"
    groups = []
    while n:
        groups.append(n % 10000)
        n //= 10000
    out, pending_zero = "", False
    for i in range(len(groups) - 1, -1, -1):
        g = groups[i]
        if g == 0:
            pending_zero = bool(out)
            continue
        if out and (pending_zero or g < 1000):
            out += "零"
        out += _read_under_10000(g, leading=not out) + ("", "万", "亿", "万亿")[i]
        pending_zero = False
    return out


def number_chars(text: str) -> list[str]:
    """The characters a learner has to know to read a number piece, in order, without repeats.
    Chinese numerals are taken as they are (三十五 → 三 十 五; 〇 → 零). Arabic digits are read the
    usual way (35 → 三 十 五, 3.5 → 三 点 五); a digit string of 7+ digits or with a leading zero
    (a phone number, 010) is read digit by digit. Years are read as numbers (2024 → 二 千 零 十 四),
    close enough for counting which characters are new."""
    text = unicodedata.normalize("NFKC", text)
    out = []

    def add(chars):
        for c in chars:
            if c not in out:
                out.append(c)

    for m in re.finditer(r"\d+(?:\.\d+)?|.", text):
        tok = m.group()
        if tok[0].isdigit():
            whole, _, frac = tok.partition(".")
            if (len(whole) > 1 and whole.startswith("0")) or len(whole) >= 7:
                add(_CN_DIGITS[int(d)] for d in whole)
            else:
                add(read_integer(int(whole)))
            if frac:
                add("点")
                add(_CN_DIGITS[int(d)] for d in frac)
        elif tok == "〇":
            add("零")
        elif tok in NUMERAL_CHARS or tok in "两点":
            add(tok)
    return out
