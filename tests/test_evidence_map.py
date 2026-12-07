"""The regulatory evidence map.

The mapping is static data with a hard wording rule: it may say Evidenced,
Partially evidenced or Not covered, and never anything stronger. These tests
pin the structure (no orphaned control references, every jurisdiction renders,
at least one Not covered per jurisdiction) and the rule itself: no form of
the word "compliance" appears anywhere in the payload, so the map can never
drift into claiming what only a named officer can attest.
"""
import json

from evidence_map import (AEGIS_CONTROLS, JURISDICTIONS, STATUSES,
                          STATUS_NOT_COVERED, build_evidence_view)


def test_no_orphaned_control_references():
    """Every control an obligation cites must exist in the product's control
    set. A citation to a feature that does not exist is exactly the kind of
    overclaim this map is built to avoid."""
    for j in JURISDICTIONS:
        for o in j["obligations"]:
            orphans = [c for c in o["aegis_controls"] if c not in AEGIS_CONTROLS]
            assert orphans == [], f"{o['id']} cites unknown controls: {orphans}"


def test_every_jurisdiction_has_at_least_one_not_covered_row():
    """An all-green map is the tell of a tool overclaiming. The credibility of
    the evidence rows rests on the gaps being named."""
    for j in JURISDICTIONS:
        statuses = [o["status"] for o in j["obligations"]]
        assert STATUS_NOT_COVERED in statuses, \
            f"{j['code']} has no 'Not covered' row"


def test_every_not_covered_row_states_its_gap():
    for j in JURISDICTIONS:
        for o in j["obligations"]:
            if o["status"] == STATUS_NOT_COVERED:
                assert o["gap"].strip(), f"{o['id']} is Not covered with no gap statement"
            assert o["status"] in STATUSES, f"{o['id']} has unknown status {o['status']}"
            assert o["description"].strip()


def test_every_jurisdiction_renders_without_error():
    view = build_evidence_view({"registry_keys": 9, "policies": 8,
                                "chain_records": 100, "holds": 4,
                                "estop_events": 1, "open_incidents": 0})
    assert {j["code"] for j in view["jurisdictions"]} == {"IN", "US", "EU", "SG", "UK"}
    for j in view["jurisdictions"]:
        assert j["instrument"] and j["status_line"]
        for o in j["obligations"]:
            for c in o["controls"]:
                assert c["label"] and c["surface"]
        assert sum(j["counts"].values()) == len(j["obligations"])
    # Live notes resolved where a control declares a live counter.
    flat = json.dumps(view)
    assert "9 keys registered" in flat
    # Missing live keys must render, not raise.
    build_evidence_view({})
    build_evidence_view(None)


def test_the_word_compliance_appears_nowhere_in_the_payload():
    """The hard constraint from the brief, made executable: every UI label,
    heading and status says "evidence", never a claim that Aegis makes anyone
    anything. Checked case-insensitively over the entire rendered payload."""
    flat = json.dumps(build_evidence_view({})).lower()
    assert "complian" not in flat, \
        "the evidence map must never claim or even name compliance"


def test_the_eu_disclosure_row_is_honestly_not_covered():
    """The customer screen does not currently tell the applicant they are
    interacting with an AI system, so the Art. 50 row must say Not covered.
    If someone adds the disclosure line to /journey, update the map and this
    test together."""
    eu = next(j for j in JURISDICTIONS if j["code"] == "EU")
    art50 = next(o for o in eu["obligations"] if o["id"] == "EU-1")
    assert art50["status"] == STATUS_NOT_COVERED
    assert "disclosure" in art50["gap"] or "does not state" in art50["gap"]


def test_the_us_row_is_context_not_a_checklist():
    """SR 26-2 explicitly excludes agentic AI: the honest content is 'no
    binding rule yet', not controls mapped onto a rule that does not exist."""
    us = next(j for j in JURISDICTIONS if j["code"] == "US")
    assert "OUTSIDE its scope" in us["status_line"]
    assert "no binding" in us["status_line"].lower()


def test_report_payload_carries_the_evidence_map(app_client):
    from conftest import login
    client, _ = app_client
    headers = login(client, "ops", "ops123")
    body = client.get("/admin/reports/fleet", headers=headers).json()
    em = body["evidence_map"]
    assert {j["code"] for j in em["jurisdictions"]} == {"IN", "US", "EU", "SG", "UK"}
    assert "complian" not in json.dumps(em).lower()
    # The live notes are resolved against this runtime, not placeholders.
    registry_notes = [c["live"] for j in em["jurisdictions"]
                      for o in j["obligations"] for c in o["controls"]
                      if c["key"] == "registry"]
    assert any("keys registered" in n for n in registry_notes)
