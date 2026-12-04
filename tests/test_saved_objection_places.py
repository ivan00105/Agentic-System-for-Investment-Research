from research_assistant.agents import saved


def test_an_objection_points_at_its_claim_in_the_final_report():
    # Live run 30 Nov 2026: the revision added risks above a fixed claim, so its draft position was wrong.
    checked = {"sections": {"risks": [{"id": "claim-a"}, {"id": "claim-b"}, {"id": "claim-c"}]}}
    places = saved._places(checked)
    objection = {"claim": "claim-c", "version": 1, "where": "risks[0]", "issue": "stale_source", "material": True,
                 "problem": "p", "outcome": "corrected"}
    assert saved._objection(objection, places)["where"] == "risks[2]"
    assert saved._objection(objection | {"claim": "claim-gone"}, places)["where"] is None
