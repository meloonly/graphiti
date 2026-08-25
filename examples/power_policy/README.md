# 电力交易政策文件的时序知识图谱

用 Graphiti 跟踪频繁更新的电力交易政策：分辨每份文件的发布时间、自动识别哪些细则被改动、
还原任意历史时点的有效规则，并把这些结论交给智能体做影响与风险分析。

> `policies/` 下的三份政策文本全部是为演示编造的**虚构样例**，文号、机构、数值均不真实，
> 不要用于任何实际业务判断。

---

## 一、和你现在的静态 Neo4j 差在哪

假设你现在的图谱里有一条边：

```cypher
(:规则 {名称: "偏差考核带宽"})-[:适用于]->(:市场 {名称: "中长期交易"})
```

新文件把带宽从 ±2% 改成 ±3%，静态图谱只有两个选择：改写这条边（历史消失了，没法回答
"去年 3 月这条规则是什么"），或者再插一条边（两条并存，检索时分不清哪条现行有效）。

Graphiti 的做法是给每条**事实**（图里的 `RELATES_TO` 边）挂两组互相独立的时间：

| 字段 | 含义 | 时间维度 |
| --- | --- | --- |
| `valid_at` | 这条规则从什么时候开始生效 | 事件时间（政策世界） |
| `invalid_at` | 这条规则什么时候不再有效，`null` 表示仍然现行 | 事件时间 |
| `created_at` | 这条事实什么时候写进图里 | 入库时间（系统世界） |
| `expired_at` | 图谱什么时候判定它被推翻 | 入库时间 |

新文件入库时，Graphiti 会检索出可能冲突的旧事实，交给 LLM 判断是"重复"还是"矛盾"；
判定为矛盾且旧事实生效更早时，把旧边**原地更新**为 `invalid_at = 新事实的 valid_at`、
`expired_at = 当前时刻`，而不是删除它（见 `graphiti_core/utils/maintenance/edge_operations.py`
的 `resolve_edge_contradictions`）。

这就是"分辨两份政策什么时候发布、里面哪些细则变了"的全部机制来源：
**旧条款没有被覆盖掉，它带着失效时间戳留在图里，成为变更记录的"变更前"一侧。**

两组时间分开还有个实际好处：政策 3 月 20 日发布、你 4 月 2 日才补录，
`valid_at=3月20日` 而 `created_at=4月2日`，追责和复盘时这两个日期都需要。

---

## 二、你的场景怎么映射

| 你的问题 | Graphiti 里的答案 | 本目录里的实现 |
| --- | --- | --- |
| 两份政策分别什么时候发布 | `EpisodicNode.valid_at`（发布日）与 `created_at`（入库日） | `policy_tools.policy_timeline` |
| 哪些细则发生了变更 | 在时间窗内把事实分成新增/修订/废止，并把"旧条款失效 + 新条款生效"配成一对 | `policy_diff.diff_policy_facts` |
| 去年某天到底按哪条执行 | 过滤 `valid_at <= T < invalid_at` | `policy_diff.facts_in_force_at` |
| 检索时别把废止条款混进来 | `SearchFilters(invalid_at=[[DateFilter(is_null)]])` | `policy_tools.search_current_rules` |
| 变更对交易有什么影响和风险 | 用确定性算法算出变更清单，只把清单喂给 LLM 做分析 | `policy_tools.assess_impact` |

### 文件结构

```
examples/power_policy/
├── ontology.py               政策领域的实体类型、关系类型与抽取指令
├── policy_diff.py            纯函数：图谱事实的变更比对、时点快照、变更简报（无 IO）
├── policy_tools.py           智能体可直接调用的图谱操作
├── pdf_loader.py             PDF 取文、发布日期识别、按条切分、两版条款级比对
├── compare_revisions.py      命令行：对照同一规则的两个 PDF 版本
├── runner.py                 端到端演示
├── policies/                 三份虚构政策文本 + 清单
├── test_policy_diff.py       17 条单元测试
├── test_pdf_loader.py        21 条单元测试
├── test_ontology.py          3 条本体契约测试
└── test_policy_tools_int.py  4 条集成测试（内嵌 FalkorDB，无需外部服务）
```

## 先做条款级比对，再决定要不要进图谱

如果两份 PDF 是**同一部规则的两个版本**，它们共用一套条款编号，那么"哪些细则变了"可以
纯靠文本算出来——不需要 LLM，不花钱，秒出，而且结果是精确的：

```bash
uv pip install -r examples/power_policy/requirements.txt
uv run python compare_revisions.py 旧版.pdf 新版.pdf --out changes.md
```

拿《山东电力市场规则（试行）》征求意见稿（2026年3月）与 4 月修订版实测，两份各 360 余页、
20 万字，输出为：**778 → 783 条，新增 8、删除 3、修改 88、未变 687**。

这一步有三个作用：

1. **它本身就回答了"哪些细则变了"**，对同一规则的版本迭代来说比 LLM 抽取更准也更便宜。
2. **它是校验 LLM 抽取质量的标准答案**。图谱建好后，拿 Graphiti 报出的变更和这份清单对，
   就能量化抽取的漏报率。
3. **它能把入图的量削掉九成**。全量 800 段进 Graphiti 要跑几千次 LLM 调用；只把变化的
   99 条喂进去，成本降一个数量级。

它做不到的事情同样明确：**条款跨章迁移并重新编号时，只能报成"一删一增"**。实测中
14.1.16~18 三条绿电结算条款被删、14.9.2~3 新增，其中 14.1.18 与 14.9.3 原文一字未改
（纯平移），14.1.17 与 14.9.2 则是迁移加扩充。识别这种对应关系、以及判断"这对我的绿电
合约意味着什么"，才是图谱和 LLM 该干的活。

### PDF 解析的几个实测坑

`pdf_loader.py` 里的处理都是拿真实文件试出来的，换你自己的文件时留意这几处：

- **条款编号格式不止一种。** 《山东电力市场规则》用的是 `第1.1 条`（章.序 + 阿拉伯数字），
  不是 `第一条`。正则两种都认，但你的文件若用 `一、`/`（一）` 编号需要再加。
- **页码会混进正文。** pypdf 会把页脚 `—2—` 当成正文行插在句子中间，不清理会被当条款内容
  喂给抽取。
- **发布日期常常只到月份。** 这两份文件封面只写 `2026 年3 月`。日期只取封面区域，取不到
  就返回 `None` 而不是猜——正文里到处是被引用文件的日期，猜错会毁掉整条时间轴。
- **扫描件直接报错。** 每页平均不足 40 字符就抛 `ScannedPdfError`，提示先做 OCR，
  而不是静默灌一堆空 episode 进图。

---

## 三、怎么试：三步走

### 第 1 步（半小时）：跑通这个示例，看清数据形态

```bash
cd examples/power_policy
cp .env.example .env      # 填 Neo4j 连接和模型密钥
uv run python runner.py --reset
```

脚本会依次输出：政策发布时间线 → 两个窗口的条款变更 → 三个历史时点的规则快照 →
只检索现行条款 → LLM 出具的影响与风险分析。

**关键：`--reset` 只清空 `--group-id` 指定的命名空间**，默认是 `power_policy_demo`。

跑完到 Neo4j Browser 里看一眼实际长什么样：

```cypher
// 被推翻的条款：invalid_at 不为空
MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity)
WHERE e.group_id = 'power_policy_demo' AND e.invalid_at IS NOT NULL
RETURN n.name, e.name, e.fact, e.valid_at, e.invalid_at, e.expired_at
ORDER BY e.invalid_at;

// 某个时点的有效条款
MATCH (n:Entity)-[e:RELATES_TO]->(m:Entity)
WHERE e.group_id = 'power_policy_demo'
  AND (e.valid_at IS NULL OR e.valid_at <= datetime('2025-09-01T00:00:00Z'))
  AND (e.invalid_at IS NULL OR e.invalid_at > datetime('2025-09-01T00:00:00Z'))
RETURN e.name, e.fact;
```

### 第 2 步（几天量级的工程量）：换成你的真实政策，调本体

1. 把你的政策文件放进 `policies/`，在 `manifest.json` 里写清 `published_on`。
   **发布日期必须准确**，它决定了整条时间轴，错了后面全错。
2. 按发布时间**从旧到新**顺序入库。顺序反了，新文件先进图，旧文件后进，
   矛盾判定会失效——`resolve_edge_contradictions` 只在"旧事实生效更早"时才标记失效。
3. 改 `ontology.py`：实体类型的**类 docstring 就是给抽取模型看的类型说明**，
   字段的 `description` 就是属性提取的提示词，这两处写得越贴近你的业务口径，抽取越准。
4. 先只上 3~5 份文件，人工核对抽出来的事实对不对，再扩量。

调本体时有三个坑，本目录的 `test_ontology.py` 专门盯着它们：

- 自定义属性名不能和 `EntityNode` 的内置字段撞名（`uuid`/`name`/`group_id`/`labels`/
  `created_at`/`name_embedding`/`summary`/`attributes`），撞了会在入库时抛
  `EntityTypeValidationError`。
- `EDGE_TYPE_MAP` 里写了但 `EDGE_TYPES` 里没声明的关系名会被**静默忽略**
  （`edge_operations.py` 里 `type_model is None` 直接 `continue`），不会报错。
- 数值阈值字段用 `str` 而不是 `float`：政策原文写的是 "±3%"、"0.05 元/千瓦时"、
  "不低于 90%"，用 `float` 会让最关键的那些条款抽取失败。

### 第 3 步：接入智能体

见下面第五节。

---

## 四、和你已有的静态 Neo4j 怎么共处

这是最需要小心的部分。Graphiti 使用一组**通用的、没有命名空间前缀的**标签和关系类型：

- 节点标签：`Entity`、`Episodic`、`Community`、`Saga`
- 关系类型：`RELATES_TO`、`MENTIONS`、`HAS_MEMBER`、`HAS_EPISODE`、`NEXT_EPISODE`

如果你现有的图谱里已经用了 `:Entity` 或 `RELATES_TO`，Graphiti 的查询会直接扫到你的数据。
另外有两个破坏性操作要格外注意：

| 操作 | 实际行为 |
| --- | --- |
| `clear_data(driver)` 不传 `group_ids` | `MATCH (n) DETACH DELETE n`，**清空整个库** |
| `build_indices_and_constraints(delete_existing=True)` | `CALL db.indexes() YIELD name DROP INDEX name`，**删掉库里所有索引**，不只是它自己建的 |

**建议：给 Graphiti 单独开一个 Neo4j database。**

```python
from graphiti_core import Graphiti
from graphiti_core.driver.neo4j_driver import Neo4jDriver

driver = Neo4jDriver(uri, user, password, database='policy_graph')
graphiti = Graphiti(graph_driver=driver)
```

Neo4j Community Edition 只支持一个数据库，这种情况下退而求其次：所有读写都严格带
`group_id`，并且**永远不要**调用不带 `group_ids` 的 `clear_data`。

### 关于 `group_id` 的一个反直觉细节

`add_episode` 里有这么一段：

```python
if group_id != self.driver._database:
    self.driver = self.driver.clone(database=group_id)
```

看起来像是"传 group_id 就会切数据库"，但基类 `GraphDriver.clone()` 直接 `return self`，
而 `Neo4jDriver` **没有重写它**。所以对 Neo4j 来说，`group_id` 始终只是节点和边上的一个
属性（逻辑分区），不会切库。FalkorDB 才真的按 `group_id` 切图。

实践上按业务维度切分即可，比如 `policy_guangdong_spot`、`policy_national_midterm`，
检索时用 `group_ids=[...]` 限定范围。

### 存量政策要不要迁移

不建议把已有静态图谱的节点直接搬过来——Graphiti 的事实是从文本中抽取并携带时间戳的，
手工搬过来的边没有 `valid_at`，等于放弃了时序能力。更实际的做法是**把历史政策原文按发布
顺序重新灌一遍**，让 Graphiti 自己建立时间轴；老图谱作为独立的一套继续服务现有查询，
两边通过文号或规则名做关联。

---

## 五、和智能体联动

三种接法，按集成成本从低到高：

### 方案 A：MCP 服务（Cursor / Claude Desktop 直接可用）

仓库自带的 `mcp_server/` 可以直接指向你的 Neo4j：

```bash
cd mcp_server
export NEO4J_URI="bolt://localhost:7687"
export NEO4J_USER="neo4j"
export NEO4J_PASSWORD="your_password"
export GRAPHITI_GROUP_ID="policy_guangdong"
uv run main.py --database-provider neo4j --transport http
```

客户端配置：

```json
{
  "mcpServers": {
    "policy-graph": { "url": "http://localhost:8000/mcp/" }
  }
}
```

对政策场景最有用的是 `search_memory_facts`，它直接支持时间过滤参数
`valid_at_after` / `valid_at_before` / `invalid_at_after` / `invalid_at_before`，
智能体可以自己问"2025 年下半年生效的规则有哪些"。其他常用工具：`add_memory`（入库）、
`search_nodes`（按实体类型检索）、`get_episodes`（看文件时间线）、
`get_episode_entities`（溯源：这条结论出自哪份文件）。

自定义本体也能在 `mcp_server/config/config.yaml` 的 `graphiti.entity_types` /
`edge_types` / `edge_type_map` 里配置，不用改代码。

### 方案 B：REST 服务

`server/` 提供 FastAPI 接口（`POST /messages` 入库、`POST /search` 检索、
`GET /episodes/{group_id}` 时间线）。注意它的 `SearchQuery` DTO 目前**不透传时间过滤参数**，
需要按时点/时间窗查询的话得自己扩一个端点。

### 方案 C：直接把本目录的函数注册成 Agent 工具（推荐）

`policy_tools.py` 里的函数就是按工具签名写的，套上你的 Agent 框架即可：

```python
tools = [
    policy_timeline,       # 有哪些文件，什么时候发布的
    policy_changes,        # 两个日期之间哪些条款变了
    rules_in_force,        # 某个时点的有效规则
    search_current_rules,  # 只检索现行有效条款
    assess_impact,         # 影响与风险分析
]
```

**为什么推荐这条：变更清单是用确定性算法从图里算出来的，只有最后的影响分析交给 LLM，
而且分析时只给它看这份清单。** 模型没有机会凭记忆编造政策条文，每条结论都能回溯到
具体的事实边和它的来源文件。纯靠 RAG 把政策原文塞进上下文让模型自己比对，
在条款多、版本多的时候很容易漏和串。

---

## 六、生产化之前需要知道的

**长文档要自己切。** Graphiti 有基于实体密度的自动分块
（`CHUNK_TOKEN_SIZE` / `CHUNK_MIN_TOKENS` / `CHUNK_DENSITY_THRESHOLD`），但散文类文本
默认判定为低密度、不切分，以免丢上下文。几万字的政策全文建议你自己按章节拆成多个 episode，
**共用同一个 `reference_time`**，并用 `previous_episode_uuids` 串起来。

**抽取质量决定一切。** Graphiti 依赖结构化输出，OpenAI 和 Gemini 系列最稳。
国产模型走 OpenAI 兼容网关：

```python
from graphiti_core.llm_client import LLMConfig, OpenAIGenericClient

client = OpenAIGenericClient(
    config=LLMConfig(api_key='...', base_url='https://api.deepseek.com/v1', model='deepseek-chat'),
    structured_output_mode='json_object',   # 网关不支持 json_schema 时用这个
)
```

默认的 `OpenAIRerankerClient` 依赖 logprobs，很多兼容网关不支持，会在检索重排时报错。
换成本地重排：`BGERerankerClient`（需要 `graphiti-core[sentence-transformers]`），
或者只用不走 cross-encoder 的检索配方（`EDGE_HYBRID_SEARCH_RRF`，也就是 `graphiti.search()`
的默认行为）。

**成本与限流。** 每份文件的入库会触发多轮 LLM 调用（实体抽取 → 去重 → 关系抽取 →
矛盾判定 → 属性提取）。用 `SEMAPHORE_LIMIT` 控制并发，用 `small_model` 承接轻量调用。

**入库要串行。** 同一命名空间内的 episode 必须依次 `await`，并发写会让去重和矛盾判定
读到不一致的中间状态。MCP 服务内部就是按 `group_id` 排队处理的。

**LLM 判错怎么办。** 矛盾判定是模型做的，会有误判：该失效的没失效，或者把两条本来
并行有效的规则误判成矛盾。上线前务必人工抽检 `invalid_at IS NOT NULL` 的那批边
（用上面第 1 步的 Cypher）。发现错判可以直接改：

```python
edge = await EntityEdge.get_by_uuid(driver, uuid)
edge.invalid_at = None
edge.expired_at = None
await edge.save(driver)
```

---

## 七、跑测试

```bash
# 纯逻辑，秒级，不需要数据库和模型
uv run pytest examples/power_policy/ -m "not integration"

# 图谱读写链路，用内嵌 FalkorDB，不需要 Docker
uv sync --extra dev --extra falkordblite
uv run pytest examples/power_policy/test_policy_tools_int.py
```
