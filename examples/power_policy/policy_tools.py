"""Agent-facing operations over a policy knowledge graph.

Every function here is a candidate tool for an agent: ingest a circular, list what has
been published, diff two dates, snapshot the rules in force, or search only the clauses
that are still current. The temporal reasoning itself lives in ``policy_diff`` as pure
functions; this module is the thin database and LLM layer around it.
"""

from datetime import datetime

from ontology import EDGE_TYPE_MAP, EDGE_TYPES, ENTITY_TYPES, EXTRACTION_INSTRUCTIONS
from policy_diff import PolicyDiff, diff_policy_facts, facts_in_force_at, render_diff_brief
from pydantic import BaseModel, Field

from graphiti_core import Graphiti
from graphiti_core.edges import EntityEdge
from graphiti_core.graphiti import AddEpisodeResults
from graphiti_core.nodes import EpisodeType, EpisodicNode
from graphiti_core.prompts.models import Message
from graphiti_core.search.search_filters import ComparisonOperator, DateFilter, SearchFilters
from graphiti_core.utils.datetime_utils import ensure_utc

MAX_FACTS_PER_GROUP = 5000


async def ingest_policy(
    graphiti: Graphiti,
    *,
    group_id: str,
    title: str,
    body: str,
    published_on: datetime,
    source_description: str,
    previous_episode_uuids: list[str] | None = None,
) -> AddEpisodeResults:
    """Ingest one circular.

    ``published_on`` is the load-bearing argument: it becomes the episode's ``valid_at``
    and the default event time of every fact extracted from the document, which is what
    later lets the graph distinguish "the rule changed" from "we read the file today".
    Ingest documents in publication order so contradiction resolution sees the older
    wording before the newer one.
    """
    return await graphiti.add_episode(
        name=title,
        episode_body=body,
        source=EpisodeType.text,
        source_description=source_description,
        reference_time=published_on,
        group_id=group_id,
        entity_types=ENTITY_TYPES,
        edge_types=EDGE_TYPES,
        edge_type_map=EDGE_TYPE_MAP,
        custom_extraction_instructions=EXTRACTION_INSTRUCTIONS,
        previous_episode_uuids=previous_episode_uuids,
    )


async def policy_timeline(
    graphiti: Graphiti,
    *,
    group_id: str,
    as_of: datetime | None = None,
    limit: int = 50,
) -> list[EpisodicNode]:
    """List the ingested documents, newest publication first.

    ``EpisodicNode.valid_at`` is the publication date and ``created_at`` is when the
    document entered the graph -- keeping both is what lets you answer "when was this
    published" separately from "when did we find out".
    """
    reference = ensure_utc(as_of) or datetime.now().astimezone()
    return await graphiti.retrieve_episodes(
        reference_time=reference,
        last_n=limit,
        group_ids=[group_id],
    )


async def load_policy_facts(
    graphiti: Graphiti,
    *,
    group_id: str,
    limit: int = MAX_FACTS_PER_GROUP,
) -> list[EntityEdge]:
    """Load every fact in the namespace, including the ones already invalidated.

    Invalidated facts are the whole point: they are the "before" side of each amendment.
    """
    return await EntityEdge.get_by_group_ids(graphiti.driver, [group_id], limit=limit)


async def policy_changes(
    graphiti: Graphiti,
    *,
    group_id: str,
    since: datetime,
    until: datetime,
) -> PolicyDiff:
    """Report which clauses changed between two dates."""
    facts = await load_policy_facts(graphiti, group_id=group_id)
    return diff_policy_facts(facts, since=since, until=until)


async def rules_in_force(
    graphiti: Graphiti,
    *,
    group_id: str,
    moment: datetime,
) -> list[EntityEdge]:
    """Snapshot the rules that applied at a given date, including past dates."""
    facts = await load_policy_facts(graphiti, group_id=group_id)
    return facts_in_force_at(facts, moment)


async def search_current_rules(
    graphiti: Graphiti,
    query: str,
    *,
    group_id: str,
    limit: int = 10,
) -> list[EntityEdge]:
    """Hybrid search restricted to clauses that have not been superseded.

    Without the ``invalid_at IS NULL`` filter, search happily returns a repealed clause
    next to the one that replaced it, which is the failure mode that makes a
    policy assistant untrustworthy.
    """
    return await graphiti.search(
        query,
        group_ids=[group_id],
        num_results=limit,
        search_filter=SearchFilters(
            invalid_at=[[DateFilter(comparison_operator=ComparisonOperator.is_null)]],
        ),
    )


class ImpactAssessment(BaseModel):
    """Structured impact analysis of a set of policy changes."""

    summary: str = Field(description='一段话概述本次政策变更的核心内容')
    impacts: list[str] = Field(description='对交易业务的具体影响，逐条列出')
    risks: list[str] = Field(description='由此产生的风险点，逐条列出')
    actions: list[str] = Field(description='建议采取的应对动作，逐条列出')


IMPACT_SYSTEM_PROMPT = """你是电力市场交易的合规与风控分析师。
你只能依据给定的政策变更简报作答，不得引入简报之外的规则或数字。
如果简报中的信息不足以判断某项影响，请明确说明"简报信息不足"，不要臆测。"""


async def assess_impact(
    graphiti: Graphiti,
    diff: PolicyDiff,
    *,
    portfolio_note: str,
) -> ImpactAssessment:
    """Ask the LLM to turn a change brief into an impact and risk assessment.

    The diff is computed deterministically from the graph and only the resulting brief
    is shown to the model, so the analysis is anchored to facts the graph can cite
    rather than to the model's recollection of policy.
    """
    messages = [
        Message(role='system', content=IMPACT_SYSTEM_PROMPT),
        Message(
            role='user',
            content=(
                f'我方业务情况：{portfolio_note}\n\n'
                f'{render_diff_brief(diff)}\n\n'
                '请分析这些变更对我方交易业务的影响与风险，并给出应对建议。'
            ),
        ),
    ]

    response = await graphiti.llm_client.generate_response(
        messages,
        response_model=ImpactAssessment,
        prompt_name='power_policy.assess_impact',
    )
    return ImpactAssessment(**response)
