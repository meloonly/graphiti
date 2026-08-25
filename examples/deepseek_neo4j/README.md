# DeepSeek + Neo4j

Builds a Graphiti knowledge graph using DeepSeek for extraction and Neo4j for storage.

## Why an extra embedding provider is required

Graphiti needs three model capabilities: chat completions, embeddings, and (optionally)
reranking. DeepSeek's API publishes chat models only — the
[Models & Pricing](https://api-docs.deepseek.com/quick_start/pricing) page lists
`deepseek-v4-flash`, `deepseek-v4-pro`, and `deepseek-v4-flash-vision-exp`, all chat, and the
[API reference](https://api-docs.deepseek.com/api/create-chat-completion) documents no
`/embeddings` route. Embeddings are not optional in Graphiti: entity deduplication searches
candidates by cosine similarity before it ever consults the LLM, and hybrid search ranks on
`fact_embedding`. So the embedder points at a second, OpenAI-compatible endpoint.

Reranking is different — it is only invoked by search recipes whose reranker is
`cross_encoder`. Ingestion uses reciprocal rank fusion and never calls it, so the runner
defaults to a no-op reranker and needs no third provider.

## Two DeepSeek-specific settings

**`structured_output_mode='json_object'`.** DeepSeek's `response_format` accepts only `text`
or `json_object`; it has no `json_schema` mode. In `json_object` mode `OpenAIGenericClient`
embeds the response schema in the prompt instead of relying on constrained decoding, which
also satisfies DeepSeek's requirement that the word "json" appear in the prompt.

**Thinking mode off.** DeepSeek V4 defaults to `thinking: {"type": "enabled"}` at
`reasoning_effort: high`. Graphiti issues five or more structured calls per episode, so
reasoning tokens dominate latency and cost while adding little — the prompts already carry
explicit extraction rules. The runner disables it; set `DEEPSEEK_THINKING=enabled` to compare.

## Setup

Install dependencies from the repository root:

```bash
uv sync --extra dev
```

Start Neo4j 5.26+ and set an initial password. With Docker:

```bash
docker run -d --name neo4j --network host \
  -e NEO4J_AUTH=neo4j/testpass \
  neo4j:5.26-community
```

Or install the package directly (no Docker, requires Java 17 or 21):

```bash
curl -fsSL https://debian.neo4j.com/neotechnology.gpg.key \
  | sudo gpg --dearmor -o /usr/share/keyrings/neo4j.gpg
echo "deb [signed-by=/usr/share/keyrings/neo4j.gpg] https://debian.neo4j.com stable 5" \
  | sudo tee /etc/apt/sources.list.d/neo4j.list
sudo apt-get update && sudo apt-get install -y neo4j
sudo neo4j-admin dbms set-initial-password testpass
sudo neo4j start
```

APOC is not required; `graphiti_core` calls no `apoc.*` procedures.

## Configuration

```bash
export DEEPSEEK_API_KEY=sk-...

# Any OpenAI-compatible /embeddings endpoint. EMBEDDING_DIM must match the
# model's output width — Graphiti pads its zero-vector fallback to this size.
# The example below is Alibaba Cloud Model Studio (Bailian).
export EMBEDDING_API_KEY=sk-...
export EMBEDDING_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export EMBEDDING_MODEL=text-embedding-v2
export EMBEDDING_DIM=1536

export NEO4J_URI=bolt://localhost:7687
export NEO4J_USER=neo4j
export NEO4J_PASSWORD=testpass
```

Confirm the model name and dimension against your provider's own documentation before
running; both vary between providers and change over time. Note that Graphiti never sends
a `dimensions` parameter — it truncates whatever the endpoint returns down to
`EMBEDDING_DIM` — so the cleanest setup is one where the model's native width already
equals `EMBEDDING_DIM`.

`EMBEDDING_MAX_BATCH` (default 25) caps rows per embeddings request. Graphiti embeds every
entity and every fact of an episode in one call, and an episode can produce dozens, so a
provider row cap would otherwise surface as a mid-ingestion failure. Bailian's
`text-embedding-v2` allows 25 rows and `text-embedding-v4` only 10; lower this to match
whichever model you use.

Also optional: `DEEPSEEK_MODEL` (default `deepseek-v4-flash`), `DEEPSEEK_SMALL_MODEL`,
`DEEPSEEK_THINKING`, `GROUP_ID`, and `RERANKER=bge` to enable the local
`BAAI/bge-reranker-v2-m3` cross encoder (needs `uv sync --extra sentence-transformers`
and downloads roughly 2 GB on first use).

## Run

```bash
GRAPHITI_TELEMETRY_ENABLED=false uv run python examples/deepseek_neo4j/deepseek_neo4j_runner.py
```

The runner ingests three Chinese episodes describing a hire, a product launch, and a
promotion plus a funding round, prints the entities and facts extracted from each, then runs
an edge search and a node search. Inspect the resulting graph directly with:

```bash
cypher-shell -a bolt://localhost:7687 -u neo4j -p testpass \
  "MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity)
   RETURN n.name, e.name, m.name, e.valid_at, e.invalid_at;"
```

## Two behaviours worth knowing about

**Schema echo.** In `json_object` mode nothing forces the model to follow the schema, and
DeepSeek frequently returns the schema itself — `{"properties": {...}, "title": "Person",
"type": "object"}` — instead of values for it. `cap_string_attributes` discards keys the
model does not declare, so this normally yields empty attributes rather than a failure. The
residual risk is an attribute whose name collides with a JSON Schema keyword: it is
indistinguishable from a real value and will be stored. Name attributes accordingly, as
`Person.job_title` here does.

**Dated facts do not trigger invalidation.** The promotion in episode three does not expire
the hire from episode one. That is not a DeepSeek defect — `dedupe_edges.resolve_edge`
teaches by example that two dated events on different days are neither duplicates nor
contradictions, and both facts here carry explicit dates. Rephrased as states
(`张伟在云启科技担任后端工程师` → `张伟在云启科技担任研发总监`) the same model flags the
contradiction reliably. Measured across four variants, the deciding factor was event-vs-state
phrasing, identically in Chinese and English, and unaffected by thinking mode:

| | 事件型（带日期） | 状态型（无日期） |
| --- | --- | --- |
| 中文 | 未检测到 | 检测到矛盾 |
| 英文 | 未检测到 | 检测到矛盾 |

Worth keeping in mind when designing prompts or corpora that rely on temporal invalidation.

**Token usage is not tracked.** `OpenAIGenericClient` does not populate `token_tracker`;
only the dedicated `OpenAIClient` path does. Read consumption from the provider console.
