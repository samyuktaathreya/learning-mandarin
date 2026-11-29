"""Readers for the five sources. Each returns plain dicts; the scripts decide what to store.

Readers take file paths as arguments, so they can be tried on any file without the database.
"""
import csv
import json
import re
import unicodedata
from collections import OrderedDict, defaultdict
from pathlib import Path

from .common import MAX_LEVEL, clean_hanzi, has_cjk

KRMANIK_ATTRIBUTION = "Chinese Grammar Wiki, AllSet Learning (CC BY-NC-SA 3.0), via chinese-grammar (krmanik)"
ASG_ATTRIBUTION = "Chinese Grammar Wiki, AllSet Learning (CC BY-NC-SA 3.0)"
HSA_ATTRIBUTION = "hsk-sentences-audio (CC-BY-SA-4.0)"
MANDARIN_HQ_ATTRIBUTION = "Mandarin HQ HSK sentences"
TATOEBA_ATTRIBUTION = "Tatoeba (CC BY 2.0 FR)"


# ------------------------------------------------------------------------ krmanik

def rule_id_from_url(url: str) -> str | None:
    m = re.search(r"(ASG[0-9A-Za-z]+)\s*/?\s*$", url or "")
    return m.group(1) if m else None


def read_krmanik(path: Path, level: int, log=None) -> list[dict]:
    """hsk{N}.csv rows: split, hanzi, pinyin, english, [sound:…], :: pattern ::, used for,
    point title, AllSet URL. A header row, if any, is skipped."""
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for n, row in enumerate(csv.reader(f), 1):
            if len(row) < 9:
                if row and log:
                    log.warning("%s row %d: expected 9 columns, got %d; skipped", path.name, n, len(row))
                continue
            rule_id = rule_id_from_url(row[8])
            if not rule_id:
                if n > 1 and log:
                    log.warning("%s row %d: no AllSet id in %r; skipped", path.name, n, row[8])
                continue
            rows.append({
                "row": n, "level": level, "rule_id": rule_id, "url": row[8].strip(),
                "split": row[0].split(), "hanzi": clean_hanzi(row[1]), "pinyin": row[2].strip(),
                "english": row[3].strip(), "sound": re.sub(r"^\[sound:|\]$", "", row[4].strip()),
                "patterns": [p.strip() for p in row[5].split("::") if p.strip()],
                "used_for": [u.strip() for u in row[6].split(",") if u.strip()],
                "title": row[7].strip(),
            })
    return rows


def _norm_title(title: str) -> str:
    t = unicodedata.normalize("NFKC", title or "").lower()
    t = re.sub(r"[\"'“”‘’`]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def read_all_krmanik(krmanik_dir: Path, pages: dict, log=None, errors=None) -> list[dict]:
    """krmanik hsk1–hsk4 rows, with each row's AllSet id fixed to a real page id.

    krmanik numbers its rows onto the page id (the page ASGLQKD2 also appears as
    ASGLQKD3 … ASGLQKD15). An id that isn't a page in asg_points.json is mapped to the
    page with the same title; the original id is kept as "raw_rule_id"."""
    rows = []
    for level in range(1, MAX_LEVEL + 1):
        path = krmanik_dir / f"hsk{level}.csv"
        if not path.exists():
            if errors is not None:
                errors.append(f"missing {path}")
            continue
        rows.extend(read_krmanik(path, level, log))
    page_by_title = defaultdict(set)
    for pid, page in pages.items():
        page_by_title[_norm_title(page.get("title"))].add(pid)
    known_by_title = defaultdict(set)
    for r in rows:
        if r["rule_id"] in pages:
            known_by_title[_norm_title(r["title"])].add(r["rule_id"])
    mapping, unresolved = {}, set()
    for r in rows:
        rid = r["rule_id"]
        if rid in pages or rid in mapping or rid in unresolved:
            continue
        title = _norm_title(r["title"])
        cands = known_by_title.get(title) or page_by_title.get(title) or set()
        if len(cands) == 1:
            mapping[rid] = next(iter(cands))
        else:
            unresolved.add(rid)
            if log:
                log.warning("%s (%s): %s; kept as its own rule", rid, r["title"],
                            f"several pages have this title: {sorted(cands)}" if cands
                            else "no page in asg_points.json has this title")
    for r in rows:
        r["raw_rule_id"] = r["rule_id"]
        r["rule_id"] = mapping.get(r["rule_id"], r["rule_id"])
    if log:
        log.info("krmanik ids mapped to pages by title: %s", mapping)
    return rows


# --------------------------------------------------------------------- asg_points

# asg_points.json is made by test_scripts/parse_asg.py. Key names are matched loosely so a
# small naming difference doesn't break the run; build_rules logs which keys it used.
EXAMPLE_KEYS = {
    "hanzi": ["hanzi", "chinese", "zh", "text", "sentence"],
    "pinyin": ["pinyin"],
    "english": ["english", "en", "translation", "eng"],
    "split": ["split", "word_split", "words", "tokens", "segmented", "wiki_split"],
    "point": ["marked", "point_words", "grammar_words", "point", "highlight", "highlighted", "em", "bold"],
    "section": ["section"],
}
WRONG_KEYS = ["wrong", "incorrect", "is_wrong"]
CORRECT_KEYS = ["correct", "is_correct", "ok", "valid"]
MARK_KEYS = ["mark", "class", "kind", "type"]


def _pick(d: dict, names: list[str]):
    for n in names:
        if n in d and d[n] not in (None, "", []):
            return n, d[n]
    return None, None


def _as_words(x, split=None) -> list[str]:
    if x is None:
        return []
    if isinstance(x, str):
        return x.split()
    out = []
    for item in x:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, int) and split and 0 <= item < len(split):
            out.append(split[item])
        elif isinstance(item, dict):
            k, v = _pick(item, ["word", "text", "hanzi", "surface"])
            if isinstance(v, str):
                out.append(v)
    return [w.strip() for w in out if w and w.strip()]


def _strings(x, out):
    if isinstance(x, str):
        out.append(x)
    elif isinstance(x, list):
        for v in x:
            _strings(v, out)
    elif isinstance(x, dict):
        for v in x.values():
            _strings(v, out)
    return out


def load_asg_points(path: Path, log=None) -> dict[str, dict]:
    """{ASG id: {"id","title","hsk_2021","examples":[...],"patterns":[...],"page_text"}}."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        if all(isinstance(v, dict) for v in data.values()) and any(str(k).startswith("ASG") for k in data):
            pages = [dict(v, id=v.get("id") or k) for k, v in data.items()]
        else:
            lists = [v for v in data.values() if isinstance(v, list)]
            pages = lists[0] if lists else []
    else:
        pages = data
    used = {}
    out = {}
    for page in pages:
        if not isinstance(page, dict):
            continue
        pid = page.get("id") or rule_id_from_url(page.get("url", ""))
        if not pid:
            continue
        examples = []
        for ex in page.get("examples") or []:
            if not isinstance(ex, dict):
                continue
            norm = {}
            for field, names in EXAMPLE_KEYS.items():
                k, v = _pick(ex, names)
                if k:
                    used.setdefault(field, k)
                norm[field] = v
            split = _as_words(norm["split"])
            hanzi = norm["hanzi"] if isinstance(norm["hanzi"], str) else "".join(split)
            norm["hanzi"] = clean_hanzi(hanzi)
            norm["split"] = split or None
            norm["point"] = _as_words(norm["point"], split)
            norm["correct"] = _is_correct(ex)
            norm["english"] = norm["english"] if isinstance(norm["english"], str) else (
                (norm["english"] or {}).get("en") if isinstance(norm["english"], dict) else None)
            if has_cjk(norm["hanzi"]):
                examples.append(norm)
        blocks = page.get("blocks") or []
        # AllSet's ✗ / ○ form lists (<li class="x|o">): parse_asg keeps them as
        # [{text, ok}], at page level ("forms") or as {"type": "forms", "items"} blocks.
        # Only the ✗ ones are used, as wrong-usage contrasts; they never enter the pool.
        form_items = list(page.get("forms") or [])
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "forms":
                form_items.extend(b.get("items") or [])
        for item in form_items:
            if isinstance(item, dict) and item.get("ok") is False and isinstance(item.get("text"), str) \
                    and has_cjk(item["text"]):
                examples.append({"hanzi": clean_hanzi(item["text"]), "pinyin": None, "english": None,
                                 "split": item["text"].split() or None, "point": [], "correct": False,
                                 "section": "forms (wrong)"})
        patterns = []
        for st in page.get("structures") or []:
            text = st if isinstance(st, str) else (st.get("text") if isinstance(st, dict) else None)
            if text and text.strip() and text.strip() not in patterns:
                patterns.append(text.strip())
        for b in blocks:
            if isinstance(b, dict) and any(isinstance(b.get(k), str) and re.search(
                    r"struct|jiegou|pattern", b.get(k), re.I) for k in ("type", "kind", "class")):
                for s in _strings({k: v for k, v in b.items() if k not in ("type", "kind", "class")}, []):
                    if s.strip() and s.strip() not in patterns:
                        patterns.append(s.strip())
        page_text = "\n".join(s.strip() for s in _strings(blocks, []) if s.strip())
        out[pid] = {"id": pid, "title": page.get("title") or "", "hsk_2021": page.get("hsk_2021"),
                    "examples": examples, "patterns": patterns, "page_text": page_text[:2500]}
    if log:
        log.info("asg_points.json: %d pages; example keys used: %s", len(out), used)
        missing = [f for f in EXAMPLE_KEYS if f not in used]
        if missing:
            log.warning("asg_points.json: no example key found for %s (looked for %s)",
                        missing, {f: EXAMPLE_KEYS[f] for f in missing})
    return out


def _is_correct(ex: dict) -> bool:
    k, v = _pick(ex, CORRECT_KEYS)
    if k is not None:
        return bool(v)
    k, v = _pick(ex, WRONG_KEYS)
    if k is not None:
        return not bool(v)
    k, v = _pick(ex, MARK_KEYS)
    if isinstance(v, str) and v.strip().lower() in ("x", "wrong", "incorrect", "bad"):
        return False
    section = ex.get("section")
    if isinstance(section, str) and re.search(r"incorrect|wrong|mistake|error|not correct", section, re.I):
        return False
    return True


# ------------------------------------------------------------ hsk-sentences-audio

def read_hsa() -> list[dict]:
    from hsk_sentences_audio import audio_url, load_sentences
    out = []
    for card in load_sentences():
        out.append({
            "source_id": card["id"], "hanzi": clean_hanzi(card.get("chinese", "")),
            "english": (card.get("translation") or {}).get("en"),
            "pinyin": card.get("pinyin_numbered") or card.get("pinyin"),
            "topic": card.get("topic"), "audio": audio_url(card) if card.get("audio") else None,
            "source_level": card.get("hsk_level"),
            "split_hint": [t["word"] for t in card.get("tokens") or [] if t.get("word")] or None,
            "extra": {"sentence_type": card.get("sentence_type"),
                      "grammar_points": card.get("grammar_points"),
                      "audio_paths": card.get("audio")},
        })
    return out


# --------------------------------------------------------------------- mandarin hq

def read_mandarin_hq(path: Path, level: int) -> list[dict]:
    """No,Word,Pinyin,Chinese_Sentence,English_Translation"""
    out = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            hanzi = clean_hanzi(row.get("Chinese_Sentence", ""))
            if not hanzi:
                continue
            out.append({"source_id": f"{level}:{row.get('No')}", "hanzi": hanzi,
                        "english": (row.get("English_Translation") or "").strip() or None,
                        "pinyin": (row.get("Pinyin") or "").strip() or None,
                        "source_level": level, "target_word": (row.get("Word") or "").strip() or None})
    return out


# ------------------------------------------------------------------------ tatoeba

def read_tatoeba(path: Path) -> list[dict]:
    """cmn_filtered.tsv has one row per English translation; group them by sentence id."""
    grouped: "OrderedDict[str, dict]" = OrderedDict()
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            sid = (row.get("id") or "").strip()
            if not sid:
                continue
            item = grouped.get(sid)
            if item is None:
                item = grouped[sid] = {
                    "source_id": sid, "hanzi": clean_hanzi(row.get("text", "")), "english_all": [],
                    "attribution": f"{TATOEBA_ATTRIBUTION}, sentence #{sid} by {row.get('owner') or 'unknown'}",
                    "extra": {"owner": row.get("owner"), "eng_ids": [], "reason_kept": row.get("reason_kept")},
                }
            eng = (row.get("eng_text") or "").strip()
            if eng and eng not in item["english_all"]:
                item["english_all"].append(eng)
                item["extra"]["eng_ids"].append(row.get("eng_id"))
    for item in grouped.values():
        item["english"] = item["english_all"][0] if item["english_all"] else None
    return list(grouped.values())
