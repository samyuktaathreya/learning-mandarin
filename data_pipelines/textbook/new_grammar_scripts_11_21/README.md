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

AI stages take `--estimate` (count calls, save nothing), `--batch` (Message Batches API;
`--wait N` minutes, rerun to collect if still running) and `--limit N`.
`split_words` and `tag_grammar` default to `--scope trial` (krmanik/AllSet sentences
only). After reviewing the trial reports, run them again with `--scope all`.

Trial, then review:

1. `split_words`, `write_filters`, `tag_grammar` (trial scope).
2. Read `reports/summary.md`: krmanik accuracy, `no_test_rules.csv`, `shortcuts.csv`,
   `tag_sample.csv`, `not_in_list.csv`.
3. To compare models: `tag_grammar --redo --model sonnet`. Switching back is free (cached).
4. `split_words --scope all`, `tag_grammar --scope all`, `set_levels`.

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
| Hand fixes | `rule_filter_fixes.json`, `tag_fixes.json` here (in git) |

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
