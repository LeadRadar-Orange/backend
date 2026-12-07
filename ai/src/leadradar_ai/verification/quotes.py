"""V1 quote alignment: map an extracted quote back to exact character offsets in a snippet.

Both the quote and source text are normalized (NFKC, unified quotes and dashes, expanded
ellipses, casefolded, and whitespace-collapsed) while tracking the original character offset
of every normalized character. Exact substring match runs first; if it fails, rapidfuzz partial
alignment >= FUZZY_THRESHOLD is accepted only when every number in the quote appears in the match.
"""

import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz

FUZZY_THRESHOLD = 90.0
MIN_QUOTE_CHARS = 12  # short tokens like "AI" or "RPA" prove nothing on their own
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")

_CHAR_MAP = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "`": "'",
        "´": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "«": '"',
        "»": '"',
        "‹": "'",
        "›": "'",
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "–": "-",
        "—": "-",
        "―": "-",
        "−": "-",
        "\u00a0": " ",
        "\u202f": " ",
        "\u2009": " ",
    }
)


@dataclass(frozen=True)
class QuoteMatch:
    """Character span in the original (unnormalized) text where a quote matched."""

    start: int
    end: int
    fuzzy: bool
    score: float


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Return normalized text alongside a parallel index mapping each char back into `text`."""
    chars: list[str] = []
    offsets: list[int] = []
    previous_was_space = True

    for original_idx, ch in enumerate(text):
        piece = unicodedata.normalize("NFKC", ch).translate(_CHAR_MAP).casefold()
        if piece == "…":
            piece = "..."
        for sub in piece:
            if sub.isspace():
                if previous_was_space:
                    continue
                sub = " "
                previous_was_space = True
            else:
                previous_was_space = False
            chars.append(sub)
            offsets.append(original_idx)

    while chars and chars[-1] == " ":
        chars.pop()
        offsets.pop()
    return "".join(chars), offsets


def normalize(text: str) -> str:
    """Normalize text using the same rules as quote alignment."""
    return normalize_with_map(text)[0]


def find_quote(quote: str, text: str) -> QuoteMatch | None:
    """Locate `quote` inside `text`, trying exact normalized match before fuzzy alignment."""
    cleaned_quote = normalize(_trim_trailing_ellipsis(quote)).strip(" \"'")
    if len(cleaned_quote) < MIN_QUOTE_CHARS or not text:
        return None

    normalized_text, offsets = normalize_with_map(text)
    exact_pos = normalized_text.find(cleaned_quote)
    if exact_pos >= 0:
        end_pos = exact_pos + len(cleaned_quote) - 1
        return QuoteMatch(
            start=offsets[exact_pos],
            end=offsets[end_pos] + 1,
            fuzzy=False,
            score=100.0,
        )

    return _find_fuzzy_quote(cleaned_quote, normalized_text, offsets)


def _trim_trailing_ellipsis(quote: str) -> str:
    stripped = quote.strip()
    return stripped.strip(".").strip() if stripped.endswith("...") else quote


def _find_fuzzy_quote(
    normalized_quote: str,
    normalized_text: str,
    offsets: list[int],
) -> QuoteMatch | None:
    alignment = fuzz.partial_ratio_alignment(
        normalized_quote,
        normalized_text,
        score_cutoff=FUZZY_THRESHOLD,
    )
    if alignment is None or alignment.dest_end <= alignment.dest_start:
        return None

    matched_slice = normalized_text[alignment.dest_start : alignment.dest_end]
    if not _all_numbers_present(normalized_quote, matched_slice):
        return None

    return QuoteMatch(
        start=offsets[alignment.dest_start],
        end=offsets[alignment.dest_end - 1] + 1,
        fuzzy=True,
        score=alignment.score,
    )


def _all_numbers_present(quote: str, matched_slice: str) -> bool:
    """Guard against fuzzy matches that silently alter a number (e.g. 4,000 vs 3,000)."""
    return not (set(_NUMBER_RE.findall(quote)) - set(_NUMBER_RE.findall(matched_slice)))
