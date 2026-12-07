"""The settled-admission payload cap: an oversized prompt a terminal admission still carries, which the store elides in
place once the target session has ended.

A terminal admission row is the durable identity of a settled turn, so it is never deleted (exact-retry replay, the
one-target request-key guard, provider redelivery dedupe and the cron run id all read it after the turn ends). What it
does not need is the whole pasted prompt: the interactive turn's text already lives in ``messages``. This rule elides
that one field and leaves every other key, and the stored digest, untouched.

Standard library only.
"""

from __future__ import annotations

import json

# The payloads that may be capped hold the stored prompt and the gateway's small turn flags only. Anything else
# (media references, ingress dedupe hashes, a hosted turn body, a cron execution identity) is read after the turn
# settles and stays complete.
ELIGIBLE_KEYS = frozenset({'text', 'finite', 'cli_turn_v1'})
# Marks a payload this rule already rewrote, so a second pass over it is a no-op.
ELIDED_KEY = '_elided'
# The SQL selection and this rule share one size floor so they can never disagree about a row.
DEFAULT_MAX_PAYLOAD_CHARS = 65_536
DEFAULT_MIN_TEXT_CHARS = 10_240
HEAD_CHARS = 8_192
TAIL_CHARS = 2_048


def elision_marker(dropped):
    """The text a capped prompt carries where the elided middle was."""
    return (f'\n\n[Prompt text elided: {dropped} characters omitted from this stored admission. '
            'The turn already finished and its full text remains in the session transcript.]\n\n')


def elided_payload(payload, *, min_text_chars=DEFAULT_MIN_TEXT_CHARS, head=HEAD_CHARS, tail=TAIL_CHARS):
    """``payload`` with an oversized ``text`` elided, or ``None`` when nothing changes.

    Only a dict whose keys are all :data:`ELIGIBLE_KEYS`, whose ``text`` is a string longer than *min_text_chars*
    and which carries no :data:`ELIDED_KEY` is rewritten: the first *head* characters, a marker, then the last *tail*
    characters. Every other key is kept as is. The result is returned only when its canonical encoding is strictly
    smaller, so a caller can write it without also measuring the row."""
    if not isinstance(payload, dict) or ELIDED_KEY in payload:
        return None
    if set(payload) - ELIGIBLE_KEYS:
        return None
    text = payload.get('text')
    if not isinstance(text, str) or len(text) <= min_text_chars:
        return None
    dropped = len(text) - head - tail
    if dropped <= 0:
        return None
    capped = {**payload,
              'text': text[:head] + elision_marker(dropped) + (text[len(text) - tail:] if tail else ''),
              ELIDED_KEY: {'v': 1, 'chars': dropped}}
    if len(json.dumps(capped, ensure_ascii=False)) >= len(json.dumps(payload, ensure_ascii=False)):
        return None
    return capped
