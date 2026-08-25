"""End-to-end demo: tracking electricity-trading policy changes in a temporal graph.

Ingests three versions of a (fictional) provincial trading circular in publication
order, then answers the questions a static graph cannot:

* when was each document published, and when did we learn about it;
* which clauses changed between two dates, and what they said before;
* which rules were in force on an arbitrary past date;
* what the changes mean for a specific trading book.

Run from this directory:

    uv run python runner.py --reset
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from ontology import sensitivity_of
from policy_diff import render_diff_brief
from policy_tools import (
    assess_impact,
    ingest_policy,
    policy_changes,
    policy_timeline,
    rules_in_force,
    search_current_rules,
)

from graphiti_core import Graphiti
from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
from graphiti_core.llm_client import LLMConfig, OpenAIClient
from graphiti_core.utils.maintenance.graph_data_operations import clear_data

load_dotenv()

POLICIES_DIR = Path(__file__).parent / 'policies'
DEFAULT_GROUP_ID = 'power_policy_demo'
DEFAULT_PORTFOLIO = (
    '我方是示例省的售电公司，持有约 3 亿千瓦时的年度中长期合约，'
    '其中一半是与风电场签订的绿电合约，现货市场敞口较大。'
)

logger = logging.getLogger(__name__)


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%H:%M:%S',
        stream=sys.stdout,
    )
    # Graphiti logs one line per LLM call at INFO, which drowns out the demo output.
    logging.getLogger('graphiti_core').setLevel(logging.WARNING)
    logging.getLogger('httpx').setLevel(logging.WARNING)


def build_graphiti() -> Graphiti:
    """Wire Graphiti to Neo4j and to an OpenAI-compatible model endpoint.

    ``OPENAI_BASE_URL`` lets the same code run against DeepSeek, Qwen, Ollama or any
    other OpenAI-compatible gateway; the reranker is built from the same config so a
    custom endpoint is not silently bypassed for search.
    """
    api_key = os.environ.get('OPENAI_API_KEY')
    if not api_key:
        raise SystemExit('请先设置 OPENAI_API_KEY（或兼容网关的密钥）后再运行本示例。')

    base_url = os.environ.get('OPENAI_BASE_URL')
    llm_config = LLMConfig(
        api_key=api_key,
        base_url=base_url,
        model=os.environ.get('MODEL_NAME', 'gpt-4.1-mini'),
        small_model=os.environ.get('SMALL_MODEL_NAME', 'gpt-4.1-mini'),
    )

    return Graphiti(
        os.environ.get('NEO4J_URI', 'bolt://localhost:7687'),
        os.environ.get('NEO4J_USER', 'neo4j'),
        os.environ.get('NEO4J_PASSWORD', 'password'),
        llm_client=OpenAIClient(config=llm_config),
        embedder=OpenAIEmbedder(
            config=OpenAIEmbedderConfig(
                api_key=api_key,
                base_url=base_url,
                embedding_model=os.environ.get('EMBEDDING_MODEL_NAME', 'text-embedding-3-small'),
            )
        ),
        cross_encoder=OpenAIRerankerClient(config=llm_config),
    )


def load_manifest() -> list[dict[str, str]]:
    """Read the documents to ingest, oldest publication first."""
    entries = json.loads((POLICIES_DIR / 'manifest.json').read_text(encoding='utf-8'))
    return sorted(entries, key=lambda entry: entry['published_on'])


def parse_day(value: str) -> datetime:
    return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=timezone.utc)


async def ingest_all(graphiti: Graphiti, group_id: str) -> None:
    """Ingest every document in publication order.

    Order matters: contradiction resolution can only mark the old wording superseded if
    it is already in the graph when the amendment arrives. Each episode is chained to
    the previous one so the extractor sees the document it is amending.
    """
    previous_uuid: str | None = None
    for entry in load_manifest():
        body = (POLICIES_DIR / entry['file']).read_text(encoding='utf-8')
        published_on = parse_day(entry['published_on'])
        print(f'\n>>> 正在入库：{entry["title"]}（发布于 {entry["published_on"]}）')

        result = await ingest_policy(
            graphiti,
            group_id=group_id,
            title=entry['title'],
            body=body,
            published_on=published_on,
            source_description=entry['source_description'],
            previous_episode_uuids=[previous_uuid] if previous_uuid else None,
        )
        previous_uuid = result.episode.uuid

        invalidated = [edge for edge in result.edges if edge.invalid_at is not None]
        print(f'    抽取实体 {len(result.nodes)} 个，事实 {len(result.edges)} 条')
        if invalidated:
            print(f'    其中 {len(invalidated)} 条旧事实被本次文件推翻：')
            for edge in invalidated[:5]:
                print(f'      - {edge.fact}（失效于 {edge.invalid_at:%Y-%m-%d}）')


async def show_timeline(graphiti: Graphiti, group_id: str) -> None:
    print('\n' + '=' * 78)
    print('一、政策发布时间线（发布时间 vs. 入库时间）')
    print('=' * 78)

    episodes = await policy_timeline(graphiti, group_id=group_id)
    for episode in sorted(episodes, key=lambda ep: ep.valid_at):
        print(
            f'  发布 {episode.valid_at:%Y-%m-%d}｜入库 {episode.created_at:%Y-%m-%d %H:%M}'
            f'｜{episode.name}'
        )


async def show_changes(graphiti: Graphiti, group_id: str, since: str, until: str) -> None:
    print('\n' + '=' * 78)
    print(f'二、{since} 至 {until} 期间的条款变更')
    print('=' * 78)

    diff = await policy_changes(
        graphiti, group_id=group_id, since=parse_day(since), until=parse_day(until)
    )
    print(render_diff_brief(diff))

    if diff.changes:
        print('\n  按关注度排序的复核队列：')
        order = {'high': 0, 'medium': 1, 'low': 2}
        for change in sorted(diff.changes, key=lambda c: order[sensitivity_of(c.relation)]):
            fact = change.after or change.before
            print(f'    [{sensitivity_of(change.relation):>6}] {change.relation}：{fact.fact}')


async def show_snapshots(graphiti: Graphiti, group_id: str, dates: list[str]) -> None:
    print('\n' + '=' * 78)
    print('三、任意历史时点的有效规则快照')
    print('=' * 78)

    for date in dates:
        facts = await rules_in_force(graphiti, group_id=group_id, moment=parse_day(date))
        print(f'\n  截至 {date} 共 {len(facts)} 条有效规则，例如：')
        for fact in facts[:6]:
            print(f'    - [{fact.name}] {fact.fact}')


async def show_search(graphiti: Graphiti, group_id: str, queries: list[str]) -> None:
    print('\n' + '=' * 78)
    print('四、只检索当前仍然有效的条款')
    print('=' * 78)

    for query in queries:
        print(f'\n  问：{query}')
        for fact in await search_current_rules(graphiti, query, group_id=group_id, limit=5):
            valid_from = f'{fact.valid_at:%Y-%m-%d}' if fact.valid_at else '未标注'
            print(f'    - {fact.fact}（自 {valid_from} 起有效）')


async def show_impact(graphiti: Graphiti, group_id: str, since: str, until: str, note: str) -> None:
    print('\n' + '=' * 78)
    print('五、变更对交易业务的影响与风险')
    print('=' * 78)

    diff = await policy_changes(
        graphiti, group_id=group_id, since=parse_day(since), until=parse_day(until)
    )
    if not diff.changes:
        print('  区间内无变更，跳过影响分析。')
        return

    assessment = await assess_impact(graphiti, diff, portfolio_note=note)
    print(f'\n  概述：{assessment.summary}')
    for title, items in (
        ('业务影响', assessment.impacts),
        ('风险点', assessment.risks),
        ('建议动作', assessment.actions),
    ):
        print(f'\n  {title}：')
        for item in items:
            print(f'    - {item}')


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group-id', default=DEFAULT_GROUP_ID, help='图谱命名空间')
    parser.add_argument('--reset', action='store_true', help='入库前清空该命名空间的数据')
    parser.add_argument('--skip-ingest', action='store_true', help='跳过入库，直接查询已有图谱')
    parser.add_argument('--portfolio', default=DEFAULT_PORTFOLIO, help='用于影响分析的业务背景')
    return parser.parse_args()


async def main() -> None:
    setup_logging()
    args = parse_args()

    graphiti = build_graphiti()
    try:
        await graphiti.build_indices_and_constraints()

        if args.reset:
            await clear_data(graphiti.driver, group_ids=[args.group_id])
            print(f'已清空命名空间 {args.group_id}')

        if not args.skip_ingest:
            await ingest_all(graphiti, args.group_id)

        await show_timeline(graphiti, args.group_id)
        await show_changes(graphiti, args.group_id, since='2025-01-15', until='2025-07-01')
        await show_changes(graphiti, args.group_id, since='2025-07-01', until='2026-04-01')
        await show_snapshots(graphiti, args.group_id, ['2025-03-01', '2025-09-01', '2026-06-01'])
        await show_search(
            graphiti,
            args.group_id,
            ['发电企业的偏差考核免考核带宽是多少', '售电公司注册保证金要求', '中长期交易怎么结算'],
        )
        await show_impact(
            graphiti, args.group_id, since='2025-07-01', until='2026-04-01', note=args.portfolio
        )
    finally:
        await graphiti.close()


if __name__ == '__main__':
    asyncio.run(main())
