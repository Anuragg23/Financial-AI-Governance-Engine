"""The agent dependency and blast-radius graph.

The graph is drawn from the same prerequisite edges `blast_radius` walks, so
these tests exist to keep the picture honest rather than to check that a
picture exists: if the stage graph gains an agent, loses an edge or changes
its delegation, the console must either follow it or fail here. The frontend
positions nodes from a hardcoded layout table, so a node the backend invents
without a coordinate would render on top of another one at the fallback
position; `test_every_node_has_a_frontend_coordinate` is what catches that.
"""
import re
from pathlib import Path

import pytest

from conftest import build_gateway
from control import ControlPlane
from downstream import ACTIVATION_REQUIRES, DOWNSTREAM_SYSTEMS
from journey import (ALL_STAGES, CARD_JOURNEY_AGENTS, JourneyEngine,
                     dependency_graph, graph_state)

APP_JS = Path(__file__).resolve().parent.parent / "frontend" / "app.js"


async def _silent(_message):
    """The console's WebSocket is not under test here."""


def _node_ids(graph):
    return {n["id"] for n in graph["agents"]} | {n["id"] for n in graph["downstream"]}


# ---- the static shape ----------------------------------------------------
def test_the_graph_covers_every_card_journey_agent_and_downstream_system():
    graph = dependency_graph()
    assert [a["id"] for a in graph["agents"]] == CARD_JOURNEY_AGENTS
    assert {d["id"] for d in graph["downstream"]} == {f"ds:{k}" for k in DOWNSTREAM_SYSTEMS}
    # Every downstream node carries the full sentence for its tooltip.
    assert all(d["description"] for d in graph["downstream"])


def test_no_edge_points_at_a_node_that_does_not_exist():
    graph = dependency_graph()
    ids = _node_ids(graph)
    dangling = [e for e in graph["edges"] if e["from"] not in ids or e["to"] not in ids]
    assert dangling == []


def test_sequence_edges_are_derived_from_the_stage_graph_not_hand_drawn():
    """The point of computing edges from `requires` is that the drawing cannot
    drift from the enforcement. Rebuild the expectation the same way from the
    stages themselves and demand an exact match."""
    graph = dependency_graph()
    by_key = {s.key: s for s in ALL_STAGES}
    expected = set()
    for stage in ALL_STAGES:
        for req in stage.requires:
            owner = by_key[req].agent_id
            if owner != stage.agent_id:
                expected.add((owner, stage.agent_id))
    drawn = {(e["from"], e["to"]) for e in graph["edges"] if e["kind"] == "sequence"}
    assert drawn == expected


def test_fulfillment_fans_out_to_exactly_the_systems_activation_is_gated_on():
    graph = dependency_graph()
    provision = {e["to"] for e in graph["edges"] if e["kind"] == "provision"}
    assert provision == {f"ds:{k}" for k in ACTIVATION_REQUIRES}
    assert all(e["from"] == "fulfillment-agent"
               for e in graph["edges"] if e["kind"] == "provision")


def test_the_one_delegation_edge_is_servicing_to_dispute():
    graph = dependency_graph()
    delegation = [(e["from"], e["to"]) for e in graph["edges"] if e["kind"] == "delegation"]
    assert delegation == [("servicing-agent", "dispute-agent")]


def test_every_node_has_a_frontend_coordinate():
    """The console lays the graph out from a literal table in app.js. A node
    with no entry falls back to a shared centre position and silently lands on
    top of another one, which is the kind of defect nobody notices until it is
    on a projector."""
    source = APP_JS.read_text(encoding="utf-8")
    block = re.search(r"const GRAPH_LAYOUT = \{(.*?)\n\};", source, re.S)
    assert block, "GRAPH_LAYOUT is gone from app.js: the graph cannot lay itself out"
    placed = set(re.findall(r'"([^"]+)":\s*\[', block.group(1)))
    ids = _node_ids(dependency_graph())
    assert ids - placed == set(), "backend nodes with no coordinate in app.js"
    assert placed - ids == set(), "app.js coordinates for nodes the backend no longer emits"


# ---- the live highlight --------------------------------------------------
def _control():
    return ControlPlane(build_gateway().store)


def test_a_quiet_fleet_highlights_nothing():
    assert graph_state(_control(), {})["highlights"] == {}


def test_revoking_fulfillment_puts_the_downstream_systems_at_risk():
    control = _control()
    control.revoke("fulfillment-agent", "test")
    state = graph_state(control, {})
    highlight = state["highlights"]["fulfillment-agent"]
    assert set(highlight["downstream_at_risk"]) == set(ACTIVATION_REQUIRES)
    assert "fulfillment-agent" in highlight["at_risk_agents"]
    assert highlight["summary"]


def test_revoking_servicing_strands_disputes_delegated_mandate():
    """Dispute owns no stage that requires one servicing owns, so the stage
    graph alone would call it safe. Its key for `account.update` is delegated
    from servicing and dies with it, which is the whole point of drawing the
    dashed edge."""
    control = _control()
    control.revoke("servicing-agent", "test")
    highlight = graph_state(control, {})["highlights"]["servicing-agent"]
    assert highlight["mandate_broken"] is True
    assert "dispute-agent" in highlight["at_risk_agents"]


def test_a_revoked_agent_that_is_not_servicing_breaks_no_mandate():
    control = _control()
    control.revoke("application-agent", "test")
    assert graph_state(control, {})["highlights"]["application-agent"]["mandate_broken"] is False


def test_two_agents_down_at_once_each_get_their_own_highlight():
    """An operator's revoke and an incident's auto-quarantine land on the same
    ControlPlane, so the console has to be able to draw both at once."""
    control = _control()
    control.revoke("application-agent", "operator")
    control.revoke("servicing-agent", "auto-quarantine")
    highlights = graph_state(control, {})["highlights"]
    assert set(highlights) == {"application-agent", "servicing-agent"}


def test_the_highlight_names_the_applicants_a_revocation_strands():
    """The number under the graph is the one a judge asks about, so it comes
    from real in-flight journeys, not a count of anything static."""
    engine = JourneyEngine(build_gateway(), _silent, pace=0)
    engine.create("Maya Chandra", 18_000, "Platinum Card")
    control = _control()
    control.revoke("decisioning-agent", "test")
    highlight = graph_state(control, engine.journeys)["highlights"]["decisioning-agent"]
    assert highlight["in_flight"] >= 1
    assert any(a["applicant"] == "Maya Chandra" for a in highlight["applicants"])
    assert all(a["blocked_on"] for a in highlight["applicants"])
