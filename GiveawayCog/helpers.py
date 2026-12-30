"""Discord-free helpers for GiveawayCog (kept separate so they unit-test
without Red or discord.py)."""

import re
import xml.etree.ElementTree as ET

# Discord embed limits.
FIELD_VALUE_LIMIT = 1024
FIELD_NAME_LIMIT = 256
MAX_FIELDS = 25
EMBED_TOTAL_LIMIT = 6000


def parse_card_link(link):
    """Extract (card_id, season) as canonical digit strings from a card link.

    Accepts the usual NationStates forms:
        https://www.nationstates.net/page=deck/card=123/season=2
        https://www.nationstates.net/page=deck/card=123/season=2/
        .../card=123&season=2   ...?cardid=123&season=2
    Returns (None, None) for anything else.
    """
    if not link or not isinstance(link, str):
        return None, None
    card = re.search(r"card(?:id)?[=/](\d+)", link)
    season = re.search(r"season[=/](\d+)", link)
    if not card or not season:
        return None, None
    # Canonicalise (strip leading zeros) so keys built here match keys built
    # from the int arguments of cancel_giveaway / potsgiveaway.
    return str(int(card.group(1))), str(int(season.group(1)))


def card_key(card_id, season):
    return f"{card_id}_{season}"


def truncate(text, limit):
    text = str(text)
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def chunk_lines(lines, limit=FIELD_VALUE_LIMIT):
    """Pack lines into strings of at most `limit` chars (embed field values).

    A single over-long line is truncated rather than crashing the embed.
    """
    chunks = []
    current = ""
    for line in lines:
        line = truncate(str(line), limit)
        if not current:
            current = line
        elif len(current) + 1 + len(line) <= limit:
            current += "\n" + line
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


def embed_fields(title, lines, max_fields=MAX_FIELDS, char_budget=None):
    """Build (name, value) embed fields for `lines`, respecting Discord's
    1024-char field, 25-field and 6000-char total embed limits.

    Overflow is summarised as a final "…and N more" line instead of raising
    (discord.py raises / the API rejects oversized embeds).
    Returns a list of (name, value) tuples; empty list if there are no lines.
    """
    lines = [str(line) for line in lines]
    if not lines:
        return []
    if char_budget is None:
        char_budget = EMBED_TOTAL_LIMIT
    # Reserve room for the possible "…and N more" overflow note.
    total_budget = char_budget
    char_budget = max(0, char_budget - 40)

    fields = []
    used = 0
    shown = 0
    for chunk in chunk_lines(lines):
        # Reserve room for a possible overflow note in the last field.
        if len(fields) >= max_fields:
            break
        name = truncate(title if not fields else f"{title} (cont.)",
                        FIELD_NAME_LIMIT)
        available = char_budget - used - len(name)
        if available <= 0:
            break
        if len(chunk) > available:
            # Even the first chunk must fit the caller's remaining budget.
            chunk = truncate(chunk, available)
            fields.append((name, chunk))
            shown += chunk.count("\n")  # last line may be partial
            break
        fields.append((name, chunk))
        used += len(name) + len(chunk)
        shown += chunk.count("\n") + 1

    remaining = len(lines) - shown
    if remaining > 0:
        note = f"…and {remaining} more"
        if fields and len(fields[-1][1]) + 1 + len(note) <= FIELD_VALUE_LIMIT:
            name, value = fields[-1]
            fields[-1] = (name, value + "\n" + note)
        elif len(fields) < max_fields and (
            sum(len(n) + len(v) for n, v in fields)
            + len(truncate(title, FIELD_NAME_LIMIT)) + len(note) <= total_budget
        ):
            fields.append((truncate(title, FIELD_NAME_LIMIT), note))
        elif fields:
            name, value = fields[-1]
            fields[-1] = (name, truncate(value, FIELD_VALUE_LIMIT - len(note) - 1) + "\n" + note)
    return fields


def format_win(win):
    """One-line summary of a stored win dict (tolerant of old/malformed rows)."""
    if isinstance(win, dict) and "cardid" in win:
        season = win.get("season", "?")
        return f"Card {win['cardid']} (S{season})"
    return truncate(win, 200)


def parse_success_token(text):
    """Return the <SUCCESS> text from a NationStates API reply, or None."""
    if not text:
        return None
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    token = root.findtext("SUCCESS")
    return token.strip() if token and token.strip() else None


def retry_after_seconds(headers, default=None):
    """Seconds to wait from NationStates rate-limit headers, or `default`.

    NS sends Retry-After on 429s and RateLimit-Reset (seconds until the
    window resets) on normal replies.
    """
    if not headers:
        return default
    for key in ("Retry-After", "RateLimit-Reset", "X-RateLimit-Reset"):
        value = headers.get(key)
        if value is None:
            continue
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError):
            continue
    return default


def normalize_nation(name):
    """NationStates API nation parameter form: lowercase, underscores."""
    return "_".join(str(name).strip().lower().split())
