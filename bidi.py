"""
Unicode Bidirectional Algorithm (UAX #9) implementation.

Reference: https://www.unicode.org/reports/tr9/ (Unicode Standard Annex #9)
Unicode version caveat: This implementation targets Unicode 17.0.
  Bracket pairs and mirrored characters are read from BidiBrackets.txt and
  BidiMirroring.txt in the ucd/ folder (currently Unicode 17.0.0).
  Character Bidi_Class values come from Python's unicodedata module,
  which reflects the Unicode version bundled with your Python build:
  Unicode 17.0 from Python 3.15 on, Unicode 16.0 in Python 3.14.

Usage:
    from bidi import apply_bidi_algorithm, split_into_paragraphs
    levels, reordered, paragraph_level, visual_order = apply_bidi_algorithm("Hello עולם", verbose=False)

    apply_bidi_algorithm handles one paragraph. For text that may hold several
    (for example, several lines), split it first with rule P1:
    for paragraph in split_into_paragraphs(text):
        levels, reordered, paragraph_level, visual_order = apply_bidi_algorithm(paragraph)

Demo:
    python bidi.py
    Lists the built-in examples and shows how to run one of them, all of
    them, or your own text with verbose output. See demo.py.
"""

import unicodedata
from dataclasses import dataclass
from typing import NamedTuple

# Formatting of the verbose-mode tables; not part of the algorithm itself.
from verbose_table import (print_table, print_isolating_run_sequences,
                           format_char_for_table, format_level_for_table,
                           format_irs_label)

# Three lookup tables are read, at import time, from the Unicode Character
# Database (UCD) files kept unchanged in the ucd/ folder (see ucd_data.py for how):
#   OPEN_BRACKET_TO_CLOSE - opening bracket code point -> closing bracket (rule N0)
#   CLOSE_BRACKET_TO_OPEN - closing bracket code point -> opening bracket (rule N0)
#   BIDI_MIRROR_TABLE     - code point -> its mirrored counterpart (rule L4)
from ucd_data import OPEN_BRACKET_TO_CLOSE, CLOSE_BRACKET_TO_OPEN, BIDI_MIRROR_TABLE

# ============================================================
# Data Model
# ============================================================

@dataclass
class CharacterInfo:
    index:           int   # position in original text (never changes)
    character:       str   # the character in the input text (never changes)
    original_type:   str   # Bidi_Class from unicodedata.bidirectional(); set once, never mutated
    character_type:  str   # working Bidi_Class; mutated by each phase
    embedding_level: int   # assigned in X phase, adjusted in I phase
    displayed_character: str  # the character as displayed: starts as character, L4 may mirror it


class DirectionalStatus(NamedTuple):
    """One entry of the directional status stack used by rules X1-X8."""
    level:    int    # embedding level
    override: str    # directional override status: 'neutral', 'left-to-right' or 'right-to-left'
    isolate:  bool   # directional isolate status: True if pushed by an isolate initiator


class BracketStackEntry(NamedTuple):
    """One entry of the opening-bracket stack used by BD16 (_find_bracket_pairs)."""
    close_code_point: int   # the closing bracket that pairs with this opening bracket
    open_position:    int   # position of the opening bracket in the isolating run sequence


# ============================================================
# SECTION: Constants
# ============================================================

MAX_DEPTH         = 125
BRACKET_STACK_MAX = 63

STRONG_TYPES             = frozenset({'L', 'R', 'AL'})
WEAK_TYPES               = frozenset({'EN', 'ES', 'ET', 'AN', 'CS', 'NSM', 'BN'})
NEUTRAL_TYPES            = frozenset({'B', 'S', 'WS', 'ON'})
ISOLATE_INITIATOR_TYPES  = frozenset({'LRI', 'RLI', 'FSI'})
EXPLICIT_EMBEDDING_TYPES = frozenset({'LRE', 'RLE', 'LRO', 'RLO'})
X9_REMOVE_TYPES          = frozenset({'LRE', 'RLE', 'LRO', 'RLO', 'PDF', 'BN'})
R_EQUIVALENT_TYPES       = frozenset({'R', 'AL', 'EN', 'AN'})

# NI (rules N1 and N2): a neutral or an isolate formatting character,
# that is B, S, WS, ON, LRI, RLI, FSI or PDI
NI_TYPES                 = NEUTRAL_TYPES | ISOLATE_INITIATOR_TYPES | frozenset({'PDI'})

# Rule L1: the types whose level is reset when they come before a separator
# or at the end of the line: whitespace, the isolate formatting characters,
# and the characters removed by X9
L1_RESET_TYPES           = (frozenset({'WS'}) | ISOLATE_INITIATOR_TYPES | frozenset({'PDI'})
                            | X9_REMOVE_TYPES)


# ============================================================
# SECTION: Shared helpers
# ============================================================
#
# Helpers used by the rules of more than one phase.

def _direction_of_level(level: int) -> str:
    """Return the embedding direction of an embedding level (BD3): 'L' if even, 'R' if odd."""
    if level % 2 == 0:
        return 'L'
    return 'R'


# ============================================================
# SECTION: P rules
# ============================================================
#
# Rule P1 works on the raw text and is applied before everything else:
# split_into_paragraphs cuts the text into paragraphs, and each paragraph
# then goes through apply_bidi_algorithm (rules P2 to L4) on its own.

def split_into_paragraphs(text: str) -> list[str]:
    """
    P1: Split the text into paragraphs.

    A paragraph ends after each paragraph separator (bidi type B, such as a
    newline or U+2029 PARAGRAPH SEPARATOR). The separator is kept at the end
    of the paragraph it closes, as P1 says. CR LF counts as a single
    separator, so it is not split in two. Text after the last separator,
    if any, forms the final paragraph.
    """
    paragraphs = []
    current_paragraph = ''
    for i, character in enumerate(text):
        current_paragraph += character
        if unicodedata.bidirectional(character) != 'B':
            continue
        next_is_lf = i + 1 < len(text) and text[i + 1] == '\n'
        if character == '\r' and next_is_lf:
            continue  # the LF that follows ends this paragraph
        paragraphs.append(current_paragraph)
        current_paragraph = ''
    if current_paragraph:
        paragraphs.append(current_paragraph)
    return paragraphs


def determine_paragraph_embedding_level(chars: list[CharacterInfo], verbose: bool = False) -> int:
    """
    P2-P3: Find the first strong bidi type (L, R, AL) at the paragraph level.
    Characters between an isolate initiator and its matching PDI (or end of
    paragraph) are skipped — only top-level characters are considered.
    Returns 0 for LTR paragraph, 1 for RTL paragraph.
    """
    open_isolate_count = 0
    paragraph_level = 0          # P3 default: LTR if no strong type is found
    first_strong_char = None     # the character found by P2, if any

    for char_info in chars:
        char_type = char_info.original_type
        if char_type in ISOLATE_INITIATOR_TYPES:
            open_isolate_count += 1
        elif char_type == 'PDI':
            if open_isolate_count > 0:
                open_isolate_count -= 1
        elif open_isolate_count == 0:
            if char_type in STRONG_TYPES:
                first_strong_char = char_info
                if char_type == 'L':
                    paragraph_level = 0
                else:  # R or AL
                    paragraph_level = 1
                break

    if verbose:
        # Phase P changes no types, so a before/after table would be empty.
        # Instead, name the character that decided the level (P2), or say
        # that none was found and the default applied (P3).
        print(f"=== Phase P: Paragraph Embedding Level = {paragraph_level} ===")
        if first_strong_char is not None:
            shown_char = format_char_for_table(first_strong_char.character)
            print(f"--- Rule P2 --- first strong character outside isolates: "
                  f"index {first_strong_char.index} "
                  f"(U+{ord(first_strong_char.character):04X} {shown_char}, "
                  f"type {first_strong_char.original_type}) "
                  f"-> level {paragraph_level}")
        else:
            print(f"--- Rule P3 --- no strong character outside isolates "
                  f"-> default level {paragraph_level}")

    return paragraph_level


# ============================================================
# SECTION: X rules
# ============================================================

def _least_greater_odd(level: int) -> int:
    """Return least odd number greater than level."""
    return level + 1 if (level % 2) == 0 else level + 2


def _least_greater_even(level: int) -> int:
    """Return least even number greater than level."""
    return level + 2 if (level % 2) == 0 else level + 1


def _resolve_fsi_direction(chars: list[CharacterInfo], fsi_index: int) -> str:
    """
    X5c: Determine whether FSI should act as RLI or LRI.
    Scan forward from fsi_index+1 to the matching PDI (or end of paragraph if
    there is no matching PDI), applying the P2 rule: find the first strong type
    (L, R, AL) while skipping over nested isolate pairs.
    Returns 'RLI' if the first strong type is R or AL, 'LRI' otherwise (including
    when no strong type is found — the P3 default).
    Does not mutate chars.
    """
    depth = 1
    for i in range(fsi_index + 1, len(chars)):
        char_type = chars[i].original_type
        if char_type in ISOLATE_INITIATOR_TYPES:
            depth += 1
        elif char_type == 'PDI':
            depth -= 1
            if depth == 0:
                break
        elif depth == 1:
            if char_type in STRONG_TYPES:
                if char_type == 'L':
                    return 'LRI'
                else:  # R or AL
                    return 'RLI'
    return 'LRI'  # default


def _apply_override(char_info: CharacterInfo, override: str) -> None:
    """
    X5a-X6a: If the directional override status is not neutral, reset the
    character's type to L (left-to-right override) or R (right-to-left override).
    """
    if override == 'left-to-right':
        char_info.character_type = 'L'
    elif override == 'right-to-left':
        char_info.character_type = 'R'


def _apply_x9(chars: list[CharacterInfo]) -> None:
    """
    X9: Remove the explicit embedding and override characters (RLE, LRE, RLO,
    LRO, PDF) and BN. They stay in chars, but their character_type becomes
    'BN', and the later rules leave them out.
    """
    for char_info in chars:
        if char_info.original_type in X9_REMOVE_TYPES:
            char_info.character_type = 'BN'


def apply_explicit_levels(chars: list[CharacterInfo], paragraph_embedding_level: int,
                          verbose: bool = False) -> None:
    """
    X1-X9: Assign embedding levels based on explicit formatting characters.
    Modifies the embedding_level and character_type of the characters in
    chars in place.
    character_type changes: characters inside a directional override (RLO/LRO)
    have their type set to 'R' or 'L'; an FSI's type becomes 'RLI' or 'LRI'
    (X5c); characters whose original_type is in X9_REMOVE_TYPES (RLE, LRE,
    RLO, LRO, PDF, BN) are reset to 'BN'.
    In verbose mode, prints one table for the levels (before = the paragraph
    level from X1) and one for the types.
    """
    # X1: Initialize
    stack = [DirectionalStatus(level=paragraph_embedding_level, override='neutral', isolate=False)]
    overflow_isolate_count = 0
    overflow_embedding_count = 0
    valid_isolate_count = 0

    before_types = [char_info.original_type for char_info in chars]

    # For the verbose levels table: X1 starts every character at the
    # paragraph embedding level, so that is the "before" level.
    before_levels = [paragraph_embedding_level] * len(chars)

    for char_info in chars:
        char_type = char_info.character_type
        stack_top = stack[-1]
        level = stack_top.level

        # X2: RLE pushes a new right-to-left embedding level onto the stack
        if char_type == 'RLE':
            char_info.embedding_level = level
            new_level = _least_greater_odd(level)
            # The spec's test, used by X2-X5c: the initiator "is valid" if the
            # new level is at most MAX_DEPTH and both overflow counts are zero.
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                stack.append(DirectionalStatus(level=new_level, override='neutral', isolate=False))
            else:
                if overflow_isolate_count == 0:
                    overflow_embedding_count += 1

        # X3: LRE pushes a new left-to-right embedding level onto the stack
        elif char_type == 'LRE':
            char_info.embedding_level = level
            new_level = _least_greater_even(level)
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                stack.append(DirectionalStatus(level=new_level, override='neutral', isolate=False))
            else:
                if overflow_isolate_count == 0:
                    overflow_embedding_count += 1

        # X4: RLO pushes a right-to-left override level onto the stack
        elif char_type == 'RLO':
            char_info.embedding_level = level
            new_level = _least_greater_odd(level)
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                stack.append(DirectionalStatus(level=new_level, override='right-to-left', isolate=False))
            else:
                if overflow_isolate_count == 0:
                    overflow_embedding_count += 1

        # X5: LRO pushes a left-to-right override level onto the stack
        elif char_type == 'LRO':
            char_info.embedding_level = level
            new_level = _least_greater_even(level)
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                stack.append(DirectionalStatus(level=new_level, override='left-to-right', isolate=False))
            else:
                if overflow_isolate_count == 0:
                    overflow_embedding_count += 1

        # X5a: RLI pushes a right-to-left isolate entry onto the stack
        elif char_type == 'RLI':
            char_info.embedding_level = level
            _apply_override(char_info, stack_top.override)
            new_level = _least_greater_odd(level)
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                valid_isolate_count += 1
                stack.append(DirectionalStatus(level=new_level, override='neutral', isolate=True))
            else:
                overflow_isolate_count += 1

        # X5b: LRI pushes a left-to-right isolate entry onto the stack
        elif char_type == 'LRI':
            char_info.embedding_level = level
            _apply_override(char_info, stack_top.override)
            new_level = _least_greater_even(level)
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                valid_isolate_count += 1
                stack.append(DirectionalStatus(level=new_level, override='neutral', isolate=True))
            else:
                overflow_isolate_count += 1

        # X5c: FSI resolves direction first, then pushes as an isolate (like RLI or LRI)
        elif char_type == 'FSI':
            direction = _resolve_fsi_direction(chars, char_info.index)
            char_info.character_type = direction
            char_info.embedding_level = level
            _apply_override(char_info, stack_top.override)
            # Level is determined by the resolved direction, not by the
            # (possibly overridden) character_type above.
            if direction == 'RLI':
                new_level = _least_greater_odd(level)
            else:
                new_level = _least_greater_even(level)
            is_valid = new_level <= MAX_DEPTH and overflow_isolate_count == 0 and overflow_embedding_count == 0
            if is_valid:
                valid_isolate_count += 1
                stack.append(DirectionalStatus(level=new_level, override='neutral', isolate=True))
            else:
                overflow_isolate_count += 1

        # X6a: PDI closes the matching isolate entry
        elif char_type == 'PDI':
            if overflow_isolate_count > 0:
                overflow_isolate_count -= 1
            elif valid_isolate_count > 0:
                overflow_embedding_count = 0
                while not stack[-1].isolate:  # pop embeddings until the isolate entry
                    stack.pop()
                stack.pop()  # pop the isolate entry itself
                valid_isolate_count -= 1
            # The PDI gets the level and override of the entry now on top.
            char_info.embedding_level = stack[-1].level
            _apply_override(char_info, stack[-1].override)

        # X7: PDF closes the matching embedding entry
        elif char_type == 'PDF':
            if overflow_isolate_count > 0:
                pass
            elif overflow_embedding_count > 0:
                overflow_embedding_count -= 1
            elif not stack_top.isolate and len(stack) >= 2:
                stack.pop()
            # Assign the level of the new stack top (after any pop).  X9
            # removes the PDF, so this level takes no part in the later rules.
            char_info.embedding_level = stack[-1].level

        # X8: paragraph separator resets to paragraph embedding level
        elif char_type == 'B':
            char_info.embedding_level = paragraph_embedding_level

        # X6: all other characters get the current level; apply override type if active.
        # This rule covers every type not handled above, so it comes last, as the
        # final else. The spec also excludes BN from X6, but BN characters land here
        # too. That is harmless: X9 (below) resets their type to BN, and the later
        # rules ignore removed characters.
        else:
            char_info.embedding_level = level
            _apply_override(char_info, stack_top.override)

    _apply_x9(chars)

    if verbose:
        print("=== Phase X: Explicit Embedding Levels ===")
        # Two tables: the levels set by X1-X8, then the types changed by
        # directional overrides (X5a-X6a, FSI resolution in X5c) and by X9.
        after_levels = [char_info.embedding_level for char_info in chars]
        print_table("X1-X8 (levels)", chars,
                    [str(level) for level in before_levels],
                    [str(level) for level in after_levels])
        after_types = [char_info.character_type for char_info in chars]
        print_table("X1-X9 (types)", chars, before_types, after_types)


def _find_level_runs(chars: list[CharacterInfo]) -> list[list[int]]:
    """
    BD7: Split the paragraph into level runs, the maximal runs of characters
    with the same embedding level.  Returns each run as a list of indices.

    Characters removed by rule X9 (type BN here) are left out of every run, as
    if they were not in the text: a removed character between two characters
    at the same level does not split their run.
    """
    runs = []
    current_run = []
    for i in range(len(chars)):
        if chars[i].character_type == 'BN':
            continue  # removed by X9
        if current_run and chars[i].embedding_level != chars[current_run[-1]].embedding_level:
            runs.append(current_run)
            current_run = []
        current_run.append(i)
    if current_run:
        runs.append(current_run)
    return runs


def _find_matching_pdi(chars: list[CharacterInfo], initiator_index: int) -> int | None:
    """
    BD9: Return the index of the PDI that matches the isolate initiator at
    initiator_index, or None if it has no matching PDI in the paragraph.
    Isolates nested inside are skipped by counting initiators and PDIs.
    BD9 matches the characters as written, so original_type is read: a
    directional override (X5a-X6a) may have changed an initiator's or a
    PDI's character_type to L or R, but it is still an initiator or a PDI.
    """
    depth = 1  # the initiator itself; 0 means its matching PDI was found
    for i in range(initiator_index + 1, len(chars)):
        char_type = chars[i].original_type
        if char_type in ISOLATE_INITIATOR_TYPES:
            depth += 1
        elif char_type == 'PDI':
            depth -= 1
            if depth == 0:
                return i
    return None


def _compute_sos_eos(chars: list[CharacterInfo], first_index: int, last_index: int,
                     sequence_level: int, paragraph_level: int) -> tuple[str, str]:
    """
    X10: Return (sos, eos) for the isolating run sequence that starts at
    first_index and ends at last_index.

    Each is 'R' or 'L' according to the higher of two levels: the level of the
    sequence, and the level of the neighbouring character outside it.
    Characters removed by X9 are skipped when looking for that neighbour.  The
    paragraph level is used instead when there is no neighbour (the start or
    end of the paragraph) and, for eos, when the sequence ends with an isolate
    initiator.  Such an initiator has no matching PDI, or the sequence would
    have continued at its PDI.  As in BD13, the initiator test reads
    original_type, so an initiator inside a directional override still counts.
    """
    # sos: the nearest remaining character before the sequence
    index_before = first_index - 1
    while index_before >= 0 and chars[index_before].character_type == 'BN':
        index_before -= 1
    if index_before >= 0:
        level_before = chars[index_before].embedding_level
    else:
        level_before = paragraph_level
    sos_level = max(level_before, sequence_level)
    sos = _direction_of_level(sos_level)

    # eos: the nearest remaining character after the sequence
    index_after = last_index + 1
    while index_after < len(chars) and chars[index_after].character_type == 'BN':
        index_after += 1
    if index_after < len(chars) and chars[last_index].original_type not in ISOLATE_INITIATOR_TYPES:
        level_after = chars[index_after].embedding_level
    else:
        level_after = paragraph_level
    eos_level = max(level_after, sequence_level)
    eos = _direction_of_level(eos_level)

    return sos, eos


def get_isolating_run_sequences(chars: list[CharacterInfo], paragraph_level: int) -> list[dict]:
    """
    X10: Compute the isolating run sequences (definition BD13).
    Returns list of dicts with keys: char_indices, embedding_level, sos, eos.
    char_indices holds the positions in chars of the sequence's characters,
    in order, across all of its level runs.

    A sequence starts with a level run and, while its last run ends with an
    isolate initiator, continues with the run that starts with the matching
    PDI.  Characters removed by rule X9 (type BN here) belong to no level run
    and to no sequence, so the W and N rules never see them.

    Isolate initiators and PDIs are recognised by original_type: BD13 is
    about the characters as written, and a directional override (X5a-X6a)
    may have changed their character_type to L or R.
    """
    runs = _find_level_runs(chars)
    used = [False] * len(runs)
    sequences = []

    for run_number, run in enumerate(runs):
        if used[run_number]:
            continue  # already chained into an earlier sequence

        # Start a new sequence with this run
        sequence_runs = [run]
        used[run_number] = True

        while True:
            # A run that ends with an isolate initiator continues at the
            # run that starts with its matching PDI.
            last_index = sequence_runs[-1][-1]
            if chars[last_index].original_type not in ISOLATE_INITIATOR_TYPES:
                break
            pdi_index = _find_matching_pdi(chars, last_index)
            if pdi_index is None:
                break

            next_run_number = None
            for other_number, other_run in enumerate(runs):
                if not used[other_number] and other_run[0] == pdi_index:
                    next_run_number = other_number
                    break
            if next_run_number is None:
                break

            used[next_run_number] = True
            sequence_runs.append(runs[next_run_number])

        all_indices = []
        for sequence_run in sequence_runs:
            all_indices.extend(sequence_run)

        # All runs of a sequence have the same level
        sequence_level = chars[all_indices[0]].embedding_level
        sos, eos = _compute_sos_eos(chars, all_indices[0], all_indices[-1],
                                    sequence_level, paragraph_level)

        sequences.append({
            'char_indices': all_indices,
            'embedding_level': sequence_level,
            'sos': sos,
            'eos': eos,
        })

    return sequences


# ============================================================
# SECTION: W rules
# ============================================================

def _apply_w1(types: list[str], sos: str) -> list[str]:
    """W1: NSM takes type of preceding character (or sos).
    Exception: if the preceding character is an isolate initiator or PDI, NSM -> ON.
    """
    new_types = list(types)
    prev_type = sos
    for i in range(len(types)):
        if new_types[i] == 'NSM':
            if prev_type in ISOLATE_INITIATOR_TYPES or prev_type == 'PDI':
                new_types[i] = 'ON'
            else:
                new_types[i] = prev_type
        prev_type = new_types[i]
    return new_types


def _apply_w2(types: list[str], sos: str) -> list[str]:
    """W2: EN -> AN if the nearest preceding strong type (L, R, AL, or sos),
    looking back through all non-strong characters, is AL.

    UAX #9 states W2 as a search backward from each EN. Instead, this
    function makes a single pass forward and remembers in last_strong the
    most recent strong type seen so far (starting with sos). When it reaches
    an EN, last_strong is exactly what the backward search would find.
    Changing an EN to AN leaves last_strong as it is, because AN is not a
    strong type.
    """
    new_types = list(types)
    last_strong = sos
    for i in range(len(types)):
        current_type = new_types[i]
        if current_type in STRONG_TYPES:
            last_strong = current_type
        elif current_type == 'EN' and last_strong == 'AL':
            new_types[i] = 'AN'
        # Every other type leaves last_strong unchanged
    return new_types


def _apply_w3(types: list[str]) -> list[str]:
    """W3: AL -> R."""
    return ['R' if bidi_type == 'AL' else bidi_type for bidi_type in types]


def _apply_w4(types: list[str]) -> list[str]:
    """W4: Single ES between EN-EN -> EN; single CS between EN-EN or AN-AN -> that type."""
    new_types = list(types)
    for i in range(1, len(new_types) - 1):
        if new_types[i] not in ('ES', 'CS'):
            continue
        prev_type = new_types[i - 1]
        next_type = new_types[i + 1]
        if new_types[i] == 'ES':
            if prev_type == 'EN' and next_type == 'EN':
                new_types[i] = 'EN'
        else:  # CS
            if prev_type == 'EN' and next_type == 'EN':
                new_types[i] = 'EN'
            elif prev_type == 'AN' and next_type == 'AN':
                new_types[i] = 'AN'
    return new_types


def _apply_w5(types: list[str]) -> list[str]:
    """W5: A sequence of ETs adjacent to an EN (before or after it) -> all EN."""
    new_types = list(types)
    sequence_length = len(new_types)
    run_start = 0
    while run_start < sequence_length:
        if new_types[run_start] != 'ET':
            run_start += 1
            continue
        # Find the end of the run of ETs that starts at run_start:
        # afterwards, new_types[run_start:run_end] is that whole run.
        run_end = run_start
        while run_end < sequence_length and new_types[run_end] == 'ET':
            run_end += 1
        en_before = run_start > 0 and new_types[run_start - 1] == 'EN'
        en_after = run_end < sequence_length and new_types[run_end] == 'EN'
        if en_before or en_after:
            for position in range(run_start, run_end):
                new_types[position] = 'EN'
        run_start = run_end
    return new_types


def _apply_w6(types: list[str]) -> list[str]:
    """W6: Remaining ES, ET, CS -> ON."""
    return ['ON' if bidi_type in ('ES', 'ET', 'CS') else bidi_type for bidi_type in types]


def _apply_w7(types: list[str], sos: str) -> list[str]:
    """W7: EN -> L if the nearest preceding strong type (L or R, or sos),
    looking back through all non-strong characters, is L.

    UAX #9 states W7 as a search backward from each EN. As in _apply_w2,
    this function makes a single pass forward instead and remembers in
    last_strong the most recent strong type seen so far (starting with sos).
    When it reaches an EN, last_strong is exactly what the backward search
    would find. An EN changed to L would count as a strong L for the ENs
    after it, but that changes nothing: it is changed only when last_strong
    is already L.
    """
    new_types = list(types)
    last_strong = sos
    for i in range(len(types)):
        current_type = new_types[i]
        # Only L and R are strong here: W3 has already turned every AL into R,
        # so this test needs no AL (unlike _apply_w2, which uses STRONG_TYPES).
        if current_type in ('L', 'R'):
            last_strong = current_type
        elif current_type == 'EN' and last_strong == 'L':
            new_types[i] = 'L'
        # Every other type leaves last_strong unchanged
    return new_types


def apply_weak_rules(chars: list[CharacterInfo], sequences: list[dict],
                     verbose: bool = False) -> None:
    """W1-W7: Resolve weak bidi types per isolating run sequence.

    `sequences` are the isolating run sequences computed by X10
    (get_isolating_run_sequences). Mutates the character_type of the
    characters in chars in place. Returns None.
    """
    # sequence_number (counted from 1) is only used to label the verbose tables
    for sequence_number, sequence in enumerate(sequences, start=1):
        char_indices = sequence['char_indices']
        sos = sequence['sos']
        level = sequence['embedding_level']
        irs_label = format_irs_label(sequence_number, level)

        # The characters of this isolating run sequence, only for the verbose tables
        if verbose:
            sequence_chars = [chars[char_index] for char_index in char_indices]

        # The current types of the characters of this isolating run sequence
        types = [chars[char_index].character_type for char_index in char_indices]

        # Each _apply_w* helper returns a new list and leaves its argument
        # unchanged, so after each rule `before` still holds the types the
        # rule started from, for the verbose table.

        # Apply W1
        before = types
        types = _apply_w1(types, sos)
        if verbose:
            print_table("W1", sequence_chars, before, types, irs_label)

        # Apply W2
        before = types
        types = _apply_w2(types, sos)
        if verbose:
            print_table("W2", sequence_chars, before, types, irs_label)

        # Apply W3
        before = types
        types = _apply_w3(types)
        if verbose:
            print_table("W3", sequence_chars, before, types, irs_label)

        # Apply W4
        before = types
        types = _apply_w4(types)
        if verbose:
            print_table("W4", sequence_chars, before, types, irs_label)

        # Apply W5
        before = types
        types = _apply_w5(types)
        if verbose:
            print_table("W5", sequence_chars, before, types, irs_label)

        # Apply W6
        before = types
        types = _apply_w6(types)
        if verbose:
            print_table("W6", sequence_chars, before, types, irs_label)

        # Apply W7
        before = types
        types = _apply_w7(types, sos)
        if verbose:
            print_table("W7", sequence_chars, before, types, irs_label)

        # Write back: types[position] belongs to the character at chars[char_index]
        for position, char_index in enumerate(char_indices):
            chars[char_index].character_type = types[position]


# ============================================================
# SECTION: N rules
# ============================================================

def _direction_for_neutral_rules(bidi_type: str) -> str | None:
    """
    Return the direction ('L' or 'R') that bidi_type counts as when N0 and N1
    look for strong types, or None if it counts as neither.

    L counts as L. R and AL count as R, and so do EN and AN: they are not
    strong types, but N0 and N1 both say that European and Arabic numbers
    act as R. (After W3, no AL is left, but it is listed for completeness.)
    """
    if bidi_type == 'L':
        return 'L'
    if bidi_type in R_EQUIVALENT_TYPES:
        return 'R'
    return None


def _find_bracket_pairs(chars: list[CharacterInfo], char_indices: list[int]) -> list[tuple[int, int]]:
    """
    BD16: Find the bracket pairs of one isolating run sequence (step a of N0).

    char_indices holds the indices into chars of the sequence's characters,
    in order; the characters removed by X9 are not among them. chars is only
    read, never changed.

    Returns a list of (open_position, close_position) pairs sorted by open
    bracket position, where each value is a position in char_indices (not an
    index into chars).

    Brackets are matched by code point, using the pairs in BidiBrackets.txt,
    not by bidi type. A closing bracket also matches an opening bracket whose
    partner is canonically equivalent to it (U+232A and U+3009, for example).
    When a closing bracket matches, the opening brackets pushed after its
    partner are dropped: they were never closed.

    Only characters whose current type (character_type) is ON can be part of
    a pair: a bracket that a directional override (LRO/RLO) turned into L or
    R is skipped.

    If an opening bracket is found when the stack already holds
    BRACKET_STACK_MAX (63) opening brackets, the search stops there and the
    pairs found so far are returned.
    """
    bracket_stack = []  # list of BracketStackEntry, most recent last
    pairs = []

    for position, char_index in enumerate(char_indices):
        # BD14/BD15 count a character as a bracket only while its current
        # type is ON. An override (X6) may have turned a bracket into L or R;
        # such a character is not a bracket here.
        if chars[char_index].character_type != 'ON':
            continue

        character = chars[char_index].character
        code_point = ord(character)

        if code_point in OPEN_BRACKET_TO_CLOSE:
            if len(bracket_stack) >= BRACKET_STACK_MAX:
                break  # overflow: return pairs found so far (BD16)
            close_code_point = OPEN_BRACKET_TO_CLOSE[code_point]
            bracket_stack.append(BracketStackEntry(close_code_point, position))

        elif code_point in CLOSE_BRACKET_TO_OPEN:
            # Search bracket_stack, from the top down, for the matching open.
            # BD16 compares the brackets up to canonical equivalence (e.g.
            # U+2329/U+3008 and U+232A/U+3009 are canonical equivalents).
            close_nfd = unicodedata.normalize('NFD', character)
            for stack_index in range(len(bracket_stack) - 1, -1, -1):
                entry = bracket_stack[stack_index]
                expected_nfd = unicodedata.normalize('NFD', chr(entry.close_code_point))
                if expected_nfd == close_nfd:
                    # Found match
                    pairs.append((entry.open_position, position))
                    # Pop the matched opening bracket and every opening bracket
                    # above it: those were never closed, and BD16 drops them.
                    bracket_stack = bracket_stack[:stack_index]
                    break

    # The pairs were found in the order of their closing brackets. BD16 sorts
    # them by opening bracket, the order in which N0 must resolve them.
    pairs.sort(key=lambda pair: pair[0])
    return pairs


def _apply_n0(chars: list[CharacterInfo], char_indices: list[int],
              sos: str, embedding_level: int) -> None:
    """
    N0: Resolve the direction of bracket pairs within an isolating run sequence.

    The steps follow the lettering of N0 in the spec. Throughout, EN and AN
    count as R (see _direction_for_neutral_rules).
      a. Find the bracket pairs (BD16, _find_bracket_pairs). Then, for each
         pair, in the order of their opening brackets:
      b. If a strong type of the embedding direction is found inside the
         pair, set both brackets to the embedding direction.
      c. Otherwise, if a strong type of the opposite direction is found
         inside, look back from the opening bracket for the first strong
         type (falling back to sos):
           c.1. if it is also opposite, set both brackets to the opposite
                direction;
           c.2. otherwise, set both brackets to the embedding direction.
      d. Otherwise (no strong type inside), leave both brackets as ON.
    Finally, as the note at the end of N0 asks, if the brackets were set to a
    direction, the characters immediately following each bracket whose
    original type is NSM are set to that direction too. The test reads
    original_type because W1 has already changed these NSMs to ON, the type
    of the bracket before them.

    Mutates the character_type of the characters in chars in place.
    Returns None.

    The order of the pairs matters: N0 requires each pair to see the brackets
    resolved by the pairs before it. This works because the brackets' new
    types are written into chars at once, so the backward scan for the
    context of a later pair reads them. Keep this in mind before changing
    this function to return a new list, like _apply_n1 and _apply_n2.

    Preconditions: W rules have already been applied (character_type reflects
    post-W state). sos is 'L' or 'R'.
    """
    # N0 step a: find the bracket pairs
    pairs = _find_bracket_pairs(chars, char_indices)
    if not pairs:
        return

    embedding_direction = _direction_of_level(embedding_level)

    for open_position, close_position in pairs:
        # Look inside the pair for strong types (EN and AN counting as R).
        # direction_inside ends up as the embedding direction if any strong
        # type inside has it, else the opposite direction if any has that,
        # else None.
        direction_inside = None
        for position in range(open_position + 1, close_position):
            char_index = char_indices[position]
            char_direction = _direction_for_neutral_rules(chars[char_index].character_type)
            if char_direction is None:
                continue
            if char_direction == embedding_direction:
                direction_inside = embedding_direction
                break
            direction_inside = char_direction

        if direction_inside is None:
            continue  # N0 step d: no strong type inside, leave both brackets as ON

        if direction_inside == embedding_direction:
            # N0 step b
            direction = embedding_direction
        else:
            # N0 step c: find the first strong type before the opening bracket.
            # This reads chars, so it sees brackets already resolved by
            # earlier pairs, as N0 requires.
            context = sos
            for position in range(open_position - 1, -1, -1):
                char_index = char_indices[position]
                char_direction = _direction_for_neutral_rules(chars[char_index].character_type)
                if char_direction is not None:
                    context = char_direction
                    break
            # One assignment covers both c.1 and c.2: the context is either
            # the opposite direction (c.1: use it) or the embedding direction
            # (c.2: use the embedding direction), so it is the answer either way.
            direction = context

        # Set both brackets to direction
        open_char_index = char_indices[open_position]
        close_char_index = char_indices[close_position]
        chars[open_char_index].character_type = direction
        chars[close_char_index].character_type = direction

        # The note at the end of N0: NSMs (by original type) after each bracket
        # take the bracket's new direction.
        # Set NSMs after open bracket
        for position in range(open_position + 1, len(char_indices)):
            char_index = char_indices[position]
            if chars[char_index].original_type != 'NSM':
                break
            chars[char_index].character_type = direction

        # Set NSMs after close bracket
        for position in range(close_position + 1, len(char_indices)):
            char_index = char_indices[position]
            if chars[char_index].original_type != 'NSM':
                break
            chars[char_index].character_type = direction


def _apply_n1(types: list[str], sos: str, eos: str) -> list[str]:
    """
    N1: Resolve the runs of NI characters of one isolating run sequence
    whose two sides have the same direction.

    A run of NI characters between two strong characters of the same
    direction takes that direction. Runs flanked by strong characters of
    differing direction are left unchanged (to be resolved by N2).

    NI characters are the neutrals (B, S, WS, ON) and the isolate formatting
    characters (LRI, RLI, FSI, PDI); see NI_TYPES.

    EN and AN count as R here, as N1 says European and Arabic numbers act as
    R (see _direction_for_neutral_rules). sos and eos, each 'L' or 'R', stand
    in for the strong type before the first character and after the last.

    `types` is not modified; a new list with resolved types is returned.

    Precondition: the W rules have run, so every type that is not NI is
    L, R, EN or AN. If any other type is found next to a run of NI
    characters, ValueError is raised.
    """
    new_types = list(types)
    sequence_length = len(new_types)

    def direction_of_type_beside_run(bidi_type):
        """The direction ('L' or 'R') of bidi_type, the type just before or after a run of NI characters."""
        direction = _direction_for_neutral_rules(bidi_type)
        if direction is None:
            # Not reachable when the precondition holds. Without this check,
            # two unexpected types on both sides of a run would compare equal
            # and the run would be resolved to a wrong value.
            raise ValueError(f"N1: unexpected type {bidi_type!r} next to a run of NI characters")
        return direction

    run_start = 0
    while run_start < sequence_length:
        if new_types[run_start] in NI_TYPES:
            # Find the end of the run of NI characters that starts at run_start:
            # afterwards, new_types[run_start:run_end] is that whole run.
            run_end = run_start
            while run_end < sequence_length and new_types[run_end] in NI_TYPES:
                run_end += 1

            # Strong direction before the run (sos at the start of the sequence)
            if run_start == 0:
                direction_before = sos
            else:
                direction_before = direction_of_type_beside_run(new_types[run_start - 1])

            # Strong direction after the run (eos at the end of the sequence)
            if run_end == sequence_length:
                direction_after = eos
            else:
                direction_after = direction_of_type_beside_run(new_types[run_end])

            # N1: both sides agree -> resolve the NI characters to that direction
            if direction_before == direction_after:
                for position in range(run_start, run_end):
                    new_types[position] = direction_before

            run_start = run_end
        else:
            run_start += 1

    return new_types


def _apply_n2(types: list[str], embedding_level: int) -> list[str]:
    """
    N2: Resolve the remaining NI characters of one isolating run sequence
    to the embedding direction.

    Any remaining NI characters (those not resolved by N1; see NI_TYPES)
    take the embedding direction: the direction of embedding_level, the
    level shared by every character of the isolating run sequence (not the
    paragraph level).

    `types` is not modified; a new list with resolved types is returned.
    """
    new_types = list(types)
    embedding_direction = _direction_of_level(embedding_level)

    for position in range(len(new_types)):
        if new_types[position] in NI_TYPES:
            new_types[position] = embedding_direction

    return new_types


def apply_neutral_rules(chars: list[CharacterInfo], sequences: list[dict],
                        verbose: bool = False) -> None:
    """N0-N2: Resolve neutral and isolate formatting characters per isolating run sequence.

    In N0 and N1, "strong" includes EN and AN, which count as R
    (see _direction_for_neutral_rules).

    N0: A bracket pair containing a strong character of the embedding direction
        takes the embedding direction. A pair containing only strong characters
        of the opposite direction takes the opposite direction if the strong
        character before the opening bracket (or sos) is also opposite, and the
        embedding direction otherwise. A pair with no strong character inside
        is left for N1 and N2. NSMs right after a resolved bracket take its
        direction.
    N1: A run of NI characters between two strong characters of the same direction
        takes that direction; sos and eos count as the strong characters at
        the edges of the sequence.
    N2: Any remaining NI characters take the embedding direction.

    `sequences` are the isolating run sequences computed by X10
    (get_isolating_run_sequences). Mutates the character_type of the
    characters in chars in place. Returns None.
    """
    # sequence_number (counted from 1) is only used to label the verbose tables
    for sequence_number, sequence in enumerate(sequences, start=1):
        char_indices = sequence['char_indices']
        sos = sequence['sos']
        eos = sequence['eos']
        level = sequence['embedding_level']
        irs_label = format_irs_label(sequence_number, level)

        # The characters of this isolating run sequence, only for the verbose tables
        if verbose:
            sequence_chars = [chars[char_index] for char_index in char_indices]

        # N0: bracket pairs. Unlike the other rules, _apply_n0 changes the
        # types in chars directly, so the types are read out of chars before
        # and after it.
        if verbose:
            before_n0 = [chars[char_index].character_type for char_index in char_indices]
        _apply_n0(chars, char_indices, sos, level)
        if verbose:
            after_n0 = [chars[char_index].character_type for char_index in char_indices]
            print_table("N0", sequence_chars, before_n0, after_n0, irs_label)

        # _apply_n1 and _apply_n2 each return a new list and leave their
        # argument unchanged, so after each rule `before` still holds the
        # types the rule started from, for the verbose table.

        # The current types of the characters of this isolating run sequence.
        # They are read after N0, so N1 sees the brackets N0 resolved.
        types = [chars[char_index].character_type for char_index in char_indices]

        # Apply N1
        before = types
        types = _apply_n1(types, sos, eos)
        if verbose:
            print_table("N1", sequence_chars, before, types, irs_label)

        # Apply N2
        before = types
        types = _apply_n2(types, level)
        if verbose:
            print_table("N2", sequence_chars, before, types, irs_label)

        # Write back: types[position] belongs to the character at chars[char_index]
        for position, char_index in enumerate(char_indices):
            chars[char_index].character_type = types[position]


# ============================================================
# SECTION: I rules
# ============================================================

def _apply_i1(chars: list[CharacterInfo], verbose: bool = False) -> None:
    """I1: For characters at an even (L) level — R goes up one, EN and AN go up two.

    Characters removed by X9 (type BN) are skipped. Mutates the
    embedding_level of the characters in chars in place. Returns None.
    """
    if verbose:
        before = [format_level_for_table(char_info) for char_info in chars]
    for char_info in chars:
        if char_info.character_type == 'BN':
            continue
        if _direction_of_level(char_info.embedding_level) == 'L':
            if char_info.character_type == 'R':
                char_info.embedding_level += 1
            elif char_info.character_type in ('EN', 'AN'):
                char_info.embedding_level += 2
    if verbose:
        after = [format_level_for_table(char_info) for char_info in chars]
        print_table("I1", chars, before, after, after_x9=True)


def _apply_i2(chars: list[CharacterInfo], verbose: bool = False) -> None:
    """I2: For characters at an odd (R) level — L, EN, and AN go up one.

    Characters removed by X9 (type BN) are skipped. Mutates the
    embedding_level of the characters in chars in place. Returns None.
    """
    if verbose:
        before = [format_level_for_table(char_info) for char_info in chars]
    for char_info in chars:
        if char_info.character_type == 'BN':
            continue
        if _direction_of_level(char_info.embedding_level) == 'R':
            if char_info.character_type in ('L', 'EN', 'AN'):
                char_info.embedding_level += 1
    if verbose:
        after = [format_level_for_table(char_info) for char_info in chars]
        print_table("I2", chars, before, after, after_x9=True)


def apply_implicit_rules(chars: list[CharacterInfo], verbose: bool = False) -> None:
    """I1-I2: Raise embedding levels so every character resolves to its natural direction.

    I1: For characters at an even (L) level — R goes up one, EN and AN go up two.
    I2: For characters at an odd (R) level — L, EN, and AN go up one.

    UAX #9 applies these rules to each isolating run sequence, like W and N.
    Unlike W and N, though, I1 and I2 look only at each character's own type
    and level (no neighbours, no sos/eos), and every character not removed
    by X9 belongs to exactly one sequence (removed characters belong to none,
    and are skipped). So they are applied here to the whole paragraph at
    once, which gives the same levels.

    I1 runs over the whole paragraph before I2 starts. This is safe because
    no character changed by I1 is touched by I2: R moves to an odd level,
    where I2 leaves R alone, and EN and AN move from an even level to
    another even level, which I2 does not look at.

    Precondition: weak and neutral rules must have resolved all character types to
    L, R, EN, AN, or BN before this function is called. BN characters are skipped
    and their levels are left unchanged. Mutates the embedding_level of the
    characters in chars in place. Returns None.
    """
    _apply_i1(chars, verbose=verbose)
    _apply_i2(chars, verbose=verbose)


# ============================================================
# SECTION: L rules
# ============================================================

def _apply_l1(chars: list[CharacterInfo], paragraph_embedding_level: int) -> None:
    """
    L1: Reset these characters to the paragraph embedding level:
      1. every segment separator (type S),
      2. every paragraph separator (type B),
      3. every sequence of whitespace, isolate formatting characters and
         characters removed by X9 that comes before a separator,
      4. every such sequence at the end of the line.
    The types allowed in those sequences are L1_RESET_TYPES.  UAX #9
    lists only whitespace and isolate formatting characters; its notes on
    keeping the characters removed by X9 in the text (as this
    implementation does) add them to these sequences.

    UAX #9 applies L1 to each line of the displayed text.  This
    implementation does no line breaking, so the whole paragraph is one
    line, and "the end of the line" is the end of the paragraph.

    Reads original_type, not character_type: earlier rules have changed
    character_type (an override turns whitespace into L or R, X9 turns
    removed characters into BN, and N1/N2 resolve whitespace to L or R),
    but L1 is about the characters as written.

    Mutates the embedding_level of the characters in chars in place.
    Returns None.
    """
    # Items 1-3: each S or B, and the sequence of L1_RESET_TYPES
    # characters just before it.
    for separator_index in range(len(chars)):
        original_type = chars[separator_index].original_type
        if original_type in ('S', 'B'):
            chars[separator_index].embedding_level = paragraph_embedding_level
            index_before = separator_index - 1
            while index_before >= 0 and chars[index_before].original_type in L1_RESET_TYPES:
                chars[index_before].embedding_level = paragraph_embedding_level
                index_before -= 1

    # Item 4: the sequence of L1_RESET_TYPES characters at the end of the
    # line (here, the end of the paragraph).
    trailing_index = len(chars) - 1
    while trailing_index >= 0 and chars[trailing_index].original_type in L1_RESET_TYPES:
        chars[trailing_index].embedding_level = paragraph_embedding_level
        trailing_index -= 1


def _apply_l2(chars: list[CharacterInfo]) -> None:
    """
    L2: For each level from the highest level in the text (odd or even)
    down to the lowest odd level, reverse each maximal contiguous sequence
    of chars at that level or higher.  Every level in that range is
    visited, including levels that no character has.

    UAX #9 applies L2 to each line; as in L1, the whole paragraph is one
    line here.

    Characters removed by rule X9 are left out of run detection, so they
    do not split runs of visible characters at higher embedding levels.
    After reordering the visible characters, the removed characters are
    left in their original slots in the chars list; apply_reorder_rules
    leaves them out of the visual order and the reordered text.

    Rearranges the chars list in place (no CharacterInfo is changed).
    Returns None.
    """
    # Identify which positions hold visible (non-X9) characters.
    visible_indices = [char_index for char_index, char_info in enumerate(chars)
                       if char_info.original_type not in X9_REMOVE_TYPES]
    if not visible_indices:
        return

    # Work only on the visible characters.
    visible_chars = [chars[char_index] for char_index in visible_indices]
    levels = [char_info.embedding_level for char_info in visible_chars]

    max_level = max(levels)

    # Find lowest odd level among visible characters only.
    odd_levels = [level for level in levels if level % 2 == 1]
    if not odd_levels:
        return  # no RTL content
    lowest_odd_level = min(odd_levels)

    visible_count = len(visible_chars)
    for level in range(max_level, lowest_odd_level - 1, -1):
        # Find maximal runs where level >= current level
        run_start = 0
        while run_start < visible_count:
            if levels[run_start] >= level:
                # Find the end of the run that starts at run_start:
                # afterwards, visible_chars[run_start:run_end] is that whole run.
                run_end = run_start + 1
                while run_end < visible_count and levels[run_end] >= level:
                    run_end += 1
                # Reverse visible_chars[run_start:run_end] in-place
                visible_chars[run_start:run_end] = visible_chars[run_start:run_end][::-1]
                # levels[k] is the level of visible_chars[k], so reverse it
                # too: the passes for lower levels must see each level
                # next to its own character.
                levels[run_start:run_end] = levels[run_start:run_end][::-1]
                run_start = run_end
            else:
                run_start += 1

    # Write the reordered visible characters back into the slots they
    # originally occupied.  The characters removed by X9 stay in their own
    # slots.
    # visible_chars[position] goes back into the slot chars[char_index].
    for position, char_index in enumerate(visible_indices):
        chars[char_index] = visible_chars[position]


def _apply_l3(chars: list[CharacterInfo]) -> None:
    """
    L3: Not applied.

    In logical order a combining mark (NSM) follows its base character.
    L2 reverses right-to-left runs, so in visual order a combining mark on
    a right-to-left base character now comes before it.  L3 says: if the
    rendering engine expects combining marks after their base character,
    reverse each sequence of a base character and its combining marks
    again.

    L3 is optional, because it depends on the rendering engine, and this
    implementation does not apply it.  The official conformance files
    treat L3 as out of scope, so their expected orders are the ones you
    get without it.
    """
    pass


def _apply_l4(chars: list[CharacterInfo]) -> None:
    """
    L4: For each character at an odd (RTL) embedding level, display its
    mirrored form if one exists in BIDI_MIRROR_TABLE (BidiMirroring.txt).

    UAX #9 asks for a mirrored glyph, that is, the same character drawn as
    its mirror image.  Replacing the character with its mirrored partner
    is the usual stand-in for that.  For most pairs, such as ( and ), the
    result is exact; for some, marked [BEST FIT] in BidiMirroring.txt, the
    partner only looks roughly like the mirror image.

    Sets char_info.displayed_character in place; char_info.character keeps
    the character from the input text, so the verbose tables can still show
    which character was there.  Some characters with Bidi_Mirrored=Yes
    (e.g. U+221B CUBE ROOT) have no mirrored counterpart character; they are
    left unchanged, and drawing their mirrored glyph is the rendering
    engine's responsibility.  Returns None.
    """
    for char_info in chars:
        if _direction_of_level(char_info.embedding_level) == 'R':
            code_point = ord(char_info.character)
            if code_point in BIDI_MIRROR_TABLE:
                char_info.displayed_character = chr(BIDI_MIRROR_TABLE[code_point])


def apply_reorder_rules(
    chars: list[CharacterInfo], verbose: bool = False
) -> tuple[str, list[int]]:
    """
    L2-L4: Reorder the characters into visual order (L2) and mirror the
    characters that need it (L4).

    L1 is not applied here: apply_bidi_algorithm applies it before calling
    this function, because the levels just after L1 are the resolved levels
    the algorithm returns, and they must be read before L2 reorders.

    Characters removed by rule X9 (RLE, LRE, RLO, LRO, PDF, BN) have no
    place in the visual order, so they are left out of both results.

    The chars list itself stays in logical order: L2 rearranges a copy of
    it.  The only change to chars is L4's, which sets displayed_character
    on the characters it mirrors.

    Returns:
        (reordered_text, visual_order)
        reordered_text: the characters in visual order, with L4 mirroring applied
        visual_order: for each visual position, the logical index of the
            character shown there
    """
    # L2 rearranges the list it is given.  Give it a copy, so that chars
    # stays in logical order: the verbose tables show the characters in
    # that order, like every other table, and so does the caller's list.
    visual_chars = list(chars)

    _apply_l2(visual_chars)
    if verbose:
        # For each character, report its position before L2 (its logical
        # index) and its position after L2 (where it is displayed).
        # Characters removed by X9 are not displayed, so they get 'x'.
        visual_position_of = {}
        position = 0
        for char_info in visual_chars:
            if char_info.original_type not in X9_REMOVE_TYPES:
                visual_position_of[char_info.index] = position
                position += 1
        before_positions = []
        after_positions = []
        for char_info in chars:
            before_positions.append(str(char_info.index))
            if char_info.index in visual_position_of:
                after_positions.append(str(visual_position_of[char_info.index]))
            else:
                after_positions.append('x')
        print("=== After L2: Visual Reorder ===")
        print_table("L2", chars, before_positions, after_positions,
                    after_x9=True)

    _apply_l3(visual_chars)
    if verbose:
        print("--- Rule L3 --- (not applied: optional rule, see _apply_l3)")

    # L4 looks at each character on its own, so the order of the list
    # does not matter: apply it to chars, which is in logical order.
    if verbose:
        before_chars = [format_char_for_table(char_info.displayed_character)
                        for char_info in chars]
    _apply_l4(chars)
    if verbose:
        after_chars = [format_char_for_table(char_info.displayed_character)
                       for char_info in chars]
        print("=== After L4: Mirror ===")
        print_table("L4", chars, before_chars, after_chars,
                    after_x9=True)

    # visual_chars holds the same CharacterInfo objects as chars, in visual
    # order, so it sees L4's changes too.  Each CharacterInfo remembers its
    # logical position in char_info.index, so we can report both the
    # displayed text (including mirrored characters) and where each
    # character came from.  Rule X9 removed the embedding and override
    # controls (and BN), so they are not part of the displayed text.
    reordered_text = ''
    visual_order = []
    for char_info in visual_chars:
        if char_info.original_type in X9_REMOVE_TYPES:
            continue
        reordered_text += char_info.displayed_character
        visual_order.append(char_info.index)

    return reordered_text, visual_order


# ============================================================
# SECTION: Entry point
# ============================================================

def apply_bidi_algorithm(
    text: str,
    verbose: bool = False,
    paragraph_embedding_level: int | None = None,
) -> tuple[list[int | None], str, int, list[int]]:
    """
    Apply the Unicode Bidirectional Algorithm (UAX #9) to one paragraph.

    The text must be a single paragraph: a paragraph separator (type B) may
    only appear as its last character. Split longer text with
    split_into_paragraphs (rule P1) and call this function on each part.

    The whole paragraph is treated as one line. UAX #9 applies rules L1 and
    L2 to each line after the paragraph has been broken into lines; this
    implementation does no line breaking, so a paragraph that would wrap
    onto several lines on screen is still reordered as a single line.

    Args:
        text: the paragraph to process.
        verbose: if True, print a table for each rule application, so that
            every step of the algorithm can be traced.
        paragraph_embedding_level: If provided (0 or 1), use this as the paragraph
            embedding level instead of running the P2/P3 auto-detection rules.
            UAX #9 allows this as a higher-level protocol (rule HL1).

    Raises:
        ValueError: if paragraph_embedding_level is not None, 0 or 1, or if
            a paragraph separator (type B) appears before the last character
            (the CR of a final CR LF is allowed: CR LF is one separator).

    Returns:
        (logical_levels, reordered_text, paragraph_level, visual_order)
        logical_levels: resolved embedding levels in logical (input) order, after L1 resets
            (one per input character; None for each character removed by X9)
        reordered_text: visually reordered string, with L4 mirroring applied
            (without the characters removed by X9)
        paragraph_level: resolved paragraph embedding level (0=LTR, 1=RTL)
        visual_order: for each visual position, the logical index of the
            character shown there (so reordered_text[k] comes from text[visual_order[k]]);
            the characters removed by X9 have no visual position
    """
    # Check the two preconditions given in the docstring, so that breaking
    # them gives a clear error instead of a result that only looks valid.
    if paragraph_embedding_level not in (None, 0, 1):
        raise ValueError(f"paragraph_embedding_level must be None, 0 or 1, "
                         f"not {paragraph_embedding_level!r}")
    # A separator may only be the last character, except that CR LF counts
    # as a single separator (as in split_into_paragraphs), so a CR may come
    # just before a final LF.
    for index, character in enumerate(text[:-1]):
        if unicodedata.bidirectional(character) != 'B':
            continue
        is_cr_of_final_cr_lf = (character == '\r' and index == len(text) - 2
                                and text[-1] == '\n')
        if not is_cr_of_final_cr_lf:
            raise ValueError(f"paragraph separator U+{ord(character):04X} at index "
                             f"{index}: the text holds more than one paragraph; "
                             f"split it first with split_into_paragraphs (rule P1)")

    # Empty text has no characters to resolve or reorder. Its paragraph
    # level is the one given by the caller, or else P3's default, 0 (no
    # strong character was found). Nothing is printed, even in verbose
    # mode, because no rule has anything to act on.
    if not text:
        if paragraph_embedding_level is not None:
            empty_level = paragraph_embedding_level
        else:
            empty_level = 0
        return [], '', empty_level, []

    # Initialize CharacterInfo for each character
    chars = []
    for index, character in enumerate(text):
        bidi_type = unicodedata.bidirectional(character)
        if not bidi_type:
            # Before Python 3.15, unicodedata gives no Bidi_Class for code
            # points that are unassigned in its Unicode version (16.0 in
            # Python 3.14). Treating them all as L is a simplification: the
            # Unicode Character Database (DerivedBidiClass.txt) gives some
            # unassigned ranges another default, such as R in the Hebrew
            # block, AL in the Arabic blocks, ET for currency symbols and BN
            # for noncharacters and default ignorable code points. From
            # Python 3.15 on, unicodedata gives those defaults itself, so
            # this branch is never taken.
            bidi_type = 'L'
        chars.append(CharacterInfo(
            index=index,
            character=character,
            original_type=bidi_type,
            character_type=bidi_type,
            embedding_level=0,
            displayed_character=character,
        ))

    # Phase P: Determine paragraph embedding level
    if paragraph_embedding_level is not None:
        paragraph_level = paragraph_embedding_level
        if verbose:
            print(f"=== Phase P: Paragraph Embedding Level = {paragraph_level} ===")
            print("--- Rule P2/P3 --- (skipped: paragraph embedding level given by the caller)")
    else:
        paragraph_level = determine_paragraph_embedding_level(chars, verbose=verbose)

    # Phase X: Explicit embedding levels
    apply_explicit_levels(chars, paragraph_level, verbose=verbose)

    # X10: Split the paragraph into isolating run sequences, each with its
    # sos and eos types.  The sequences are computed once, here, and phases
    # W and N then work on each sequence separately.
    #
    # UAX #9 takes each sequence through W1-W7, N0-N2 and I1-I2 before moving
    # to the next sequence.  Here, every sequence goes through phase W, then
    # every sequence through phase N, then phase I.  The result is the same,
    # because the rules for one sequence look only at the characters in that
    # sequence (and at its sos/eos), never at the other sequences.
    sequences = get_isolating_run_sequences(chars, paragraph_level)
    if verbose:
        print_isolating_run_sequences(sequences, chars)

    # Phase W: Weak types
    apply_weak_rules(chars, sequences, verbose=verbose)

    # Phase N: Neutral types
    apply_neutral_rules(chars, sequences, verbose=verbose)

    # Phase I: Implicit levels (applied to the whole paragraph at once; see
    # apply_implicit_rules for why that matches applying them per sequence)
    apply_implicit_rules(chars, verbose=verbose)

    # Phase L: Reordering
    # L1 resets some levels to the paragraph level: each segment separator
    # (S) and paragraph separator (B), and any run of the types in
    # L1_RESET_TYPES (whitespace, isolate formatting characters, characters
    # removed by X9) just before one of them or at the end of the line.
    # Those reset levels are part of the "resolved" levels that conformance
    # tests check.  Apply L1 now, capture levels, then run L2-L4 for reordering.
    if verbose:
        before_levels = [format_level_for_table(char_info) for char_info in chars]
    _apply_l1(chars, paragraph_level)
    if verbose:
        after_levels = [format_level_for_table(char_info) for char_info in chars]
        print("=== After L1: Level Reset ===")
        print_table("L1", chars, before_levels, after_levels, after_x9=True)
    # Characters removed by X9 have no level in the result: None.
    logical_levels = []
    for char_info in chars:
        if char_info.original_type in X9_REMOVE_TYPES:
            logical_levels.append(None)
        else:
            logical_levels.append(char_info.embedding_level)

    reordered_text, visual_order = apply_reorder_rules(chars, verbose=verbose)

    return logical_levels, reordered_text, paragraph_level, visual_order


# ============================================================
# SECTION: Demo
# ============================================================

# The command-line demo (built-in examples, your own text, options) lives in
# demo.py, so that this file holds only the algorithm.

if __name__ == '__main__':
    import demo
    demo.main()
