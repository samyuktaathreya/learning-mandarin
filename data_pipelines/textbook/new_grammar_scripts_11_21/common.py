"""Shared paths, per-run logging and small text helpers for the Part A scripts.

Nothing here imports `app`, so the helpers can be used and tested on their own.
"""
import argparse
import hashlib
import json
import logging
import re
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
TEXTBOOK_DIR = SCRIPT_DIR.parent                     # data_pipelines/textbook
INTERMEDIATE_DIR = TEXTBOOK_DIR / "data" / "intermediate"
REPORTS_DIR = SCRIPT_DIR / "reports"
DEBUG_DIR = TEXTBOOK_DIR / "debug"

RESULTS_DB = TEXTBOOK_DIR / "new_grammar.db"         # results (gitignored)
CACHE_DB = TEXTBOOK_DIR / "ai_cache.db"              # every AI answer, kept across rebuilds

RULE_FILTER_FIXES = SCRIPT_DIR / "rule_filter_fixes.json"
TAG_FIXES = SCRIPT_DIR / "tag_fixes.json"

ASG_POINTS_FILE = INTERMEDIATE_DIR / "allsetlearning" / "asg_points.json"
TATOEBA_FILE = INTERMEDIATE_DIR / "tatoeba" / "cmn_filtered.tsv"
KRMANIK_DIRNAME = "chinese_grammar_krmanik"          # hsk1.csv … hsk4.csv
MANDARIN_HQ_DIRNAME = "mandarin_hq_hsk_sentences"    # 1.csv, 2.csv

MAX_LEVEL = 4                                        # HSK 1–4
COMMIT_EVERY = 200

# Sources, best first. Where merged duplicates disagree on a field, the first wins.
SOURCE_PRIORITY = ["hsa", "krmanik", "asg", "mandarin_hq", "tatoeba", "written"]   # written = AI (step 12)
TRIAL_SOURCES = {"krmanik", "asg"}                   # sentences with a rule label


def raw_dir() -> Path:
    from app.core.config.textbook import TEXTBOOK_RAW_DIR
    return Path(TEXTBOOK_RAW_DIR)


LEVEL_PREFIX = "new-"                                 # word levels: HSK 3.0 (2021), like AllSet's hsk_2021
SENSE_CHOICES_FILE = TEXTBOOK_DIR / "data" / "archived" / "sense_choices.csv"   # old pipeline's choices


def vocab_file() -> Path:
    from data_pipelines.textbook.scripts import hsk_vocab_source as hvs
    return raw_dir() / hvs.VOCAB_FILE


def overrides_file() -> Path:
    from data_pipelines.textbook.scripts import hsk_vocab_source as hvs
    return raw_dir() / hvs.OVERRIDES_FILE


# --------------------------------------------------------------------------- run

class Run:
    """Per-run state: logger, stats, AI decisions to review, errors."""

    def __init__(self, name: str, estimate: bool = False):
        self.name = name
        self.estimate = estimate
        self.stats = Counter()
        self.review: list[str] = []
        self.errors: list[str] = []
        log_dir = DEBUG_DIR / name
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = log_dir / f"{datetime.now():%Y%m%d_%H%M%S}.txt"
        self.logger = logging.getLogger(f"{name}.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        fh = logging.FileHandler(self.log_path, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        ch = logging.StreamHandler()
        ch.setLevel(logging.WARNING)
        ch.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self.logger.addHandler(fh)
        self.logger.addHandler(ch)

    def error(self, msg: str):
        self.logger.error(msg)
        self.errors.append(msg)

    def progress(self, msg: str):
        """A progress line on the terminal (and in the log), for steps that take a while."""
        self.logger.info(msg)
        print(f"[{datetime.now():%H:%M:%S}] {self.name}: {msg}", flush=True)

    def decided(self, msg: str):
        """Record one AI-made decision for the '-- review these' list."""
        self.logger.info("AI: %s", msg)
        self.review.append(msg)

    def write_summary(self):
        log = self.logger
        log.info("-- stats")
        for k, v in sorted(self.stats.items()):
            log.info("  %s: %s", k, v)
        if self.review:
            log.info("-- review these (%d)", len(self.review))
            for m in self.review:
                log.info("  %s", m)
        if self.errors:
            log.info("-- errors (%d)", len(self.errors))
            for m in self.errors:
                log.info("  %s", m)
        print(f"\n{self.name}{' (estimate, nothing saved)' if self.estimate else ''}")
        for k, v in sorted(self.stats.items()):
            print(f"  {k}: {v}")
        if self.review:
            print(f"  AI decisions to review: {len(self.review)} (listed in the log)")
        if self.errors:
            print(f"  errors: {len(self.errors)}")
            for m in self.errors[:5]:
                print(f"    {m}")
        print(f"  log: {self.log_path}")


# -------------------------------------------------------------------------- text

def is_cjk(ch: str) -> bool:
    o = ord(ch)
    return 0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2FA1F


def is_punct(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "PSZ" or ch.isspace()


def has_cjk(text: str) -> bool:
    return any(is_cjk(c) for c in text)


def clean_hanzi(text: str) -> str:
    """Trim, and drop spaces except between two Latin letters/digits ("Tom Smith")."""
    text = unicodedata.normalize("NFC", (text or "").strip())
    return re.sub(r"\s+", lambda m: " " if _ascii_alnum_around(text, m) else "", text)


def _ascii_alnum_around(text, m):
    before = text[m.start() - 1] if m.start() > 0 else ""
    after = text[m.end()] if m.end() < len(text) else ""
    return before.isascii() and before.isalnum() and after.isascii() and after.isalnum()


def sentence_key(text: str) -> str:
    """Two sentences are the same when these keys match: no punctuation, no spaces."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    return "".join(c for c in text if not is_punct(c))


def strip_er(word: str) -> str:
    """有点儿 and 有点 count as the same word when matching."""
    return word[:-1] if len(word) > 1 and word.endswith("儿") else word


def parse_json_object(text: str):
    """Pull a JSON object out of an AI reply. Returns None if there isn't one."""
    if not text:
        return None
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.S)
    for candidate in (t, (re.search(r"\{.*\}", t, re.S) or [None])[0]):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
            return obj if isinstance(obj, dict) else None
        except ValueError:
            # text after the JSON: decode just the first object
            try:
                obj, _ = json.JSONDecoder().raw_decode(candidate[candidate.index("{"):])
                return obj if isinstance(obj, dict) else None
            except ValueError:
                continue
    return None


def stable_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def load_json(path: Path, default):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def chunked(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def add_common_args(parser, ai: bool = False, scope: bool = False):
    parser.add_argument("--limit", type=int, help="process at most N items")
    if ai:
        parser.add_argument("--estimate", action="store_true",
                            help="make no AI calls; count the calls needed and save nothing")
        parser.add_argument("--batch", action=argparse.BooleanOptionalAction, default=True,
                            help="send AI calls through the Message Batches API: about half price, slower "
                                 "(the default; --no-batch sends them one by one at full price)")
        parser.add_argument("--wait", type=int, default=120,
                            help="batch mode: minutes to wait for results before exiting (default 120; "
                                 "run the same command again later to collect)")
    if scope:
        parser.add_argument("--scope", choices=["trial", "all"], default="trial",
                            help="trial = krmanik/AllSet sentences only (default); all = whole pool")
    return parser
