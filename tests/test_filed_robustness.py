"""A well-formed reading with an unexpected but recoverable shape keeps its findings."""
from decimal import Decimal

from nightsuper.filed_mail import TextSum, check_amounts
from test_filed_mail import ROLE, deliver, filed_reading, mail


def test_a_stated_figure_in_place_of_a_total_position_is_mapped_back():
    # A utility statement written for this test: two charges and a stated total.
    amounts = {1: ("item", "$", Decimal("31.50"), "Visible text, line 2"),
               2: ("item", "$", Decimal("12.25"), "Visible text, line 3"),
               3: ("total", "$", Decimal("45.75"), "Visible text, line 4")}
    group = TextSum.model_validate({"total": 45.75, "addends": [1, 2]})
    calculations, uncertain, normalized, _ = check_amounts(amounts, [group], {}, set())
    assert normalized == 1 and not uncertain
    stated, computed, *_ = calculations[0]
    assert stated == Decimal("45.75") and computed == Decimal("43.75")


def test_an_unmatched_figure_stays_uncertain():
    amounts = {1: ("item", "$", Decimal("31.50"), "a"), 2: ("total", "$", Decimal("31.50"), "b")}
    group = TextSum.model_validate({"total": 99.5, "addends": [1]})
    calculations, uncertain, _, _ = check_amounts(amounts, [group], {}, set())
    assert uncertain and not calculations


async def test_malformed_filed_reading_is_sampled_again_once(tmp_path):
    body = "The allotment society meets on Thursday to plan the spring planting."
    reading = filed_reading(summary="The allotment society meets on Thursday to plan spring planting.",
                            request_kind="summary_only")
    model_outputs = [{"summary": "x", "unexpected": {"},": 1}}, reading]
    entry, trace, _ = await deliver(tmp_path, mail(body), model_outputs[0], confirmed=model_outputs[1])
    assert any(row["step"] == "filed_reader_retried" for row in trace)
    assert entry["reason"] == "Not maintenance, filed."



def test_reading_fields_nested_inside_a_cited_fact_are_lifted_back():
    from nightsuper.filed_mail import FiledReading
    from test_filed_mail import filed_reading

    reading = filed_reading(request_kind="summary_only")
    reading["outcome"] = {"value": "Mulching reduced weeds.", "evidence": "fewer weeds", "kind": "result",
                          "study_points": [{"kind": "topic", "value": "Mulch", "evidence": "mulch"}],
                          "cause": None}
    parsed = FiledReading.model_validate(reading)
    assert parsed.outcome.value == "Mulching reduced weeds." and parsed.outcome.evidence == "fewer weeds"
    assert [point.value for point in parsed.study_points] == ["Mulch"]


def test_a_fact_with_unknown_fields_that_are_not_reading_fields_keeps_only_its_evidence():
    from nightsuper.filed_mail import FiledReading
    from test_filed_mail import filed_reading

    reading = filed_reading(request_kind="summary_only")
    reading["cause"] = {"value": "Frost", "evidence": "night frost", "},": 1}
    parsed = FiledReading.model_validate(reading)
    assert parsed.cause.value == "Frost" and parsed.study_points == []

