"""Integration tests for the graph-backed policy tools.

These run against an embedded FalkorDB instance and write facts directly, so no LLM and
no external database are involved. What they check is the part that pure unit tests
cannot: that the queries behind the tools are valid, that an invalidated fact survives
the round-trip with its ``invalid_at`` intact, and that current-rule search really does
hide clauses that have been superseded.

Run from the repository root with:

    uv sync --extra dev --extra falkordblite
    uv run pytest examples/power_policy/test_policy_tools_int.py
"""

import os
import tempfile
from collections.abc import Iterable
from datetime import datetime, timezone

import pytest
from policy_diff import ChangeKind
from policy_tools import load_policy_facts, policy_changes, rules_in_force, search_current_rules

from graphiti_core import Graphiti
from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
from graphiti_core.edges import EntityEdge
from graphiti_core.embedder.client import EmbedderClient
from graphiti_core.llm_client import LLMConfig, OpenAIClient
from graphiti_core.nodes import EntityNode
from graphiti_core.utils.maintenance.graph_data_operations import clear_data

pytestmark = pytest.mark.integration

GROUP_ID = 'power_policy_int'
EMBEDDING_DIM = 8

PUBLISHED_V1 = datetime(2025, 1, 15, tzinfo=timezone.utc)
PUBLISHED_V2 = datetime(2025, 7, 1, tzinfo=timezone.utc)

OLD_WORDING = '发电企业月度偏差在 ±2% 以内不予考核'
NEW_WORDING = '发电企业月度偏差在 ±3% 以内不予考核'


class ConstantEmbedder(EmbedderClient):
    """Returns one fixed vector so cosine search runs without calling a provider."""

    async def create(
        self, input_data: str | list[str] | Iterable[int] | Iterable[Iterable[int]]
    ) -> list[float]:
        return [0.1] * EMBEDDING_DIM

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        return [[0.1] * EMBEDDING_DIM for _ in input_data_list]


def make_rule_edge(
    *,
    source_uuid: str,
    target_uuid: str,
    fact: str,
    valid_at: datetime,
    invalid_at: datetime | None = None,
) -> EntityEdge:
    return EntityEdge(
        group_id=GROUP_ID,
        source_node_uuid=source_uuid,
        target_node_uuid=target_uuid,
        created_at=PUBLISHED_V1,
        name='SETS_THRESHOLD',
        fact=fact,
        fact_embedding=[0.1] * EMBEDDING_DIM,
        valid_at=valid_at,
        invalid_at=invalid_at,
        expired_at=PUBLISHED_V2 if invalid_at else None,
    )


@pytest.fixture
async def graphiti_with_amendment():
    """A graph holding one rule that was amended: the ±2% wording replaced by ±3%."""
    pytest.importorskip('redislite', reason='needs the falkordblite extra')
    from redislite.async_falkordb_client import AsyncFalkorDB

    from graphiti_core.driver.falkordb_driver import FalkorDriver

    db_path = os.path.join(tempfile.mkdtemp(), 'power_policy_int.db')
    driver = FalkorDriver(falkor_db=AsyncFalkorDB(dbfilename=db_path), database=GROUP_ID)

    # These tests never reach an LLM, but Graphiti builds its default OpenAI clients
    # eagerly and those refuse to construct without a key.
    unused_llm_config = LLMConfig(api_key='unused-in-these-tests')
    graphiti = Graphiti(
        graph_driver=driver,
        embedder=ConstantEmbedder(),
        llm_client=OpenAIClient(config=unused_llm_config),
        cross_encoder=OpenAIRerankerClient(config=unused_llm_config),
    )

    try:
        await clear_data(driver, group_ids=[GROUP_ID])
        await graphiti.build_indices_and_constraints()

        rule = EntityNode(
            name='偏差考核免考核带宽',
            group_id=GROUP_ID,
            labels=['Entity', 'TradingRule'],
            name_embedding=[0.1] * EMBEDDING_DIM,
        )
        segment = EntityNode(
            name='中长期交易',
            group_id=GROUP_ID,
            labels=['Entity', 'MarketSegment'],
            name_embedding=[0.1] * EMBEDDING_DIM,
        )
        await rule.save(driver)
        await segment.save(driver)

        superseded = make_rule_edge(
            source_uuid=rule.uuid,
            target_uuid=segment.uuid,
            fact=OLD_WORDING,
            valid_at=PUBLISHED_V1,
            invalid_at=PUBLISHED_V2,
        )
        current = make_rule_edge(
            source_uuid=rule.uuid,
            target_uuid=segment.uuid,
            fact=NEW_WORDING,
            valid_at=PUBLISHED_V2,
        )
        await superseded.save(driver)
        await current.save(driver)

        yield graphiti
    finally:
        await graphiti.close()


async def test_superseded_fact_survives_the_round_trip(graphiti_with_amendment):
    facts = await load_policy_facts(graphiti_with_amendment, group_id=GROUP_ID)

    retired = [fact for fact in facts if fact.fact == OLD_WORDING]
    assert len(retired) == 1
    assert retired[0].invalid_at == PUBLISHED_V2


async def test_amendment_is_reconstructed_from_the_graph(graphiti_with_amendment):
    diff = await policy_changes(
        graphiti_with_amendment,
        group_id=GROUP_ID,
        since=PUBLISHED_V1,
        until=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    assert [(c.kind, c.before.fact, c.after.fact) for c in diff.changes] == [
        (ChangeKind.amended, OLD_WORDING, NEW_WORDING)
    ]


async def test_snapshot_returns_the_wording_of_that_date(graphiti_with_amendment):
    before = await rules_in_force(
        graphiti_with_amendment,
        group_id=GROUP_ID,
        moment=datetime(2025, 3, 1, tzinfo=timezone.utc),
    )
    after = await rules_in_force(
        graphiti_with_amendment,
        group_id=GROUP_ID,
        moment=datetime(2025, 9, 1, tzinfo=timezone.utc),
    )

    assert [fact.fact for fact in before] == [OLD_WORDING]
    assert [fact.fact for fact in after] == [NEW_WORDING]


async def test_current_rule_search_hides_the_repealed_clause(graphiti_with_amendment):
    hits = await search_current_rules(
        graphiti_with_amendment, '偏差考核', group_id=GROUP_ID, limit=10
    )

    facts = [hit.fact for hit in hits]
    assert NEW_WORDING in facts
    assert OLD_WORDING not in facts
