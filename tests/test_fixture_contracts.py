"""Contract tests for the Stage 0 fixtures.

These assert that the saved real payloads still match the shapes documented in
docs/findings.md. They are the tripwire for a fixture refresh (or an upstream API
change) that silently drifts from the contract every downstream stage relies on.
"""


def test_tender_has_no_top_level_classification(tender_active):
    """findings.md §5: CPV is item-level only; there is no tender-level classification."""
    assert "classification" not in tender_active
    assert tender_active["items"][0]["classification"]["id"]


def test_tender_funders_shape(tender_signed_with_funders):
    """findings.md §4: UF/external funding is identified by funders[] on the tender."""
    funders = tender_signed_with_funders["funders"]
    assert isinstance(funders, list) and funders
    assert funders[0]["identifier"]["scheme"]
    assert funders[0]["identifier"]["id"]
    # dateSigned (the point-in-time cutoff for Stage 4) lives under contracts[].
    assert tender_signed_with_funders["contracts"][0]["dateSigned"]


def test_monitoring_addressed_is_a_positive_label(monitoring_addressed):
    """findings.md §6: status=addressed + violationOccurred=true → label 1."""
    assert monitoring_addressed["status"] == "addressed"
    conclusion = monitoring_addressed["conclusion"]
    assert conclusion["violationOccurred"] is True
    assert isinstance(conclusion["violationType"], list) and conclusion["violationType"]
    # conclusion.datePublished is the label_asof anchor (Stage 5/7).
    assert conclusion["datePublished"]
    # tender_id is the snake_case linkage field.
    assert monitoring_addressed["tender_id"]


def test_monitoring_declined_is_a_negative_label(monitoring_declined):
    """findings.md §6: status=declined + violationOccurred=false → label 0."""
    assert monitoring_declined["status"] == "declined"
    assert monitoring_declined["conclusion"]["violationOccurred"] is False
    assert monitoring_declined["tender_id"]
