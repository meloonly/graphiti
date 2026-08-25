"""Contract tests for the power-trading policy ontology.

These guard the failure modes that Graphiti swallows silently: an attribute name that
collides with a built-in node field, an edge type referenced from the signature map but
never declared, and a relation the triage table has never heard of.

Run from the repository root with:

    uv run pytest examples/power_policy/test_ontology.py
"""

from ontology import EDGE_TYPE_MAP, EDGE_TYPES, ENTITY_TYPES, sensitivity_of

from graphiti_core.utils.ontology_utils.entity_types_utils import validate_entity_types


def test_entity_types_are_accepted_by_graphiti():
    assert validate_entity_types(ENTITY_TYPES) is True


def test_every_mapped_edge_type_is_declared():
    mapped = {name for names in EDGE_TYPE_MAP.values() for name in names}

    assert mapped - EDGE_TYPES.keys() == set()


def test_unrecognised_relation_still_reaches_the_review_queue():
    assert sensitivity_of('CARBON_QUOTA_ALLOCATION') != 'low'
