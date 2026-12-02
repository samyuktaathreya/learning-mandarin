# Part A: rules and sentence pool

Run from the repo root, in this order:

```
python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_rules
python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_pool
python -m data_pipelines.textbook.new_grammar_scripts_11_21.import_old
python -m data_pipelines.textbook.new_grammar_scripts_11_21.split_words
python -m data_pipelines.textbook.new_grammar_scripts_11_21.write_filters
python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_grammar
python -m data_pipelines.textbook.new_grammar_scripts_11_21.set_levels
```

| Stage | Part | AI |
|---|---|---|
| build_rules | A1 | none |
| build_pool | A2 | none |
| import_old | reuse the old pipeline's word splits and meanings (`data/archived/sense_choices.csv`); run before split_words | none |
| split_words | A3 words: word levels from the `new-` levels of the word list | Haiku, only for pieces not in the list |
| write_filters | A3 filters | Sonnet, one call per rule |
| tag_grammar | A3 grammar | Haiku |
| set_levels | A4 | none |

AI stages take `--estimate` (count calls, save nothing) and `--limit N`. They use the Message
Batches API by default (about half price; `--wait N` minutes, rerun the same command to collect if
still running); `--no-batch` sends calls one by one at full price. A rerun never sends requests
that are already in an unfinished batch.
`split_words` and `tag_grammar` default to `--scope trial` (krmanik/AllSet sentences
only). After reviewing the trial reports, run them again with `--scope all`.

Trial, then review:

1. `split_words`, `write_filters`, `tag_grammar` (trial scope).
2. Read `reports/summary.md`: krmanik accuracy, `no_test_rules.csv`, `shortcuts.csv`,
   `tag_sample.csv`, `not_in_list.csv`.
3. To compare models: `tag_grammar --redo --model sonnet`. Switching back is free (cached).
4. `split_words --scope all`, `tag_grammar --scope all`, `set_levels`.

## Tagging one rule at a time (current method)

`tag_by_rule` is the method chosen after the test below. By default it only tags
hsk-sentences-audio sentences whose words are all HSK 1–2, to keep costs down while experimenting:

```
python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_by_rule --estimate
python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_by_rule
python -m data_pipelines.textbook.new_grammar_scripts_11_21.set_levels
```

`--sources hsa trial all` and `--max-word-level N` (0 = no limit) widen the scope.
`level_exempt_rules.json` lists rules that stay tagged but don't set a sentence's level
(umbrella pages and rules whose AllSet level is too high for their basic use). The cost
estimate uses the prices at the top of `tag_by_rule.py`; edit them if yours differ.

Rule levels: a rule counts at its AllSet level, raised to the lowest level its filter allows
(a filter that needs 怎么样, an HSK 2 word, makes the rule HSK 2). `set_levels` prints every
rule it raises. `rule_overlaps.json` (hand-edited) lists pairs of a specific rule and a
general rule tagged with it: `redundant` (the general one doesn't count for levels or units on
sentences with both; the tag stays) or `wrong` (the general tag is removed from them).

## Word meanings

Words with several meanings are counted per meaning. Two AI steps, both with `--estimate`
first; rerun `set_levels` and `build_units` afterwards (free).

```
python -m data_pipelines.textbook.new_grammar_scripts_11_21.group_meanings --estimate
python -m data_pipelines.textbook.new_grammar_scripts_11_21.group_meanings
python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_meanings --estimate
python -m data_pipelines.textbook.new_grammar_scripts_11_21.tag_meanings
```

`group_meanings` turns each HSK 1–2 word's dictionary definitions into its distinct, common
meanings (`reports/meanings/word_meanings.csv`). `tag_meanings` tags which meaning each HSK 1–2
sentence uses; a sentence using a meaning that was left out as rare is dropped and listed in
`reports/meanings/rare_meanings.csv`; a word that is only part of a name or longer word there
(上 in 上海) isn't counted (`reports/meanings/part_of_longer_words.csv`). Words whose meaning list
dropped sentences are regrouped with prompt version 2 (keeps grammatical uses). `meaning_fixes.json`
(hand-edited) removes meanings: `{"黄色": {"drop": ["porn"]}}`.

A word also counts at a rule's level when the rule's filter names it and at least 80% of its
sentences carry the rule (一下儿 and "Verbing briefly with yixia"); `set_levels` lists them.

## Part B: units

`build_units` builds the units of HSK 1 to `--max-level` (default 2) from the tagged sentences
that have a level. No AI: step 12 (sentences the AI would write) is only a plan.

```
python -m data_pipelines.textbook.new_grammar_scripts_11_21.build_units
```

Settings are in `constants.py`; change them and rerun (free, same result for the same
settings). Results go to the `units`, `unit_sentences`, `unit_rules`, `unit_words` and
`unit_gaps` tables, rebuilt on every run, and to `reports/units/`:
`units.md` (every unit: rules, new words, gaps), `checks.md` (step 15 and the AI plan's size
and rough cost), `units.csv`, `sentences.csv`, `ai_plan.csv`.

## Step 12: AI-written sentences

`write_sentences` has the AI write sentences for the gaps of selected units (`--level`,
`--units 1-5`), with English. They join the pool as the source `written` (kept by `build_pool`)
and go through the usual steps; see the command list at the top of `write_sentences.py`.
`write_sentences --report` checks what became of them and writes `reports/written/`
(one row per sentence, why it failed, targets still short). Running it again without `--report`
writes one more round (the retry) for the gaps left; after two rounds a target is given up.
Sentences written for a word go together into the unit with the fewest new rules + new words.

## Fixing translations

`retranslate` checks the English of sentences whose English comes from one source (default
krmanik) and replaces translations that are wrong or unnatural. Fixes are kept in
`english_ai`, which build_pool doesn't overwrite; every change is listed in
`reports/retranslations.csv`.

```
python -m data_pipelines.textbook.new_grammar_scripts_11_21.retranslate --estimate
python -m data_pipelines.textbook.new_grammar_scripts_11_21.retranslate
```

`--source asg` (or another source) checks a different source.

## Test: one rule at a time

`test_by_rule` checks each test rule on its own against its sentences (yes / unsure / no) and
compares with the current method on the same pairs, without changing the real tags:

```
python -m data_pipelines.textbook.new_grammar_scripts_11_21.test_by_rule --model sonnet --estimate
python -m data_pipelines.textbook.new_grammar_scripts_11_21.test_by_rule --model sonnet --batch --wait 120
python -m data_pipelines.textbook.new_grammar_scripts_11_21.test_by_rule --model haiku --batch --wait 120
```

Results: `reports/by_rule_test/` (summary.md, rules.csv, label_misses.csv, disagreements.csv).

## Where things live

| What | Where |
|---|---|
| Results | `data_pipelines/textbook/new_grammar.db` (gitignore) |
| Every AI answer | `data_pipelines/textbook/ai_cache.db` (gitignore; back it up, it costs money to recreate) |
| Reports | `reports/` here (gitignore; rebuilt by every stage, or `python -m …reports`) |
| Logs | `data_pipelines/textbook/debug/<script>/<time>.txt` |
| Hand fixes | `rule_filter_fixes.json`, `tag_fixes.json`, `label_review.csv`, `level_exempt_rules.json`, `rule_overlaps.json`, `meaning_fixes.json` here (in git) |

Hand fixes:

```json
// rule_filter_fixes.json: a hand-written test wins over the AI's
{"ASG846EA": {"type": "any_word", "words": ["在", "正在"]}}
// tag_fixes.json: by sentence text or id
{"她在看书。": {"add": ["ASG846EA"], "remove": ["ASGxxxx"]}}
```

## Changing things

| To… | Do this |
|---|---|
| Rewrite every filter / tag | Bump `PROMPT_VERSION` in `write_filters.py` / `tag_grammar.py` |
| Loosen a check | Edit it and rerun: saved answers that now pass are reused for free |
| Add a filter type | `filters.py`: `TEST_TYPES_DOC`, `check_spec`, `passes` |
| Change the pass-share limit | `MAX_PASS_SHARE` in `write_filters.py` |
