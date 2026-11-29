# Test: one rule at a time vs. the current method

Rules tested: 32 weak (under 90%), 30 controls.

## claude-haiku-4-5
**Weak rules** (265 labelled sentences)
- labels found — current method: 196 (74.0%); new, yes: 216 (81.5%); new, yes or unsure: 240 (90.6%)
- other sentences checked: 1335 — current method said yes to 359; new said yes to 439 and unsure to 151

**Control rules** (407 labelled sentences)
- labels found — current method: 405 (99.5%); new, yes: 340 (83.5%); new, yes or unsure: 382 (93.9%)
- other sentences checked: 1323 — current method said yes to 593; new said yes to 475 and unsure to 150

**All test rules** (672 labelled sentences)
- labels found — current method: 601 (89.4%); new, yes: 556 (82.7%); new, yes or unsure: 622 (92.6%)
- other sentences checked: 2658 — current method said yes to 952; new said yes to 914 and unsure to 301

## claude-sonnet-5-5
**Weak rules** (265 labelled sentences)
- labels found — current method: 196 (74.0%); new, yes: 235 (88.7%); new, yes or unsure: 247 (93.2%)
- other sentences checked: 1335 — current method said yes to 359; new said yes to 446 and unsure to 113

**Control rules** (407 labelled sentences)
- labels found — current method: 405 (99.5%); new, yes: 397 (97.5%); new, yes or unsure: 406 (99.8%)
- other sentences checked: 1323 — current method said yes to 593; new said yes to 531 and unsure to 58

**All test rules** (672 labelled sentences)
- labels found — current method: 601 (89.4%); new, yes: 632 (94.0%); new, yes or unsure: 653 (97.2%)
- other sentences checked: 2658 — current method said yes to 952; new said yes to 977 and unsure to 171

Files:
- rules.csv: per rule and model
- label_misses.csv: labelled sentences the new method didn't answer yes to
- disagreements.csv: other sentences where the two methods differ; fill in which is right
