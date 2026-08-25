"""Ontology for electricity-trading policy documents.

Graphiti reads the class docstring as the type description it shows the extraction
LLM, and each ``Field`` description as the hint for that attribute -- so the prose
below is functional, not decorative. Attribute names may not collide with the
built-in fields of ``EntityNode`` (``uuid``, ``name``, ``group_id``, ``labels``,
``created_at``, ``name_embedding``, ``summary``, ``attributes``).

Numeric thresholds are typed as ``str`` on purpose: circulars express them as
"±3%", "0.05 元/千瓦时" or "不低于 90%", and forcing a float makes the extraction
call fail on exactly the clauses that matter most.
"""

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------------------
# Entity types
# --------------------------------------------------------------------------------------


class PolicyDocument(BaseModel):
    """一份电力交易政策文件，例如国家能源局或电力交易中心发布的通知、规则、实施细则。"""

    document_number: str | None = Field(
        default=None, description='发文文号，例如 "发改能源〔2026〕123号"'
    )
    issuing_body: str | None = Field(default=None, description='发文机构名称')
    published_on: str | None = Field(default=None, description='发布日期，ISO 格式 YYYY-MM-DD')
    effective_from: str | None = Field(default=None, description='施行日期，ISO 格式 YYYY-MM-DD')
    document_level: str | None = Field(
        default=None, description='效力层级：国家级 / 区域级 / 省级 / 交易中心业务规则'
    )


class TradingRule(BaseModel):
    """一条可执行的交易规则细则，例如申报方式、成交出清、结算周期、价格上下限。"""

    rule_category: str | None = Field(
        default=None, description='规则类别：申报 / 出清 / 结算 / 价格机制 / 准入 / 信息披露'
    )
    threshold_text: str | None = Field(
        default=None, description='规则中的数量约束原文，例如 "±3%"、"0.05 元/千瓦时"'
    )


class PenaltyRule(BaseModel):
    """偏差考核、违约责任或信用惩戒条款。"""

    trigger_condition: str | None = Field(default=None, description='触发考核或违约的条件')
    penalty_basis: str | None = Field(default=None, description='考核费用或违约金的计算口径')


class MarketSegment(BaseModel):
    """电力市场的交易板块，例如中长期交易、现货市场、辅助服务市场、绿电交易。"""

    time_scale: str | None = Field(
        default=None, description='时间尺度：年度 / 月度 / 多日 / 日前 / 日内 / 实时'
    )


class MarketParticipant(BaseModel):
    """市场主体类别，例如发电企业、售电公司、批发用户、储能或虚拟电厂。"""

    participant_type: str | None = Field(
        default=None, description='主体类型：发电侧 / 售电侧 / 用户侧 / 新型主体'
    )
    qualification: str | None = Field(default=None, description='准入或注册资质要求')


class Organization(BaseModel):
    """政策的发布或执行机构，例如能源主管部门、电力交易中心、电力调度机构。"""

    org_type: str | None = Field(
        default=None, description='机构类型：主管部门 / 监管机构 / 交易中心 / 调度机构'
    )
    jurisdiction: str | None = Field(default=None, description='管辖范围，例如全国、南方区域、某省')


ENTITY_TYPES: dict[str, type[BaseModel]] = {
    'PolicyDocument': PolicyDocument,
    'TradingRule': TradingRule,
    'PenaltyRule': PenaltyRule,
    'MarketSegment': MarketSegment,
    'MarketParticipant': MarketParticipant,
    'Organization': Organization,
}


# --------------------------------------------------------------------------------------
# Edge (fact) types
# --------------------------------------------------------------------------------------


class IssuedBy(BaseModel):
    """政策文件由某机构发布。"""


class Supersedes(BaseModel):
    """新政策文件替代、修订或废止此前的文件。"""

    supersession_scope: str | None = Field(
        default=None, description='替代范围：全文废止 / 部分条款修订'
    )


class Stipulates(BaseModel):
    """政策文件规定了某条细则。"""

    clause_number: str | None = Field(default=None, description='条款编号，例如 "第十二条"')


class AppliesTo(BaseModel):
    """某条细则适用于特定的市场板块或市场主体。"""

    scope_note: str | None = Field(default=None, description='适用范围的限定说明或例外情形')


class SetsThreshold(BaseModel):
    """某条细则为一项指标设定了数量阈值。"""

    threshold_text: str | None = Field(default=None, description='阈值原文，例如 "±3%"')
    direction: str | None = Field(default=None, description='约束方向：上限 / 下限 / 区间')


class Penalizes(BaseModel):
    """考核条款对某类市场主体施加的责任。"""

    penalty_basis: str | None = Field(default=None, description='考核或赔偿的计算口径')


EDGE_TYPES: dict[str, type[BaseModel]] = {
    'ISSUED_BY': IssuedBy,
    'SUPERSEDES': Supersedes,
    'STIPULATES': Stipulates,
    'APPLIES_TO': AppliesTo,
    'SETS_THRESHOLD': SetsThreshold,
    'PENALIZES': Penalizes,
}

# Graphiti matches a signature against the Cartesian product of the two endpoints'
# labels, and every entity also carries the 'Entity' label -- so the last entry acts
# as the fallback for pairs the extractor typed in an unexpected way.
EDGE_TYPE_MAP: dict[tuple[str, str], list[str]] = {
    ('PolicyDocument', 'Organization'): ['ISSUED_BY'],
    ('PolicyDocument', 'PolicyDocument'): ['SUPERSEDES'],
    ('PolicyDocument', 'TradingRule'): ['STIPULATES'],
    ('PolicyDocument', 'PenaltyRule'): ['STIPULATES'],
    ('TradingRule', 'MarketSegment'): ['APPLIES_TO', 'SETS_THRESHOLD'],
    ('TradingRule', 'MarketParticipant'): ['APPLIES_TO', 'SETS_THRESHOLD'],
    ('PenaltyRule', 'MarketSegment'): ['APPLIES_TO'],
    ('PenaltyRule', 'MarketParticipant'): ['PENALIZES', 'APPLIES_TO'],
    ('Entity', 'Entity'): ['APPLIES_TO', 'SETS_THRESHOLD', 'STIPULATES'],
}


# Extra guidance appended to the extraction prompts. Without it the LLM tends to
# date every fact with the ingestion time rather than the circular's effective date.
EXTRACTION_INSTRUCTIONS = """
这是中国电力市场的政策文件。抽取时请遵守：
1. 只抽取文件正文明确写出的内容，不要根据常识补全或推断未写明的细则。
2. 每条规则尽量拆分为一条独立事实，并保留原文中的数值、单位和百分号。
3. 事实的 valid_at 使用文件写明的施行日期；若正文只给出发布日期，则使用发布日期。
4. 当文件写明"自X日起废止/停止执行"某条旧规定时，为该旧事实设置 invalid_at。
5. 保留文号、条款编号等可追溯信息。
"""


# --------------------------------------------------------------------------------------
# Change triage
# --------------------------------------------------------------------------------------

# Which relation types deserve a trader's attention first. This is a triage heuristic
# for ordering a review queue, not a compliance judgement -- tune it to your desk.
CHANGE_SENSITIVITY: dict[str, str] = {
    'SETS_THRESHOLD': 'high',
    'PENALIZES': 'high',
    'SUPERSEDES': 'high',
    'STIPULATES': 'medium',
    'APPLIES_TO': 'medium',
    'ISSUED_BY': 'low',
}

DEFAULT_SENSITIVITY = 'medium'


def sensitivity_of(relation: str) -> str:
    """Triage level for a changed relation type, defaulting to review-worthy."""
    return CHANGE_SENSITIVITY.get(relation, DEFAULT_SENSITIVITY)
