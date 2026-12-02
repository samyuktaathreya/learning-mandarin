"""Part B (units) settings. build_units.py reads these; change them here and rerun (no AI, free)."""

SENTENCES_PER_RULE = 5      # sentences of a rule in the unit that introduces it
SENTENCES_PER_WORD = 2      # sentences with a word (each meaning separately) in its level
GRAMMAR_THRESHOLD = 4       # most rules a unit may introduce
VOCAB_BUDGET = 8            # placing a leftover rule: most new words its sentences may add to a unit
VOCAB_LIMIT = 25            # most new words a unit may introduce before it is split
UNIT_MINIMUM = 10           # fewest new rules + new words a unit should introduce (not vocab-split units)

RANDOM_SEED = 0             # order of the starting topic units (same seed = same result)
