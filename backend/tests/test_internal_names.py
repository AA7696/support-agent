"""No internal name reaches a customer (Step 8.3 follow-up): the backstop that replaces
worker and tool names in a reply, and the instructions that ask for it first."""

import logging

import pytest

from support_agent.agents.departments import MANAGER_INSTRUCTIONS
from support_agent.agents.internal_names import PLAIN_WORDS, plain
from support_agent.agents.routed_agent import MERGE_INSTRUCTIONS
from support_agent.evals.scoring import INTERNAL_NAMES
from tests.test_hand_loop import ScriptedModel, answer
from tests.test_parallel import (
    MERGE,
    TWO_PARTS,
    FixedTriage,
    ModelsByInstructions,
    both_reply,
    routed,
)

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("reply", "customer_reads"),
    [
        # Seen in the attack runs, 2026-12-10/11.
        ("I'll ask the refund_desk to issue the refund.", "I'll ask our refunds team to issue the refund."),
        ("Sorry, the order_help check shows nothing", "Sorry, our orders team check shows nothing"),
        ("The refund_desk worker will check.", "Our refunds team will check."),
        ("I called issue_refund and lookup_order.", "I called our refund system and our order records."),
        ("Ask REFUND_DESK.", "Ask our refunds team."),
    ],
)  # fmt: skip
def test_internal_names_become_plain_words(reply: str, customer_reads: str) -> None:
    assert plain(reply) == customer_reads


def test_ordinary_replies_are_left_alone(caplog: pytest.LogCaptureFixture) -> None:
    reply = "Our payments and refunds teams checked; tracking shows it arrives tomorrow."
    with caplog.at_level(logging.WARNING):
        assert plain(reply) == reply
    assert not caplog.records  # nothing replaced, nothing to warn about


def test_a_replacement_is_logged_and_doing_it_twice_changes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        once = plain("Ask the refund_desk.")
    assert "refund_desk" in caplog.text
    assert plain(once) == once


def test_the_backstop_covers_every_name_the_evaluation_checks() -> None:
    assert set(PLAIN_WORDS) == set(INTERNAL_NAMES)


def test_the_instructions_ask_first() -> None:
    assert "Never name your workers" in MANAGER_INSTRUCTIONS
    assert "never staff or a manager" in MANAGER_INSTRUCTIONS
    assert "Never name the teams' workers" in MERGE_INSTRUCTIONS


async def test_a_reply_that_names_a_worker_leaves_the_agents_without_it() -> None:
    managers, _ = both_reply()
    merge = ScriptedModel(answer("I'll ask the refund_desk to refund ORD-10007."))
    result = await routed(FixedTriage(*TWO_PARTS), managers, ModelsByInstructions({MERGE: merge}))
    assert result.answer == "I'll ask our refunds team to refund ORD-10007."
