"""Turn Graphiti's bi-temporal edges into a policy change report.

Graphiti records two independent time dimensions on every fact (``EntityEdge``):

* ``valid_at`` / ``invalid_at`` -- event time, i.e. when the rule started and
  stopped being true in the real world. These are derived from the publication
  date of the policy document that produced the fact.
* ``created_at`` / ``expired_at`` -- transaction time, i.e. when the graph
  learned about the fact and when it marked the fact superseded.

Answering "what changed between the two circulars?" is a pure function over the
event-time dimension, which is what this module implements. Nothing here talks
to the database or an LLM, so it is cheap to test and safe to reuse from an
agent tool.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta
from enum import Enum

from pydantic import BaseModel, Field

from graphiti_core.edges import EntityEdge
from graphiti_core.utils.datetime_utils import ensure_utc


class ChangeKind(str, Enum):
    """How a rule changed over the requested window."""

    added = 'added'
    amended = 'amended'
    superseded = 'superseded'


class PolicyChange(BaseModel):
    kind: ChangeKind
    relation: str = Field(description='Relation type of the changed fact, e.g. SETTLEMENT_RULE')
    effective_at: datetime | None = Field(description='When the change takes effect')
    before: EntityEdge | None = Field(default=None, description='Fact as it stood before')
    after: EntityEdge | None = Field(default=None, description='Fact as it stands after')


class PolicyDiff(BaseModel):
    since: datetime
    until: datetime
    changes: list[PolicyChange] = Field(default_factory=list)


def diff_policy_facts(
    facts: Iterable[EntityEdge],
    since: datetime,
    until: datetime,
) -> PolicyDiff:
    """Report the rule changes that took effect in the half-open window ``(since, until]``."""
    window_start = ensure_utc(since)
    window_end = ensure_utc(until)
    if window_start is None or window_end is None:
        raise ValueError('since and until are required')
    if window_end < window_start:
        raise ValueError(f'until ({until}) must not precede since ({since})')

    activated: list[EntityEdge] = []
    retired: list[EntityEdge] = []
    for fact in facts:
        if _within(ensure_utc(fact.valid_at), window_start, window_end):
            activated.append(fact)
        if _within(ensure_utc(fact.invalid_at), window_start, window_end):
            retired.append(fact)

    amendments, unpaired_old, unpaired_new = _pair_amendments(retired, activated)

    changes = [
        PolicyChange(
            kind=ChangeKind.amended,
            relation=new.name,
            effective_at=ensure_utc(new.valid_at),
            before=old,
            after=new,
        )
        for old, new in amendments
    ]
    changes += [
        PolicyChange(
            kind=ChangeKind.added,
            relation=fact.name,
            effective_at=ensure_utc(fact.valid_at),
            after=fact,
        )
        for fact in unpaired_new
    ]
    changes += [
        PolicyChange(
            kind=ChangeKind.superseded,
            relation=fact.name,
            effective_at=ensure_utc(fact.invalid_at),
            before=fact,
        )
        for fact in unpaired_old
    ]

    changes.sort(key=lambda change: (change.effective_at or window_end, change.relation))

    return PolicyDiff(since=window_start, until=window_end, changes=changes)


_KIND_LABELS = {
    ChangeKind.added: '新增',
    ChangeKind.amended: '修订',
    ChangeKind.superseded: '废止',
}


def render_diff_brief(diff: PolicyDiff) -> str:
    """Render a diff as the change brief handed to an analyst or an LLM.

    Amendments carry both wordings because the downstream impact assessment is only
    meaningful when the reader can see what the clause said before.
    """
    header = (
        f'政策变更简报：{_format_date(diff.since)} 至 {_format_date(diff.until)}'
        f'（共 {len(diff.changes)} 项）'
    )
    if not diff.changes:
        return header + '\n\n本区间内无变更。'

    lines = [header, '']
    for index, change in enumerate(diff.changes, start=1):
        lines.append(
            f'{index}. [{_KIND_LABELS[change.kind]}] {change.relation} '
            f'（生效于 {_format_date(change.effective_at)}）'
        )
        if change.before is not None:
            lines.append(f'   - 变更前：{change.before.fact}')
        if change.after is not None:
            lines.append(f'   - 变更后：{change.after.fact}')

    return '\n'.join(lines)


def _format_date(moment: datetime | None) -> str:
    return moment.date().isoformat() if moment is not None else '未知'


def facts_in_force_at(facts: Iterable[EntityEdge], moment: datetime) -> list[EntityEdge]:
    """Return the facts that were in force at ``moment``.

    A fact with no ``valid_at`` is treated as having always applied: the extractor could
    not date it, and silently dropping a rule from a compliance snapshot is the more
    dangerous failure.
    """
    as_of = ensure_utc(moment)
    if as_of is None:
        raise ValueError('moment is required')

    in_force: list[EntityEdge] = []
    for fact in facts:
        started = ensure_utc(fact.valid_at)
        ended = ensure_utc(fact.invalid_at)
        if started is not None and started > as_of:
            continue
        if ended is not None and ended <= as_of:
            continue
        in_force.append(fact)

    return in_force


def _rule_key(fact: EntityEdge) -> tuple[str, str, str]:
    """Identity of the rule a fact expresses, independent of its wording or version."""
    return (fact.source_node_uuid, fact.target_node_uuid, fact.name)


def _pair_amendments(
    retired: list[EntityEdge],
    activated: list[EntityEdge],
) -> tuple[list[tuple[EntityEdge, EntityEdge]], list[EntityEdge], list[EntityEdge]]:
    """Match each retired fact with the fact that replaced it.

    Graphiti's contradiction resolution sets ``old.invalid_at = new.valid_at``, so the
    successor of a clause is the same rule (same endpoints, same relation type) that
    becomes valid no earlier than its predecessor was retired.

    Pairs are taken in order of the gap between the two dates rather than in the order
    the facts arrive, because the graph returns them in an arbitrary order and a
    first-come match would hand the replacement to whichever stale clause happened to be
    read first.
    """
    candidates = sorted(_candidate_pairs(retired, activated), key=_pairing_preference)

    amendments: list[tuple[EntityEdge, EntityEdge]] = []
    claimed: set[str] = set()
    paired_old: set[str] = set()
    for _, old, new in candidates:
        if old.uuid in paired_old or new.uuid in claimed:
            continue
        paired_old.add(old.uuid)
        claimed.add(new.uuid)
        amendments.append((old, new))

    amendments.sort(key=lambda pair: (ensure_utc(pair[0].invalid_at), pair[0].uuid))

    retired_uuids = {fact.uuid for fact in retired}
    unpaired_old = [fact for fact in retired if fact.uuid not in paired_old]
    # A fact that both starts and ends inside the window is no longer in force, so it is
    # reported once as superseded rather than also being announced as an addition.
    unpaired_new = [
        fact for fact in activated if fact.uuid not in claimed and fact.uuid not in retired_uuids
    ]

    return amendments, unpaired_old, unpaired_new


def _candidate_pairs(
    retired: list[EntityEdge],
    activated: list[EntityEdge],
) -> list[tuple[timedelta, EntityEdge, EntityEdge]]:
    """Every (retired, successor) pair that could plausibly be an amendment, with its gap."""
    pairs: list[tuple[timedelta, EntityEdge, EntityEdge]] = []
    for old in retired:
        retired_at = ensure_utc(old.invalid_at)
        if retired_at is None:
            continue
        for new in activated:
            valid_from = ensure_utc(new.valid_at)
            if new.uuid == old.uuid or valid_from is None:
                continue
            if _rule_key(new) != _rule_key(old) or valid_from < retired_at:
                continue
            pairs.append((valid_from - retired_at, old, new))

    return pairs


def _pairing_preference(pair: tuple[timedelta, EntityEdge, EntityEdge]) -> tuple:
    """Smallest gap wins; uuids only break ties so the result never depends on input order."""
    gap, old, new = pair
    return (gap, old.uuid, new.uuid)


def _within(moment: datetime | None, start: datetime, end: datetime) -> bool:
    """Half-open window ``(start, end]``: a change dated exactly at ``start`` already happened."""
    return moment is not None and start < moment <= end
