# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A pure-Python implementation of the Unicode Bidirectional Algorithm (UAX #9), targeting Unicode 17.0. The entire algorithm lives in a single file: [bidi.py](bidi.py). The tables printed in verbose mode are formatted by [verbose_table.py](verbose_table.py), which holds no algorithm logic. The algorithm uses lookup tables built from two Unicode Character Database files, kept unchanged in [ucd/](ucd/): `BidiBrackets.txt` and `BidiMirroring.txt` (currently Unicode 17.0.0). They are read by [ucd_data.py](ucd_data.py), which also holds no algorithm logic. The command-line demo lives in [demo.py](demo.py), again with no algorithm logic; the `__main__` block of `bidi.py` only calls `demo.main()`. To update the data, replace these files; do not hand-copy their contents into code.

No external dependencies — only Python stdlib (`unicodedata`, `dataclasses`, `pathlib`).

## Design philosophy

This project is **educational**. The primary goal is to make the algorithm easy to read, understand, and trace — not to be fast or concise.

- Prefer explicit loops over complex list comprehensions when the loop body has logic.
- Avoid "clever" or compact expressions; spell out what is happening.
- Each UAX #9 rule gets its own function, named after the rule, so the code can be read alongside the spec.
- Verbose mode exists specifically to let readers trace every rule application step by step.

When modifying code, keep this priority order: **clarity > correctness > performance**.

## Conformance testing

The test files and their runners are verification tools used to check the correctness of `bidi.py` against the official Unicode test suite. They are **not** part of the educational project — readers do not need to read, run, or even know about them in order to understand the Unicode Bidirectional Algorithm.

`tests/BidiCharacterTest.txt` (Unicode 17.0.0) tests the algorithm against real Unicode codepoints:
```bash
python tests/run_bidi_tests.py [--max-failures N] [--lines START-END] [--fail-fast]
```

`tests/BidiTest.txt` (Unicode 17.0.0) tests the algorithm against abstract bidi type sequences. The runner synthesizes representative Unicode characters for each bidi type, then verifies both embedding levels and visual reordering:
```bash
python tests/run_bidi_type_tests.py [--max-failures N] [--lines START-END] [--fail-fast]
```

## Commands

**Run the demo** (`demo.py`, reached through `bidi.py`):
```bash
python bidi.py                     # list the nine built-in examples and usage hints
python bidi.py --all               # run every example with verbose output
python bidi.py --example N         # run one example
python bidi.py "text"              # run your own text
python bidi.py --file PATH         # run the text in a UTF-8 file
```
Every mode accepts `--brief` (results only, no tables) and `--direction {auto,ltr,rtl}` (passed as `paragraph_embedding_level`). User text (argument or file) and the built-in `EXAMPLES` may contain `[LRI]`-style tags for the bidi controls and `\uXXXX` / `\UXXXXXXXX` escapes; `expand_escapes_and_tags` turns them into characters before the text is run. Write controls in `EXAMPLES` as tags, not escapes. `show_controls_as_tags` does the reverse for the printed Input and Reordered text lines. `run_text` splits every text (user text and built-in examples alike) with `split_into_paragraphs` from `bidi.py` (rule P1) and runs each paragraph separately through `run_paragraph`. Each built-in example in `EXAMPLES` carries a "Watch for" note; if you change an example, check that its note still matches the verbose output. `main()` calls `sys.stdout.reconfigure(encoding="utf-8")` so Hebrew/Arabic output works in Windows consoles.

**Use as a library:**
```python
from bidi import apply_bidi_algorithm
levels, reordered, para_level, visual_order = apply_bidi_algorithm("Hello שלום", verbose=False)
```

## Architecture

### Data model

`CharacterInfo` is the central dataclass passed through every phase. It has two type fields:
- `original_type` — set once from `unicodedata.bidirectional()`, never mutated
- `character_type` — working copy mutated in-place by each phase

and two character fields:
- `character` — the character from the input text, never mutated (the verbose tables' Codepoint and Character rows show it)
- `displayed_character` — starts equal to `character`; L4 (`_apply_l4`) sets it to the mirrored character, and `reordered_text` is built from it

### Algorithm phases

Rule P1 is `split_into_paragraphs`, which works on the raw string and runs before everything else: it splits after each type-B character (CR LF counts as one), keeping the separator at the end of its paragraph. `apply_bidi_algorithm` handles **one paragraph** (a B may only be its last character); callers with longer text call it once per paragraph. It raises `ValueError` if a B comes earlier, or if `paragraph_embedding_level` is not `None`, 0 or 1. It treats the paragraph as a single line (no line breaking), so L1 and L2 run once over the whole paragraph. Bidi types come from `unicodedata`, whose Unicode version depends on the Python running the code: 17.0 from Python 3.15 on, 16.0 in Python 3.14. Python 3.15+ gives every code point a Bidi_Class, including the DerivedBidiClass.txt defaults (R, AL, ET or BN for some ranges) for unassigned code points. Older versions give unassigned code points (including those new in 17.0) no Bidi_Class, and `apply_bidi_algorithm` then uses type L; this is a simplification. The conformance files pass on both 3.14 and 3.15, because they contain none of the affected characters. The conformance files contain no B except at the end, so P1 is not covered by them.

`apply_bidi_algorithm` orchestrates these steps in order, each corresponding to a section of UAX #9:

| Phase | Function | UAX #9 rules |
|-------|----------|--------------|
| P | `determine_paragraph_embedding_level` | P2–P3 (P1 is applied beforehand) |
| X | `apply_explicit_levels` | X1–X9 |
| X10 | `get_isolating_run_sequences` | X10 (BD13) |
| W | `apply_weak_rules` | W1–W7 |
| N | `apply_neutral_rules` | N0–N2 |
| I | `apply_implicit_rules` | I1–I2 |
| L | `_apply_l1`, then `apply_reorder_rules` | L1, then L2–L4 |

Phase L is the one phase split in two: `apply_bidi_algorithm` calls `_apply_l1` itself (and prints its verbose table), reads `logical_levels` from the levels L1 leaves, and only then calls `apply_reorder_rules` for L2–L4. The levels just after L1 are the resolved levels the algorithm returns and the conformance files check, so they must be read before L2 reorders the characters.

Phases W and N operate on **isolating run sequences** (BD13), computed by `get_isolating_run_sequences`. Each IRS chains contiguous level runs that are linked by isolate initiators (LRI/RLI/FSI) to their matching PDI, and carries `sos`/`eos` context types. X10 recognises isolate initiators and PDIs by `original_type` (in `_find_matching_pdi`, `_compute_sos_eos` and the chaining loop), as do the P2 scans: a directional override may have changed their `character_type` to L or R, but BD9/BD13 are about the characters as written. Characters removed by X9 (`character_type` BN) stay in `chars` but are left out of every level run and IRS: the characters on either side of them count as adjacent, and `sos`/`eos` skip them when looking at neighbouring levels. This matches the reference implementation's trace (removed characters have level `x` and belong to no run). As a result, the W and N helpers contain no BN handling; only phase I (which runs over the whole paragraph and skips BN) and the L rules (which use `original_type`) still meet removed characters. `apply_bidi_algorithm` computes the list once (rule X10), right after phase X, and passes it to `apply_weak_rules` and `apply_neutral_rules`. The spec takes each IRS through W, N and I in turn, but the code runs each phase across all sequences. This is equivalent because no rule reads outside its own IRS (except through `sos`/`eos`). Phase I is not given the sequences: I1/I2 depend only on each character's own type and level, so `apply_implicit_rules` runs over the whole paragraph. Comments in `apply_bidi_algorithm` and `apply_implicit_rules` explain both points.

The W and N phases each delegate to private per-rule helpers (`_apply_w1`…`_apply_w7`, `_apply_n0`, `_apply_n1`, `_apply_n2`). The L rules similarly have `_apply_l1`…`_apply_l4` (L1 called from `apply_bidi_algorithm`, L2–L4 from `apply_reorder_rules`); `_apply_l3` is a deliberate no-op whose docstring explains why L3, an optional rule, is not applied. `apply_explicit_levels` is the exception: X2–X8 share the directional status stack (a list of `DirectionalStatus` named tuples: `level`, `override`, `isolate`) and three counters, so they stay as one loop with one labelled branch per rule, in spec order. Only `_apply_override` (the override step repeated in X5a–X6a) and `_apply_x9` (a separate pass after the loop) are pulled out. `get_isolating_run_sequences` (X10) keeps only the BD13 chaining loop and delegates to `_find_level_runs` (BD7), `_find_matching_pdi` (BD9) and `_compute_sos_eos`.

Bracket pair detection for N0 (definition BD16, step a of N0) is handled by `_find_bracket_pairs`, using `OPEN_BRACKET_TO_CLOSE` / `CLOSE_BRACKET_TO_OPEN` tables; its stack holds `BracketStackEntry` named tuples (`close_code_point`, `open_position`). N0 and N1 share `_direction_for_neutral_rules`, which gives the direction a type counts as when those rules look for strong types (L for L; R for R, AL, EN and AN), or `None`. L4 mirroring uses `BIDI_MIRROR_TABLE`. All three tables are imported from `ucd_data.py`, which builds them at import time: `load_bracket_pairs` reads `ucd/BidiBrackets.txt` and `load_mirror_pairs` reads `ucd/BidiMirroring.txt`, both through `read_ucd_file`. A comment above the import in `bidi.py` describes the tables and the rules that use them.

### Verbose mode

Every phase function (and `_apply_i1`/`_apply_i2`) accepts `verbose=True`; the per-rule W, N and L helpers do not, and their phase function prints on their behalf. When enabled, `print_table` (in `verbose_table.py`, together with the helpers below) prints a before/after table for each rule application, with rows for character index, code point, the character itself, the type (or level, or position) before and after the rule, and embedding level. `print_table` decides "(no changes)" by comparing only the Before/After rows, so Phase X prints two tables: "X1-X8 (levels)" (Before is the paragraph level from X1) and "X1-X9 (types)" (overrides, FSI resolution, X9's BN). Without the levels table, an isolate or embedding with no override would show as "(no changes)". Phase P changes no types, so `determine_paragraph_embedding_level` prints no table: after the Phase P header it prints one line, either "Rule P2" naming the first strong character outside isolates (index, code point, type) or "Rule P3" saying that none was found and the default level applies. When `paragraph_embedding_level` is given (the demo's `--direction ltr|rtl`), `determine_paragraph_embedding_level` is not called; `apply_bidi_algorithm` prints the Phase P header itself, followed by a line saying that P2/P3 were skipped. Likewise, L3 is not applied, so between the L2 and L4 tables `apply_reorder_rules` prints one line saying so. After phase X, `apply_bidi_algorithm` calls `print_isolating_run_sequences` (also in `verbose_table.py`), which prints the X10 sequences one line each (label, character indices as ranges, `sos`/`eos`), then the indices of the characters removed by X9. The label, built by `format_irs_label` (also in `verbose_table.py`), gives the sequence's number (counted from 1) and level, e.g. `IRS 2, level=0`; `apply_weak_rules` and `apply_neutral_rules` count the sequences the same way and pass the same label to `print_table`, so each W/N table header names the sequence it belongs to, even when two sequences share a level. Columns are always in logical order, including the L2 and L4 tables, where Before/After give each character's position before and after reordering. From I1 on (the I1, I2, L1, L2 and L4 tables), a character removed by X9 shows `x` as its level, in the Level row and in the I1/I2/L1 Before/After rows, and `x` as its L2 position. `print_table` does this when passed `after_x9=True`, through `format_level_for_table`. The X tables keep the numbers the X rules assigned, and the W and N tables never contain removed characters.

Characters in table cells go through `format_char_for_table`: controls and whitespace are left blank, combining marks are shown on a dotted circle, and each R/AL character is followed by an invisible LEFT-TO-RIGHT MARK so that bidi-aware viewers (Markdown previews, GitHub) don't reverse runs of the row. Cells are sized and centered by `display_width`/`center_in_column`, not `len()`, because those marks take no column on screen. The tracing example in README.md is copied from real output (LRMs included); update it whenever the table format changes.

### Return value

`apply_bidi_algorithm` returns `(logical_levels, reordered_text, paragraph_level, visual_order)`:
- `logical_levels` — embedding levels captured after L1 resets (before L2–L4 reordering); one per input character, with `None` for each character removed by X9 (the demo prints it as `x`, like the conformance files; the runners compare the list directly with the file's levels, parsed with `None` for `x`)
- `reordered_text` — visually reordered string after all L rules, including L4 mirroring; characters removed by X9 are left out
- `paragraph_level` — resolved paragraph embedding level (0 = LTR, 1 = RTL)
- `visual_order` — logical index of the character at each visual position (`reordered_text[k]` comes from `text[visual_order[k]]`); characters removed by X9 are left out, as in the conformance files' expected order. The conformance runners compare this, not characters, so mirroring and duplicate characters don't affect the order check

`apply_reorder_rules` does the X9 filtering when it builds both results. It gives `_apply_l2` and `_apply_l3` a copy of the list (`visual_chars`), so the caller's `chars` stays in logical order; `_apply_l2` leaves removed characters in their old slots of that copy, and the verbose L2 table shows `x` as their position after reordering. L4 changes only `displayed_character`, so after the call `chars` is in logical order with every `character` unchanged.
