"""Unit tests for the input data query fit assessment module."""

from unittest.mock import MagicMock, patch

import pytest

from inrules_data_agent.app import Step, create_app
from inrules_data_agent.fit_assessment import (
    _build_llm_client,
    assess_fit,
    augment_query,
    evaluate_input_data_query,
)

MOCK_SQL = (
    "SELECT [PARAMETER_VALUE] FROM [HRX].[dbo].[NDCParameters] WITH (NOLOCK) "
    "WHERE [PARAMETER_NAME] = 'Medicare_Age_Years'"
)
AUGMENTED_SQL = (
    "SELECT [PARAMETER_VALUE] FROM [HRX].[dbo].[NDCParameters] WITH (NOLOCK) "
    "WHERE [PARAMETER_NAME] = 'Medicare_Age_Years' "
    "AND {{DateOfService}} BETWEEN [EFFDATE] AND [ENDDATE]"
)
MOCK_DDL = "CREATE TABLE [HRX].[dbo].[NDCParameters] ([PARAMETER_NAME] varchar(50), [PARAMETER_VALUE] varchar(50), [EFFDATE] datetime, [ENDDATE] datetime);"


def _mock_llm_response(content: dict):
    """Build a mock OpenAI chat completion response."""
    import json

    choice = MagicMock()
    choice.message.content = json.dumps(content)
    response = MagicMock()
    response.choices = [choice]
    return response


def test_local_mo_fit_uses_openai_only_outside_kubernetes(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "LOCAL")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    with patch("inrules_data_agent.fit_assessment.OpenAI") as client, patch(
        "inrules_data_agent.fit_assessment.httpx.Client"
    ):
        _build_llm_client("MO")
        assert client.call_args.kwargs["api_key"] == "synthetic-key"
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        with pytest.raises(EnvironmentError, match="LOCAL is not allowed inside Kubernetes"):
            _build_llm_client("MO")


# --- assess_fit tests ---


@pytest.mark.parametrize("sql", [
    "SELECT CAST(0 AS int) AS MatchCount",
    "SELECT [",
    "SELECT 0; SELECT 1",
])
def test_evaluate_bypasses_fit_for_constant_only_or_invalid_sql(sql):
    step = Step(
        step_number=1,
        business_meaning="Retrieve an active member bypass entry.",
        requires_data_query=True,
        input_data_query={"query_text": sql},
    )
    with patch("inrules_data_agent.fit_assessment.assess_fit") as assess:
        assert evaluate_input_data_query(step, step.business_meaning) is None
    assess.assert_not_called()


def test_evaluate_accepts_bound_projection_for_grounded_rebate_template():
    template = (
        "SELECT {{:output}} FROM HRX.dbo.NDC_Rebate_Mstr WITH (NOLOCK) "
        "WHERE NDCKey = '{{:Ndc}}' AND '{{:DateOfService}}' BETWEEN EffDate AND EndDate"
    )
    meaning = "Return the current NDC rebate agreement value."
    params = {":output": "TOP 1 Rebate", ":Ndc": "{{Ndc}}", ":DateOfService": "{{DateOfService}}"}
    step = Step(
        step_number=1,
        business_meaning=meaning,
        requires_data_query=True,
        input_data_query={"query_text": template, "query_params": params},
    )
    verdict = {"verdict": "FIT", "reason": "Returns the effective rebate value.", "missing_params": []}
    with patch("inrules_data_agent.fit_assessment.assess_fit", return_value=verdict) as assessor:
        result = evaluate_input_data_query(step, meaning)
    assert result is not None
    assert result["data_query"]["query_text"] == template
    assert result["data_query"]["query_params"] == params
    assert "SELECT TOP 1 Rebate" in assessor.call_args.args[1]


def test_evaluate_bypasses_fit_for_unbound_output_template():
    step = Step(
        step_number=1,
        business_meaning="Return the configured age threshold.",
        requires_data_query=True,
        input_data_query={
            "query_text": "SELECT {{:output}} FROM HRX.dbo.NDCParameters WITH (NOLOCK)",
        },
    )
    with patch("inrules_data_agent.fit_assessment.assess_fit") as assess:
        assert evaluate_input_data_query(step, step.business_meaning) is None
    assess.assert_not_called()


def test_evaluate_skips_procedure_input_without_fit_assessment():
    # Fit validation always rejects a procedure call (no DDL), so the model calls are skipped.
    sql = "EXECUTE HRX.dbo.CheckApprovedHistory @MemberId = '{{:MemberId}}'"
    step = Step(
        step_number=1,
        business_meaning="Lookup current member history.",
        requires_data_query=True,
        input_data_query={"query_text": sql},
    )
    with patch("inrules_data_agent.fit_assessment.assess_fit") as assess:
        assert evaluate_input_data_query(step, step.business_meaning) is None
    assess.assert_not_called()


def test_assess_fit_returns_fit_verdict():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _mock_llm_response(
        {"verdict": "FIT", "reason": "Query matches the business meaning.", "missing_params": []}
    )

    with patch("inrules_data_agent.fit_assessment._build_llm_client", return_value=(mock_client, "test-model")):
        result = assess_fit("Return the configured Medicare age threshold.", MOCK_SQL)

    assert result["verdict"] == "FIT"
    assert result["reason"] == "Query matches the business meaning."
    assert result["missing_params"] == []


def test_assess_fit_returns_partial_fit_with_missing_params():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _mock_llm_response({
        "verdict": "PARTIAL_FIT",
        "reason": "Missing DateOfService effective window.",
        "missing_params": ["DateOfService BETWEEN EFFDATE AND ENDDATE"],
    })

    with patch("inrules_data_agent.fit_assessment._build_llm_client", return_value=(mock_client, "test-model")):
        result = assess_fit("Return the active configured parameter for date of service.", MOCK_SQL)

    assert result["verdict"] == "PARTIAL_FIT"
    assert len(result["missing_params"]) == 1


def test_assess_fit_returns_not_fit():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _mock_llm_response({
        "verdict": "NOT_FIT",
        "reason": "Query retrieves a different parameter.",
        "missing_params": [],
    })

    with patch("inrules_data_agent.fit_assessment._build_llm_client", return_value=(mock_client, "test-model")):
        result = assess_fit("Count active enrollment segments for the member.", MOCK_SQL)

    assert result["verdict"] == "NOT_FIT"


def test_assess_fit_returns_none_on_llm_failure():
    with patch("inrules_data_agent.fit_assessment._build_llm_client", side_effect=Exception("LLM unavailable")):
        result = assess_fit("Some business meaning.", MOCK_SQL)

    assert result is None


def test_assess_fit_treats_unexpected_verdict_as_not_fit():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _mock_llm_response({
        "verdict": "MAYBE",
        "reason": "Not sure.",
        "missing_params": [],
    })

    with patch("inrules_data_agent.fit_assessment._build_llm_client", return_value=(mock_client, "test-model")):
        result = assess_fit("Some meaning.", MOCK_SQL)

    assert result["verdict"] == "NOT_FIT"


# --- augment_query tests ---


def test_augment_query_returns_augmented_sql():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _mock_llm_response(
        {"query_text": AUGMENTED_SQL, "query_params": {"DateOfService": "{{DateOfService}}"}, "return_vals": ["PARAMETER_VALUE"]}
    )

    with patch("inrules_data_agent.fit_assessment._build_llm_client", return_value=(mock_client, "test-model")):
        result = augment_query(
            MOCK_SQL,
            "Return the active configured parameter for date of service.",
            ["DateOfService BETWEEN EFFDATE AND ENDDATE"],
            MOCK_DDL,
        )

    assert result is not None
    assert result["query_text"] == AUGMENTED_SQL
    assert result["query_params"] == {"DateOfService": "{{DateOfService}}"}
    assert result["return_vals"] == ["PARAMETER_VALUE"]


def test_augment_query_returns_none_on_null_response():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _mock_llm_response(
        {"query_text": None}
    )

    with patch("inrules_data_agent.fit_assessment._build_llm_client", return_value=(mock_client, "test-model")):
        result = augment_query(MOCK_SQL, "Some meaning.", ["missing filter"], MOCK_DDL)

    assert result is None


def test_augment_query_returns_none_on_exception():
    with patch("inrules_data_agent.fit_assessment._build_llm_client", side_effect=Exception("fail")):
        result = augment_query(MOCK_SQL, "Some meaning.", ["missing filter"], MOCK_DDL)

    assert result is None


# --- evaluate_input_data_query tests ---


def test_evaluate_returns_none_when_no_input_query():
    step = Step(step_number=1, business_meaning="Some meaning", requires_data_query=True)
    result = evaluate_input_data_query(step, "Some meaning")
    assert result is None


def test_evaluate_returns_none_when_input_query_is_empty():
    step = Step(
        step_number=1,
        business_meaning="Some meaning",
        requires_data_query=True,
        input_data_query={"query_text": ""},
    )
    result = evaluate_input_data_query(step, "Some meaning")
    assert result is None


def test_evaluate_fit_returns_reuse_decision():
    step = Step(
        step_number=1,
        business_meaning="Return the configured Medicare age threshold.",
        requires_data_query=True,
        input_data_query={"query_text": MOCK_SQL, "data_query_id": 42, "data_query_name": "DQ_MedicareAge"},
    )

    with patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
        "verdict": "FIT",
        "reason": "Query matches.",
        "missing_params": [],
    }):
        result = evaluate_input_data_query(step, "Return the configured Medicare age threshold.")

    assert result is not None
    assert result["reuse_decision"] == "REUSE_INPUT_DATAQUERY"
    assert result["data_query"]["query_text"] == MOCK_SQL
    assert result["data_query"]["data_query_id"] == 42
    assert result["data_query"]["data_query_name"] == "DQ_MedicareAge"
    assert result["fit_assessment"]["verdict"] == "FIT"
    assert result["fit_assessment"]["original_query"] == MOCK_SQL
    assert result["queries"] == [MOCK_SQL]
    assert result["matched"] is True
    assert result["validation_status"] == "VALIDATED"
    assert result["review_warnings"] == []


def test_evaluate_partial_fit_augmented():
    step = Step(
        step_number=1,
        business_meaning="Return the active configured parameter for date of service.",
        requires_data_query=True,
        input_data_query={"query_text": MOCK_SQL},
    )

    with (
        patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
            "verdict": "PARTIAL_FIT",
            "reason": "Missing date window.",
            "missing_params": ["DateOfService effective window"],
        }),
        patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[MOCK_DDL]),
        patch("inrules_data_agent.fit_assessment.augment_query", return_value={
            "query_text": AUGMENTED_SQL,
            "query_params": {"DateOfService": "{{DateOfService}}"},
            "return_vals": ["PARAMETER_VALUE"],
        }),
        patch("inrules_data_agent.fit_assessment._validate_fit_sql", return_value=("VALIDATED", [])),
    ):
        result = evaluate_input_data_query(
            step, "Return the active configured parameter for date of service."
        )

    assert result is not None
    assert result["reuse_decision"] == "REUSE_INPUT_DATAQUERY_AUGMENTED"
    assert result["data_query"]["query_text"] == AUGMENTED_SQL
    assert result["data_query"]["query_params"] == {"DateOfService": "{{DateOfService}}"}
    assert result["fit_assessment"]["verdict"] == "PARTIAL_FIT"
    assert result["fit_assessment"]["original_query"] == MOCK_SQL
    assert result["queries"] == [AUGMENTED_SQL]


def test_evaluate_partial_fit_augmentation_fails_falls_through():
    step = Step(
        step_number=1,
        business_meaning="Some meaning.",
        requires_data_query=True,
        input_data_query={"query_text": MOCK_SQL},
    )

    with (
        patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
            "verdict": "PARTIAL_FIT",
            "reason": "Missing filter.",
            "missing_params": ["some filter"],
        }),
        patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[MOCK_DDL]),
        patch("inrules_data_agent.fit_assessment.augment_query", return_value=None),
    ):
        result = evaluate_input_data_query(step, "Some meaning.")

    assert result is None


def test_evaluate_partial_fit_no_ddl_falls_through():
    step = Step(
        step_number=1,
        business_meaning="Some meaning.",
        requires_data_query=True,
        input_data_query={"query_text": MOCK_SQL},
    )

    with (
        patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
            "verdict": "PARTIAL_FIT",
            "reason": "Missing filter.",
            "missing_params": ["some filter"],
        }),
        patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[]),
    ):
        result = evaluate_input_data_query(step, "Some meaning.")

    assert result is None


def test_evaluate_not_fit_falls_through():
    step = Step(
        step_number=1,
        business_meaning="Count enrollment segments.",
        requires_data_query=True,
        input_data_query={"query_text": MOCK_SQL},
    )

    with patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
        "verdict": "NOT_FIT",
        "reason": "Query retrieves a different parameter.",
        "missing_params": [],
    }):
        result = evaluate_input_data_query(step, "Count enrollment segments.")

    assert result is None


def test_evaluate_accepts_string_input_data_query():
    step = Step(
        step_number=1,
        business_meaning="Return the threshold.",
        requires_data_query=True,
        input_data_query=MOCK_SQL,
    )

    with patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
        "verdict": "FIT",
        "reason": "Matches.",
        "missing_params": [],
    }):
        result = evaluate_input_data_query(step, "Return the threshold.")

    assert result is not None
    assert result["reuse_decision"] == "REUSE_INPUT_DATAQUERY"
    assert result["data_query"]["data_query_id"] is None
    assert result["validation_status"] == "VALIDATED"


def test_evaluate_fit_with_string_query_params():
    step = Step(
        step_number=1,
        business_meaning="Return the SNOMED codes.",
        requires_data_query=True,
        input_data_query={
            "query_text": MOCK_SQL,
            "data_query_name": "NdcparametersByParameter_nameEnddate_76",
            "query_params": '{":output":"parameter_value", ":ParameterName":"SterileCompoundSnomedCodes"}',
            "return_vals": ["SterileCompoundSnomedCodes"],
        },
    )

    with patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
        "verdict": "FIT",
        "reason": "Matches.",
        "missing_params": [],
    }):
        result = evaluate_input_data_query(step, "Return the SNOMED codes.")

    assert result is not None
    assert result["reuse_decision"] == "REUSE_INPUT_DATAQUERY"
    assert isinstance(result["data_query"]["query_params"], dict)
    assert result["data_query"]["query_params"][":output"] == "parameter_value"
    assert result["data_query"]["return_vals"] == ["SterileCompoundSnomedCodes"]


def test_evaluate_partial_fit_still_validates():
    step = Step(
        step_number=1,
        business_meaning="Return the active parameter.",
        requires_data_query=True,
        input_data_query={"query_text": MOCK_SQL},
    )

    with (
        patch("inrules_data_agent.fit_assessment.assess_fit", return_value={
            "verdict": "PARTIAL_FIT",
            "reason": "Missing date window.",
            "missing_params": ["DateOfService window"],
        }),
        patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[MOCK_DDL]),
        patch("inrules_data_agent.fit_assessment.augment_query", return_value={
            "query_text": AUGMENTED_SQL,
            "query_params": {"DateOfService": "{{DateOfService}}"},
            "return_vals": ["PARAMETER_VALUE"],
        }),
        patch("inrules_data_agent.fit_assessment._validate_fit_sql", return_value=("DRAFT_REQUIRES_REVIEW", ["invalid table ref"])),
    ):
        result = evaluate_input_data_query(step, "Return the active parameter.")

    assert result is None

def test_input_fit_rejects_a_fixed_requested_count_next_to_real_data():
    step = Step(
        step_number=1,
        business_meaning="Count active member bypass entries for the current member.",
        requires_data_query=True,
        input_data_query={
            "query_text": "SELECT {{:output}} FROM HRX.dbo.MemberExclusion AS m",
            "query_params": {":output": "0 AS MatchCount, m.Memid"},
        },
    )
    with patch("inrules_data_agent.fit_assessment.assess_fit") as assess:
        assert evaluate_input_data_query(step, step.business_meaning) is None
    assess.assert_not_called()

def test_input_fit_checks_nonstandard_output_named_by_the_consumer():
    step = Step(
        step_number=1,
        business_meaning="Check for an active member bypass entry.",
        requires_data_query=True,
        expected_return_fields=["Response"],
        input_data_query="SELECT 0 AS Response, Memid FROM HRX.dbo.MemberExclusion",
    )
    with patch("inrules_data_agent.fit_assessment.assess_fit") as assess:
        assert evaluate_input_data_query(step, step.business_meaning) is None
    assess.assert_not_called()

@pytest.mark.parametrize(("column", "runtime"), [
    ("PrescriberNpi", "{{ProviderId}}"),
    ("PrescriberNpi", "{{BillingProvider.NPI}}"),
    ("ProviderId", "{{PrescriberNpi}}"),
])
def test_input_fit_validates_the_bound_prescriber_role(column, runtime):
    meaning = "The incoming claim prescriber NPI resolves to an internal provider ID."
    query = "SELECT p.ID FROM InMemory.dbo.PROVIDER p WHERE p.NPI = '{{:" + column + "}}'"
    step = Step(
        step_number=1,
        business_meaning=meaning,
        requires_data_query=True,
        input_data_query={"query_text": query, "query_params": {column: runtime}},
    )
    with patch("inrules_data_agent.fit_assessment.assess_fit", return_value=None) as assessor:
        assert evaluate_input_data_query(step, meaning) is None
    assert assessor.called == (runtime == "{{PrescriberNpi}}")
    if assessor.called:
        assert "{{PrescriberNpi}}" in assessor.call_args.args[1]


# Mechanical repair of stored queries: missing NOLOCK (edit 7528) and NDCParameters DOS window (edit 7717).
from pathlib import Path

from inrules_data_agent.fit_assessment import _add_parameter_dos_window, _repair_stored_query

_SCHEMA = Path(__file__).resolve().parents[1] / "src" / "inrules_data_agent" / "schema"
DIAG_DDL = (_SCHEMA / "IPA.dbo.DiagCode.sql").read_text(encoding="utf-8")
PARAM_DDL = (_SCHEMA / "HRX.dbo.NDCParameters.sql").read_text(encoding="utf-8")
FIT = {"verdict": "FIT", "reason": "Matches.", "missing_params": []}
PARTIAL = {"verdict": "PARTIAL_FIT", "reason": "Missing DOS window.", "missing_params": ["DOS window"]}
EDIT_7528_TASK = (
    "ATOMIC DATA RETRIEVAL OBJECTIVE:\nLocate the approved external source for UNRESOLVED:ipa.diagcode "
    "validity count supplied by existing DataQuery DiagcodeIcdversionTermdate_429 / DiagCodeIsValid. "
    "Return only the required external value or values; do not evaluate the final business condition. "
    "Required result shape: count.\n\nCURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\n"
    "For the current submitted Diagnosis Code (424-DO) occurrence, no valid diagnosis-code row exists on "
    "the configured diagnosis-code source where codeid equals the submitted diagnosis code, IcdVersion "
    "equals 0, and ClaimRequest.DateOfService is between the row effdate and termdate."
)
EDIT_7528_DQ = {
    "query_text": "select {{:output}} from DiagCode where codeid = '{{:Diagcode}}' and IcdVersion = "
                  "'{{:Icdversion}}' and '{{:Dateofservice}}' between effdate and termdate",
    "query_params": {":output": "count(*)",
                     ":Diagcode": "{{ClaimTransaction.ClaimDetail.ClinicalSeg.DiagCodes:$.diagCode_424_DO}}",
                     ":Icdversion": "0", ":Dateofservice": "{{DateOfService}}"},
    "return_vals": ["DiagCodeIsValid"],
}
EDIT_7717_TASK = (
    "ATOMIC DATA RETRIEVAL OBJECTIVE:\nReuse/modify the existing NdcparametersBy_19 / "
    "DataQuery_IncarcerationRestriction lookup to return a string dataset of distinct parameter_value "
    'values from HRX.dbo.NDCParameters where parameter_name = "INCARCERATION_RESTRICTION" and '
    "ClaimRequest.DateOfService is within the parameter effective date and end date range. Return only "
    "the active incarceration restriction value(s). Required result shape: value_set.\n\n"
    "CURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\nThe member's RestrictionId matches an "
    'active HRX NDCParameters value for parameter_name = "INCARCERATION_RESTRICTION".'
)
EDIT_7717_DQ = {
    "query_text": "select {{:output}} from NDCParameters (nolock) where (PARAMETER_NAME = '{{:ParameterName}}')",
    "query_params": {":output": "distinct PARAMETER_VALUE", ":ParameterName": "INCARCERATION_RESTRICTION"},
    "return_vals": ["IncarcerationRestriction"],
}


def _evaluate(dq, task, ddl, verdicts):
    step = Step(step_number=1, business_meaning=task, requires_data_query=True, input_data_query=dq)
    with (
        patch("inrules_data_agent.fit_assessment.assess_fit", side_effect=verdicts) as assess,
        patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.fit_assessment.augment_query", return_value=None) as augment,
    ):
        return evaluate_input_data_query(step, task), assess, augment


def test_fit_query_missing_nolock_is_repaired_in_code():
    result, assess, augment = _evaluate(EDIT_7528_DQ, EDIT_7528_TASK, DIAG_DDL, [FIT, FIT])

    assert result["reuse_decision"] == "REUSE_INPUT_DATAQUERY_AUGMENTED"
    assert result["data_query"]["query_text"] == EDIT_7528_DQ["query_text"].replace(
        "from DiagCode where", "from DiagCode WITH (NOLOCK) where")
    assert result["data_query"]["query_params"] == EDIT_7528_DQ["query_params"]
    assert result["fit_assessment"]["original_query"] == EDIT_7528_DQ["query_text"]
    assert assess.call_count == 2
    augment.assert_not_called()


def test_partial_fit_parameter_missing_window_is_repaired_before_model_rewrite():
    result, assess, augment = _evaluate(EDIT_7717_DQ, EDIT_7717_TASK, PARAM_DDL, [PARTIAL, FIT])

    assert result["reuse_decision"] == "REUSE_INPUT_DATAQUERY_AUGMENTED"
    assert result["data_query"]["query_text"] == (
        "select {{:output}} from NDCParameters (nolock) where (PARAMETER_NAME = '{{:ParameterName}}') "
        "and '{{:fcDateOfService}}' between EFFDATE and ENDDATE"
    )
    assert result["data_query"]["query_params"][":fcDateOfService"] == "{{DateOfService}}"
    assert result["validation_status"] == "VALIDATED"
    augment.assert_not_called()


def test_repaired_query_must_still_be_a_full_fit():
    result, assess, augment = _evaluate(EDIT_7717_DQ, EDIT_7717_TASK, PARAM_DDL, [PARTIAL, PARTIAL])

    assert result is None
    augment.assert_called_once()


def test_repair_refuses_when_any_gap_is_not_mechanical():
    with patch("inrules_data_agent.fit_assessment._validate_fit_sql", return_value=(
        "DRAFT_REQUIRES_REVIEW",
        ["physical table DiagCode must use NOLOCK", "required business concept 'GCN' is absent from the SQL"],
    )), patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[DIAG_DDL]):
        assert _repair_stored_query(
            EDIT_7528_DQ["query_text"], EDIT_7528_DQ["query_params"], EDIT_7528_TASK, "IL") is None


@pytest.mark.parametrize("text, params, expected", [
    ("select x from NDCParameters (nolock) where a = 1 or b = 2",
     {":D": "{{DateOfService}}"},
     ("select x from NDCParameters (nolock) where (a = 1 or b = 2) and '{{:D}}' between EFFDATE and ENDDATE",
      {":D": "{{DateOfService}}"})),
    ("select x from NDCParameters (nolock) order by x",
     {},
     ("select x from NDCParameters (nolock) where '{{:fcDateOfService}}' between EFFDATE and ENDDATE order by x",
      {":fcDateOfService": "{{DateOfService}}"})),
    ("select x from NDCParameters p (nolock) join claim c (nolock) on c.id = p.PARAM_ID", {}, None),
])
def test_parameter_dos_window_placement(text, params, expected):
    assert _add_parameter_dos_window(text, params) == expected


@pytest.mark.parametrize("text, expected", [
    ("select a from DiagCode d where d.x = 1", "select a from DiagCode d WITH (NOLOCK) where d.x = 1"),
    ("select a from IPA.dbo.DiagCode as d where d.x = 1",
     "select a from IPA.dbo.DiagCode as d WITH (NOLOCK) where d.x = 1"),
    ("select a from DiagCode", "select a from DiagCode WITH (NOLOCK)"),
])
def test_nolock_repair_places_hint_after_alias(text, expected):
    with patch("inrules_data_agent.fit_assessment._validate_fit_sql", return_value=(
        "DRAFT_REQUIRES_REVIEW", ["physical table DiagCode must use NOLOCK"],
    )), patch("inrules_data_agent.fit_assessment.select_ddls", return_value=[DIAG_DDL]):
        assert _repair_stored_query(text, {}, "Return the diagnosis code.", "IL") == (expected, {})
