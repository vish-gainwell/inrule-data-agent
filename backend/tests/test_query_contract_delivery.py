"""Regression tests for the contract delivered after SQL validation."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from inrules_data_agent.app import create_app
from inrules_data_agent.retrieval.querytext_shadow import (
    StoredQueryText,
    expand_query_contract,
    find_reuse_match,
    propose_new_data_query,
)


@pytest.mark.parametrize(
    ("sql", "retained", "return_vals"),
    [
        (
            "SELECT TOP (1) d.DESI AS Desi FROM HRX.dbo.NDC_DESI_Mstr d "
            "WHERE d.NDCKey = {{IngredientNdc}} ORDER BY Desi DESC",
            ("TOP (1)", "ORDER BY Desi DESC"),
            ["Desi"],
        ),
        (
            "SELECT DISTINCT m.Memid AS MemberId FROM HRX.dbo.MemberExclusion m",
            ("DISTINCT",),
            ["MemberId"],
        ),
        (
            "SELECT (SELECT MAX(m.EffDate) FROM HRX.dbo.MemberExclusion m) AS Latest "
            "FROM HRX.dbo.NDCParameters p",
            ("FROM HRX.dbo.MemberExclusion m)", "FROM HRX.dbo.NDCParameters p"),
            ["Latest"],
        ),
        (
            "WITH x AS (SELECT Memid FROM HRX.dbo.MemberExclusion) "
            "SELECT TOP (1) x.Memid AS MemberId FROM x",
            ("WITH x AS", "TOP (1)"),
            ["MemberId"],
        ),
    ],
)
def test_proposal_preserves_query_structure(sql, retained, return_vals):
    proposal = propose_new_data_query(sql)
    assert all(part in proposal.query_text for part in retained)
    assert proposal.proposed_return_vals == return_vals


def test_projection_preserves_distinct_runtime_bindings_in_the_delivered_response(monkeypatch):
    sql = (
        "SELECT {{IngredientQuantity}} AS IngredientQuantity, "
        "TRY_CONVERT(int, '{{DaysSupply}}') AS DaysSupply, PA.DailyDoseUnits "
        "FROM InMemory.dbo.PRIOR_AUTH AS PA WHERE PA.ReferralId = {{AuthorizationId}}"
    )
    monkeypatch.setenv("DATAQUERY_REUSE_ENABLED", "false")
    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        return_value={"queries": [sql], "failure_category": None, "failure_reason": None,
                      "validation_status": "VALIDATED"},
    ):
        reply = TestClient(create_app()).post(
            "/generate_queries",
            json={"edit_id": "7218", "steps": [
                {"step_number": 3, "business_meaning": "Read the daily dose inputs",
                 "requires_data_query": True},
            ]},
        )

    result = reply.json()["step_queries"][0]
    assert result["validation_status"] == "VALIDATED"
    contract = result["data_query"]
    assert "__INRULE_" not in str(contract)
    assert "{{IngredientQuantity}}" in contract["query_params"].values()
    assert "{{DaysSupply}}" in contract["query_params"].values()
    assert contract["return_vals"] == ["IngredientQuantity", "DaysSupply", "DailyDoseUnits"]


def test_reuse_requires_same_row_selection_as_accepted_sql():
    generated = (
        "SELECT TOP (1) Rebate FROM HRX.dbo.NDC_Rebate_Mstr WITH (NOLOCK) "
        "WHERE NDCKey = {{IngredientNdc}} ORDER BY EffDate DESC"
    )
    unsafe = StoredQueryText(
        78, "RebateByNdc", 1,
        "SELECT {{:output}} FROM NDC_Rebate_Mstr (nolock) WHERE NDCKey = '{{:Ndc}}'",
    )
    assert find_reuse_match(generated, {78: (unsafe, ())}) is None


def test_delivered_template_expands_all_named_bindings_and_preserves_modifier():
    sql = (
        "SELECT TOP (1) p.PARAMETER_VALUE AS Value "
        "FROM HRX.dbo.NDCParameters p "
        "WHERE p.PARAMETER_NAME IN ('O''Brien', 'Another') "
        "AND {{DateOfService}} BETWEEN p.EffDate AND p.EndDate "
        "ORDER BY Value"
    )
    proposal = propose_new_data_query(sql)
    assert proposal.proposed_query_params == {
        ":ParamNames": ["O'Brien", "Another"],
        ":DateOfService": "{{DateOfService}}",
    }
    assert expand_query_contract(proposal.query_text, proposal.proposed_query_params) == sql


def test_contract_expansion_rejects_unbound_slots_and_parser_markers():
    assert expand_query_contract("SELECT {{:output}} FROM HRX.dbo.NDCParameters", {}) is None
    assert expand_query_contract("SELECT [[ABC]]", {"ABC": []}) is None
    assert expand_query_contract("SELECT {{:Field}}", {"Field": "__INRULE_RUNTIME__"}) is None


def test_api_leaves_query_unresolved_when_contract_cannot_be_delivered(monkeypatch):
    monkeypatch.setenv("DATAQUERY_REUSE_ENABLED", "false")
    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        return_value={"queries": ["SELECT {{:output}} FROM HRX.dbo.NDCParameters"],
                      "failure_category": None, "failure_reason": None,
                      "validation_status": "VALIDATED"},
    ):
        reply = TestClient(create_app()).post(
            "/generate_queries",
            json={"edit_id": "1", "steps": [
                {"step_number": 2, "business_meaning": "Read the configuration value",
                 "requires_data_query": True},
            ]},
        )

    response = reply.json()
    result = response["step_queries"][0]
    assert result["validation_status"] is None
    assert result["data_query"] is None
    assert result["queries"] == []
    assert result["failure_category"] == "INVALID_QUERY_CONTRACT"
    assert response["unmatched_steps"] == [2]


def test_reuse_preserves_modifier_and_supplies_the_projection_binding():
    generated = (
        "SELECT TOP (1) q.Rebate FROM HRX.dbo.NDC_Rebate_Mstr q WITH (NOLOCK) "
        "WHERE q.NDCKey = {{IngredientNdc}} ORDER BY q.EffDate DESC"
    )
    stored = StoredQueryText(
        78, "RebateByNdc", 1,
        "SELECT TOP (1) {{:output}} FROM NDC_Rebate_Mstr (nolock) "
        "WHERE NDCKey = '{{:Ndc}}' ORDER BY EffDate DESC",
    )
    match = find_reuse_match(generated, {78: (stored, ())})
    assert match is not None
    assert match.proposed_query_params == {"Ndc": "{{IngredientNdc}}", ":output": "Rebate"}
    assert expand_query_contract(match.query_text, match.proposed_query_params) == (
        "SELECT TOP (1) Rebate FROM NDC_Rebate_Mstr (nolock) "
        "WHERE NDCKey = '{{IngredientNdc}}' ORDER BY EffDate DESC"
    )



def test_contract_expansion_resolves_legacy_runtime_lists_and_dates():
    sql = (
        "SELECT {{:output}} FROM MEMBER_HISTORY "
        "WHERE TherapeuticClass IN ([[:TherapeuticClass]]) "
        "AND DateOfService > #{{:MinimumDate}}#"
    )
    params = {
        ":output": "COUNT(*)",
        ":TherapeuticClass": "{{OpioidList}}",
        ":MinimumDate": "{{OpioidNaiveDate}}",
    }
    assert expand_query_contract(sql, params) == (
        "SELECT COUNT(*) FROM MEMBER_HISTORY "
        "WHERE TherapeuticClass IN ([[OpioidList]]) "
        "AND DateOfService > '{{OpioidNaiveDate}}'"
    )


def test_reuse_rejects_template_that_binds_one_field_to_two_different_inputs():
    generated = (
        "SELECT COUNT(*) FROM HRX.dbo.MemberExclusion WITH (NOLOCK) "
        "WHERE Memid = {{MemberId}} AND Value = {{EditId}}"
    )
    stored = StoredQueryText(
        79, "MemberExclusionByMember", 1,
        "SELECT {{:output}} FROM MemberExclusion (nolock) "
        "WHERE Memid = '{{:Member}}' AND Value = '{{:Member}}'",
    )
    assert find_reuse_match(generated, {79: (stored, ())}) is None


@pytest.mark.parametrize(
    ("sql", "expression", "names"),
    [
        ("SELECT COUNT(*) FROM HRX.dbo.MemberExclusion", "COUNT(*) AS MatchCount", ["MatchCount"]),
        (
            "SELECT TOP (1) RTRIM(d.NDCKey) FROM HRX.dbo.NDC_DESI_Mstr d ORDER BY d.EffDate DESC",
            "RTRIM(d.NDCKey) AS Value",
            ["Value"],
        ),
        (
            "SELECT {{IngredientQuantity}}, d.NDCKey FROM HRX.dbo.NDC_DESI_Mstr d "
            "WHERE d.NDCKey IN ([[IngredientNdcs]])",
            "{{IngredientQuantity}} AS Value",
            ["Value", "NDCKey"],
        ),
    ],
)
def test_proposals_name_previously_unnamed_results(sql, expression, names):
    proposal = propose_new_data_query(sql)
    assert proposal is not None
    expanded = expand_query_contract(proposal.query_text, proposal.proposed_query_params)
    assert expression in expanded
    assert proposal.proposed_return_vals == names


def test_existing_template_keeps_positional_return_values():
    generated = (
        "SELECT COUNT(*) AS MemberExclusionBypass7091 FROM HRX.dbo.MemberExclusion WITH (NOLOCK) "
        "WHERE Memid = {{MemberId}}"
    )
    stored = StoredQueryText(
        79, "MemberExclusionByMember", 1,
        "SELECT {{:output}} FROM MemberExclusion (nolock) WHERE Memid = '{{:Member}}'",
    )
    match = find_reuse_match(generated, {79: (stored, ())})
    assert match is not None
    assert match.proposed_query_params[":output"] == "COUNT(*)"
    assert match.proposed_return_vals == ["MemberExclusionBypass7091"]
