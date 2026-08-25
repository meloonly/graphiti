"""Build a Graphiti knowledge graph with DeepSeek models on a Neo4j backend.

DeepSeek serves chat completions only, so the embedder is pointed at a separate
OpenAI-compatible ``/embeddings`` endpoint configured through ``EMBEDDING_*``.

Required environment:
    DEEPSEEK_API_KEY       DeepSeek API key
    EMBEDDING_API_KEY      API key for the embedding provider
    EMBEDDING_BASE_URL     OpenAI-compatible embeddings base URL
    EMBEDDING_MODEL        Embedding model name
    EMBEDDING_DIM          Embedding width; must match the model's output

Optional environment:
    EMBEDDING_MAX_BATCH    Rows per embeddings request. Default: 25
    DEEPSEEK_MODEL         Default: deepseek-v4-flash
    DEEPSEEK_SMALL_MODEL   Default: same as DEEPSEEK_MODEL
    DEEPSEEK_THINKING      'disabled' (default) or 'enabled'
    NEO4J_URI              Default: bolt://localhost:7687
    NEO4J_USER             Default: neo4j
    NEO4J_PASSWORD         Default: testpass
    RERANKER               'noop' (default) or 'bge'
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

from dotenv import load_dotenv
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from graphiti_core import Graphiti
from graphiti_core.cross_encoder.client import CrossEncoderClient
from graphiti_core.driver.neo4j_driver import Neo4jDriver
from graphiti_core.embedder.client import EmbedderClient
from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
from graphiti_core.helpers import semaphore_gather
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient
from graphiti_core.nodes import EpisodeType
from graphiti_core.search.search_config_recipes import NODE_HYBRID_SEARCH_RRF

load_dotenv()

logger = logging.getLogger(__name__)

DEEPSEEK_BASE_URL = 'https://api.deepseek.com'


class DeepSeekChatClient:
    """Injects DeepSeek's ``thinking`` switch into every chat completion.

    DeepSeek V4 enables thinking mode by default at ``reasoning_effort: high``.
    Graphiti issues five or more structured calls per episode, so the reasoning
    tokens dominate both latency and cost while adding little to extraction
    quality — the prompts already carry explicit rules. The OpenAI SDK has no
    hook for default body parameters, so wrap the one method Graphiti calls.
    """

    def __init__(self, inner: AsyncOpenAI, thinking: str):
        self._inner = inner
        self._thinking = thinking
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        extra_body = dict(kwargs.pop('extra_body', None) or {})
        extra_body.setdefault('thinking', {'type': self._thinking})
        return await self._inner.chat.completions.create(extra_body=extra_body, **kwargs)


class ChunkedEmbedder(EmbedderClient):
    """Splits ``create_batch`` into request-sized chunks.

    Graphiti embeds every entity name and every fact of an episode in a single
    ``create_batch`` call, and an episode can yield dozens of each. Hosted
    endpoints cap rows per request — DashScope's ``text-embedding-v2`` rejects
    anything above 25 with ``batch size is invalid`` — so chunk here rather than
    letting the cap surface as a mid-ingestion failure.
    """

    def __init__(self, inner: EmbedderClient, max_batch_size: int):
        self._inner = inner
        self._max_batch_size = max_batch_size

    async def create(self, input_data):
        return await self._inner.create(input_data)

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        chunks = [
            input_data_list[i : i + self._max_batch_size]
            for i in range(0, len(input_data_list), self._max_batch_size)
        ]
        results = await semaphore_gather(*[self._inner.create_batch(chunk) for chunk in chunks])
        return [embedding for chunk_result in results for embedding in chunk_result]


class NoopReranker(CrossEncoderClient):
    """Preserves input order.

    Graphiti only invokes the cross encoder for search recipes whose reranker is
    ``cross_encoder``; ingestion uses RRF and never calls it. This keeps the
    pipeline free of a third provider unless cross-encoder search is wanted.
    """

    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        return [(passage, 1.0) for passage in passages]


class Person(BaseModel):
    """A named human being."""

    # Avoid attribute names that are also JSON Schema keywords ('title', 'type',
    # 'description', 'properties', 'items', 'default'). In json_object mode DeepSeek
    # tends to echo the request schema instead of filling it; undeclared echoed keys are
    # discarded downstream, but one colliding with a real field name is indistinguishable
    # from a genuine value and lands in the graph as, for example, title="Person".
    job_title: str | None = Field(None, description='Job title or role')


class Company(BaseModel):
    """A company, institution, or other organization."""

    industry: str | None = Field(None, description='Industry the organization operates in')


class Product(BaseModel):
    """A product, service, or project."""


class WorksAt(BaseModel):
    """A person is employed by an organization."""


class LaunchedBy(BaseModel):
    """A product or project was released by an organization."""


class Invested(BaseModel):
    """One organization invested in another organization."""


ENTITY_TYPES = {'Person': Person, 'Company': Company, 'Product': Product}
EDGE_TYPES = {'WORKS_AT': WorksAt, 'LAUNCHED_BY': LaunchedBy, 'INVESTED': Invested}
EDGE_TYPE_MAP = {
    ('Person', 'Company'): ['WORKS_AT'],
    ('Product', 'Company'): ['LAUNCHED_BY'],
    ('Company', 'Company'): ['INVESTED'],
}

EPISODES = [
    (
        '入职',
        '张伟于 2023 年 3 月加入云启科技，担任后端工程师。云启科技是一家做企业级数据平台的公司。',
        datetime(2023, 3, 1, tzinfo=timezone.utc),
    ),
    (
        '产品发布',
        '云启科技在 2024 年 5 月发布了数据编排产品「河图」，张伟是该产品的核心开发之一。',
        datetime(2024, 5, 20, tzinfo=timezone.utc),
    ),
    (
        '晋升与融资',
        '2025 年 9 月，张伟晋升为云启科技的研发总监。同月，鼎晖资本领投了云启科技的 B 轮融资。',
        datetime(2025, 9, 10, tzinfo=timezone.utc),
    ),
]


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(
            f'Missing required environment variable {name}.\n'
            'See the module docstring or examples/deepseek_neo4j/README.md.'
        )
    return value


def build_graphiti() -> Graphiti:
    deepseek_key = require_env('DEEPSEEK_API_KEY')
    model = os.environ.get('DEEPSEEK_MODEL', 'deepseek-v4-flash')

    raw_client = AsyncOpenAI(api_key=deepseek_key, base_url=DEEPSEEK_BASE_URL)
    thinking = os.environ.get('DEEPSEEK_THINKING', 'disabled')

    llm_client = OpenAIGenericClient(
        config=LLMConfig(
            api_key=deepseek_key,
            base_url=DEEPSEEK_BASE_URL,
            model=model,
            small_model=os.environ.get('DEEPSEEK_SMALL_MODEL', model),
            temperature=0,
        ),
        client=DeepSeekChatClient(raw_client, thinking),
        # DeepSeek's response_format accepts only 'text' or 'json_object' — never
        # 'json_schema'. In this mode Graphiti embeds the schema in the prompt instead.
        structured_output_mode='json_object',
    )

    embedder = ChunkedEmbedder(
        OpenAIEmbedder(
            config=OpenAIEmbedderConfig(
                api_key=require_env('EMBEDDING_API_KEY'),
                base_url=require_env('EMBEDDING_BASE_URL'),
                embedding_model=require_env('EMBEDDING_MODEL'),
                embedding_dim=int(require_env('EMBEDDING_DIM')),
            )
        ),
        max_batch_size=int(os.environ.get('EMBEDDING_MAX_BATCH', '25')),
    )

    if os.environ.get('RERANKER', 'noop') == 'bge':
        from graphiti_core.cross_encoder.bge_reranker_client import BGERerankerClient

        cross_encoder: CrossEncoderClient = BGERerankerClient()
    else:
        cross_encoder = NoopReranker()

    driver = Neo4jDriver(
        uri=os.environ.get('NEO4J_URI', 'bolt://localhost:7687'),
        user=os.environ.get('NEO4J_USER', 'neo4j'),
        password=os.environ.get('NEO4J_PASSWORD', 'testpass'),
    )

    return Graphiti(
        graph_driver=driver,
        llm_client=llm_client,
        embedder=embedder,
        cross_encoder=cross_encoder,
    )


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )

    graphiti = build_graphiti()
    group_id = os.environ.get('GROUP_ID', 'deepseek_demo')

    try:
        await graphiti.build_indices_and_constraints()

        for name, body, reference_time in EPISODES:
            result = await graphiti.add_episode(
                name=name,
                episode_body=body,
                source=EpisodeType.text,
                source_description='DeepSeek demo corpus',
                reference_time=reference_time,
                group_id=group_id,
                entity_types=ENTITY_TYPES,
                edge_types=EDGE_TYPES,
                edge_type_map=EDGE_TYPE_MAP,
            )

            print(f'\n=== episode: {name} ===')
            for node in result.nodes:
                print(f'  node  {node.name}  {sorted(node.labels)}  {node.attributes}')
            for edge in result.edges:
                status = 'EXPIRED' if edge.expired_at else 'live'
                print(
                    f'  edge  [{status}] {edge.name}: {edge.fact}\n'
                    f'        valid_at={edge.valid_at} invalid_at={edge.invalid_at}'
                )

        print('\n=== search: 张伟 ===')
        for edge in await graphiti.search('张伟', group_ids=[group_id]):
            print(f'  {edge.name}: {edge.fact}')

        print('\n=== node search: 云启科技 ===')
        node_results = await graphiti.search_(
            '云启科技', config=NODE_HYBRID_SEARCH_RRF, group_ids=[group_id]
        )
        for node in node_results.nodes:
            print(f'  {node.name}: {node.summary}')
    finally:
        await graphiti.close()


if __name__ == '__main__':
    asyncio.run(main())
