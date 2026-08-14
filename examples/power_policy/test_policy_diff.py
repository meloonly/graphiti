"""Unit tests for the policy change-diff algorithm.

Run from the repository root with:

    uv run pytest examples/power_policy/test_policy_diff.py
"""

from datetime import datetime, timedelta, timezone
from itertools import permutations

import pytest
from policy_diff import (
    ChangeKind,
    diff_policy_facts,
    facts_in_force_at,
    render_diff_brief,
)

from graphiti_core.edges import EntityEdge

GROUP_ID = 'power_policy_test'

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 3, 1, tzinfo=timezone.utc)
T2 = datetime(2026, 6, 1, tzinfo=timezone.utc)
T3 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def make_fact(
    *,
    fact: str,
    name: str = 'DEVIATION_TOLERANCE',
    source: str = 'rule-deviation',
    target: str = 'market-spot',
    valid_at: datetime | None = None,
    invalid_at: datetime | None = None,
) -> EntityEdge:
    return EntityEdge(
        group_id=GROUP_ID,
        source_node_uuid=source,
        target_node_uuid=target,
        created_at=T0,
        name=name,
        fact=fact,
        valid_at=valid_at,
        invalid_at=invalid_at,
    )


def test_inverted_window_is_rejected():
    with pytest.raises(ValueError):
        diff_policy_facts([], since=T2, until=T1)


def test_fact_that_became_valid_inside_window_is_added():
    fact = make_fact(fact='偏差考核免考核带宽为 ±3%', valid_at=T2)

    diff = diff_policy_facts([fact], since=T1, until=T3)

    assert [(c.kind, c.after.fact if c.after else None) for c in diff.changes] == [
        (ChangeKind.added, '偏差考核免考核带宽为 ±3%')
    ]


def test_fact_valid_exactly_at_window_start_is_not_a_change():
    fact = make_fact(fact='偏差考核免考核带宽为 ±3%', valid_at=T1)

    diff = diff_policy_facts([fact], since=T1, until=T3)

    assert diff.changes == []


def test_fact_valid_exactly_at_window_end_is_a_change():
    fact = make_fact(fact='偏差考核免考核带宽为 ±3%', valid_at=T3)

    diff = diff_policy_facts([fact], since=T1, until=T3)

    assert [c.kind for c in diff.changes] == [ChangeKind.added]


def test_retired_fact_without_successor_is_superseded():
    fact = make_fact(fact='偏差考核免考核带宽为 ±2%', valid_at=T0, invalid_at=T2)

    diff = diff_policy_facts([fact], since=T1, until=T3)

    assert [(c.kind, c.effective_at, c.after) for c in diff.changes] == [
        (ChangeKind.superseded, T2, None)
    ]
    assert diff.changes[0].before is fact


def test_replaced_fact_is_reported_as_a_single_amendment():
    old = make_fact(fact='偏差考核免考核带宽为 ±2%', valid_at=T0, invalid_at=T2)
    new = make_fact(fact='偏差考核免考核带宽为 ±3%', valid_at=T2)

    diff = diff_policy_facts([old, new], since=T1, until=T3)

    assert len(diff.changes) == 1
    change = diff.changes[0]
    assert change.kind == ChangeKind.amended
    assert change.before is old
    assert change.after is new
    assert change.effective_at == T2


def test_facts_of_different_relations_are_never_paired():
    retired = make_fact(
        fact='偏差考核免考核带宽为 ±2%', name='DEVIATION_TOLERANCE', valid_at=T0, invalid_at=T2
    )
    unrelated = make_fact(fact='结算周期调整为月结', name='SETTLEMENT_RULE', valid_at=T2)

    diff = diff_policy_facts([retired, unrelated], since=T1, until=T3)

    assert sorted(c.kind for c in diff.changes) == [ChangeKind.added, ChangeKind.superseded]


def test_successive_revisions_each_pair_with_their_nearest_successor():
    midpoint = T1 + timedelta(days=31)
    v1 = make_fact(fact='免考核带宽 ±2%', valid_at=T0, invalid_at=midpoint)
    v2 = make_fact(fact='免考核带宽 ±3%', valid_at=midpoint, invalid_at=T2)
    v3 = make_fact(fact='免考核带宽 ±5%', valid_at=T2)

    diff = diff_policy_facts([v1, v2, v3], since=T0, until=T3)

    assert [(c.kind, c.before, c.after) for c in diff.changes] == [
        (ChangeKind.amended, v1, v2),
        (ChangeKind.amended, v2, v3),
    ]


def test_successor_is_matched_to_the_clause_it_actually_replaced():
    """The graph returns facts in arbitrary order, so pairing must not be first-come.

    Both retired clauses describe the same rule, but only the second one ends exactly
    when the replacement takes effect -- that is the pair a reader would draw.
    """
    retired_earlier = make_fact(
        fact='免考核带宽 ±2%', valid_at=T0, invalid_at=T1 + timedelta(days=31)
    )
    retired_at_handover = make_fact(fact='免考核带宽 ±3%', valid_at=T0, invalid_at=T2)
    replacement = make_fact(fact='免考核带宽 ±5%', valid_at=T2)

    diff = diff_policy_facts(
        [retired_earlier, retired_at_handover, replacement], since=T0, until=T3
    )

    amendments = [c for c in diff.changes if c.kind == ChangeKind.amended]
    assert [(c.before, c.after) for c in amendments] == [(retired_at_handover, replacement)]


def test_report_does_not_depend_on_the_order_facts_come_back_from_the_graph():
    midpoint = T1 + timedelta(days=31)
    facts = [
        make_fact(fact='免考核带宽 ±2%', valid_at=T0, invalid_at=midpoint),
        make_fact(fact='免考核带宽 ±3%', valid_at=midpoint, invalid_at=T2),
        make_fact(fact='免考核带宽 ±5%', valid_at=T2),
        make_fact(fact='结算周期调整为月结', name='SETTLEMENT_RULE', valid_at=T2),
    ]

    baseline = diff_policy_facts(facts, since=T0, until=T3)

    for permutation in permutations(facts):
        assert diff_policy_facts(list(permutation), since=T0, until=T3) == baseline


def test_fact_introduced_and_withdrawn_inside_window_is_counted_once():
    short_lived = make_fact(
        fact='试行免考核带宽 ±5%', valid_at=T1 + timedelta(days=31), invalid_at=T2
    )

    diff = diff_policy_facts([short_lived], since=T1, until=T3)

    assert [(c.kind, c.before) for c in diff.changes] == [(ChangeKind.superseded, short_lived)]


def test_naive_publication_dates_are_read_as_utc():
    fact = make_fact(fact='偏差考核免考核带宽为 ±3%', valid_at=datetime(2026, 6, 1))

    diff = diff_policy_facts([fact], since=T1, until=T3)

    assert [(c.kind, c.effective_at) for c in diff.changes] == [(ChangeKind.added, T2)]


def test_changes_are_ordered_by_effective_date():
    midpoint = T1 + timedelta(days=31)
    late = make_fact(fact='新增绿电交易品种', name='MARKET_PRODUCT', valid_at=T3)
    early = make_fact(
        fact='取消月度集中竞价', name='TRADING_MODE', valid_at=T0, invalid_at=midpoint
    )
    middle = make_fact(fact='结算周期调整为月结', name='SETTLEMENT_RULE', valid_at=T2)

    diff = diff_policy_facts([late, early, middle], since=T1, until=T3)

    assert [c.effective_at for c in diff.changes] == [midpoint, T2, T3]


def test_fact_is_out_of_force_from_the_instant_it_is_invalidated():
    fact = make_fact(fact='免考核带宽 ±2%', valid_at=T0, invalid_at=T2)

    assert facts_in_force_at([fact], T2) == []


def test_undated_fact_is_kept_in_the_snapshot():
    undated = make_fact(fact='市场主体应遵守信息披露要求', valid_at=None)

    assert facts_in_force_at([undated], T2) == [undated]


def test_brief_shows_both_sides_of_an_amendment():
    old = make_fact(fact='偏差考核免考核带宽为 ±2%', valid_at=T0, invalid_at=T2)
    new = make_fact(fact='偏差考核免考核带宽为 ±3%', valid_at=T2)

    brief = render_diff_brief(diff_policy_facts([old, new], since=T1, until=T3))

    assert '偏差考核免考核带宽为 ±2%' in brief
    assert '偏差考核免考核带宽为 ±3%' in brief


def test_brief_states_when_nothing_changed():
    brief = render_diff_brief(diff_policy_facts([], since=T1, until=T3))

    assert '无变更' in brief
