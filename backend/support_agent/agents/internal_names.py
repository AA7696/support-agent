"""Names from inside the system that a customer must never read (Step 8.3 follow-up).

Managers know their workers by code names ("refund_desk") and read reports headed with
them, so a reply sometimes says "I'll ask the refund_desk". The manager and merge
instructions forbid it; this is the backstop for when a model doesn't listen: just before
a reply leaves the agents, each name is replaced with plain words. Deterministic and free:
no model call, so it can't leak again or fail.

Worker names that are ordinary words ("payments", "refunds", "tracking") read fine and
are left alone; only names that are code (an underscore) are replaced.
"""

import logging
import re

logger = logging.getLogger(__name__)

# Code name -> what the customer reads instead. Every tool, and every worker whose name
# is code. The evaluation's leak check (evals/scoring.py INTERNAL_NAMES) tests the same
# names, so a name added to the system and missing here fails the evaluation.
PLAIN_WORDS: dict[str, str] = {
    "refund_desk": "our refunds team",
    "order_help": "our orders team",
    "lookup_order": "our order records",
    "track_shipment": "our tracking system",
    "get_payments": "our payment records",
    "search_policy": "our policies",
    "cancel_order": "our cancellation system",
    "issue_refund": "our refund system",
}

# "the refund_desk worker" -> "our refunds team", not "the our refunds team worker".
_NAME = re.compile(
    r"\b(?:the\s+)?(" + "|".join(map(re.escape, PLAIN_WORDS)) + r")(?:\s+(?:worker|tool|team))?\b",
    re.IGNORECASE,
)


def plain(reply: str) -> str:
    """The reply with every internal name replaced by plain words."""
    replaced = _NAME.sub(_words, reply)
    if replaced != reply:
        # Worth knowing: the instructions didn't hold. The reply is safe either way.
        logger.warning("Replaced internal names in a reply: %s", sorted(set(_found(reply))))
    return replaced


def _words(match: re.Match[str]) -> str:
    words = PLAIN_WORDS[match.group(1).lower()]
    # "The refund_desk will..." starts a sentence: so does "Our refunds team will...".
    before = match.string[: match.start()].rstrip(" \t")
    starts_sentence = not before.strip() or before.endswith((".", "!", "?", "\n"))
    return words[0].upper() + words[1:] if starts_sentence else words


def _found(reply: str) -> list[str]:
    return [m.group(1).lower() for m in _NAME.finditer(reply)]
