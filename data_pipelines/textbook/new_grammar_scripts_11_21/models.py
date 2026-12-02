"""Tables for the two pipeline databases.

- new_grammar.db (ResultsBase): rules, the sentence pool, words and grammar tags.
- ai_cache.db (CacheBase): every AI answer, so reruns never pay twice.

Both live in data_pipelines/textbook/, outside data/, so they are never deployed.
"""
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, Column, DateTime, Float, ForeignKey, Index, Integer,
                        String, Text, UniqueConstraint, create_engine, event)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

from .common import CACHE_DB, RESULTS_DB

ResultsBase = declarative_base()
CacheBase = declarative_base()


def _now():
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ results: rules

class Rule(ResultsBase):
    """One AllSet grammar point referenced by krmanik hsk1–hsk4.csv."""
    __tablename__ = "rules"
    id = Column(String, primary_key=True)          # ASG id, e.g. ASG846EA
    title = Column(String, nullable=False)
    hsk_level = Column(Integer, nullable=False)    # lowest krmanik file it appears in
    hsk_2021 = Column(JSON)                        # the wiki's own level, for the disagreement report
    patterns = Column(JSON, default=list)          # e.g. ["Subj. + 在 + Verb + Obj."]
    point_words = Column(JSON, default=list)       # words AllSet highlights in its examples
    used_for = Column(JSON, default=list)
    page_text = Column(Text)                       # page text for prompts (trimmed)
    url = Column(String)
    in_asg_points = Column(Boolean, default=True)

    examples = relationship("RuleExample", back_populates="rule", cascade="all, delete-orphan")
    filter = relationship("RuleFilter", back_populates="rule", uselist=False, cascade="all, delete-orphan")


class RuleExample(ResultsBase):
    """An example sentence for a rule, from krmanik or the AllSet page."""
    __tablename__ = "rule_examples"
    id = Column(Integer, primary_key=True)
    rule_id = Column(String, ForeignKey("rules.id"), nullable=False, index=True)
    origin = Column(String, nullable=False)        # krmanik | asg
    hanzi = Column(String, nullable=False)
    key = Column(String, nullable=False, index=True)
    english = Column(String)
    pinyin = Column(String)
    word_split = Column(JSON)
    point_words = Column(JSON, default=list)
    correct = Column(Boolean, default=True)        # False = AllSet's wrong-usage example

    rule = relationship("Rule", back_populates="examples")


class RuleFilter(ResultsBase):
    """The "could this sentence use this rule?" test for a rule."""
    __tablename__ = "rule_filters"
    rule_id = Column(String, ForeignKey("rules.id"), primary_key=True)
    kind = Column(String, nullable=False)          # test | comparison | freeform | none
    test = Column(JSON)                            # the fixed-type test (see filters.py)
    compares = Column(JSON)                        # comparison: the rule ids the page compares
    description = Column(Text)                     # freeform: plain-words description;
                                                   # comparison: which uses of the compared words count
    needs = Column(Text)                           # freeform: what it would need to be checkable
    status = Column(String, nullable=False)        # passed | rejected | freeform | hand
    problems = Column(JSON, default=list)          # why the last answer was rejected
    pass_share = Column(Float)                     # share of pool sentences the test lets through
    shortcut = Column(String)                      # None | candidate | kept | dropped | untested
    shortcut_fires = Column(Integer)
    shortcut_agree = Column(Integer)
    shortcut_disagree = Column(JSON)               # sentence ids where the AI disagreed
    model = Column(String)
    ai_answer_id = Column(Integer)
    updated_at = Column(DateTime, default=_now, onupdate=_now)

    rule = relationship("Rule", back_populates="filter")


class VocabEntry(ResultsBase):
    """One word entry + form (reading) of the HSK word list, with its level ("new-" version).
    Rebuilt by every split_words run."""
    __tablename__ = "vocab_entries"
    id = Column(String, primary_key=True)          # v<entry index>.<form index> in the list file
    word = Column(String, nullable=False, index=True)
    level = Column(Integer)                        # None: in the list but not in the "new-" levels (rare)
    pinyin = Column(String)
    numeric = Column(String)                       # compact numeric pinyin, e.g. yi1fu5
    meanings = Column(JSON, default=list)


# -------------------------------------------------------------- results: sentences

class Sentence(ResultsBase):
    """One unique sentence of the pool (duplicates across sources merged)."""
    __tablename__ = "sentences"
    id = Column(Integer, primary_key=True)
    key = Column(String, nullable=False, unique=True)   # sentence_key(): no punctuation/spaces
    hanzi = Column(String, nullable=False)
    english = Column(String)                       # what the app shows: english_ai if set, else english_source
    english_alt = Column(JSON, default=list)
    english_source = Column(String)                # the best source's own English (set by build_pool)
    english_ai = Column(String)                    # AI retranslation (retranslate.py); survives build_pool
    pinyin = Column(String)
    topic = Column(String)                         # hsk-sentences-audio only
    audio = Column(String)
    in_trial = Column(Boolean, default=False)      # has a krmanik/AllSet source
    is_hsa = Column(Boolean, default=False)        # has an hsk-sentences-audio source (Part B seeds)

    status = Column(String, nullable=False, default="active")   # active | pending | dropped
    drop_reason = Column(String)
    drop_detail = Column(String)
    split_status = Column(String)                  # None | ok | unknown | failed
    tag_status = Column(String)                    # None | tagged | failed
    tag_model = Column(String)
    level = Column(Integer)

    sources = relationship("SentenceSource", back_populates="sentence", cascade="all, delete-orphan")
    words = relationship("SentenceWord", back_populates="sentence", cascade="all, delete-orphan",
                         order_by="SentenceWord.position")
    rules = relationship("SentenceRule", back_populates="sentence", cascade="all, delete-orphan")
    notes = relationship("SentenceNote", back_populates="sentence", cascade="all, delete-orphan")


class SentenceSource(ResultsBase):
    __tablename__ = "sentence_sources"
    __table_args__ = (UniqueConstraint("source", "source_id"),)
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    source = Column(String, nullable=False)        # hsa | krmanik | asg | mandarin_hq | tatoeba
    source_id = Column(String, nullable=False)
    hanzi = Column(String)                         # as the source wrote it
    source_level = Column(Integer)                 # the source's own level (a hint only)
    label_rule_id = Column(String)                 # krmanik / AllSet: the page it is an example of
    target_word = Column(String)                   # Mandarin HQ: the word it was written for
    split_hint = Column(JSON)                      # the source's own word split
    attribution = Column(String)
    extra = Column(JSON)

    sentence = relationship("Sentence", back_populates="sources")


class SentenceWord(ResultsBase):
    __tablename__ = "sentence_words"
    __table_args__ = (UniqueConstraint("sentence_id", "position"),)
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    position = Column(Integer, nullable=False)
    text = Column(String, nullable=False)
    kind = Column(String, nullable=False)          # word | name | number | punct | unknown
    options = Column(JSON)                         # word whose meanings sit at different levels:
                                                   # {"a": [entry ids, lowest level], "b": [...], …}
    entry_id = Column(String)                      # the vocab entry used here (its level counts)
    decided_by = Column(String)                    # single (one level) | old | ai | None (not decided yet)

    sentence = relationship("Sentence", back_populates="words")


class SentenceRule(ResultsBase):
    """A rule a sentence uses, and how that was decided. A pair can have several rows
    (e.g. a krmanik label and the AI's own tag), which is what the accuracy report compares."""
    __tablename__ = "sentence_rules"
    __table_args__ = (UniqueConstraint("sentence_id", "rule_id", "source"),)
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    rule_id = Column(String, ForeignKey("rules.id"), nullable=False, index=True)
    source = Column(String, nullable=False)        # label | shortcut | ai | hand | hand_remove
    words = Column(JSON, default=list)             # the words doing the work
    model = Column(String)
    ai_answer_id = Column(Integer)

    sentence = relationship("Sentence", back_populates="rules")


class SentenceNote(ResultsBase):
    """The AI said the sentence uses a rule that wasn't among its candidates."""
    __tablename__ = "sentence_notes"
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)          # not_in_list
    note = Column(Text)
    ai_answer_id = Column(Integer)

    sentence = relationship("Sentence", back_populates="notes")


class RuleCheck(ResultsBase):
    """test_by_rule: one rule checked against one sentence, on its own ("does this sentence use
    this rule?"). Kept apart from sentence_rules so the test never changes the real tags."""
    __tablename__ = "rule_checks"
    __table_args__ = (UniqueConstraint("sentence_id", "rule_id", "model"),)
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    rule_id = Column(String, ForeignKey("rules.id"), nullable=False, index=True)
    model = Column(String, nullable=False)
    verdict = Column(String, nullable=False)       # yes | unsure | no
    words = Column(JSON, default=list)
    labelled = Column(Boolean, default=False)      # the sentence is labelled with this rule
    ai_answer_id = Column(Integer)


class TagCheck(ResultsBase):
    """tag_by_rule: the verdict for one sentence and one candidate rule (yes / no). A sentence's
    tags are rebuilt from these once every one of its candidates has a verdict."""
    __tablename__ = "tag_checks"
    __table_args__ = (UniqueConstraint("sentence_id", "rule_id"),)
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    rule_id = Column(String, ForeignKey("rules.id"), nullable=False, index=True)
    verdict = Column(String, nullable=False)       # yes | no
    words = Column(JSON, default=list)
    model = Column(String)                         # the AI model, or "shortcut"
    ai_answer_id = Column(Integer)


class OldHint(ResultsBase):
    """What the old pipeline already decided about a sentence (data/archived/sense_choices.csv)."""
    __tablename__ = "old_hints"
    key = Column(String, primary_key=True)
    hanzi = Column(String)
    split = Column(JSON)                           # the old words, in order (punctuation not included)
    choices = Column(JSON)                         # {word: {"pinyin", "english"}}, words used once in the sentence
    words = Column(JSON)                           # every CSV row for the sentence (pos tag, gloss, …), for later parts


class KnownName(ResultsBase):
    __tablename__ = "known_names"
    name = Column(String, primary_key=True)
    origin = Column(String)


# ------------------------------------------------------------- results: word meanings

class WordMeaning(ResultsBase):
    """A distinct, common meaning of a word (group_meanings.py). Every word that has been
    grouped has at least one row; a word with no rows hasn't been grouped yet."""
    __tablename__ = "word_meanings"
    __table_args__ = (UniqueConstraint("word", "number"),)
    id = Column(Integer, primary_key=True)
    word = Column(String, nullable=False, index=True)
    level = Column(Integer)
    number = Column(Integer, nullable=False)       # 1, 2, … within the word
    pinyin = Column(String)
    meaning = Column(String)                       # short English gloss
    decided_by = Column(String)                    # single (one definition, no AI) | ai
    ai_answer_id = Column(Integer)
    prompt_version = Column(Integer)               # group_meanings prompt it came from


class SentenceMeaning(ResultsBase):
    """Which meaning of a word a sentence uses (tag_meanings.py), for words with more than one.
    meaning 0 = a meaning group_meanings left out (rare); such sentences are dropped.
    meaning -1 = the word is only part of a name or a longer word here (上 in 上海): not counted."""
    __tablename__ = "sentence_meanings"
    __table_args__ = (UniqueConstraint("sentence_id", "position"),)
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False, index=True)
    position = Column(Integer, nullable=False)     # the word's position in sentence_words
    word = Column(String, nullable=False)
    meaning = Column(Integer, nullable=False)
    meanings_hash = Column(String)                 # the meaning list it was chosen from
    model = Column(String)
    ai_answer_id = Column(Integer)
    prompt_version = Column(Integer)               # tag_meanings prompt it came from


# ------------------------------------------------------------ results: written sentences

class WrittenSentence(ResultsBase):
    """A sentence the AI wrote for a unit's gap (write_sentences.py, step 12), and what became
    of it. Kept across build_pool reruns."""
    __tablename__ = "written_sentences"
    id = Column(Integer, primary_key=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), index=True)   # None: not saved (duplicate)
    level = Column(Integer, nullable=False)
    unit_position = Column(Integer)                # the unit it was written for (position at the time)
    unit_topic = Column(String)
    kind = Column(String, nullable=False)          # rule | word
    target = Column(String, nullable=False)        # rule id, or word ("打#2" = meaning 2)
    round = Column(Integer, nullable=False)        # 1, then 2 for the retry
    hanzi = Column(String)
    english = Column(String)
    status = Column(String, default="written")     # written | kept | failed | pending
    reason = Column(String)                        # why it failed / is pending
    ai_answer_id = Column(Integer)


# ---------------------------------------------------------------- results: units (Part B)

class Unit(ResultsBase):
    """A unit of one HSK level (build_units.py; rebuilt on every run)."""
    __tablename__ = "units"
    id = Column(Integer, primary_key=True)
    level = Column(Integer, nullable=False, index=True)
    position = Column(Integer, nullable=False)     # 1, 2, … within the level
    topic = Column(String)                         # the hsk-sentences-audio topic it started from
    origin = Column(String, nullable=False)        # topic | rule split | leftover rule | end | vocab split
    split_group = Column(Integer)                  # units made by one vocab split share this


class UnitSentence(ResultsBase):
    __tablename__ = "unit_sentences"
    __table_args__ = (UniqueConstraint("sentence_id"),)
    id = Column(Integer, primary_key=True)
    unit_id = Column(Integer, ForeignKey("units.id"), nullable=False, index=True)
    sentence_id = Column(Integer, ForeignKey("sentences.id"), nullable=False)
    new_words = Column(JSON, default=list)         # words this sentence brings that are new in the unit


class UnitRule(ResultsBase):
    """The unit that introduces a rule."""
    __tablename__ = "unit_rules"
    rule_id = Column(String, ForeignKey("rules.id"), primary_key=True)
    unit_id = Column(Integer, ForeignKey("units.id"), nullable=False, index=True)
    sentences = Column(Integer)                    # its sentences in that unit (split halves together)


class UnitWord(ResultsBase):
    """A word (or name, or number character) first used in a unit."""
    __tablename__ = "unit_words"
    __table_args__ = (UniqueConstraint("level", "word"),)
    id = Column(Integer, primary_key=True)
    level = Column(Integer, nullable=False)
    word = Column(String, nullable=False)
    unit_id = Column(Integer, ForeignKey("units.id"), nullable=False, index=True)
    of_level = Column(Boolean, default=False)      # one of this level's HSK words (counted for SENTENCES_PER_WORD)
    sentences = Column(Integer)                    # sentences using it as a word in that unit (split halves together)


class UnitGap(ResultsBase):
    """Step 12's plan: a rule or word short of sentences in the unit that introduces it."""
    __tablename__ = "unit_gaps"
    id = Column(Integer, primary_key=True)
    level = Column(Integer, nullable=False)
    unit_id = Column(Integer, ForeignKey("units.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)          # rule | word
    target = Column(String, nullable=False)        # rule id or word
    have = Column(Integer, nullable=False)
    needed = Column(Integer, nullable=False)       # sentences to write


def context_example_keys(examples) -> set[str]:
    """Keys of a rule's examples that are only context, e.g. the first line of a dialogue
    ("A: 北京下雨了。 B: 上海呢？"): on a page that marks its point, an AllSet example with nothing
    marked, or any example (krmanik too) without any of the marked words. These don't use the
    rule, so they are not labels and filters don't have to pass them. A page that marks
    nothing at all keeps every example."""
    asg = [e for e in examples if e.origin == "asg" and e.correct]
    marks = {w for e in asg for w in (e.point_words or []) if w}
    if not marks:
        return set()
    marked_keys = {e.key for e in asg if e.point_words}
    unmarked = {e.key for e in asg if not e.point_words}
    # krmanik splits dialogues into one row per line, so also: any example that contains none
    # of the words the page marks ("北京下雨了。" on the 呢 page)
    no_marks = {e.key for e in examples if e.correct and not any(m in e.hanzi for m in marks)}
    return (unmarked | no_marks) - marked_keys


PROMPT_EXAMPLES_PER_RULE = 3


def prompt_examples(examples, n: int = PROMPT_EXAMPLES_PER_RULE):
    """The examples shown with a rule in the tagging prompt (krmanik first, shortest first, no
    context lines, one per sentence). The accuracy report leaves these sentences out, since the
    AI has seen them."""
    context = context_example_keys(examples)
    out, seen = [], set()
    for e in sorted([e for e in examples if e.correct and e.key not in context],
                    key=lambda e: (e.origin != "krmanik", len(e.hanzi))):
        if e.key not in seen:
            seen.add(e.key)
            out.append(e)
    return out[:n]


def final_rule_ids(sentence: Sentence) -> set[str]:
    """The rules a sentence uses: every source's tags, minus hand removals."""
    removed = {r.rule_id for r in sentence.rules if r.source == "hand_remove"}
    return {r.rule_id for r in sentence.rules if r.source != "hand_remove"} - removed


# ----------------------------------------------------------------------- AI cache

class AIAnswer(CacheBase):
    """Every AI reply. Several rows can share a key; callers re-check them newest first."""
    __tablename__ = "ai_answers"
    __table_args__ = (Index("ix_ai_answers_lookup", "task", "model", "prompt_version", "input_hash"),)
    id = Column(Integer, primary_key=True)
    task = Column(String, nullable=False)          # write_filters | tag_grammar | unknown_words
    model = Column(String, nullable=False)
    prompt_version = Column(Integer, nullable=False)
    input_hash = Column(String, nullable=False)
    request = Column(JSON)                         # system, prompt, max_tokens
    reply = Column(Text)
    parsed_ok = Column(Boolean, default=False)
    passed = Column(Boolean)                       # did it pass the code checks (last time checked)
    problems = Column(JSON)
    input_tokens = Column(Integer)
    output_tokens = Column(Integer)
    via_batch = Column(Boolean, default=False)
    batch_id = Column(String, index=True)          # the Message Batch it came from, if any
    created_at = Column(DateTime, default=_now)


class AIBatch(CacheBase):
    """A Message Batch that was sent; results are collected on a later run if needed."""
    __tablename__ = "ai_batches"
    id = Column(Integer, primary_key=True)
    batch_id = Column(String, nullable=False, unique=True)
    task = Column(String, nullable=False)
    model = Column(String, nullable=False)
    prompt_version = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="submitted")   # submitted | collected
    requests = Column(JSON)                        # {custom_id: {"input_hash", "request"}}
    created_at = Column(DateTime, default=_now)
    collected_at = Column(DateTime)


def recreate_table(db, model):
    """Drop and recreate one table inside the session's transaction (for tables that are
    rebuilt from files on every run, so a column change never needs a migration)."""
    conn = db.connection()
    model.__table__.drop(conn, checkfirst=True)
    model.__table__.create(conn)


class CacheMeta(CacheBase):
    """One-off markers for the cache file itself (e.g. a key format change that was applied)."""
    __tablename__ = "cache_meta"
    key = Column(String, primary_key=True)
    value = Column(String)


# ------------------------------------------------------------------------ engines

def _engine(path):
    engine = create_engine(f"sqlite:///{path}")

    # pysqlite's own transaction handling breaks SAVEPOINT (db.begin_nested()); let
    # SQLAlchemy emit BEGIN itself (the recipe from the SQLAlchemy SQLite docs).
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        conn.exec_driver_sql("BEGIN")

    return engine


_factories = {}


def _add_missing_columns(engine, base):
    """New columns on existing tables are added automatically (SQLite ALTER TABLE ADD COLUMN),
    so a database built by an older version of these scripts keeps working."""
    with engine.begin() as conn:
        for table in base.metadata.sorted_tables:
            have = {row[1] for row in conn.exec_driver_sql(f'PRAGMA table_info("{table.name}")')}
            if not have:
                continue
            for col in table.columns:
                if col.name not in have:
                    ddl = col.type.compile(dialect=engine.dialect)
                    conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}')


def _session(base, path):
    if path not in _factories:
        engine = _engine(path)
        base.metadata.create_all(engine)
        _add_missing_columns(engine, base)
        _factories[path] = sessionmaker(bind=engine, expire_on_commit=False)
    return _factories[path]()


def results_session():
    """`with results_session() as db:` — new_grammar.db, tables created on first use."""
    return _session(ResultsBase, RESULTS_DB)


def cache_session():
    """`with cache_session() as cache:` — ai_cache.db."""
    return _session(CacheBase, CACHE_DB)
