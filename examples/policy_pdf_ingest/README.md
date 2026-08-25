# 中文政策 PDF 摄取

把逐条编号的中文法规 PDF 建成 Graphiti 知识图谱。基于
《山东电力市场规则（试行）》（2026年4月修订版）开发并验证 —— 365 页、205,201 字符、792 条条文。

模型接线复用 `../deepseek_neo4j/`（DeepSeek 出抽取，百炼出向量，Neo4j 存图），
所需的 `DEEPSEEK_*`、`EMBEDDING_*`、`NEO4J_*` 环境变量见该目录的 README。

## 分块策略

中文法规带逐条编号，条文本身就是天然的语义单元，因此 `chunker.py` 按条切分再打包成
episode，而不是按页或按固定字数硬切。

有两个坑值得记下来。一是**编号层级并不统一**：正文多数是 `第3.1.24 条`（章.节.条），
但靠后的章节改用 `第20.1 条`（章.条）。只匹配三级形式会让后面 5 个章节全部被吸进最后一条，
表现为一个 17,968 字的畸形 episode，很难察觉。二是**页码行会插进句子中间** ——
`—34—` 这类页眉页脚必须先剔除，否则会切断正文语义。

处理完是 146 个 episode，中位数 1,451 字，最长 3,052 字，无异常长块。

## 本体

`ingest.py` 定义五类实体和五类关系。类型名必须是 ASCII —— Graphiti 会把它们当作 Neo4j 标签，
中文名过不了校验；中文表述放在 docstring 里，那才是真正喂给模型的内容。

| 实体类型 | 含义 |
| --- | --- |
| `MarketParticipant` | 经营主体：发电企业、售电公司、电力用户、电网企业、储能、虚拟电厂 |
| `Institution` | 机构：交易机构、调度机构、市场管理委员会、监管办、发改委、能源局 |
| `TradingProduct` | 交易品种：中长期、现货、辅助服务、容量补偿、绿电 |
| `Mechanism` | 机制：价格、结算、注册、停牌复牌、信息披露、偏差考核 |
| `Instrument` | 文书：购售电合同、并网调度协议、履约保函 |

关系为 `PARTICIPATES_IN`、`REGULATES`、`BOUND_BY`、`SIGNS`、`APPLIES_TO`，并通过
`EDGE_TYPE_MAP` 约束首尾实体类型。

## 运行

```bash
uv run python examples/policy_pdf_ingest/chunker.py rule.pdf          # 先看分块结果
uv run python examples/policy_pdf_ingest/ingest.py --pdf rule.pdf --limit 5   # 小规模试跑
uv run python examples/policy_pdf_ingest/ingest.py --pdf rule.pdf --limit 999 # 全量
```

## 实测数据

用 `deepseek-v4-flash` + `text-embedding-v2` 跑山东规则，每个 episode 约 42 次 LLM 调用、
73K 输入 token、6K 输出 token，耗时 30–50 秒。外推到全部 146 个 episode：约 105 分钟、
6,100 次调用、1,070 万输入 token、87 万输出 token，非高峰时段约 $2.6，高峰约 $5.2。

前 7 个 episode 产出 91 个唯一节点、136 条边。实体分类基本准确，
`Mechanism` 24 个、`TradingProduct` 16 个、`MarketParticipant` 16 个、`Institution` 10 个、
`Instrument` 10 个。

## 已知的质量限制

**同一 episode 内的别名不会合并。** Graphiti 的实体去重是在*已有图节点*中做向量检索找候选，
所以同时首次出现的两个别名互相都不是候选，会各自建节点。`EXTRACTION_INSTRUCTIONS` 里的
别名归一规则就是为此而加 —— 实测把 `山东能源监管办`/`国家能源局山东监管办公室` 等四组分裂
消除，实体数从 53 降到 49。文档里出现新的简称时需要补进这条规则。

**关系类型签名只是建议。** `EDGE_TYPE_MAP` 会注入 prompt，但模型不匹配签名时不会被拒绝 ——
代码只是跳过该边的结构化属性抽取。实跑中 `BOUND_BY` 被当成了万能兜底
（「有权获得输配电服务」也归进去），`REGULATES` 也出现过经营主体作首实体的情况。
需要严格约束的话得在摄取后自行校验。

**实体类型跨 episode 可能漂移。** 同一实体在不同 episode 可能被分到不同类型，
例如「山东电力市场规则（试行）」在一处是 `Entity`、另一处是 `TradingProduct`。
去重会把节点合并，但标签取决于先到者。
