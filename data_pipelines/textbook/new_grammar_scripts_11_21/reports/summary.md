# Part A summary

Rules: 297 (HSK 1: 50, HSK 2: 74, HSK 3: 73, HSK 4: 100)
Filters: hand: 4, passed: 292, too_loose: 1; rules with no filter row: 0

Sentences: 55493 — active: 15355, dropped: 26040, pending: 14098
By source (a merged sentence counts once per source): asg: 3330, hsa: 9926, krmanik: 3444, mandarin_hq: 1485, tatoeba: 40414, written: 108
Split (not dropped): ok: 15355, unknown: 14098
Tagging (active): tagged: 3912, not tagged: 11443
Levels (active): HSK 1: 637, HSK 2: 1597, HSK 3: 827, HSK 4: 851
Drop reasons: rare meaning: 25, rare word: 26015

**krmanik / AllSet accuracy** (AI found each sentence's own rule): 2021/2068 (97.7%); rules below 90%: 18

## Reports

- [no_test_rules.csv](no_test_rules.csv): 1 rows — rules with a freeform test, a too-loose test, or none, and why
- [comparisons.csv](comparisons.csv): 13 rows — comparison pages: which rules each compares, and which uses count
- [krmanik_accuracy.csv](krmanik_accuracy.csv): 287 rows — per rule: how often the AI found the labelled rule (worst first)
- [krmanik_misses.csv](krmanik_misses.csv): 73 rows — each labelled sentence where the AI missed its rule; copy rows you judge debatable or wrong into label_review.csv
- [tag_sample.csv](tag_sample.csv): 200 rows — 200 random AI tags no label confirms: fill in the last column
- [shortcuts.csv](shortcuts.csv): 5 rows — shortcuts kept, dropped or untested, and where the AI disagreed
- [not_in_list.csv](not_in_list.csv): 14 rows — the AI saw a rule that wasn't a candidate (not_in_list), or a tag was dropped (dropped_tag)
- [dropped_sentences.csv](dropped_sentences.csv): 26040 rows — every dropped sentence and why
- [rule_coverage.csv](rule_coverage.csv): 297 rows — per rule: tagged sentences at its level (fewest first; levels 1–4)
- [level_disagreements.csv](level_disagreements.csv): 173 rows — krmanik file level vs the wiki's hsk_2021
