"""StrictModel forgives harmless slips but still rejects real schema violations."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from neeldesk.agents.schemas import (
    AgentAsk,
    AnalystReport,
    DynAnalystReport,
    EvidenceItem,
    Trigger,
)

BASE = {"role": "technical", "summary": "s", "pre_vote": "SHORT", "confidence": 0.6}


def test_empty_stray_key_is_dropped() -> None:
    report = AnalystReport.model_validate({**BASE, "asks": [], "teammate_note": ""})
    assert report.pre_vote == "SHORT"


def test_non_empty_stray_key_still_fails() -> None:
    with pytest.raises(ValidationError):
        AnalystReport.model_validate({**BASE, "asks": [{"to": "orderflow", "task": "x"}]})
    with pytest.raises(ValidationError):
        AnalystReport.model_validate({**BASE, "properties": {"a": 1}})


def test_overlong_lists_and_strings_are_cut() -> None:
    report = AnalystReport.model_validate(
        {**BASE, "cited_fields": [f"f{i}" for i in range(24)], "key_levels": ["1"] * 15,
         "data_quality_concern": "x" * 900}
    )
    assert len(report.cited_fields) == 20
    assert len(report.key_levels) == 12
    assert len(report.data_quality_concern) == 500


def test_nested_ask_why_is_cut() -> None:
    report = DynAnalystReport.model_validate(
        {**BASE, "asks": [{"to": "derivatives", "task": "t", "why": "y" * 500}]}
    )
    assert len(report.asks[0].why) == 300
    assert AgentAsk.model_validate({"to": "news", "task": "t"}).why == ""


def test_numbers_become_text_for_string_fields() -> None:
    item = EvidenceItem.model_validate({"field": "atr", "value": 0.00088, "note": ""})
    assert item.value == "0.00088"
    assert EvidenceItem.model_validate({"field": "f", "value": False}).value == "False"


def test_wrong_enum_and_missing_field_still_fail() -> None:
    with pytest.raises(ValidationError):
        AnalystReport.model_validate({**BASE, "pre_vote": "MAYBE"})
    with pytest.raises(ValidationError):
        AnalystReport.model_validate({"role": "technical", "summary": "s"})


def test_blank_market_trigger_price_becomes_zero() -> None:
    trig = Trigger.model_validate({"type": "MARKET", "timeframe": "15m", "price": ""})
    assert trig.price == Decimal(0)
    with pytest.raises(ValidationError):
        Trigger.model_validate({"type": "LIMIT", "timeframe": "15m", "price": ""})


def test_suffixed_decoration_of_a_given_or_optional_field_is_dropped() -> None:
    ask = AgentAsk.model_validate({"to": "news", "task": "t", "why": "w", "why1": "also w"})
    assert ask.why == "w"
    # `why` is optional, so a stray `why1` alone is harmless too.
    assert AgentAsk.model_validate({"to": "news", "task": "t", "why1": "x"}).why == ""
    report = AnalystReport.model_validate(
        {**BASE, "data_quality_concern": "d", "data_quality_concern_sources": ["a"]}
    )
    assert report.data_quality_concern == "d"


def test_suffixed_key_cannot_stand_in_for_a_missing_required_field() -> None:
    with pytest.raises(ValidationError):
        AgentAsk.model_validate({"to": "news", "tasks": "t"})
    with pytest.raises(ValidationError):
        AnalystReport.model_validate({"role": "technical", "summary_text": "s",
                                      "pre_vote": "SHORT", "confidence": 0.5})
