"""Ingest a Chinese electricity-market rules PDF into Graphiti via DeepSeek + Neo4j.

Built against 《山东电力市场规则（试行）》（2026年4月修订版）, 365 pages / 792 articles.
Reuses the provider wiring from ../deepseek_neo4j/; see that example's README for the
required DEEPSEEK_*, EMBEDDING_* and NEO4J_* environment variables.

Usage:
    uv run python examples/policy_pdf_ingest/ingest.py --pdf rule.pdf [--limit N] [--start N]
"""

import argparse
import asyncio
import os
import sys
import time
from datetime import datetime, timezone

from pydantic import BaseModel

# Examples are plain scripts rather than a package, so make this directory and the
# sibling provider-wiring example importable.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), 'deepseek_neo4j'))

from chunker import pack_episodes  # noqa: E402
from deepseek_neo4j_runner import build_graphiti  # noqa: E402

from graphiti_core.nodes import EpisodeType  # noqa: E402

# The rules took effect on their issue date; every clause shares it.
EFFECTIVE_DATE = datetime(2026, 4, 30, tzinfo=timezone.utc)


# Type names become Neo4j labels, which Graphiti restricts to ASCII identifiers, so the
# Chinese naming lives in the docstrings — those are what actually reach the model.


class MarketParticipant(BaseModel):
    """经营主体：参与电力市场交易的企业或用户，例如发电企业、售电公司、电力用户、电网企业、
    储能、虚拟电厂。不包括监管机构和运营机构。"""


class Institution(BaseModel):
    """机构：负责监管、调度、交易组织或争议处理的机构，例如电力交易机构、电力调度机构、
    市场管理委员会、能源监管办、发展改革委、能源局。"""


class TradingProduct(BaseModel):
    """交易品种：一类电力市场交易或市场板块，例如中长期交易、现货交易、辅助服务市场、
    容量补偿、绿电交易。"""


class Mechanism(BaseModel):
    """机制：规则设定的制度、流程或机制，例如价格机制、结算机制、市场注册、停牌复牌、
    信息披露、偏差考核。"""


class Instrument(BaseModel):
    """文书：具有约束力的合同、协议或凭证，例如购售电合同、并网调度协议、履约保函。"""


ENTITY_TYPES = {
    'MarketParticipant': MarketParticipant,
    'Institution': Institution,
    'TradingProduct': TradingProduct,
    'Mechanism': Mechanism,
    'Instrument': Instrument,
}


class PARTICIPATES_IN(BaseModel):
    """参与：经营主体有权或应当参与某类交易。"""


class REGULATES(BaseModel):
    """监管：机构对主体、市场或机制行使监管、调度或组织职责。"""


class BOUND_BY(BaseModel):
    """承担义务：经营主体须遵守某项机制或履行某项制度要求。"""


class SIGNS(BaseModel):
    """签订：经营主体签订或执行某份文书。"""


class APPLIES_TO(BaseModel):
    """适用于：某项机制适用于某类交易品种。"""


EDGE_TYPES = {
    'PARTICIPATES_IN': PARTICIPATES_IN,
    'REGULATES': REGULATES,
    'BOUND_BY': BOUND_BY,
    'SIGNS': SIGNS,
    'APPLIES_TO': APPLIES_TO,
}

EDGE_TYPE_MAP = {
    ('MarketParticipant', 'TradingProduct'): ['PARTICIPATES_IN'],
    ('Institution', 'MarketParticipant'): ['REGULATES'],
    ('Institution', 'TradingProduct'): ['REGULATES'],
    ('Institution', 'Mechanism'): ['REGULATES'],
    ('MarketParticipant', 'Mechanism'): ['BOUND_BY'],
    ('MarketParticipant', 'Instrument'): ['SIGNS'],
    ('Mechanism', 'TradingProduct'): ['APPLIES_TO'],
}

EXTRACTION_INSTRUCTIONS = """
本文档为电力市场规则条文。抽取时请注意：
- 权利义务条款请表述为「主体 -> 具体机制/交易品种/文书」的关系，不要把「权利」「义务」本身当作实体。
- 保留条文中的具体名称（如「并网调度协议」「辅助服务市场」），不要泛化为「协议」「市场」。
- 条文编号（如第2.1.1条）不是实体，不要抽取。
- 「（一）（二）（三）」等条目序号不是实体。
- 同一机构/主体在文中可能出现全称与简称（如「国家能源局山东监管办公室」与「山东能源监管办」，
  「山东省能源局」与「省能源局」，「电力零售市场」与「零售市场」）。请统一只抽取一次，
  并一律使用首次出现的全称作为实体名，简称不要另立实体。
"""
# The alias rule matters more than it looks. Graphiti resolves duplicates by searching the
# *existing* graph, so two aliases first seen in the same episode have no candidate to match
# against and both become permanent nodes. Measured on episode 0, the rule collapsed four
# such pairs (山东能源监管办, 省发展改革委, 省能源局, 零售市场) and took the entity count
# from 53 to 49.


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit', type=int, default=6)
    parser.add_argument('--start', type=int, default=0)
    parser.add_argument('--group-id', default='sd_power_market')
    parser.add_argument('--pdf', default='/tmp/sd_pdf/rule.pdf')
    args = parser.parse_args()

    episodes = pack_episodes(args.pdf)
    selected = episodes[args.start : args.start + args.limit]
    print(
        f'总 episode 数 {len(episodes)}，本次摄取 {len(selected)} 个 '
        f'（{args.start} .. {args.start + len(selected) - 1}）\n'
    )

    graphiti = build_graphiti()
    started = time.time()
    node_total = edge_total = 0

    try:
        await graphiti.build_indices_and_constraints()

        for offset, episode in enumerate(selected):
            t0 = time.time()
            result = await graphiti.add_episode(
                name=episode.name,
                episode_body=episode.body,
                source=EpisodeType.text,
                source_description='山东电力市场规则（试行）2026年4月修订版',
                reference_time=EFFECTIVE_DATE,
                group_id=args.group_id,
                entity_types=ENTITY_TYPES,
                edge_types=EDGE_TYPES,
                edge_type_map=EDGE_TYPE_MAP,
                custom_extraction_instructions=EXTRACTION_INSTRUCTIONS,
            )
            node_total += len(result.nodes)
            edge_total += len(result.edges)
            print(
                f'### [{args.start + offset}] {episode.name}  '
                f'({len(episode.body)}字, {time.time() - t0:.1f}s)'
            )
            for node in result.nodes:
                specific = [label for label in node.labels if label != 'Entity']
                print(f'    实体  {node.name}  [{"/".join(specific) or "Entity"}]')
            for edge in result.edges:
                print(f'    关系  {edge.name}: {edge.fact}')
            print()

        elapsed = time.time() - started
        print(
            f'--- {len(selected)} 个 episode 用时 {elapsed:.0f}s '
            f'（平均 {elapsed / max(len(selected), 1):.1f}s），'
            f'累计返回 {node_total} 实体 / {edge_total} 关系 ---'
        )
    finally:
        await graphiti.close()


if __name__ == '__main__':
    asyncio.run(main())
