import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from inrules_data_agent.generator import generate as generate_module
from inrules_data_agent.sql_executor import SQLResult
from inrules_data_agent.app import (
    Step,
    _acceptance_criteria_for_step,
    _query_task_for_step,
    create_app,
)
from inrules_data_agent.generator.generate import (
    SYSTEM_PROMPT,
    _build_artifact_repair_feedback,
    _build_user_message,
    _column_repair_suggestions,
    _find_atomic_source_guard_artifacts,
    _find_deterministic_selection_artifacts,
    _find_invalid_sql_artifacts,
    _find_invalid_column_refs,
    _find_invalid_table_refs,
    _find_output_name_artifacts,
    _find_required_business_concept_artifacts,
    _find_runtime_column_mapping_artifacts,
    _grounded_business_pattern_candidate,
    _normalize_count_output_aliases,
    _normalize_missing_physical_table_hints,
    _normalize_quoted_runtime_placeholders,
    _normalize_physical_hint_alias_order,
    _normalize_reserved_table_aliases,
    _parse_model_query_response,
    _repair_invalid_column_references,
    generate_query_result_for_step,
    select_ddls,
)

MOCK_SQL = "select count(*) from HRX.dbo.DrugOverrides (nolock) where Type = '3013_Opioid'"


def _configure_mock_completion_provider(monkeypatch, client):
    def complete(
        business_meaning,
        ddl_context,
        repair_feedback=None,
        **kwargs,
    ):
        kwargs.pop("jurisdiction", None)
        return generate_module._complete_query_request(
            client,
            "gpt-5.6-luna",
            business_meaning,
            ddl_context,
            repair_feedback=repair_feedback,
            **kwargs,
        )

    monkeypatch.setattr(generate_module, "_call_configured_provider", complete)


@pytest.mark.parametrize(
    ("jurisdiction", "expected_project"),
    [("IL", "project-il"), ("MO", "project-mo")],
)
def test_bedrock_query_call_uses_jurisdiction_project(
    monkeypatch, jurisdiction, expected_project
):
    captured = {}

    monkeypatch.setenv("BEDROCK_PROJECT_IL", "project-il")
    monkeypatch.setenv("BEDROCK_PROJECT_MO", "project-mo")
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
    monkeypatch.setenv("BEDROCK_MODEL", "openai.gpt-5.5")
    monkeypatch.setattr(
        generate_module,
        "bedrock",
        lambda **kwargs: captured.setdefault("provider", kwargs),
    )
    monkeypatch.setattr(
        generate_module,
        "OpenAI",
        lambda **kwargs: captured.setdefault("client", kwargs),
    )
    monkeypatch.setattr(
        generate_module,
        "_complete_query_request",
        lambda client, model, *args, **kwargs: captured.setdefault("model", model)
        and MOCK_SQL,
    )

    result = generate_module._call_bedrock(
        "Load a value", "DDL", jurisdiction=jurisdiction
    )

    assert result == MOCK_SQL
    assert captured["provider"] == {"region": "us-east-1", "api_key": None}
    assert captured["client"]["project"] == expected_project
    assert captured["model"] == "openai.gpt-5.5"


@pytest.mark.parametrize("environment", ["dev", "SIT", "uat", "Prod"])
def test_deployed_environments_route_to_bedrock(monkeypatch, environment):
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setattr(generate_module, "_call_bedrock", lambda *args, **kwargs: MOCK_SQL)
    call_openai = MagicMock()
    monkeypatch.setattr(generate_module, "_call_openai_legacy", call_openai)

    result = generate_module._call_configured_provider(
        "Load a value", "DDL", jurisdiction="MO"
    )

    assert result == MOCK_SQL
    call_openai.assert_not_called()


def test_local_il_routes_to_openai_legacy(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "local")
    monkeypatch.setattr(
        generate_module, "_call_openai_legacy", lambda *args, **kwargs: MOCK_SQL
    )
    call_bedrock = MagicMock()
    monkeypatch.setattr(generate_module, "_call_bedrock", call_bedrock)

    result = generate_module._call_configured_provider(
        "Load a value", "DDL", jurisdiction="IL"
    )

    assert result == MOCK_SQL
    call_bedrock.assert_not_called()


@pytest.mark.parametrize(
    ("environment", "message"),
    [(None, "ENVIRONMENT is required"), ("qa", "Unsupported ENVIRONMENT")],
)
def test_missing_or_invalid_environment_fails_closed(monkeypatch, environment, message):
    if environment is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", environment)

    with pytest.raises(EnvironmentError, match=message):
        generate_module._call_configured_provider("Load a value", "DDL")


def test_local_inside_kubernetes_fails_closed(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "LOCAL")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")

    with pytest.raises(EnvironmentError, match="LOCAL is not allowed inside Kubernetes"):
        generate_module._call_configured_provider("Load a value", "DDL")


def test_local_mo_fails_closed(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "LOCAL")

    with pytest.raises(EnvironmentError, match="supports IL, LA and BASE only, not MO"):
        generate_module._call_configured_provider(
            "Load a value", "DDL", jurisdiction="MO"
        )


def test_local_il_query_generation_uses_openai_legacy(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "LOCAL")

    with (
        patch(
            "inrules_data_agent.generator.generate._call_openai_legacy",
            return_value=MOCK_SQL,
        ) as call_openai,
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Query DrugOverrides where NDC matches incoming ndc",
            jurisdiction="IL",
        )

    assert result["queries"] == [MOCK_SQL]
    call_openai.assert_called_once()
    call_bedrock.assert_not_called()


def test_local_openai_defaults_to_us_regional_endpoint(monkeypatch):
    captured = {}
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    monkeypatch.setattr(generate_module.httpx, "Client", lambda **kwargs: object())

    def fake_openai(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(generate_module, "OpenAI", fake_openai)
    monkeypatch.setattr(
        generate_module,
        "_complete_query_request",
        lambda *args, **kwargs: MOCK_SQL,
    )

    result = generate_module._call_openai_legacy("Load a value", "DDL")

    assert result == MOCK_SQL
    assert captured["base_url"] == "https://us.api.openai.com/v1"


def test_create_app_smoke():
    app = create_app()
    assert app is not None


def test_create_app_does_not_connect_to_database():
    with patch(
        "inrules_data_agent.app._db_connect",
        side_effect=AssertionError("DB should be connected only by database execution"),
    ):
        app = create_app()

    assert app is not None


def test_health_identifies_the_loaded_data_agent_implementation():
    client = TestClient(create_app())

    body = client.get("/health").json()

    assert body["status"] == "ok"
    assert body["data_agent_runtime"]["package_version"]
    assert body["data_agent_runtime"]["implementation_path"].endswith(
        "inrules_data_agent\\app.py"
    ) or body["data_agent_runtime"]["implementation_path"].endswith(
        "inrules_data_agent/app.py"
    )
    assert "model" in body["data_agent_runtime"]
    assert body["data_agent_runtime"]["environment"] == "SIT"
    assert body["data_agent_runtime"]["provider"] == "bedrock"
    assert body["data_agent_runtime"]["configuration_error"] is None


def test_dev_runtime_metadata_reports_bedrock_provider(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")

    metadata = generate_module.provider_runtime_metadata()

    assert metadata == {
        "environment": "DEV",
        "provider": "bedrock",
        "configuration_error": None,
    }


def test_health_reports_invalid_provider_configuration_without_hiding_health(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    body = TestClient(create_app()).get("/health").json()

    assert body["status"] == "ok"
    assert body["data_agent_runtime"]["environment"] is None
    assert body["data_agent_runtime"]["provider"] is None
    assert "ENVIRONMENT is required" in body["data_agent_runtime"]["configuration_error"]


def test_requires_data_query_filter_skips_false_steps():
    with patch(
        "inrules_data_agent.generator.generate._call_bedrock", return_value=MOCK_SQL
    ) as call_bedrock:
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "test",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "global check only",
                        "requires_data_query": False,
                    },
                    {
                        "step_number": 2,
                        "business_meaning": "Query DrugOverrides where NDC matches incoming ndc",
                        "requires_data_query": True,
                    },
                ],
            },
        )

    body = response.json()
    assert len(body["queries"]) == 1
    assert body["queries"][0]["step_number"] == 2
    assert body["queries"][0]["queries"] == [MOCK_SQL]
    assert body["data_agent_runtime"]["implementation_path"]
    call_bedrock.assert_called_once()


def test_rule_context_is_passed_to_data_query_generation():
    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        return_value={
            "queries": [MOCK_SQL],
            "failure_category": None,
            "failure_reason": None,
            "generation_attempts": [{"attempt": 1, "outcome": "accepted"}],
        },
    ) as generate_step:
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "3018",
                "description": "CHIP eligibility rule",
                "acceptance_criteria": [
                    "Member has an active CHIP rate code",
                    "Member has no active CHIP indicator",
                ],
                "steps": [
                    {
                        "step_number": 4,
                        "business_meaning": "Return active member rate-code values",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    assert response.status_code == 200
    generate_step.assert_called_once_with(
        "Return active member rate-code values",
        description="CHIP eligibility rule",
        acceptance_criteria=None,
        consumer_contract=None,
        expected_return_fields=None,
        draft_mode=False,
        jurisdiction="IL",
    )
    assert response.json()["description"] == "CHIP eligibility rule"
    assert response.json()["queries"][0]["generation_attempts"] == [
        {"attempt": 1, "outcome": "accepted"}
    ]


def test_same_step_consumer_contract_is_passed_to_validation():
    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        return_value={
            "queries": [MOCK_SQL],
            "failure_category": None,
            "failure_reason": None,
        },
    ) as generate_step:
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "consumer-test",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Count matching records.",
                    "requires_data_query": True,
                    "expression": 'GetDataQueryIntFunc(FieldName:"MatchingRecordCount") > 0',
                    "expected_return_fields": ["MatchingRecordCount"],
                }],
            },
        )

    assert response.status_code == 200
    generate_step.assert_called_once_with(
        "Count matching records.",
        description=None,
        acceptance_criteria=None,
        consumer_contract='GetDataQueryIntFunc(FieldName:"MatchingRecordCount") > 0',
        expected_return_fields=["MatchingRecordCount"],
        draft_mode=True,
        jurisdiction="IL",
    )


def test_uses_atomic_data_query_reason_when_no_resolved_instruction_exists():
    step = Step(
        step_number=2,
        business_meaning="Compare the original claim date plus the configured reversal threshold.",
        requires_data_query=True,
        data_query_reason="Lookup NDCParameters value for 7013_Reversal_Days.",
    )

    assert _query_task_for_step(step) == (
        "ATOMIC DATA RETRIEVAL OBJECTIVE:\n"
        "Lookup NDCParameters value for 7013_Reversal_Days.\n\n"
        "CURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\n"
        "Compare the original claim date plus the configured reversal threshold."
    )


def test_appends_and_echoes_deterministic_query_result_shape():
    step = Step(
        step_number=2,
        business_meaning="Compare the submitted code with active configured values.",
        requires_data_query=True,
        query_result_shape="value_set",
        entity_resolution={
            "entities": [
                {
                    "data_query_instruction": (
                        "Return active configured DelayReason codes. "
                        "Required result shape: value_set."
                    )
                }
            ]
        },
    )

    assert _query_task_for_step(step) == (
        "ATOMIC DATA RETRIEVAL OBJECTIVE:\n"
        "Return active configured DelayReason codes. Required result shape: value_set.\n\n"
        "CURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\n"
        "Compare the submitted code with active configured values."
    )

    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        return_value={
            "queries": ["SELECT PARAMETER_VALUE FROM HRX.dbo.NDCParameters"],
            "failure_category": None,
            "failure_reason": None,
        },
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"edit_id": "7200", "steps": [step.model_dump()]},
        )

    assert response.status_code == 200
    assert response.json()["step_queries"][0]["query_result_shape"] == "value_set"


def test_uses_resolved_query_instruction_and_reports_unmatched_step():
    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        side_effect=[
            {
                "queries": [
                    "SELECT [PARAMETER_VALUE] FROM [HRX].[dbo].[NDCParameters] WITH (NOLOCK) "
                    "WHERE [PARAMETER_NAME] = 'Medicare_Age_Years'"
                ],
                "failure_category": None,
                "failure_reason": None,
            },
            {
                "queries": [],
                "failure_category": "NO_SUPPORTED_GROUNDED_QUERY",
                "failure_reason": "The task could not be mapped to a safe, grounded SELECT query.",
            },
        ],
    ) as generate_step:
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={
                "edit_id": "9999",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Determine the configured Medicare age threshold in years.",
                        "requires_data_query": True,
                        "entity_resolution": {
                            "entities": [
                                {
                                    "data_query_instruction": "Query HRX.dbo.NDCParameters WHERE PARAMETER_NAME = 'Medicare_Age_Years' RETURNS PARAMETER_VALUE."
                                }
                            ]
                        },
                    },
                    {
                        "step_number": 2,
                        "business_meaning": "Retrieve a value from an unsupported source.",
                        "requires_data_query": True,
                        "entity_resolution": {
                            "entities": [
                                {"data_query_instruction": "Query an unsupported source."}
                            ]
                        },
                    },
                ],
            },
        )

    body = response.json()
    assert response.status_code == 200
    assert body["step_queries"] == body["queries"]
    assert "query_task" not in body["step_queries"][0]
    assert body["step_queries"][0]["matched"] is True
    assert body["step_queries"][1]["matched"] is False
    assert body["unmatched_steps"] == [2]
    assert body["inconclusive_steps"] == []
    assert body["data_agent_status"] == "available"
    assert body["data_agent_mode"] == "in_process"
    assert body["generation_mode"] == "draft"
    assert generate_step.call_count == 2


def test_draft_mode_returns_safe_schema_valid_candidate_with_review_warnings():
    with patch(
        "inrules_data_agent.generator.generate.select_ddls",
        return_value=["CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"],
    ), patch(
        "inrules_data_agent.generator.generate._call_bedrock",
        return_value="SELECT Id FROM HRX.dbo.KnownTable WITH (NOLOCK) WHERE 1 = 1",
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={
                "edit_id": "draft-test",
                "generation_mode": "draft",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Retrieve a value from an unresolved source.",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["step_queries"][0]
    assert result["matched"] is True
    assert result["query_generated"] is True
    assert result["validation_status"] == "DRAFT_REQUIRES_REVIEW"
    assert "1 = 0/1 predicate" in result["review_warnings"]
    assert result["failure_category"] is None
    assert result["failure_reason"] is None
    assert result["queries"] == [
        "SELECT Id FROM HRX.dbo.KnownTable WITH (NOLOCK) WHERE 1 = 1"
    ]


def test_strict_mode_still_rejects_semantically_incomplete_candidate():
    with patch(
        "inrules_data_agent.generator.generate.select_ddls",
        return_value=["CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"],
    ), patch(
        "inrules_data_agent.generator.generate._call_bedrock",
        return_value="SELECT Id FROM HRX.dbo.KnownTable WITH (NOLOCK) WHERE 1 = 1",
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "strict-test",
                "generation_mode": "strict",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Retrieve a value from an unresolved source.",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["step_queries"][0]
    assert result["matched"] is False
    assert result["failure_category"] == "VALIDATION_REJECTED"
    assert result["queries"] == []


def test_draft_mode_retries_model_null_with_runtime_placeholder_instruction():
    candidate = "SELECT {{SystemProcessingHalt}} AS SystemProcessingHalt"
    with (
        patch(
            "inrules_data_agent.generator.generate.select_ddls",
            return_value=["CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"],
        ),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=["NO_SUPPORTED_QUERY", candidate],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return the supplied runtime input indicating whether processing is halted.",
            description="Processing halted due to a system condition.",
            acceptance_criteria="Stop when processing cannot continue.",
            draft_mode=True,
        )

    assert result["queries"] == [candidate]
    assert result["validation_status"] == "DRAFT_REQUIRES_REVIEW"
    repair_feedback = call_bedrock.call_args_list[1].args[2]
    assert "authoritative business meaning" in repair_feedback
    assert "do not use irAuthor contracts" in repair_feedback
    assert "actual source for a database lookup" in repair_feedback
    assert "Return null if the required source is unavailable" in repair_feedback


@pytest.mark.parametrize("sql", [
    "SELECT CAST(0 AS int) AS MatchCount",
    "SELECT CAST(NULL AS int) AS MatchCount",
    "SELECT COUNT(*) AS MatchCount FROM (SELECT 0 AS Value) AS x",
    "SELECT COALESCE(NULL, 0) AS MatchCount /* FROM HRX.dbo.KnownTable {{Ignored}} */",
    "SELECT 0 AS MatchCount WHERE {{RequestedValue}} IS NOT NULL",
    "WITH stub AS (SELECT 0 AS Value) SELECT COUNT(*) AS MatchCount FROM stub",
])
def test_draft_reports_unresolved_for_constant_only_sql(sql):
    ddl = "CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=sql),
    ):
        response = TestClient(create_app()).post("/generate_queries", json={
            "edit_id": "source-free-test",
            "steps": [{
                "step_number": 1,
                "business_meaning": "Count matching records from the available lookup source.",
                "requires_data_query": True,
            }],
        })

    body = response.json()
    result = body["step_queries"][0]
    assert body["unmatched_steps"] == [1]
    assert result["queries"] == []
    assert result["data_query"] is None
    assert result["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"


@pytest.mark.parametrize("meaning,stub", [
    ("Check for an active provider attribute record.", "SELECT COUNT(*) AS MatchCount FROM HRX.dbo.KnownTable"),
    ("Check for an active member bypass entry.", "SELECT {{MemberBypassCount}} AS MatchCount"),
    ("Count active NDC rebate agreements.", "SELECT COUNT(*) AS MatchCount FROM HRX.dbo.KnownTable"),
    ("Check for an active NDC_Rebate_Mstr agreement.", "SELECT {{RebateMatchCount}} AS MatchCount"),
    ("Determine whether the drug has a rebate.", "SELECT Id AS ProviderId FROM HRX.dbo.KnownTable"),
    ("Retrieve a historical authorization record for the incoming claim.", "SELECT {{ClaimId}} AS ClaimId"),
    ("The resolved member has a valid Date of Death before the Eligibility Request date.", "SELECT {{DateOfService}} AS DateOfService"),
    ("Return the current claim NDC.", "SELECT {{:output}} AS Ndc"),
])
def test_draft_requires_lookup_source_named_by_the_business_fact(meaning, stub):
    with (
        patch(
            "inrules_data_agent.generator.generate.select_ddls",
            return_value=["CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"],
        ),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=stub),
    ):
        result = generate_query_result_for_step(meaning, draft_mode=True)
    assert result["queries"] == []
    assert result["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"


def test_draft_retries_constant_candidate_and_accepts_grounded_aggregate():
    source = "HRX.dbo.KnownTable"
    candidate = f"SELECT COALESCE(COUNT(*), 0) AS MatchCount FROM {source} WITH (NOLOCK)"
    with (
        patch(
            "inrules_data_agent.generator.generate.select_ddls",
            return_value=[f"CREATE TABLE {source} ([Id] int NULL);"],
        ),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=["SELECT CAST(0 AS int) AS MatchCount", candidate],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step("Count available lookup records.", draft_mode=True)
    assert result["queries"] == [candidate]
    assert source.casefold() in call_bedrock.call_args.args[2].casefold()


def test_draft_rejects_provider_id_only_even_with_provider_attribute_join():
    ddl = [
        "CREATE TABLE plandata_rx_production.dbo.provider ([provid] varchar(15), [npi] varchar(10));",
        "CREATE TABLE plandata_rx_production.dbo.providerattribute ([provid] varchar(15), [attributeid] varchar(15));",
    ]
    candidate = (
        "SELECT p.provid AS ProviderId FROM plandata_rx_production.dbo.provider p "
        "JOIN plandata_rx_production.dbo.providerattribute a ON a.provid = p.provid "
        "WHERE p.npi = {{BillingProviderNpi}}"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddl),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=candidate),
    ):
        result = generate_query_result_for_step(
            "Check for a ProviderAttribute PayerID record for the billing provider.",
            draft_mode=True,
        )
    assert result["queries"] == []
    assert result["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"


@pytest.mark.parametrize("source,key,projection,predicate,meaning,expected", [
    ("providerattribute", "provid", "1 AS Found", " AND a.attributeid = {{AttributeId}}", "Check for a provider attribute record.", True),
    ("memberattribute", "memid", "COUNT(*) AS MatchCount", "", "Check for a member attribute record.", False),
    ("memberattribute", "memid", "COUNT(*) AS MatchCount", " AND a.attributeid = {{AttributeId}}", "Check for a member attribute record.", True),
    ("memberattribute", "memid", "a.thevalue AS MemberAttributeValue", "", "Return the member attribute value.", True),
])
def test_draft_requires_attribute_fact_in_an_output_or_existence_predicate(
    source, key, projection, predicate, meaning, expected,
):
    candidate = (
        f"SELECT {projection} FROM plandata_rx_production.dbo.{source} a WITH (NOLOCK) "
        f"WHERE a.{key} = {{{{SubjectId}}}}{predicate}"
    )
    with patch("inrules_data_agent.generator.generate._call_bedrock", return_value=candidate):
        result = generate_query_result_for_step(meaning, draft_mode=True)
    assert result["queries"] == ([candidate] if expected else [])
    if not expected:
        assert result["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"


def test_packaged_schemas_include_attribute_and_rebate_lookup_sources(monkeypatch):
    monkeypatch.setenv("QDRANT_ENABLED", "false")
    ddl = "\n".join(select_ddls("Check for a lookup record."))
    for source, sql in (
        ("[plandata_rx_production].[dbo].[providerattribute]", "SELECT a.thevalue FROM plandata_rx_production.dbo.providerattribute a WHERE a.attributeid = {{AttributeId}}"),
        ("[plandata_rx_production].[dbo].[memberattribute]", "SELECT a.thevalue FROM plandata_rx_production.dbo.memberattribute a WHERE {{DateOfService}} BETWEEN a.effdate AND a.termdate"),
        ("[HRX].[dbo].[NDC_Rebate_Mstr]", "SELECT a.Rebate FROM HRX.dbo.NDC_Rebate_Mstr a WHERE a.NDCKey = {{NDC}} AND {{DateOfService}} BETWEEN a.EffDate AND a.EndDate"),
    ):
        assert f"CREATE TABLE {source}" in ddl
        assert _find_invalid_table_refs(sql, ddl) == []
        assert _find_invalid_column_refs(sql, ddl) == []


def test_target_lookup_schema_is_available_when_retrieval_omits_it():
    retrieved = "CREATE TABLE [HRX].[dbo].[NDC_Mstr] ([NDCKey] char(11));"
    with patch(
        "inrules_data_agent.generator.generate.retrieve_schema_ddls", return_value=[retrieved]
    ):
        ddls = select_ddls("Check for an active NDC rebate agreement.")
    assert retrieved in ddls
    assert any("CREATE TABLE [HRX].[dbo].[NDC_Rebate_Mstr]" in ddl for ddl in ddls)


def test_api_provides_edit_id_to_member_bypass_lookup():
    sql = (
        "SELECT COUNT(*) AS MatchCount FROM HRX.dbo.MemberExclusion WITH (NOLOCK) "
        "WHERE Memid = {{MemberId}} AND Type = 'Bypass' AND Value = '1234' "
        "AND {{DateOfService}} BETWEEN EffDate AND TermDate"
    )
    with patch("inrules_data_agent.generator.generate._call_bedrock", return_value=sql) as provider:
        body = TestClient(create_app()).post("/generate_queries", json={
            "edit_id": "EditRule_1234",
            "steps": [{
                "step_number": 1,
                "business_meaning": "Check for an active member bypass entry for this edit.",
                "requires_data_query": True,
            }],
        }).json()
    assert body["step_queries"][0]["queries"] == [sql]
    assert "Current edit identifier: 1234" in provider.call_args.args[0]


def test_draft_retries_provider_attribute_when_configured_value_is_hardcoded():
    source = "[plandata_rx_production].[dbo].[providerattribute]"
    stale = f"SELECT COUNT(*) AS MatchCount FROM {source} a WITH (NOLOCK) WHERE a.thevalue = '40'"
    repaired = stale.replace("'40'", "{{ConfiguredAttributeValue}}")
    with patch(
        "inrules_data_agent.generator.generate._call_bedrock", side_effect=[stale, repaired]
    ) as provider:
        result = generate_query_result_for_step(
            "Count ProviderAttribute records where the attribute value equals the configured category value.",
            draft_mode=True,
        )
    assert result["queries"] == [repaired]
    assert "configured attribute value" in provider.call_args.args[2]


@pytest.mark.parametrize("candidate,meaning", [
    ("SELECT {{PrescriberIdQualifier}} AS PrescriberIdQualifier", "Confirm the submitted Prescriber ID Qualifier indicates NPI."),
    ("SELECT [[SubmittedCodes]] AS Codes", "Return the submitted claim codes supplied as a runtime collection."),
    ("SELECT {{BatchClaimIndicator}} AS BatchClaimIndicator", "The claim is not a batch claim."),
    ("SELECT {{ClaimTransaction.Ndc}} AS Ndc", "Current claim NDC"),
    ("SELECT {{Member.MemberId}} AS MemberId", "The resolved member identifier"),
])
def test_draft_mode_returns_safe_runtime_only_select_with_warning(candidate, meaning):
    with (
        patch(
            "inrules_data_agent.generator.generate.select_ddls",
            return_value=["CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"],
        ),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=candidate,
        ),
    ):
        result = generate_query_result_for_step(
            meaning,
            draft_mode=True,
        )

    assert result["queries"] == [candidate]
    assert result["validation_status"] == "DRAFT_REQUIRES_REVIEW"
    assert "SELECT has no table reference" in result["review_warnings"]


def test_draft_mode_does_not_return_unknown_table_candidate():
    with patch(
        "inrules_data_agent.generator.generate.select_ddls",
        return_value=["CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int NULL);"],
    ), patch(
        "inrules_data_agent.generator.generate._call_bedrock",
        return_value="SELECT Id FROM HRX.dbo.UnknownTable WITH (NOLOCK)",
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "unknown-table",
                "generation_mode": "draft",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Retrieve a value from an unresolved source.",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["step_queries"][0]
    assert result["queries"] == []
    assert result["matched"] is False
    assert result["failure_category"] == "TABLE_NOT_IN_DDL"




def test_prompt_separates_context_from_authoritative_query_task():
    message = _build_user_message(
        "Return active member rate-code values",
        "CREATE TABLE [InMemory].[dbo].[ENROLLMENT] ([RateCode] nvarchar(max));",
        description="CHIP eligibility rule",
        acceptance_criteria=["Member has active coverage", "No CHIP indicator"],
    )

    assert "RULE DESCRIPTION (overall objective only; do not import query logic):\nCHIP eligibility rule" in message
    assert "1. Member has active coverage" in message
    assert "2. No CHIP indicator" in message
    assert "DIRECTLY REFERENCED ACCEPTANCE CRITERIA (supporting context only):" in message
    assert "CURRENT DATA QUERY BUSINESS MEANING (authoritative atomic query task):" in message
    assert message.endswith("Return active member rate-code values")
    assert "Apply this information hierarchy strictly" in SYSTEM_PROMPT
    assert "project those exact mapped columns" in SYSTEM_PROMPT
    assert "do not import other acceptance-" in SYSTEM_PROMPT
    assert "Never guess semantic mappings" in SYSTEM_PROMPT
    assert "One business fact" in SYSTEM_PROMPT
    assert "no more than 40 characters" in SYSTEM_PROMPT


def test_selects_only_acceptance_criterion_referenced_by_step():
    step = Step(
        step_number=4,
        business_meaning="Retrieve SCC=05 historical source values.",
        requires_data_query=True,
        ado_criterion_ref="Acceptance Criteria 4",
    )
    criteria = ["Partial fill", "CII history", "SCC=61 history", "SCC=05 history"]

    assert _acceptance_criteria_for_step(step, criteria) == ["SCC=05 history"]


def test_omits_unreferenced_acceptance_criteria_from_query_context():
    step = Step(step_number=1, business_meaning="Retrieve one fact", requires_data_query=True)

    assert _acceptance_criteria_for_step(step, ["Unrelated flow A", "Unrelated flow B"]) is None


def test_grounded_scc_history_pattern_uses_clean_column_ownership():
    ddl = "\n".join([
        "CREATE TABLE [plandata_rx_production].[dbo].[edi_pharm_universal] ([claimid] char(15), [claimline] int, [metricqty] money, [dayssupply] int, [rxnumber] char(15), [SubmissionClarification] char(2));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] char(15), [memid] char(15), [provid] char(15), [startdate] datetime, [status] char(10), [formtype] char(15), [resubclaimid] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ([claimid] char(15), [claimline] int, [ndckey] char(11));",
        "CREATE TABLE [HRX].[dbo].[NDC_Mstr] ([NDCKey] char(11), [GCN_SeqNo] char(6));",
    ])
    sql = _grounded_business_pattern_candidate(
        "For SCC=05 Therapy Change, return same-GCN history quantity and days supply", ddl
    )

    assert sql is not None
    assert "e.SubmissionClarification" in sql
    assert "e.metricqty AS HistoryQuantity" in sql
    assert "c.status" in sql
    assert "n.GCN_SeqNo = {{GCNSeqNo}}" in sql


def test_submitted_scc_uses_runtime_request_value_not_epu_history():
    meaning = "The submitted claim Submission Clarification Code equals 20."
    unscoped_epu = (
        "SELECT e.SubmissionClarification "
        "FROM plandata_rx_production.dbo.edi_pharm_universal e WITH (NOLOCK) "
        "WHERE RTRIM(e.SubmissionClarification) = '20'"
    )
    claim_scoped_epu = unscoped_epu.replace(
        "WHERE ", "WHERE e.claimid = {{ClaimId}} AND "
    )
    runtime_value = (
        "SELECT {{SubmissionClarificationCode}} AS SubmissionClarificationCode"
    )
    historical_epu = unscoped_epu.replace(
        "submitted claim", "historical claim"
    )

    expected = [
        "submitted Submission Clarification Code must use a runtime request value, not EPU history"
    ]
    assert _find_required_business_concept_artifacts(unscoped_epu, meaning) == expected
    assert _find_required_business_concept_artifacts(claim_scoped_epu, meaning) == expected
    assert _find_required_business_concept_artifacts(runtime_value, meaning) == []
    assert _find_required_business_concept_artifacts(
        historical_epu,
        "Return the historical claim Submission Clarification Code.",
    ) == []


def test_grounded_compound_pattern_uses_prefiltered_tcns():
    ddl = "\n".join([
        "CREATE TABLE [HRX].[dbo].[COMPOUND] ([tcn] nvarchar(17), [ndc] nvarchar(50), [drug_qty] nvarchar(50));",
        "CREATE TABLE [HRX].[dbo].[NDC_Mstr] ([NDCKey] char(11), [GCN_SeqNo] char(6));",
    ])
    sql = _grounded_business_pattern_candidate(
        "Calculate historical compound quantity for the same GCN_SeqNo. The reviewed "
        "HistoricalTcns contract is prefiltered to paid PAY/WAITPAY claims, UNIVERSALC, "
        "non-reversed rows, the current member, and the DaysTillRefill date window.",
        ddl,
    )

    assert sql is not None
    assert "c.tcn IN ([[HistoricalTcns]])" in sql
    assert "n.NDCKey = c.ndc" in sql
    assert "SUM(TRY_CONVERT(decimal(29,9), c.drug_qty))" in sql


def test_grounded_same_candidate_eo_pattern_keeps_all_predicates_on_one_row():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[EO_HISTORY] ("
        "[AuthorizationId] nvarchar(max), [CardHolderId] nvarchar(max), "
        "[StartDate] datetime2, [EndDate] datetime2, [Status] nvarchar(max), "
        "[GCNSeqNo] nvarchar(max), [IT_CNT] int, "
        "[RejectEdits_EditId] nvarchar(max));"
    )

    sql = _grounded_business_pattern_candidate(
        "For the same candidate EO_history occurrence, the claim Date of Service is "
        "within the EO effective window.",
        ddl,
    )

    assert sql is not None
    assert "COUNT(DISTINCT eh.AuthorizationId) AS MatchingEoCount" in sql
    assert "eh.CardHolderId = {{MemberId}}" in sql
    assert "eh.GCNSeqNo = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}}" in sql
    assert "{{DateOfService}} BETWEEN eh.StartDate AND eh.EndDate" in sql
    assert "eh.Status = '1'" in sql
    assert "eh.RejectEdits_EditId LIKE CONCAT('%', {{RejectEditId}}, '%')" in sql
    assert "eh.IT_CNT > 0" in sql
    assert "7073" not in sql


def test_grounded_selected_partial_pattern_returns_one_reusable_latest_row():
    ddl = "\n".join([
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] "
        "([claimid] char(15), [memid] char(15), [provid] char(15), "
        "[startdate] datetime, [status] char(10), [resubclaimid] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([claimid] char(15), [claimline] int, [rxnumber] char(50), [ndckey] char(11));",
        "CREATE TABLE [plandata_rx_production].[dbo].[ClaimPartial] "
        "([claimid] char(15), [DispensingStatus] char(1), "
        "[AssociatedPrescriptionRefNumber] char(15));",
    ])

    sql = _grounded_business_pattern_candidate(
        "The submitted Associated Prescription/Service Reference Number identifies "
        "the same selected prior partial-fill history occurrence.",
        ddl,
    )

    assert sql is not None
    assert "TOP (1)" in sql
    assert "c.claimid AS SelectedPartialClaimId" in sql
    assert "c.startdate AS SelectedPartialDateOfService" in sql
    assert "RTRIM(c.status) IN ('PAID', 'PAY', 'WAITPAY')" in sql
    assert "RTRIM(c.resubclaimid) = ''" in sql
    assert "RTRIM(p.ndckey) = {{ClaimTransaction.Ndc}}" in sql
    assert "TRY_CONVERT(bigint, {{AssociatedPrescriptionRefNumber}})" in sql
    assert "ORDER BY c.startdate DESC, c.claimid DESC, p.claimline DESC" in sql
    assert "{{ClaimId}}" not in sql


def test_grounded_compound_ingredient_max_day_dose_uses_maintenance_scope():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDCMaintDetails] ("
        "[Planid] varchar(15), [EffDate] smalldatetime, [NDCKey] char(11), "
        "[GCN_SeqNo] char(6), [TC] char(3), [TermDate] smalldatetime, "
        "[MaxDayDose] varchar(15), [ChangedDate] smalldatetime);"
    )

    sql = _grounded_business_pattern_candidate(
        "For the current compound ingredient occurrence, return the applicable "
        "plan/date-effective NDCMaintDetails MaxDayDose.",
        ddl,
    )

    assert sql is not None
    assert "FROM HRX.dbo.NDCMaintDetails" in sql
    assert "nmd.NDCKey = {{IngredientNdc}}" in sql
    assert "RTRIM(nmd.Planid) = RTRIM({{PlanId}})" in sql
    assert "{{DateOfService}} BETWEEN nmd.EffDate AND nmd.TermDate" in sql
    assert "ORDER BY nmd.EffDate DESC, nmd.ChangedDate DESC" in sql
    assert "nmd.GCN_SeqNo ASC, nmd.TC ASC" in sql
    assert "NDC_Mstr" not in sql
    assert "{{ClaimTransaction.Ndc}}" not in sql
    assert "QuantityDispensed" not in sql


def test_compound_ingredient_max_day_dose_validation_rejects_current_drug_source():
    meaning = (
        "For the current compound ingredient occurrence, return the applicable "
        "plan/date-effective MaxDayDose."
    )
    wrong = (
        "SELECT n.MaxDayDose AS MaxDayDose FROM HRX.dbo.NDC_Mstr n WITH (NOLOCK) "
        "WHERE n.NDCKey = {{ClaimTransaction.Ndc}}"
    )
    corrected = (
        "SELECT TOP (1) nmd.MaxDayDose AS MaxDayDose "
        "FROM HRX.dbo.NDCMaintDetails nmd WITH (NOLOCK) "
        "WHERE nmd.NDCKey = {{IngredientNdc}} "
        "AND RTRIM(nmd.Planid) = RTRIM({{PlanId}}) "
        "AND {{DateOfService}} BETWEEN nmd.EffDate AND nmd.TermDate "
        "ORDER BY nmd.EffDate DESC, nmd.ChangedDate DESC, "
        "nmd.GCN_SeqNo ASC, nmd.TC ASC"
    )

    artifacts = _find_required_business_concept_artifacts(wrong, meaning)
    assert "compound-ingredient MaxDayDose lookup is missing NDCMaintDetails" in artifacts
    assert "compound-ingredient MaxDayDose lookup incorrectly uses NDC_Mstr" in artifacts
    assert "compound-ingredient MaxDayDose lookup is not scoped by IngredientNdc" in artifacts
    assert "compound-ingredient MaxDayDose lookup is not scoped by PlanId" in artifacts
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_grounded_effective_ingredient_desi_pattern_returns_one_attribute_bundle():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDC_DESI_Mstr] ("
        "[NDCKey] char(11), [DESI] char(1), [DESIDate] datetime, "
        "[EffDate] datetime, [EndDate] datetime, "
        "CONSTRAINT [PK_NDC_DESI_Mstr] PRIMARY KEY ([NDCKey], [EffDate], [EndDate]));"
    )

    sql = _grounded_business_pattern_candidate(
        "For the current compound ingredient, look up the date-effective "
        "NDC_DESI_Mstr row and return its DESI and DESI date values.",
        ddl,
    )

    assert sql is not None
    assert "SELECT TOP (1)" in sql
    assert "1 AS RecordFound" in sql
    assert "d.DESI AS Desi" in sql
    assert "d.DESIDate AS DesiDate" in sql
    assert "d.NDCKey = {{IngredientNdc}}" in sql
    assert "{{DateOfService}} BETWEEN d.EffDate AND d.EndDate" in sql
    assert "ORDER BY d.EffDate DESC, d.EndDate DESC" in sql
    assert "{{ClaimTransaction.Ndc}}" not in sql


def test_effective_ingredient_desi_validation_rejects_independent_attribute_lookup():
    meaning = (
        "For the same effective NDC_DESI_Mstr row found for the current compound "
        "ingredient, the DESI value is one of the configured denial values."
    )
    independent = (
        "SELECT d.DESI AS Desi FROM HRX.dbo.NDC_DESI_Mstr d WITH (NOLOCK) "
        "WHERE d.NDCKey = {{ClaimTransaction.Ndc}} "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.EndDate"
    )
    bundled = (
        "SELECT TOP (1) 1 AS RecordFound, d.DESI AS Desi, d.DESIDate AS DesiDate "
        "FROM HRX.dbo.NDC_DESI_Mstr d WITH (NOLOCK) "
        "WHERE d.NDCKey = {{IngredientNdc}} "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.EndDate "
        "ORDER BY d.EffDate DESC, d.EndDate DESC"
    )

    artifacts = _find_required_business_concept_artifacts(independent, meaning)
    assert "same effective ingredient DESI row is missing bundled outputs: RecordFound, DESIDate" in artifacts
    assert "same effective ingredient DESI lookup is not scoped by IngredientNdc" in artifacts
    assert "same effective ingredient DESI lookup does not select one row" in artifacts
    assert _find_required_business_concept_artifacts(bundled, meaning) == []


def test_effective_current_ndc_desi_validation_rejects_independent_attribute_lookup():
    meaning = (
        "The DESI value on the same date-effective NDC_DESI_Mstr record for the "
        "current NDC and DOS is an invalid value."
    )
    independent = (
        "SELECT RTRIM(d.DESI) AS DesiValue "
        "FROM HRX.dbo.NDC_DESI_Mstr d WITH (NOLOCK) "
        "WHERE d.NDCKey = {{ClaimTransaction.Ndc}} "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.EndDate "
        "AND RTRIM(d.DESI) IN ('5', '6')"
    )
    bundled = (
        "SELECT TOP (1) 1 AS RecordFound, d.DESI AS Desi, d.DESIDate AS DesiDate "
        "FROM HRX.dbo.NDC_DESI_Mstr d WITH (NOLOCK) "
        "WHERE d.NDCKey = {{ClaimTransaction.Ndc}} "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.EndDate "
        "ORDER BY d.EffDate DESC, d.EndDate DESC"
    )

    artifacts = _find_required_business_concept_artifacts(independent, meaning)
    assert "same effective current-NDC DESI row is missing bundled outputs: RecordFound, DESI, DESIDate" in artifacts
    assert "same effective current-NDC DESI lookup does not select one row" in artifacts
    assert _find_required_business_concept_artifacts(bundled, meaning) == []


def test_resolved_member_id_cannot_filter_inmemory_member_cardholder_id():
    meaning = "Return the already-resolved current member's Date of Birth."
    wrong = (
        "SELECT m.BirthDate FROM InMemory.dbo.MEMBER m "
        "WHERE m.CardholderID = {{MemberId}}"
    )
    corrected = wrong.replace("m.CardholderID", "m.MemberID")
    explicit_cardholder_lookup = wrong.replace("{{MemberId}}", "{{CardholderId}}")

    assert _find_required_business_concept_artifacts(wrong, meaning) == [
        "resolved MemberId cannot filter InMemory MEMBER.CardholderID; use MEMBER.MemberID"
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []
    assert _find_required_business_concept_artifacts(
        explicit_cardholder_lookup,
        "Return a member by the explicitly submitted CardholderId.",
    ) == []


def test_resolved_member_id_filters_enrollment_member_id_not_cardholder_id():
    meaning = (
        "Count qualifying current-member enrollment segments for the resolved current "
        "MemberId on the claim Date of Service."
    )
    wrong = (
        "SELECT COUNT(*) FROM InMemory.dbo.ENROLLMENT e "
        "WHERE e.CardholderId = {{MemberId}} "
        "AND {{DateOfService}} BETWEEN e.EffectiveDate AND e.TermDate"
    )
    corrected = wrong.replace("e.CardholderId", "e.MemberId")
    wrong_cardholder_placeholder = wrong.replace("{{MemberId}}", "{{CardholderId}}")
    explicit_cardholder_lookup = wrong_cardholder_placeholder

    assert _find_required_business_concept_artifacts(wrong, meaning) == [
        "resolved MemberId cannot filter InMemory ENROLLMENT.CardholderId; use ENROLLMENT.MemberId",
        "current-member enrollment lookup must filter ENROLLMENT.MemberId by resolved MemberId",
    ]
    assert _find_required_business_concept_artifacts(
        wrong_cardholder_placeholder, meaning
    ) == [
        "current-member enrollment lookup must filter ENROLLMENT.MemberId by resolved MemberId"
    ]
    physical_wrong = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.enrollkeys e WITH (NOLOCK) "
        "WHERE RTRIM(e.carriermemid) = {{CardholderId}} "
        "AND {{DateOfService}} BETWEEN e.effdate AND e.termdate"
    )
    physical_corrected = physical_wrong.replace(
        "RTRIM(e.carriermemid) = {{CardholderId}}",
        "RTRIM(e.memid) = {{MemberId}}",
    )

    assert _find_required_business_concept_artifacts(corrected, meaning) == []
    assert _find_required_business_concept_artifacts(physical_wrong, meaning) == [
        "current-member physical enrollment lookup must filter enrollkeys.memid by resolved MemberId"
    ]
    assert _find_required_business_concept_artifacts(physical_corrected, meaning) == []
    assert _find_required_business_concept_artifacts(
        explicit_cardholder_lookup,
        "Count enrollment segments for an explicitly submitted CardholderId.",
    ) == []


def test_grounded_carrier_member_history_resolution_preserves_source_path():
    ddl = "\n".join([
        "CREATE TABLE [plandata_rx_production].[dbo].[carriermemidhistory] "
        "([enrollid] char(15), [carriermemid] char(25));",
        "CREATE TABLE [plandata_rx_production].[dbo].[enrollkeys] "
        "([enrollid] char(15), [memid] char(15), [segtype] char(3), "
        "[termdate] smalldatetime, [effdate] smalldatetime);",
    ])

    sql = _grounded_business_pattern_candidate(
        "Submitted Cardholder ID does not resolve to a memid through "
        "carriermemidhistory enrollid and enrollkeys.",
        ddl,
    )

    assert sql is not None
    assert "JOIN plandata_rx_production.dbo.enrollkeys" in sql
    assert "ON ek.enrollid = cmh.enrollid" in sql
    assert "RTRIM(cmh.carriermemid) = {{CardholderId}}" in sql
    assert "RTRIM(ek.memid) AS MemberId" in sql
    assert "ORDER BY ek.segtype DESC, ek.termdate DESC, ek.effdate ASC" in sql
    assert "ek.carriermemid" not in sql
    assert "{{MemberId}}" not in sql


def test_grounded_member_secondary_id_resolution_uses_physical_member():
    ddl = (
        "CREATE TABLE [plandata_rx_production].[dbo].[member] "
        "([memid] char(15), [secondaryid] char(15));"
    )

    sql = _grounded_business_pattern_candidate(
        "Submitted Cardholder ID is not found as a member secondary ID "
        "with an associated memid.",
        ddl,
    )

    assert sql is not None
    assert "FROM plandata_rx_production.dbo.member" in sql
    assert "RTRIM(m.secondaryid) = {{CardholderId}}" in sql
    assert "RTRIM(m.memid) AS MemberId" in sql
    assert "InMemory" not in sql
    assert "CardholderID" not in sql


def test_member_resolution_generation_repairs_both_physical_fallback_paths_end_to_end():
    history_ddl = "\n".join([
        "CREATE TABLE [plandata_rx_production].[dbo].[carriermemidhistory] "
        "([enrollid] char(15), [carriermemid] char(25));",
        "CREATE TABLE [plandata_rx_production].[dbo].[enrollkeys] "
        "([enrollid] char(15), [memid] char(15), [segtype] char(3), "
        "[termdate] smalldatetime, [effdate] smalldatetime);",
    ])
    member_ddl = (
        "CREATE TABLE [plandata_rx_production].[dbo].[member] "
        "([memid] char(15), [secondaryid] char(15));"
    )

    with patch(
        "inrules_data_agent.generator.generate.select_ddls",
        side_effect=[[history_ddl], [member_ddl]],
    ):
        history_result = generate_query_result_for_step(
            "Submitted Cardholder ID does not resolve to a memid through "
            "carriermemidhistory enrollid and enrollkeys."
        )
        secondary_result = generate_query_result_for_step(
            "Submitted Cardholder ID is not found as a member secondary ID "
            "with an associated memid."
        )

    assert history_result["failure_category"] is None
    assert "cmh.carriermemid) = {{CardholderId}}" in history_result["queries"][0]
    assert history_result["generation_attempts"][0]["source"] == "deterministic_pattern"
    assert secondary_result["failure_category"] is None
    assert "m.secondaryid) = {{CardholderId}}" in secondary_result["queries"][0]
    assert secondary_result["generation_attempts"][0]["source"] == "deterministic_pattern"


def test_member_resolution_validation_rejects_collapsed_fallback_sources():
    history_meaning = (
        "Resolve the submitted Cardholder ID through carriermemidhistory enrollid "
        "and enrollkeys memid."
    )
    direct_only = (
        "SELECT RTRIM(e.memid) AS MemberId "
        "FROM plandata_rx_production.dbo.enrollkeys e WITH (NOLOCK) "
        "WHERE RTRIM(e.carriermemid) = {{CardholderId}}"
    )
    secondary_meaning = (
        "Resolve the submitted Cardholder ID using member secondary ID and return memid."
    )
    dto_substitute = (
        "SELECT m.MemberID FROM InMemory.dbo.MEMBER m "
        "WHERE m.CardholderID = {{CardholderId}}"
    )

    history_artifacts = _find_required_business_concept_artifacts(
        direct_only, history_meaning
    )
    assert "historical carrier-member resolution is missing carriermemidhistory" in history_artifacts
    assert "historical carrier-member resolution does not correlate enrollid" in history_artifacts
    assert _find_required_business_concept_artifacts(dto_substitute, secondary_meaning) == [
        "secondary-ID member resolution must use physical plandata member",
        "secondary-ID member resolution does not filter member.secondaryid by CardholderId",
    ]


def test_required_business_concepts_accept_approved_runtime_placeholders():
    sql = (
        "SELECT {{QuantityDispensed}} AS QuantityDispensed, n.PS AS PackageSize "
        "FROM HRX.dbo.NDC_Mstr n WITH (NOLOCK) "
        "WHERE n.NDCKey = {{ClaimTransaction.Ndc}}"
    )

    assert _find_required_business_concept_artifacts(
        sql, "The claim quantity dispensed is not an exact multiple of the package size."
    ) == []
    assert _find_required_business_concept_artifacts(
        "SELECT {{DaysSupply}} AS DaysSupply FROM InMemory.dbo.DRUG",
        "Return the current claim days supply.",
    ) == []
    assert _find_required_business_concept_artifacts(
        "SELECT cp.IntendedQuantityToBeDispensed, cp.IntendedDaysSupply "
        "FROM plandata_rx_production.dbo.ClaimPartial cp WITH (NOLOCK)",
        "Return the intended quantity and intended days supply.",
    ) == []


def test_system_prompt_honors_routed_runtime_input_query_contracts():
    assert "Honor the routed query task" in SYSTEM_PROMPT
    assert "Do not return null merely" in SYSTEM_PROMPT


def test_selected_occurrence_requires_a_correlation_key():
    meaning = "For the same selected DUR event occurrence, return the severity value."
    uncorrelated = "SELECT e.SeverityLevel FROM InMemory.dbo.EVENT e"
    correlated = (
        "SELECT e.SeverityLevel FROM InMemory.dbo.EVENT e "
        "WHERE e.NdcIndex = {{EventIndex}}"
    )

    assert _find_required_business_concept_artifacts(uncorrelated, meaning) == [
        "required business concept 'selected occurrence' is absent from the SQL"
    ]
    assert _find_required_business_concept_artifacts(correlated, meaning) == []


def test_required_business_concepts_reject_silently_incomplete_sql():
    meaning = (
        "Return same-GCN history quantity and days supply by Rx number for the current "
        "provider, with formtype UNIVERSALC and blank resubclaimid"
    )
    incomplete = "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WITH (NOLOCK) WHERE GCN_SeqNo = {{GCNSeqNo}}"

    artifacts = _find_required_business_concept_artifacts(incomplete, meaning)

    assert "required business concept 'quantity' is absent from the SQL" in artifacts
    assert "required business concept 'days supply' is absent from the SQL" in artifacts
    assert "required business concept 'Rx number' is absent from the SQL" in artifacts
    assert "required business concept 'provider scope' is absent from the SQL" in artifacts
    assert "required business concept 'form type' is absent from the SQL" in artifacts
    assert "required business concept 'reversal status' is absent from the SQL" in artifacts
    assert not any("'GCN'" in artifact for artifact in artifacts)


def test_provider_scope_must_be_a_history_filter_not_only_an_output():
    meaning = "Return the oldest prescription for the current provider and Rx number."
    projection_only = (
        "SELECT h.ProviderId, h.RxNumber FROM InMemory.dbo.MEMBER_HISTORY h "
        "WHERE h.RxNumber = {{RxNumber}}"
    )

    assert _find_required_business_concept_artifacts(projection_only, meaning) == [
        "required business concept 'provider scope' is absent from the SQL"
    ]


def test_required_business_concepts_preserve_primary_before_fallback():
    meaning = (
        "Read the plan/date-effective NDCMaintDetails value first; when it is missing "
        "or zero use NDCParameters as the fallback."
    )
    fallback_only = (
        "SELECT p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'DEA_DAYS_2'"
    )

    assert _find_required_business_concept_artifacts(fallback_only, meaning) == [
        "required primary source 'NDCMaintDetails' is absent from the SQL"
    ]


def test_date_sensitive_parameter_requires_effective_evaluation_window():
    meaning = (
        "Return the configured retention threshold used to evaluate the current "
        "transaction timestamp."
    )
    unscoped = (
        "SELECT p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'RetentionThreshold'"
    )
    placeholder_window = (
        "SELECT [p].[PARAMETER_VALUE] FROM [HRX].[dbo].[NDCParameters] [p] WITH (NOLOCK) "
        "WHERE [p].[PARAMETER_NAME] = 'RetentionThreshold' "
        "AND {{EvaluationDate}} BETWEEN [p].[EFFDATE] AND [p].[ENDDATE]"
    )
    current_date_window = (
        "SELECT p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'RetentionThreshold' "
        "AND p.EFFDATE <= CONVERT(date, GETDATE()) "
        "AND p.ENDDATE >= CONVERT(date, GETDATE())"
    )

    assert _find_required_business_concept_artifacts(unscoped, meaning) == [
        "date-sensitive NDCParameters lookup is missing its EFFDATE/ENDDATE evaluation window"
    ]
    assert _find_required_business_concept_artifacts(placeholder_window, meaning) == []
    assert _find_required_business_concept_artifacts(current_date_window, meaning) == []


def test_member_attribute_task_requires_application_to_the_member_record():
    meaning = (
        "Count the current member's configured member attribute whose AttributeId and "
        "TheValue match configured values, is active on DateOfService, and has an "
        "attribute effective date equal to DateOfService."
    )
    configuration_only = (
        "SELECT COUNT(*) AS ParameterCount FROM HRX.dbo.NDCParameters p "
        "WHERE p.PARAMETER_NAME IN ('AttributeId', 'AttributeValue')"
    )
    complete = (
        "SELECT COUNT(*) AS MemberAttributeCount "
        "FROM plandata_rx_production.dbo.memberattribute ma "
        "JOIN HRX.dbo.NDCParameters aid ON ma.AttributeId = aid.PARAMETER_VALUE "
        "JOIN HRX.dbo.NDCParameters av ON ma.TheValue = av.PARAMETER_VALUE "
        "WHERE ma.memid = {{MemberId}} "
        "AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate "
        "AND ma.effdate = {{DateOfService}} "
        "AND {{DateOfService}} BETWEEN aid.EFFDATE AND aid.ENDDATE "
        "AND {{DateOfService}} BETWEEN av.EFFDATE AND av.ENDDATE"
    )

    rejected = _find_required_business_concept_artifacts(
        configuration_only,
        meaning,
        consumer_contract='GetDataQueryIntFunc(FieldName:"MemberAttributeCount")',
    )
    assert "member-attribute task is missing the memberattribute source" in rejected
    assert (
        "SQL output does not match required consumer fields: MemberAttributeCount"
        in rejected
    )
    assert _find_required_business_concept_artifacts(
        complete,
        meaning,
        consumer_contract='GetDataQueryIntFunc(FieldName:"MemberAttributeCount")',
    ) == []


@pytest.mark.parametrize(
    "window",
    [
        "ma.effdate <= {{DateOfService}} AND ma.termdate >= {{DateOfService}}",
        "{{DateOfService}} >= ma.effdate AND {{DateOfService}} <= ma.termdate",
        "{{DateOfService}} BETWEEN ma.effdate AND ma.termdate",
    ],
    ids=["column-first", "runtime-first", "between"],
)
def test_member_attribute_dos_window_accepts_valid_orientation(window):
    meaning = "Count the current member's member attribute active on DateOfService."
    sql = (
        "SELECT COUNT(*) AS MemberAttributeCount "
        "FROM plandata_rx_production.dbo.memberattribute ma "
        "WHERE ma.memid = {{MemberId}} AND " + window
    )

    assert (
        "memberattribute lookup is missing its DateOfService effective/termination window"
        not in _find_required_business_concept_artifacts(sql, meaning)
    )


@pytest.mark.parametrize(
    "window",
    [
        "ma.effdate >= {{DateOfService}} AND ma.termdate <= {{DateOfService}}",
        "ma.effdate <= {{DateOfService}} OR ma.termdate >= {{DateOfService}}",
    ],
    ids=["reversed", "disjunctive"],
)
def test_member_attribute_dos_window_rejects_invalid_orientation(window):
    meaning = "Count the current member's member attribute active on DateOfService."
    sql = (
        "SELECT COUNT(*) AS MemberAttributeCount "
        "FROM plandata_rx_production.dbo.memberattribute ma "
        "WHERE ma.memid = {{MemberId}} AND (" + window + ")"
    )

    assert (
        "memberattribute lookup is missing its DateOfService effective/termination window"
        in _find_required_business_concept_artifacts(sql, meaning)
    )


def test_member_attribute_predicates_must_belong_to_memberattribute():
    meaning = (
        "Count the current member's configured member attribute whose AttributeId and "
        "attribute value match configured values and is active on DateOfService."
    )
    wrong_owner = (
        "SELECT COUNT(*) AS MemberAttributeCount "
        "FROM plandata_rx_production.dbo.memberattribute ma "
        "JOIN HRX.dbo.NDCParameters p ON p.PARAMETER_VALUE = p.PARAMETER_TITLE "
        "WHERE p.MemberId = {{MemberId}} "
        "AND {{DateOfService}} BETWEEN p.EFFDATE AND p.ENDDATE"
    )

    artifacts = _find_required_business_concept_artifacts(wrong_owner, meaning)
    assert "memberattribute lookup is not correlated to the resolved MemberId" in artifacts
    assert "memberattribute lookup is missing its DateOfService effective/termination window" in artifacts
    assert "memberattribute AttributeId is not matched to configured attribute-ID data" in artifacts
    assert "memberattribute value is not matched to configured attribute-value data" in artifacts


def test_medical_diagnosis_history_requires_member_list_and_configured_lookback():
    meaning = (
        "Count member medical diagnosis history whose diagnosis code is in the Malignant "
        "Cancer DiagnosisList within configured Cancer_Diagnosis_LookBack_Days of DateOfService."
    )
    configuration_only = (
        "SELECT COUNT(*) AS DiagnosisListCount FROM HRX.dbo.DiagnosisList dl "
        "WHERE dl.diagnosis_type = 'Malignant Cancer'"
    )
    complete = (
        "SELECT COUNT(*) AS MalignantCancerMedicalDiagnosisHistoryCount "
        "FROM IPA.dbo.meddiagnosis md "
        "JOIN HRX.dbo.DiagnosisList dl ON md.diagcode = dl.diagnosis_code "
        "JOIN HRX.dbo.NDCParameters p ON p.PARAMETER_NAME = "
        "'Cancer_Diagnosis_LookBack_Days' "
        "WHERE md.memid = {{MemberId}} "
        "AND md.DiagnosisDate >= DATEADD(day, -TRY_CONVERT(int, p.PARAMETER_VALUE), "
        "{{DateOfService}}) AND md.DiagnosisDate <= {{DateOfService}}"
    )

    rejected = _find_required_business_concept_artifacts(configuration_only, meaning)
    assert "medical-diagnosis-history task is missing its history source" in rejected
    assert "medical-diagnosis-history task is missing its configured lookback source" in rejected
    assert _find_required_business_concept_artifacts(
        complete,
        meaning,
        expected_return_fields=["MalignantCancerMedicalDiagnosisHistoryCount"],
    ) == []


@pytest.mark.parametrize(
    "date_predicate",
    [
        "md.DiagnosisDate >= DATEADD(day, -TRY_CONVERT(int, p.PARAMETER_VALUE), "
        "{{DateOfService}}) AND md.DiagnosisDate <= {{DateOfService}}",
        "DATEADD(day, -TRY_CONVERT(int, p.PARAMETER_VALUE), {{DateOfService}}) "
        "<= md.DiagnosisDate AND {{DateOfService}} >= md.DiagnosisDate",
        "md.DiagnosisDate BETWEEN DATEADD(day, "
        "-TRY_CONVERT(int, p.PARAMETER_VALUE), {{DateOfService}}) "
        "AND {{DateOfService}}",
    ],
    ids=["column-first", "operand-reversed", "between"],
)
def test_medical_diagnosis_lookback_accepts_retrospective_interval(date_predicate):
    sql, meaning = _medical_diagnosis_lookback_case(date_predicate)

    assert (
        "medical diagnosis date does not apply the configured lookback to DateOfService"
        not in _find_required_business_concept_artifacts(sql, meaning)
    )


@pytest.mark.parametrize(
    "date_predicate",
    [
        "md.DiagnosisDate >= DATEADD(day, TRY_CONVERT(int, p.PARAMETER_VALUE), "
        "{{DateOfService}}) AND md.DiagnosisDate <= {{DateOfService}}",
        "md.DiagnosisDate <= DATEADD(day, -TRY_CONVERT(int, p.PARAMETER_VALUE), "
        "{{DateOfService}}) AND md.DiagnosisDate >= {{DateOfService}}",
        "md.DiagnosisDate >= DATEADD(day, -TRY_CONVERT(int, p.PARAMETER_VALUE), "
        "{{DateOfService}})",
        "md.DiagnosisDate <= {{DateOfService}}",
        "md.DiagnosisDate >= DATEADD(day, -TRY_CONVERT(int, p.PARAMETER_VALUE), "
        "{{DateOfService}}) OR md.DiagnosisDate <= {{DateOfService}}",
    ],
    ids=[
        "positive-dateadd",
        "reversed-inequalities",
        "missing-upper",
        "missing-lower",
        "disjunctive-bounds",
    ],
)
def test_medical_diagnosis_lookback_rejects_invalid_interval(date_predicate):
    sql, meaning = _medical_diagnosis_lookback_case(date_predicate)

    assert (
        "medical diagnosis date does not apply the configured lookback to DateOfService"
        in _find_required_business_concept_artifacts(sql, meaning)
    )


def _medical_diagnosis_lookback_case(date_predicate):
    meaning = (
        "Count member medical diagnosis history whose diagnosis code is in the Malignant "
        "Cancer DiagnosisList within configured Cancer_Diagnosis_LookBack_Days of DateOfService."
    )
    sql = (
        "SELECT COUNT(*) AS MalignantCancerMedicalDiagnosisHistoryCount "
        "FROM IPA.dbo.meddiagnosis md "
        "JOIN HRX.dbo.DiagnosisList dl ON md.diagcode = dl.diagnosis_code "
        "JOIN HRX.dbo.NDCParameters p ON p.PARAMETER_NAME = "
        "'Cancer_Diagnosis_LookBack_Days' "
        "WHERE md.memid = {{MemberId}} AND " + date_predicate
    )
    return sql, meaning


def test_diagnosis_list_display_only_filter_is_atomic_to_diagnosis_value_set():
    meaning = "Return active Malignant Cancer diagnosis-list codes."
    criteria = "Use DiagnosisList where Display_Only = 'N'."
    missing = (
        "SELECT dl.diagnosis_code AS ItemValue FROM HRX.dbo.DiagnosisList dl "
        "WHERE dl.diagnosis_type = 'Malignant Cancer'"
    )
    complete = missing + " AND dl.Display_Only = 'N'"

    assert _find_required_business_concept_artifacts(
        missing, meaning, acceptance_criteria=criteria
    ) == ["DiagnosisList lookup is missing Display_Only = 'N'"]
    assert _find_required_business_concept_artifacts(
        complete, meaning, acceptance_criteria=criteria
    ) == []


def test_each_configured_parameter_alias_requires_its_own_dos_window():
    meaning = (
        "Count active coverage on DateOfService using configured STANDARD_PLAN and "
        "PEBC_CoverageCode values."
    )
    one_window = (
        "SELECT COUNT(*) AS CoverageCount FROM HRX.dbo.NDCParameters std "
        "JOIN HRX.dbo.NDCParameters pebc ON pebc.PARAMETER_NAME = 'PEBC_CoverageCode' "
        "WHERE std.PARAMETER_NAME = 'STANDARD_PLAN' "
        "AND {{DateOfService}} BETWEEN std.EFFDATE AND std.ENDDATE"
    )
    both_windows = one_window + (
        " AND {{DateOfService}} BETWEEN pebc.EFFDATE AND pebc.ENDDATE"
    )

    assert (
        "NDCParameters alias pebc is missing its DateOfService EFFDATE/ENDDATE window"
        in _find_required_business_concept_artifacts(one_window, meaning)
    )
    assert _find_required_business_concept_artifacts(both_windows, meaning) == []


def test_equivalent_drugoverride_identifier_wording_is_enforced():
    meaning = (
        "The current drug has an active DrugOverrides match on DateOfService, matched by "
        "NDC, GcnSeqNo, GCN, HICL_SeqNO, or HIC3."
    )
    incomplete = (
        "SELECT COUNT(*) AS OverrideCount FROM HRX.dbo.DrugOverrides d "
        "WHERE d.NDCKey = {{NDC}} OR d.GCN_SeqNo = {{GCNSeqNo}} OR d.HIC3 = {{HIC3}}"
    )

    assert "explicit lookup alternatives are missing: HICL_SeqNo, GCN" in (
        _find_required_business_concept_artifacts(incomplete, meaning)
    )


def test_same_step_consumer_owns_runtime_arithmetic_but_not_query_outputs():
    meaning = (
        "Use unit-dose MEQ quantity multiplied by quantity dispensed and divided by days "
        "supply, compared with the configured threshold."
    )
    sql = (
        "SELECT m.MEQ AS UnitDoseMeqQuantity, p.DEC_PARAM_VAL AS MeqMaxUnits "
        "FROM HRX.dbo.MEQ m CROSS JOIN HRX.dbo.NDCParameters p "
        "WHERE m.GCN_SEQNO = {{GCNSeqNo}} AND p.PARAMETER_NAME = 'MEQ_MAX_UNITS'"
    )
    consumer = (
        'GetDataQueryDecimalFunc(FieldName:"UnitDoseMeqQuantity") * '
        'ClaimRequest.Quantity / ClaimRequest.DaysSupply >= '
        'GetDataQueryDecimalFunc(FieldName:"MeqMaxUnits")'
    )

    artifacts = _find_required_business_concept_artifacts(
        sql, meaning, consumer_contract=consumer
    )
    assert not any("'quantity'" in artifact or "'days supply'" in artifact for artifact in artifacts)
    wrong_alias = sql.replace("MeqMaxUnits", "MaxUnits")
    assert "SQL output does not match required consumer fields: MeqMaxUnits" in (
        _find_required_business_concept_artifacts(
            wrong_alias, meaning, consumer_contract=consumer
        )
    )


def test_incoming_pharmacy_claim_wording_requires_provider_scope():
    sql = "SELECT diagnosis_code AS ItemValue FROM HRX.dbo.DiagnosisList"
    assert _find_required_business_concept_artifacts(
        sql, "Return incoming pharmacy claim diagnosis-list values."
    ) == ["required business concept 'provider scope' is absent from the SQL"]


@pytest.mark.parametrize("draft_mode", [False, True], ids=["strict", "draft"])
@pytest.mark.parametrize(
    ("meaning", "candidate", "ddl", "consumer", "expected_warning"),
    [
        (
            "Count the current member's configured member attribute active on DateOfService.",
            "SELECT COUNT(*) AS SpenddownParameterCount FROM HRX.dbo.NDCParameters WITH (NOLOCK)",
            "CREATE TABLE HRX.dbo.NDCParameters (PARAMETER_NAME varchar(50));",
            'GetDataQueryIntFunc(FieldName:"SpenddownMemberAttributeCount")',
            "The lookup requires its data source: memberattribute",
        ),
        (
            "Count the current member's configured OBRA member attribute active on DateOfService.",
            "SELECT COUNT(*) AS ObraParameterCount FROM HRX.dbo.NDCParameters WITH (NOLOCK)",
            "CREATE TABLE HRX.dbo.NDCParameters (PARAMETER_NAME varchar(50));",
            'GetDataQueryIntFunc(FieldName:"ObraMemberAttributeCount")',
            "The lookup requires its data source: memberattribute",
        ),
        (
            "Count member medical diagnosis history in the configured Cancer lookback from DateOfService.",
            "SELECT COUNT(*) AS MalignantCancerDxListCount FROM HRX.dbo.DiagnosisList WITH (NOLOCK)",
            "CREATE TABLE HRX.dbo.DiagnosisList (diagnosis_type varchar(50));",
            'GetDataQueryIntFunc(FieldName:"MalignantCancerMedicalDiagnosisHistoryCount")',
            "member diagnosis-history lookup has no supported diagnosis-history source",
        ),
        (
            "Count the current member's configured PACE member attribute active on DateOfService.",
            "SELECT COUNT(*) AS PaceAttributeConfigCount FROM HRX.dbo.NDCParameters WITH (NOLOCK)",
            "CREATE TABLE HRX.dbo.NDCParameters (PARAMETER_NAME varchar(50));",
            'GetDataQueryIntFunc(FieldName:"PaceMemberAttributeMatchCount")',
            "The lookup requires its data source: memberattribute",
        ),
        (
            "Count active DrugOverrides rows matched by NDC, GcnSeqNo, GCN, HICL_SeqNO, or HIC3.",
            "SELECT COUNT(*) AS OverrideCount FROM HRX.dbo.DrugOverrides WITH (NOLOCK) "
            "WHERE NDCKey = {{NDC}} OR GCN_SeqNo = {{GCNSeqNo}} OR HIC3 = {{HIC3}}",
            "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] varchar(11), "
            "[GCN_SeqNo] varchar(6), [HIC3] varchar(3));",
            'GetDataQueryIntFunc(FieldName:"OverrideCount")',
            "explicit lookup alternatives are missing: HICL_SeqNo, GCN",
        ),
    ],
    ids=[
        "spenddown-config-only",
        "obra-config-only",
        "cancer-config-only",
        "pace-config-only",
        "enumerated-drugoverride-incomplete",
    ],
)
def test_generation_never_validates_incomplete_atomic_business_coverage(
    draft_mode, meaning, candidate, ddl, consumer, expected_warning
):
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=candidate),
    ):
        result = generate_query_result_for_step(
            meaning,
            consumer_contract=consumer,
            draft_mode=draft_mode,
        )

    assert result["validation_status"] != "VALIDATED"
    if expected_warning.startswith("The lookup requires its data source:"):
        assert result["queries"] == []
        assert result["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"
        assert result["failure_reason"] == expected_warning
    elif draft_mode:
        assert result["queries"] == [candidate]
        assert expected_warning in result["review_warnings"]
    else:
        assert result["queries"] == []
        assert result["failure_category"] == "VALIDATION_REJECTED"


def test_current_plus_prior_aggregate_excludes_current_claim_id():
    meaning = (
        "Calculate total quantity as the current quantity plus the summed prior paid "
        "partial-fill history quantity."
    )
    aggregate = (
        "SELECT {{QuantityDispensed}} + COALESCE(SUM(e.metricqty), 0) AS TotalQuantity "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.edi_pharm_universal e WITH (NOLOCK) "
        "ON e.claimid = c.claimid "
        "WHERE RTRIM(c.status) IN ('PAID', 'WAITPAY', 'PAY')"
    )
    ambiguous = aggregate + " AND c.claimid <> {{ClaimId}}"
    corrected = aggregate + " AND c.claimid <> {{CurrentClaimId}}"

    expected = [
        "current-plus-prior aggregate does not exclude the semantic CurrentClaimId"
    ]
    assert _find_required_business_concept_artifacts(aggregate, meaning) == expected
    assert _find_required_business_concept_artifacts(ambiguous, meaning) == expected
    assert _find_required_business_concept_artifacts(corrected, meaning) == []
    assert _find_required_business_concept_artifacts(
        aggregate,
        "Sum prior paid partial-fill history quantity without adding a current value.",
    ) == []


def test_active_parameter_window_preserves_nullable_date_defaults():
    meaning = (
        "Return the active default threshold parameter for the claim date of service."
    )
    bare_window = (
        "SELECT p.DEC_PARAM_VAL FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'DefaultThreshold' "
        "AND {{DateOfService}} BETWEEN p.EFFDATE AND p.ENDDATE"
    )
    open_ended_window = (
        "SELECT p.DEC_PARAM_VAL FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'DefaultThreshold' "
        "AND {{DateOfService}} BETWEEN "
        "ISNULL(p.EFFDATE, {{MinDate}}) AND ISNULL(p.ENDDATE, {{MaxDate}})"
    )

    assert _find_required_business_concept_artifacts(bare_window, meaning) == [
        "active NDCParameters lookup is missing nullable EFFDATE/ENDDATE open-ended defaults"
    ]
    assert _find_required_business_concept_artifacts(open_ended_window, meaning) == []


def test_active_drug_override_requires_date_of_service_window():
    meaning = (
        "Resolve the active threshold override for the current drug on the date of service."
    )
    unscoped = (
        "SELECT d.Type FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.NDCKey = {{ClaimTransaction.Ndc}}"
    )
    scoped = unscoped + (
        " AND {{DateOfService}} BETWEEN d.EffDate AND d.TermDate"
    )

    assert _find_required_business_concept_artifacts(unscoped, meaning) == [
        "active DrugOverrides lookup is missing its DateOfService EffDate/TermDate window"
    ]
    assert _find_required_business_concept_artifacts(scoped, meaning) == []


def test_active_configuration_lookup_does_not_requery_current_claim_amount():
    meaning = (
        "Compare the current claim amount paid to the active configured threshold."
    )
    mixed = (
        "SELECT c.totalpaid, p.DEC_PARAM_VAL "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN HRX.dbo.NDCParameters p WITH (NOLOCK) ON 1 = 1 "
        "WHERE c.memid = {{MemberId}} AND c.startdate = {{DateOfService}} "
        "AND p.PARAMETER_NAME = 'DefaultThreshold' "
        "AND {{DateOfService}} BETWEEN "
        "ISNULL(p.EFFDATE, {{MinDate}}) AND ISNULL(p.ENDDATE, {{MaxDate}})"
    )
    configuration_only = (
        "SELECT p.DEC_PARAM_VAL AS ThresholdAmount "
        "FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'DefaultThreshold' "
        "AND {{DateOfService}} BETWEEN "
        "ISNULL(p.EFFDATE, {{MinDate}}) AND ISNULL(p.ENDDATE, {{MaxDate}})"
    )

    mixed_artifacts = _find_required_business_concept_artifacts(mixed, meaning)
    assert (
        "active configuration lookup re-reads a current-claim runtime value from physical claim history"
        in mixed_artifacts
    )
    assert _find_required_business_concept_artifacts(configuration_only, meaning) == []


def test_non_date_sensitive_parameter_does_not_require_effective_window():
    sql = (
        "SELECT p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'RetryLimit'"
    )

    assert _find_required_business_concept_artifacts(
        sql, "Return the configured retry-limit parameter."
    ) == []


def test_paid_physical_history_rejects_non_paid_statuses():
    meaning = "Count paid, non-reversed historical claims for the member."
    sql = (
        "SELECT COUNT(*) AS PaidHistoryCount "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "WHERE RTRIM(c.status) IN ('PAID', 'PAY', 'WAITPAY', 'DENY', 'WAITDENY', 'REV') "
        "AND RTRIM(c.resubclaimid) = ''"
    )

    assert _find_required_business_concept_artifacts(sql, meaning) == [
        "paid physical claim history includes non-paid statuses: DENY, REV, WAITDENY"
    ]


def test_required_like_and_same_period_semantics_are_preserved():
    meaning = (
        "Return history in the same vaccine season where override Type LIKE "
        "'%Vaccine%' and both dates use the same effective period."
    )
    exact_and_history_only = (
        "SELECT mh.GCNSeqNo FROM InMemory.dbo.MEMBER_HISTORY mh "
        "JOIN HRX.dbo.DrugOverrides d WITH (NOLOCK) ON d.GCN_SeqNo = mh.GCNSeqNo "
        "WHERE d.Type = 'Vaccine' "
        "AND mh.DateOfService BETWEEN d.EffDate AND d.TermDate"
    )
    artifacts = _find_required_business_concept_artifacts(
        exact_and_history_only, meaning
    )

    assert "required comparison operator 'LIKE' is absent from the SQL" in artifacts
    assert (
        "same-period lookup does not bind the incoming date to an effective window"
        in artifacts
    )


def test_wildcard_configuration_discriminator_requires_like_and_effective_window():
    meaning = (
        "Determine whether the current drug has an active threshold override for the "
        "claim date of service."
    )
    literal_equality = (
        "SELECT COUNT(*) AS OverrideCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE RTRIM(d.Type) = 'Claim_Threshold_Amount_%' "
        "AND d.NDCKey = {{ClaimTransaction.Ndc}}"
    )
    corrected = (
        "SELECT COUNT(*) AS OverrideCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE RTRIM(d.Type) LIKE 'Claim_Threshold_Amount_%' "
        "AND d.NDCKey = {{ClaimTransaction.Ndc}} "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.TermDate"
    )

    assert _find_required_business_concept_artifacts(literal_equality, meaning) == [
        "configuration discriminator containing SQL wildcards must use LIKE rather than equality",
        "active DrugOverrides lookup is missing its DateOfService EffDate/TermDate window",
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_current_drug_override_exclusion_requires_all_identifiers_and_active_window():
    meaning = "Check that the current prescription is not on the configured exclusion list."
    ndc_only = (
        "SELECT COUNT(*) AS ExclusionCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = 'State_Exclusion_List' "
        "AND RTRIM(d.NDCKey) = {{ClaimTransaction.Ndc}}"
    )
    corrected = (
        "SELECT COUNT(*) AS ExclusionCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = 'State_Exclusion_List' "
        "AND (RTRIM(d.NDCKey) = {{ClaimTransaction.Ndc}} "
        "OR RTRIM(d.GCN_SeqNo) = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}} "
        "OR RTRIM(d.HIC3) = {{ClaimRequest.DrugRequested.HIC3.Code}}) "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.TermDate"
    )

    assert _find_required_business_concept_artifacts(ndc_only, meaning) == [
        "DrugOverrides exclusion lookup is missing current-drug alternatives: GCN_SeqNo, HIC3",
        "DrugOverrides exclusion lookup is missing its DateOfService EffDate/TermDate window",
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_current_drug_override_exclusion_requires_or_alternatives():
    meaning = "Return an active exclusion for the incoming drug."
    sql = (
        "SELECT COUNT(*) AS ExclusionCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.NDCKey = {{Ndc}} "
        "AND d.GCN_SeqNo = {{GcnSeqNo}} "
        "AND d.HIC3 = {{Hic3}} "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.TermDate"
    )

    assert _find_required_business_concept_artifacts(sql, meaning) == [
        "DrugOverrides exclusion identifiers are not combined as NDC/GCN/HIC3 alternatives"
    ]


def test_current_member_attribute_guard_requires_source_member_and_window():
    meaning = (
        "The current member has an active member attribute where AttributeId equals the "
        "configured identifier and TheValue equals the configured value on the date of service."
    )
    configuration_only = (
        "SELECT p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'PACE_Attribute'"
    )
    correlated = (
        "SELECT COUNT(*) AS MemberAttributeCount FROM IPA.dbo.memberattribute ma WITH (NOLOCK) "
        "WHERE ma.memid = {{MemberId}} "
        "AND ma.attributeid = {{ConfiguredAttributeId}} "
        "AND ma.thevalue = {{ConfiguredAttributeValue}} "
        "AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate"
    )

    assert "current member-attribute lookup has no supported memberattribute source" in (
        _find_required_business_concept_artifacts(configuration_only, meaning)
    )
    assert _find_required_business_concept_artifacts(correlated, meaning) == []
    reversed_window = correlated.replace(
        "{{DateOfService}} BETWEEN ma.effdate AND ma.termdate",
        "ma.effdate BETWEEN {{DateOfService}} AND ma.termdate",
    )
    assert "correctly oriented DOS window" in " ".join(
        _find_required_business_concept_artifacts(reversed_window, meaning)
    )
    assert _find_required_business_concept_artifacts(
        "SELECT COUNT(*) FROM IPA.dbo.memberattribute ma WITH (NOLOCK) "
        "WHERE ma.memid = {{MemberId}} "
        "AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate",
        "The current member has an active member attribute on the date of service.",
    ) == []


def test_member_diagnosis_history_guard_rejects_configuration_only_and_unbounded_sql():
    meaning = (
        "No member medical diagnosis history record has a diagnosis code in the Malignant "
        "Cancer DiagnosisList within the configured lookback from the date of service."
    )
    configuration_only = (
        "SELECT dl.diagnosis_code FROM HRX.dbo.DiagnosisList dl WITH (NOLOCK) "
        "WHERE dl.diagnosis_type = 'Malignant Cancer'"
    )
    correlated = (
        "SELECT COUNT(*) AS DiagnosisHistoryCount FROM IPA.dbo.meddiagnosis md WITH (NOLOCK) "
        "JOIN HRX.dbo.DiagnosisList dl WITH (NOLOCK) "
        "ON md.diagnosis_code = dl.diagnosis_code "
        "WHERE md.memberid = {{MemberId}} AND md.diagnosis_date BETWEEN "
        "DATEADD(day, -{{DiagnosisLookbackDays}}, {{DateOfService}}) AND {{DateOfService}}"
    )

    assert _find_required_business_concept_artifacts(configuration_only, meaning) == [
        "member diagnosis-history lookup has no supported diagnosis-history source"
    ]
    assert _find_required_business_concept_artifacts(correlated, meaning) == []
    assert "member diagnosis-history lookup is missing a bounded retrospective lookback" in (
        _find_required_business_concept_artifacts(
            correlated.split(" AND md.diagnosis_date", 1)[0], meaning
        )
    )


def test_explicit_drug_override_identifiers_require_owned_runtime_or_alternatives():
    meaning = "Match DrugOverrides by NDC, GcnSeqNo, GCN, HICL_SeqNO, or HIC3."
    incomplete = (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) WHERE "
        "d.NDCKey = {{ClaimTransaction.Ndc}} OR "
        "d.GCN_SeqNo = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}} OR "
        "d.HIC3 = {{ClaimRequest.DrugRequested.HIC3.Code}}"
    )
    known_identifiers = meaning.replace(", GCN, HICL_SeqNO", "")
    wrong_topology = incomplete.replace(" OR d.GCN_SeqNo", " AND d.GCN_SeqNo")

    assert _find_required_business_concept_artifacts(incomplete, meaning) == [
        "DrugOverrides lookup is missing matching-runtime alternatives: GCN, HICL_SeqNO"
    ]
    assert _find_required_business_concept_artifacts(incomplete, known_identifiers) == []
    assert _find_required_business_concept_artifacts(wrong_topology, known_identifiers)


def test_drug_override_guard_requires_one_exact_owned_positive_or_group():
    meaning = "Match DrugOverrides by NDC, GCN, or HIC3."
    positive = (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = 'List' AND (d.NDCKey = {{Ndc}} OR "
        "d.GCN_SeqNo = {{GcnSeqNo}} OR d.HIC3 = {{Hic3}})"
    )
    invalid = (
        "SELECT 1 FROM HRX.dbo.NDCParameters p WITH (NOLOCK)",
        positive.replace("d.Type = 'List'", "d.Notes = 'NDC OR GCN OR HIC3'").replace(
            " OR d.GCN_SeqNo", " AND d.GCN_SeqNo"
        ),
        positive.replace(
            "d.Type = 'List' AND (d.NDCKey = {{Ndc}} OR ",
            "d.NDCKey = {{Ndc}} AND (",
        ),
        positive.replace("(d.NDCKey", "NOT (d.NDCKey"),
        positive.replace(
            "d.HIC3 = {{Hic3}})",
            "d.HIC3 = {{Hic3}} OR d.Type = {{OverrideType}})",
        ),
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "JOIN HRX.dbo.DrugOverrides x WITH (NOLOCK) ON d.NDCKey = {{Ndc}} "
        "OR x.GCN_SeqNo = {{GcnSeqNo}} WHERE d.HIC3 = {{Hic3}}",
    )

    assert _find_atomic_source_guard_artifacts(positive, meaning) == []
    assert _find_atomic_source_guard_artifacts(
        positive.replace("d.", "DrugOverrides.").replace(" d WITH", " WITH"),
        meaning,
    ) == []
    assert _find_atomic_source_guard_artifacts(
        positive.replace("d.", "").replace(" d WITH", " WITH"), meaning
    ) == []
    assert all(_find_atomic_source_guard_artifacts(sql, meaning) for sql in invalid)
    assert _find_atomic_source_guard_artifacts(invalid[0], meaning) == [
        "explicit DrugOverrides identifier lookup has no DrugOverrides source"
    ]


def test_member_attribute_guard_uses_mandatory_same_select_predicates():
    meaning = "The current member has an active memberattribute on the date of service."
    positive = (
        "SELECT COUNT(*) FROM IPA.dbo.memberattribute ma WITH (NOLOCK) "
        "WHERE ma.memid = {{MemberId}} AND "
        "{{DateOfService}} BETWEEN ma.effdate AND ma.termdate"
    )
    invalid = (
        "SELECT CASE WHEN ma.memid = {{MemberId}} AND {{DateOfService}} BETWEEN "
        "ma.effdate AND ma.termdate THEN 1 END FROM IPA.dbo.memberattribute ma WITH (NOLOCK)",
        positive.replace(" AND {{DateOfService}}", " OR {{DateOfService}}"),
        "SELECT COUNT(*) FROM IPA.dbo.memberattribute ma WITH (NOLOCK) WHERE EXISTS "
        "(SELECT 1 FROM IPA.dbo.memberattribute x WITH (NOLOCK) WHERE "
        "x.memid = {{MemberId}} AND {{DateOfService}} BETWEEN x.effdate AND x.termdate)",
        "SELECT COUNT(*) FROM HRX.dbo.NDCParameters p WITH (NOLOCK) CROSS JOIN "
        "IPA.dbo.memberattribute ma WITH (NOLOCK) WHERE ma.memid = {{MemberId}} "
        "AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate",
    )

    assert _find_atomic_source_guard_artifacts(positive, meaning) == []
    assert _find_atomic_source_guard_artifacts(
        positive.replace("ma.", "").replace(" ma WITH", " WITH"), meaning
    ) == []
    assert all(_find_atomic_source_guard_artifacts(sql, meaning) for sql in invalid)


def test_member_attribute_config_requires_semantic_runtime_or_owned_parameter():
    meaning = (
        "The current member has a memberattribute whose AttributeId and TheValue match "
        "their configured values on the date of service."
    )
    base = (
        "SELECT COUNT(*) FROM IPA.dbo.memberattribute ma WITH (NOLOCK) WHERE "
        "ma.memid = {{MemberId}} AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate "
    )
    bad = base + "AND ma.attributeid = {{EditId}} AND ma.thevalue = {{ConfiguredAttributeId}}"
    runtime = base + (
        "AND ma.attributeid = {{ConfiguredAttributeId}} "
        "AND ma.thevalue = {{ConfiguredAttributeValue}}"
    )
    parameter = (
        "SELECT COUNT(*) FROM IPA.dbo.memberattribute ma WITH (NOLOCK) JOIN "
        "HRX.dbo.NDCParameters p WITH (NOLOCK) ON ma.attributeid = p.parameter_title "
        "AND ma.thevalue = p.parameter_value WHERE ma.memid = {{MemberId}} "
        "AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate"
    )

    bad_artifacts = _find_atomic_source_guard_artifacts(bad, meaning)
    assert any("AttributeId" in item for item in bad_artifacts)
    assert any("TheValue" in item for item in bad_artifacts)
    assert _find_atomic_source_guard_artifacts(runtime, meaning) == []
    assert _find_atomic_source_guard_artifacts(parameter, meaning) == []


def test_configured_product_list_requires_structured_ndcparameters_evidence():
    candidate = (
        "SELECT COUNT(*) AS ProductMatchCount FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'REGIONAL_PRODUCTS' "
        "AND p.PARAMETER_VALUE = {{SubmittedProductCode}}"
    )
    warning = (
        "configured drug-list source is unverified; atomic evidence does not identify "
        "NDCParameters as the list source"
    )

    for subject in ("drug", "prescription", "product"):
        meaning = f"The submitted {subject} is found in the configured REGIONAL_PRODUCTS list."
        assert _find_atomic_source_guard_artifacts(candidate, meaning) == [warning]
    assert _find_atomic_source_guard_artifacts(
        candidate.replace(
            "WHERE", "JOIN HRX.dbo.ReferenceData r ON r.Code = p.PARAMETER_VALUE WHERE"
        ),
        "The current product matches the named REGIONAL_PRODUCTS list.",
    ) == [warning]

    prefix = "The incoming product is found in the configured REGIONAL_PRODUCTS list.\n"
    for declaration in (
        "Source: NDCParameters.",
        "Source: [HRX].[dbo].[NDCParameters].",
        "List contract: NDCParameters.PARAMETER_NAME and "
        "[NDCParameters].[PARAMETER_VALUE].",
        "List contract: [HRX].[dbo].[NDCParameters].[PARAMETER_NAME] and "
        "HRX.dbo.NDCParameters.PARAMETER_VALUE.",
    ):
        assert _find_atomic_source_guard_artifacts(candidate, prefix + declaration) == []

    for prose in (
        "Query NDCParameters for the list.",
        "Match using NDCParameters.",
        "The list is sourced from NDCParameters.",
        "NDCParameters is likely the source of the list.",
        "NDCParameters is not the source of the list.",
        "The reviewer says Source: NDCParameters is wrong.",
    ):
        assert _find_atomic_source_guard_artifacts(candidate, prefix + prose) == [warning]

    contradictory = (
        "Source: NDCParameters (likely).",
        "Source: NDCParameters; verify with the reviewer.",
        "Source: NDCParameters.\nSource: DrugOverrides.",
        "Source: NDCParameters.\nList contract: NDCParameters.PARAMETER_NAME and "
        "NDCParameters.PARAMETER_VALUE are unverified.",
    )
    assert all(
        _find_atomic_source_guard_artifacts(candidate, prefix + declaration) == [warning]
        for declaration in contradictory
    )


def test_authorized_ndcparameters_list_requires_owned_mandatory_predicates():
    meaning = (
        "The current product is found in the configured REGIONAL_PRODUCTS list.\n"
        "Source: NDCParameters."
    )
    valid = (
        "SELECT COUNT(*) FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'REGIONAL_PRODUCTS' "
        "AND p.PARAMETER_VALUE = {{SubmittedProductCode}}"
    )
    invalid = (
        "SELECT p.PARAMETER_NAME, p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK)",
        "SELECT CASE WHEN p.PARAMETER_NAME = 'REGIONAL_PRODUCTS' AND "
        "p.PARAMETER_VALUE = {{SubmittedProductCode}} THEN 1 END "
        "FROM HRX.dbo.NDCParameters p WITH (NOLOCK)",
        "SELECT COUNT(*) FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "JOIN HRX.dbo.NDCParameters x WITH (NOLOCK) ON p.PARAMETER_NAME = 'REGIONAL_PRODUCTS' "
        "WHERE x.PARAMETER_VALUE = {{SubmittedProductCode}}",
        "SELECT COUNT(*) FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'REGIONAL_PRODUCTS' "
        "OR p.PARAMETER_VALUE = {{SubmittedProductCode}}",
    )

    assert _find_atomic_source_guard_artifacts(valid, meaning) == []
    assert all(_find_atomic_source_guard_artifacts(sql, meaning) for sql in invalid)


def test_configured_drug_list_source_guard_rejects_strict_and_warns_in_draft():
    meaning = "The current drug is found in the named REGIONAL_DRUGS list."
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDCParameters] "
        "([PARAMETER_NAME] varchar(50), [PARAMETER_VALUE] varchar(50));"
    )
    candidate = (
        "SELECT COUNT(*) AS DrugMatchCount FROM HRX.dbo.NDCParameters WITH (NOLOCK) "
        "WHERE PARAMETER_NAME = 'REGIONAL_DRUGS' "
        "AND PARAMETER_VALUE = {{ClaimTransaction.Ndc}}"
    )

    with patch(
        "inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]
    ), patch(
        "inrules_data_agent.generator.generate._call_bedrock", return_value=candidate
    ):
        strict = generate_query_result_for_step(meaning)
        draft = generate_query_result_for_step(meaning, draft_mode=True)

    assert strict["queries"] == []
    assert strict["failure_category"] == "VALIDATION_REJECTED"
    assert draft["queries"] == [candidate]
    assert draft["validation_status"] == "DRAFT_REQUIRES_REVIEW"
    assert any(
        "configured drug-list source is unverified" in item
        for item in draft["review_warnings"]
    )


def test_diagnosis_guard_requires_mandatory_correlations_and_semantic_lookback():
    meaning = (
        "A member medical diagnosis history record matches DiagnosisList within the "
        "configured lookback from the date of service."
    )
    prefix = (
        "SELECT COUNT(*) FROM IPA.dbo.meddiagnosis md WITH (NOLOCK) JOIN "
        "HRX.dbo.DiagnosisList dl WITH (NOLOCK) ON md.diagnosis_code = dl.diagnosis_code "
        "WHERE md.memberid = {{MemberId}} AND md.diagnosis_date BETWEEN "
    )
    good = prefix + (
        "DATEADD(day, -{{DiagnosisLookbackDays}}, {{DateOfService}}) AND {{DateOfService}}"
    )
    bad_lowers = ("30", "{{MemberId}}", "{{UnrelatedDays}}")
    bad_paths = (
        good.replace("WHERE md.memberid", "WHERE CASE WHEN md.memberid").replace(
            " AND md.diagnosis_date", " THEN 1 END = 1 AND md.diagnosis_date"
        ),
        good.replace("WHERE md.memberid", "WHERE md.memberid").replace(
            " AND md.diagnosis_date", " OR md.diagnosis_date"
        ),
        "SELECT COUNT(*) FROM HRX.dbo.DiagnosisList dl WITH (NOLOCK) WHERE EXISTS ("
        + good.replace("SELECT COUNT(*)", "SELECT 1") + ")",
        good.replace("JOIN HRX.dbo.DiagnosisList", "CROSS JOIN HRX.dbo.DiagnosisList").replace(
            " ON md.diagnosis_code = dl.diagnosis_code", ""
        ),
    )

    assert _find_atomic_source_guard_artifacts(good, meaning) == []
    qualified = good.replace("md.", "meddiagnosis.").replace(
        "dl.", "DiagnosisList."
    ).replace(" md WITH", " WITH").replace(" dl WITH", " WITH")
    assert _find_atomic_source_guard_artifacts(qualified, meaning) == []
    assert all(
        _find_atomic_source_guard_artifacts(
            prefix + "DATEADD(day, -" + lower + ", {{DateOfService}}) AND {{DateOfService}}",
            meaning,
        )
        for lower in bad_lowers
    )
    assert all(_find_atomic_source_guard_artifacts(sql, meaning) for sql in bad_paths)
    parameter = good.replace(
        "JOIN HRX.dbo.DiagnosisList dl WITH (NOLOCK)",
        "JOIN HRX.dbo.DiagnosisList dl WITH (NOLOCK)",
    ).replace(
        "-{{DiagnosisLookbackDays}}",
        "-CAST(p.PARAMETER_VALUE AS int)",
    ).replace(
        "WHERE md.memberid",
        "JOIN HRX.dbo.NDCParameters p WITH (NOLOCK) ON p.PARAMETER_NAME = "
        "'Cancer_Diagnosis_LookBack_Days' WHERE md.memberid",
    )
    assert _find_atomic_source_guard_artifacts(parameter, meaning) == []


def test_atomic_guard_uses_only_one_selected_acceptance_criterion():
    meaning = "Return the current DrugOverrides match."
    candidate = "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides d WITH (NOLOCK)"
    criterion = "Match by NDC, GCN, or HIC3."

    assert _find_atomic_source_guard_artifacts(candidate, meaning, criterion) == []
    assert _find_atomic_source_guard_artifacts(candidate, meaning, [criterion])
    assert _find_atomic_source_guard_artifacts(candidate, meaning, [criterion, criterion]) == []


def test_atomic_guard_rejects_missing_member_attribute_source_in_both_modes():
    meaning = "The current member has an active member attribute on the date of service."
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDCParameters] "
        "([PARAMETER_VALUE] varchar(50), [PARAMETER_NAME] varchar(50));"
    )
    candidate = (
        "SELECT p.PARAMETER_VALUE FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'PACE_Attribute'"
    )
    with patch(
        "inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]
    ), patch(
        "inrules_data_agent.generator.generate._call_bedrock", return_value=candidate
    ):
        strict = generate_query_result_for_step(meaning)
        draft = generate_query_result_for_step(meaning, draft_mode=True)

    assert strict["queries"] == []
    assert strict["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"
    assert draft["queries"] == []
    assert draft["failure_category"] == "NO_SUPPORTED_GROUNDED_QUERY"
    assert "memberattribute" in draft["failure_reason"].casefold()


def test_reject_code_configuration_list_stays_effective_and_occurrence_independent():
    meaning = (
        "Return the approved NDCParameters Reject_Code list for the submitted COB "
        "reject-code occurrence scope."
    )
    wrong = (
        "SELECT COUNT(*) AS MatchCount "
        "FROM plandata_rx_production.dbo.edi_pharm_universal e WITH (NOLOCK) "
        "JOIN HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "ON e.OtherPayerRejects = p.PARAMETER_VALUE "
        "WHERE p.PARAMETER_NAME = 'REJECT_CODE'"
    )
    corrected = (
        "SELECT p.PARAMETER_VALUE AS RejectCode "
        "FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'REJECT_CODE' "
        "AND {{DateOfService}} BETWEEN p.EFFDATE AND p.ENDDATE"
    )

    artifacts = _find_required_business_concept_artifacts(wrong, meaning)
    assert any("configuration-list query re-queries" in item for item in artifacts)
    assert "configuration-list query returns an aggregate instead of configured values" in artifacts
    assert "effective Reject_Code lookup is missing the EFFDATE/ENDDATE DOS filter" in artifacts
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_approved_reject_code_hint_preserves_dev_prompt_safeguards():
    meaning = (
        "For the COB reject-code scope evaluated by the reject-count gate, none of the "
        "submitted Other Payer Reject Codes is in the approved NDCParameters Reject_Code list."
    )
    user_message = _build_user_message(
        meaning,
        (
            "CREATE TABLE [HRX].[dbo].[NDCParameters] ("
            "[PARAMETER_NAME] nvarchar(50), [PARAMETER_VALUE] nvarchar(100), "
            "[EFFDATE] datetime, [ENDDATE] datetime);"
        ),
        description="Invalid Other Payer Reject Code.",
        acceptance_criteria=(
            "At least one submitted code must be found among the configured approved values."
        ),
    )

    prompt = " ".join(SYSTEM_PROMPT.split())
    assert (
        "PARAMETER_NAME = 'REJECT_CODE' AND {{DateOfService}} BETWEEN EFFDATE AND ENDDATE"
        in prompt
    )
    hint = "Only approved reject-code entries effective on the claim’s date of service are valid."
    assert hint in user_message
    assert user_message.index("SUPPLEMENTAL SEMANTIC CONTEXT") < user_message.index(
        "DIRECTLY REFERENCED ACCEPTANCE CRITERIA"
    ) < user_message.index("CURRENT DATA QUERY BUSINESS MEANING")
    supplemental = user_message[
        user_message.index("SUPPLEMENTAL SEMANTIC CONTEXT") : user_message.index(
            "DIRECTLY REFERENCED ACCEPTANCE CRITERIA"
        )
    ]
    assert "NDCParameters" not in supplemental
    assert "PARAMETER_VALUE" not in supplemental
    assert "DateOfService" not in supplemental
    assert "COUNT" not in supplemental
    assert "7258" not in supplemental


def test_ncpdp_reject_master_validation_uses_submitted_effective_codes():
    meaning = (
        "Validate each submitted Other Payer Reject Code occurrence against the effective "
        "NCPDP reject-code master list."
    )
    wrong = (
        "SELECT RTRIM(e.OtherPayerRejects) AS OtherPayerRejectCode "
        "FROM plandata_rx_production.dbo.edi_pharm_universal e WITH (NOLOCK) "
        "WHERE RTRIM(e.rxnumber) = {{RxNumber}}"
    )
    corrected = (
        "SELECT RTRIM(rc.reject_code) AS NcpdpRejectCode "
        "FROM HRX.dbo.NCPDP_Reject_Codes rc WITH (NOLOCK) "
        "WHERE rc.reject_code IN ([[SubmittedOtherPayerRejectCodes]]) "
        "AND {{DateOfService}} BETWEEN rc.effdate AND rc.termdate"
    )

    artifacts = _find_required_business_concept_artifacts(wrong, meaning)
    assert "submitted NCPDP reject validation is missing NCPDP_Reject_Codes" in artifacts
    assert any("re-queries transaction/history data" in item for item in artifacts)
    assert "NCPDP reject master lookup does not return reject_code values" in artifacts
    assert "NCPDP reject master lookup is not scoped to submitted reject codes" in artifacts
    assert "NCPDP reject master lookup is missing its DOS effective window" in artifacts
    scalar_placeholder = corrected.replace(
        "[[SubmittedOtherPayerRejectCodes]]", "{{SubmittedOtherPayerRejectCodes}}"
    )
    assert _find_required_business_concept_artifacts(scalar_placeholder, meaning) == [
        "NCPDP reject master lookup is not scoped to submitted reject codes"
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_generation_uses_effective_ncpdp_master_for_submitted_reject_occurrences():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NCPDP_Reject_Codes] ("
        "[PK_INT] int, [reject_code] varchar(3), [reject_desc] varchar(100), "
        "[effdate] smalldatetime, [termdate] smalldatetime);"
    )
    meaning = (
        "For the current prescription, inspect each submitted Other Payer Reject Code "
        "occurrence up to the submitted count and first five per payer; determine whether "
        "any code is not valid in the effective NCPDP reject-code master list."
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        result = generate_query_result_for_step(meaning)

    assert result["validation_status"] == "VALIDATED"
    query = result["queries"][0]
    assert "FROM HRX.dbo.NCPDP_Reject_Codes" in query
    assert "rc.reject_code IN ([[SubmittedOtherPayerRejectCodes]])" in query
    assert "{{DateOfService}} BETWEEN rc.effdate AND rc.termdate" in query
    assert "edi_pharm_universal" not in query
    assert "COUNT(" not in query
    call_bedrock.assert_not_called()


def test_ncpdp_semantic_hint_reaches_shared_completion_boundary(monkeypatch):
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NCPDP_Reject_Codes] ("
        "[PK_INT] int, [reject_code] varchar(3), [reject_desc] varchar(100), "
        "[effdate] smalldatetime, [termdate] smalldatetime);"
    )
    meaning = (
        "For the current prescription, inspect each submitted Other Payer Reject Code "
        "occurrence and determine whether any considered code is not a valid NCPDP reject "
        "code in the master list."
    )
    generated = (
        "SELECT RTRIM(rc.reject_code) AS NcpdpRejectCode "
        "FROM HRX.dbo.NCPDP_Reject_Codes rc WITH (NOLOCK) "
        "WHERE rc.reject_code IN ([[SubmittedOtherPayerRejectCodes]]) "
        "AND {{DateOfService}} BETWEEN rc.effdate AND rc.termdate"
    )
    response = MagicMock()
    response.choices[0].message.content = json.dumps({"query_text": generated})
    client = MagicMock()
    client.chat.completions.create.return_value = response
    _configure_mock_completion_provider(monkeypatch, client)

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._grounded_business_pattern_candidate",
            return_value=None,
        ),
    ):
        result = generate_query_result_for_step(meaning)

    assert result["queries"] == [generated]
    messages = client.chat.completions.create.call_args.kwargs["messages"]
    user_message = messages[1]["content"]
    assert "SUPPLEMENTAL SEMANTIC CONTEXT" in user_message
    assert (
        "When validating the reject-code record, also require the date of service to fall "
        "inclusively within that record's effective and term dates."
    ) in user_message


def test_unrelated_prompt_omits_semantic_hint():
    message = _build_user_message(
        "Return Id from KnownTable.",
        "CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int);",
    )

    assert "SUPPLEMENTAL SEMANTIC CONTEXT" not in message


def test_quantity_prescribed_requires_distinct_source_fact():
    meaning = "Return Quantity Prescribed 460-ET from the original claim."
    dispensed_metrics = (
        "SELECT cp.metricqty AS OriginalMetricQuantity, "
        "cp.dayssupply AS OriginalDaysSupply "
        "FROM plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK)"
    )
    intended_quantity = (
        "SELECT {{QuantityPrescribed}} AS IncomingQuantityPrescribed, "
        "cp.IntendedQuantityToBeDispensed AS OriginalQuantityPrescribed "
        "FROM plandata_rx_production.dbo.ClaimPartial cp WITH (NOLOCK)"
    )
    prescribed_quantity = (
        "SELECT s.QuantityPrescribed AS OriginalQuantityPrescribed "
        "FROM InMemory.dbo.SCHEDULEII s"
    )

    expected = [
        "Quantity Prescribed task is missing an authoritative QuantityPrescribed source field"
    ]
    assert _find_required_business_concept_artifacts(
        dispensed_metrics, meaning
    ) == expected
    assert _find_required_business_concept_artifacts(
        intended_quantity, meaning
    ) == expected
    assert _find_required_business_concept_artifacts(
        prescribed_quantity, meaning
    ) == []


def test_selected_history_row_requires_stable_identifier_correlation():
    meaning = "Return Quantity Prescribed from the selected original paid claim."
    repeated_search = (
        "SELECT s.QuantityPrescribed AS OriginalQuantityPrescribed "
        "FROM InMemory.dbo.SCHEDULEII s "
        "WHERE s.MemberId = {{MemberId}} AND s.ProviderId = {{ProviderId}} "
        "AND s.RXNumber = {{RxNumber}}"
    )
    keyed_lookup = (
        "SELECT s.QuantityPrescribed AS OriginalQuantityPrescribed "
        "FROM InMemory.dbo.SCHEDULEII s "
        "WHERE s.ClaimId = {{OriginalClaimId}}"
    )
    initial_selection = (
        "SELECT s.ClaimId AS OriginalClaimId, "
        "s.QuantityPrescribed AS OriginalQuantityPrescribed "
        "FROM InMemory.dbo.SCHEDULEII s "
        "WHERE s.MemberId = {{MemberId}} AND s.ProviderId = {{ProviderId}} "
        "AND s.RXNumber = {{RxNumber}}"
    )

    assert _find_required_business_concept_artifacts(repeated_search, meaning) == [
        "selected-row lookup repeats history without a stable claim identifier"
    ]
    assert _find_required_business_concept_artifacts(keyed_lookup, meaning) == []
    assert _find_required_business_concept_artifacts(
        initial_selection,
        "Select an original paid CII claim and return its ClaimId and Quantity Prescribed.",
    ) == []


def test_same_candidate_eo_occurrence_requires_complete_correlated_scope():
    meaning = (
        "For the same candidate EO_history occurrence, the EO reject-edit list contains "
        "the requested edit."
    )
    unscoped = (
        "SELECT eh.RejectEdits_EditId FROM InMemory.dbo.EO_HISTORY eh "
        "WHERE eh.RejectEdits_EditId LIKE '%1234%'"
    )
    corrected = (
        "SELECT COUNT(DISTINCT eh.AuthorizationId) AS MatchingEoCount "
        "FROM InMemory.dbo.EO_HISTORY eh "
        "WHERE eh.CardHolderId = {{MemberId}} "
        "AND eh.GCNSeqNo = {{GcnSeqNo}} "
        "AND {{DateOfService}} BETWEEN eh.StartDate AND eh.EndDate "
        "AND eh.Status = '1' "
        "AND eh.RejectEdits_EditId LIKE CONCAT('%', {{RejectEditId}}, '%') "
        "AND eh.IT_CNT > 0"
    )

    artifacts = _find_required_business_concept_artifacts(unscoped, meaning)
    assert artifacts == [
        "required business concept 'selected occurrence' is absent from the SQL",
        "same-candidate EO lookup is missing correlated row predicates: CardHolderId, "
        "GCNSeqNo, StartDate/EndDate DOS window, approved Status, IT_CNT",
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_same_selected_history_occurrence_rejects_ambiguous_claim_id():
    meaning = "Return status from the same selected prior partial-fill history occurrence."
    ambiguous = (
        "SELECT c.status FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "WHERE c.claimid = {{ClaimId}}"
    )
    keyed = ambiguous.replace("{{ClaimId}}", "{{SelectedPartialClaimId}}")
    selection = (
        "SELECT TOP (1) c.claimid AS SelectedPartialClaimId, c.status "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "ORDER BY c.startdate DESC, c.claimid DESC"
    )

    ambiguous_artifacts = _find_required_business_concept_artifacts(ambiguous, meaning)
    assert "required business concept 'selected occurrence' is absent from the SQL" in ambiguous_artifacts
    assert "selected-row lookup repeats history without a stable claim identifier" in ambiguous_artifacts
    assert _find_required_business_concept_artifacts(keyed, meaning) == []
    assert _find_required_business_concept_artifacts(selection, meaning) == []


def test_icd10_diagnosis_reference_requires_four_character_match():
    meaning = "Return the matching ICD-10 diagnosis-code reference row."
    exact_match = (
        "SELECT COUNT(*) AS DiagnosisCodeReferenceCount "
        "FROM IPA.dbo.DiagCode d WITH (NOLOCK) "
        "WHERE d.codeid = {{DiagnosisCode}} AND d.IcdVersion = '0'"
    )
    prefix_match = (
        "SELECT COUNT(*) AS DiagnosisCodeReferenceCount "
        "FROM IPA.dbo.DiagCode d WITH (NOLOCK) "
        "WHERE SUBSTRING(d.codeid, 1, 4) = SUBSTRING({{DiagnosisCode}}, 1, 4) "
        "AND d.IcdVersion = '0'"
    )

    assert _find_required_business_concept_artifacts(exact_match, meaning) == [
        "ICD-10 diagnosis lookup does not compare the first four code characters on both sides"
    ]
    assert _find_required_business_concept_artifacts(prefix_match, meaning) == []


def test_icd10_semantic_hint_shared_completion_accepts_four_character_count_contract(
    monkeypatch,
):
    meaning = (
        "At least one submitted diagnosis code occurrence has no matching active ICD-10 "
        "diagnosis-code reference row for the claim date of service."
    )
    ddl = (
        "CREATE TABLE [IPA].[dbo].[DiagCode] ("
        "[codeid] char(8) NOT NULL, [IcdVersion] char(1) NOT NULL, "
        "[effdate] smalldatetime NOT NULL, [termdate] smalldatetime NOT NULL);"
    )
    generated = (
        "SELECT COUNT(*) AS DiagnosisCodeReferenceCount "
        "FROM IPA.dbo.DiagCode d WITH (NOLOCK) "
        "WHERE SUBSTRING(d.codeid, 1, 4) = SUBSTRING({{DiagnosisCode}}, 1, 4) "
        "AND d.IcdVersion = '0' "
        "AND {{DateOfService}} BETWEEN d.effdate AND d.termdate"
    )
    response = MagicMock()
    response.choices[0].message.content = json.dumps({"query_text": generated})
    client = MagicMock()
    client.chat.completions.create.return_value = response
    _configure_mock_completion_provider(monkeypatch, client)

    global_instruction = (
        "compare the first four characters on both sides, for example "
        "SUBSTRING(codeid, 1, 4) = SUBSTRING({{DiagnosisCode}}, 1, 4)"
    )
    assert global_instruction in " ".join(SYSTEM_PROMPT.split())
    assert "retain IcdVersion = '0' and the inclusive DOS effective window" in " ".join(
        SYSTEM_PROMPT.split()
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._grounded_business_pattern_candidate",
            return_value=None,
        ),
    ):
        result = generate_query_result_for_step(
            meaning,
            description="Missing or invalid diagnosis.",
            acceptance_criteria=(
                "The diagnosis code must be found in IPA.dbo.DiagCode for ICD version 0 "
                "and the claim date of service must be within the effective date window."
            ),
        )

    assert result["queries"] == [generated]
    assert result["validation_status"] == "VALIDATED"
    assert result["generation_attempts"] == [
        {
            "attempt": 1,
            "source": "model",
            "outcome": "accepted",
            "failure_category": None,
            "failure_reason": None,
            "candidate_query_text": generated,
        }
    ]
    user_message = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert (
        "When validating an ICD-10 diagnosis code, match using its first four characters "
        "rather than requiring exact full-code equality."
    ) in user_message
    assert "COUNT(*) AS DiagnosisCodeReferenceCount" in result["queries"][0]


def test_reviewed_drug_override_type_rejects_edit_prefixed_literal():
    meaning = (
        "Return an active package-billing bypass DrugOverrides match by NDC, GCN, or HIC3."
    )
    wrong = (
        "SELECT COUNT(*) AS PackageBillingOverrideCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = '7239_PkgBilling_Bypass' "
        "AND (d.NDCKey = {{Ndc}} OR d.GCN_SeqNo = {{GcnSeqNo}} "
        "OR d.HIC3 = {{Hic3}})"
    )
    corrected = wrong.replace("7239_PkgBilling_Bypass", "PkgBilling_Bypass")

    assert _find_required_business_concept_artifacts(wrong, meaning) == [
        "reviewed DrugOverrides Type literal 'PkgBilling_Bypass' is required; "
        "found '7239_PkgBilling_Bypass'"
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_member_exclusion_gcn_uses_reviewed_type_literal():
    meaning = (
        "Count active MemberExclusion rows where the exclusion is at the GCN sequence "
        "number level."
    )
    wrong = (
        "SELECT COUNT(*) AS MemberExclusionCount "
        "FROM HRX.dbo.MemberExclusion m WITH (NOLOCK) "
        "WHERE m.Memid = {{MemberId}} AND m.Type = 'GCN_Seqno' "
        "AND m.Value = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}} "
        "AND {{DateOfService}} BETWEEN m.EffDate AND m.TermDate"
    )
    corrected = wrong.replace("GCN_Seqno", "GCNSEQNO")

    assert _find_required_business_concept_artifacts(wrong, meaning) == [
        "reviewed MemberExclusion Type literal 'GCNSEQNO' is required; "
        "found 'GCN_Seqno'"
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_prefiltered_contract_term_drug_lookup_uses_loaded_match_result():
    meaning = (
        "Determine whether no valid direct NDC or GCN contract-term match exists for "
        "the submitted drug."
    )
    incomplete = (
        "SELECT ct.ContractId, {{Ndc}} AS SubmittedNdc "
        "FROM InMemory.dbo.CONTRACT_TERM ct "
        "WHERE ct.ContractId = {{ContractId}} "
        "AND {{DateOfService}} BETWEEN ct.EffDate AND ct.TermDate"
    )
    corrected = (
        "SELECT COUNT(*) AS ContractTermCount "
        "FROM InMemory.dbo.CONTRACT_TERM ct "
        "WHERE RTRIM(ct.ContractId) <> ''"
    )

    assert _find_required_business_concept_artifacts(incomplete, meaning) == [
        "prefiltered contract-term drug lookup must evaluate loaded rows using nonblank ContractId"
    ]
    assert _find_required_business_concept_artifacts(corrected, meaning) == []


def test_grounded_contract_term_drug_match_uses_prefiltered_collection():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[CONTRACT_TERM] ("
        "[ContractId] nvarchar(max) NOT NULL, [TermId] nvarchar(max) NOT NULL, "
        "[Status] nvarchar(max) NOT NULL, [ProvType] nvarchar(max) NOT NULL, "
        "[EffDate] datetime2 NOT NULL, [TermDate] datetime2 NOT NULL);"
    )

    candidate = _grounded_business_pattern_candidate(
        "Determine whether no valid direct NDC or GCN contract-term match exists for "
        "the submitted drug.",
        ddl,
    )

    assert candidate == (
        "SELECT COUNT(*) AS ContractTermCount\n"
        "FROM InMemory.dbo.CONTRACT_TERM ct\n"
        "WHERE RTRIM(ct.ContractId) <> ''"
    )
    assert "termndc" not in candidate.lower()
    assert "ndccode" not in candidate.lower()


def test_grounded_package_billing_pattern_uses_reviewed_type_literal():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[DrugOverrides] ("
        "[OverrideID] int NOT NULL, [NDCKey] char(11) NULL, "
        "[GCN_SeqNo] char(6) NULL, [HIC3] char(3) NULL, "
        "[Type] varchar(50) NOT NULL, [EffDate] datetime NOT NULL, "
        "[TermDate] datetime NOT NULL);"
    )

    candidate = _grounded_business_pattern_candidate(
        "Return the package-billing bypass drug override for the incoming drug.", ddl
    )

    assert candidate is not None
    assert "d.Type = 'PkgBilling_Bypass'" in candidate
    assert "7239_PkgBilling_Bypass" not in candidate


def test_scalar_row_selection_requires_direction_and_stable_tie_breaker_generically():
    meaning = "Return the Rx Written Date from the qualifying initial partial claim."
    unordered = (
        "SELECT DISTINCT p.rxdatewritten FROM plandata_rx_production.dbo.claimpharm p"
    )
    wrong_direction = (
        "SELECT TOP (1) p.rxdatewritten FROM plandata_rx_production.dbo.claimpharm p "
        "JOIN plandata_rx_production.dbo.claim c ON c.claimid = p.claimid "
        "ORDER BY p.rxdatewritten DESC, c.claimid ASC"
    )
    no_tie_breaker = (
        "SELECT TOP (1) p.rxdatewritten FROM plandata_rx_production.dbo.claimpharm p "
        "JOIN plandata_rx_production.dbo.claim c ON c.claimid = p.claimid "
        "ORDER BY c.startdate ASC"
    )
    deterministic = (
        "SELECT TOP (1) p.rxdatewritten FROM plandata_rx_production.dbo.claimpharm p "
        "JOIN plandata_rx_production.dbo.claim c ON c.claimid = p.claimid "
        "ORDER BY c.startdate ASC, c.claimid ASC, p.claimline ASC"
    )
    unrelated_latest = (
        "SELECT TOP (1) r.Value FROM HRX.dbo.RuleConfiguration r "
        "ORDER BY r.ChangedTimestamp DESC, r.RuleKey ASC"
    )
    unrelated_earliest = (
        "SELECT TOP (1) e.Status FROM HRX.dbo.AuthorizationEvent e "
        "ORDER BY e.EventTimestamp ASC, e.AuthorizationEventKey ASC"
    )

    assert _find_deterministic_selection_artifacts(unordered, meaning) == [
        "business-defined scalar row selection must use TOP (1)"
    ]
    assert _find_deterministic_selection_artifacts(wrong_direction, meaning) == [
        "earliest/initial scalar row selection must order ascending"
    ]
    assert _find_deterministic_selection_artifacts(no_tie_breaker, meaning) == [
        "business-defined scalar row selection is missing a stable tie-breaker"
    ]
    assert _find_deterministic_selection_artifacts(deterministic, meaning) == []
    assert _find_deterministic_selection_artifacts(
        unrelated_latest,
        "Return the value from the latest qualifying configuration record.",
    ) == []
    assert _find_deterministic_selection_artifacts(
        unrelated_earliest,
        "Return the status from the earliest qualifying authorization event.",
    ) == []
    assert _find_deterministic_selection_artifacts(
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.ClaimPartial",
        "Count qualifying initial partial claims.",
    ) == []


def test_top_one_selection_requires_business_direction():
    assert _find_deterministic_selection_artifacts(
        "SELECT TOP (1) h.RxDateWritten FROM InMemory.dbo.MEMBER_HISTORY h",
        "Return the oldest qualifying prescription occurrence.",
    ) == ["TOP (1) selection has no ORDER BY"]
    assert _find_deterministic_selection_artifacts(
        "SELECT TOP (1) h.RxDateWritten FROM InMemory.dbo.MEMBER_HISTORY h "
        "ORDER BY h.Fill_Date DESC, h.ClaimId",
        "Return the oldest qualifying prescription occurrence.",
    ) == ["earliest/initial scalar row selection must order ascending"]
    assert _find_deterministic_selection_artifacts(
        "SELECT TOP (1) h.RxDateWritten FROM InMemory.dbo.MEMBER_HISTORY h "
        "ORDER BY h.Fill_Date ASC, h.ClaimId",
        "Return the oldest qualifying prescription occurrence.",
    ) == []


def test_prompt_preserves_history_scope_and_primary_lookup():
    assert "preserve both predicates" in SYSTEM_PROMPT
    assert "ascending Fill_Date" in SYSTEM_PROMPT
    assert "a fallback-only query is incomplete" in SYSTEM_PROMPT
    assert "exact NDC before GCN sequence before therapeutic class" in SYSTEM_PROMPT


def test_historical_tcns_requires_an_explicit_reviewed_collection_contract():
    meaning = (
        "Sum historical compound quantity for paid UNIVERSALC claims with blank "
        "resubclaimid, the current member, a DaysTillRefill date window, and the same GCN."
    )
    sql = (
        "SELECT SUM(TRY_CONVERT(decimal(29,9), c.drug_qty)) AS HistoricalQuantity "
        "FROM HRX.dbo.COMPOUND c WITH (NOLOCK) "
        "JOIN HRX.dbo.NDC_Mstr n WITH (NOLOCK) ON n.NDCKey = c.ndc "
        "WHERE c.tcn IN ([[HistoricalTcns]]) AND n.GCN_SeqNo = {{GCNSeqNo}}"
    )

    assert _find_required_business_concept_artifacts(sql, meaning) == [
        "HistoricalTcns collection has no explicit reviewed prefilter contract"
    ]


def test_unproven_historical_tcns_candidate_remains_review_only():
    meaning = (
        "Calculate historical compound quantity for paid UNIVERSALC, non-reversed claims "
        "for the current member and DaysTillRefill window with the same GCN_SeqNo."
    )
    candidate = (
        "SELECT SUM(TRY_CONVERT(decimal(29,9), c.drug_qty)) AS HistoricalQuantity "
        "FROM HRX.dbo.COMPOUND c WITH (NOLOCK) "
        "JOIN HRX.dbo.NDC_Mstr n WITH (NOLOCK) ON n.NDCKey = c.ndc "
        "WHERE c.tcn IN ([[HistoricalTcns]]) AND n.GCN_SeqNo = {{GCNSeqNo}}"
    )

    with patch(
        "inrules_data_agent.generator.generate._call_bedrock", return_value=candidate
    ):
        result = generate_query_result_for_step(meaning, draft_mode=True)

    assert result["queries"] == [candidate]
    assert result["validation_status"] == "DRAFT_REQUIRES_REVIEW"
    assert result["review_warnings"] == [
        "HistoricalTcns collection has no explicit reviewed prefilter contract"
    ]


def test_historical_tcns_accepts_a_complete_explicit_collection_contract():
    meaning = (
        "Sum historical compound quantity for the same GCN. The reviewed HistoricalTcns "
        "contract is prefiltered to PAID, PAY, or WAITPAY UNIVERSALC claims, non-reversed "
        "rows for the current member, and the inclusive DaysTillRefill date window."
    )
    sql = (
        "SELECT SUM(TRY_CONVERT(decimal(29,9), c.drug_qty)) AS HistoricalQuantity "
        "FROM HRX.dbo.COMPOUND c WITH (NOLOCK) "
        "JOIN HRX.dbo.NDC_Mstr n WITH (NOLOCK) ON n.NDCKey = c.ndc "
        "WHERE c.tcn IN ([[HistoricalTcns]]) AND n.GCN_SeqNo = {{GCNSeqNo}}"
    )

    assert _find_required_business_concept_artifacts(sql, meaning) == []


def test_historical_tcns_contract_includes_required_certification_exclusions():
    sql = (
        "SELECT SUM(TRY_CONVERT(decimal(29,9), c.drug_qty)) "
        "FROM HRX.dbo.COMPOUND c WITH (NOLOCK) "
        "WHERE c.tcn IN ([[HistoricalTcns]])"
    )
    incomplete = (
        "Exclude certification numbers 04 and 99. The reviewed HistoricalTcns contract "
        "is prefiltered to paid UNIVERSALC, non-reversed current-member rows in the "
        "DaysTillRefill date window."
    )
    complete = (
        incomplete + " The HistoricalTcns contract excludes certification numbers 04 and 99."
    )

    assert _find_required_business_concept_artifacts(sql, incomplete) == [
        "HistoricalTcns reviewed contract does not explicitly guarantee: required certification exclusions"
    ]
    assert _find_required_business_concept_artifacts(sql, complete) == []


def test_historical_tcns_does_not_silently_choose_a_conflicting_date_boundary():
    meaning = (
        "The history date boundary is unresolved between a strict lower bound and an "
        "inclusive lower bound. The reviewed HistoricalTcns contract is prefiltered to "
        "paid UNIVERSALC, non-reversed current-member rows in the DaysTillRefill window."
    )
    sql = "SELECT 1 FROM HRX.dbo.COMPOUND c WHERE c.tcn IN ([[HistoricalTcns]])"

    assert _find_required_business_concept_artifacts(sql, meaning) == [
        "HistoricalTcns history date boundary is explicitly unresolved"
    ]


def test_output_alias_repair_requests_raw_source_fact():
    feedback = _build_artifact_repair_feedback([
        "output alias 'Active7239BypassFound' describes a final rule decision instead of an extracted fact"
    ])

    assert "underlying requested source fact" in feedback
    assert "matching row ID" in feedback
    assert "Downstream InRule logic decides" in feedback


def test_exactly_quoted_runtime_placeholders_are_normalized_to_parameters():
    sql = (
        "SELECT * FROM HRX.dbo.Example WITH (NOLOCK) "
        "WHERE MemberId = '{{MemberId}}' AND Status LIKE '{{Status}}%' "
        "AND LiteralValue = 'keep me'"
    )

    assert _normalize_quoted_runtime_placeholders(sql) == (
        "SELECT * FROM HRX.dbo.Example WITH (NOLOCK) "
        "WHERE MemberId = {{MemberId}} AND Status LIKE '{{Status}}%' "
        "AND LiteralValue = 'keep me'"
    )


def test_count_output_alias_names_the_rows_counted_not_inverse_condition():
    sql = (
        "SELECT TOP (1) COUNT(*) AS MissingActiveNDCDesiMstr "
        "FROM HRX.dbo.NDC_DESI_Mstr d WITH (NOLOCK)"
    )

    assert _normalize_count_output_aliases(sql) == (
        "SELECT TOP (1) COUNT(*) AS ActiveNDCDesiMstrCount "
        "FROM HRX.dbo.NDC_DESI_Mstr d WITH (NOLOCK)"
    )
    assert _normalize_count_output_aliases(
        "SELECT COUNT(1) AS [NoMatchingProvider] FROM HRX.dbo.Provider"
    ) == "SELECT COUNT(1) AS MatchingProviderCount FROM HRX.dbo.Provider"
    assert _normalize_count_output_aliases(
        "SELECT COUNT(*) AS ActiveRecordCount FROM HRX.dbo.Example"
    ) == "SELECT COUNT(*) AS ActiveRecordCount FROM HRX.dbo.Example"


def test_output_alias_validation_allows_domain_facts_but_rejects_rule_decisions():
    artifacts = _find_output_name_artifacts(
        "SELECT COUNT(*) AS ErBypassDueToScc0580PercentSameGcnPaidHistory "
        "FROM HRX.dbo.ClaimHistory WITH (NOLOCK)"
    )

    assert artifacts == [
        "output alias 'ErBypassDueToScc0580PercentSameGcnPaidHistory' exceeds 40 characters"
    ]
    assert _find_output_name_artifacts(
        "SELECT COUNT(*) AS Scc05HistoryFound FROM HRX.dbo.ClaimHistory WITH (NOLOCK)"
    ) == []
    assert _find_output_name_artifacts(
        "SELECT COUNT(*) AS PackageBillingBypassOverrideCount "
        "FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    ) == []
    assert _find_output_name_artifacts(
        "SELECT OverrideID AS ActivePackageBillingBypassOverrideId "
        "FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    ) == []
    assert _find_output_name_artifacts(
        "SELECT COUNT(*) AS ActiveExclusionCount "
        "FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    ) == []
    assert _find_output_name_artifacts(
        "SELECT COUNT(*) AS ShouldBypass FROM HRX.dbo.ClaimHistory WITH (NOLOCK)"
    ) == [
        "output alias 'ShouldBypass' describes a final rule decision instead of an extracted fact"
    ]
    assert _find_output_name_artifacts(
        "SELECT COUNT(*) AS BypassDecision FROM HRX.dbo.ClaimHistory WITH (NOLOCK)"
    ) == [
        "output alias 'BypassDecision' describes a final rule decision instead of an extracted fact"
    ]


def test_reserved_table_aliases_are_bracketed_before_sql_parsing():
    sql = (
        "SELECT DO.OverrideID FROM HRX.dbo.DrugOverrides DO WITH (NOLOCK) "
        "WHERE DO.Type = 'value.do.not.change'"
    )

    normalized = _normalize_reserved_table_aliases(sql)

    assert "DrugOverrides [DO] WITH (NOLOCK)" in normalized
    assert "[DO].OverrideID" in normalized
    assert "[DO].Type" in normalized
    assert "'value.do.not.change'" in normalized


def test_physical_nolock_hint_is_moved_after_alias():
    sql = "SELECT d.OverrideID FROM HRX.dbo.DrugOverrides WITH (NOLOCK) AS d"

    assert _normalize_physical_hint_alias_order(sql) == (
        "SELECT d.OverrideID FROM HRX.dbo.DrugOverrides AS d WITH (NOLOCK)"
    )


def test_missing_nolock_is_added_only_to_physical_tables():
    sql = (
        "SELECT mh.GCNSeqNo FROM InMemory.dbo.MEMBER_HISTORY mh "
        "JOIN HRX.dbo.DrugOverrides dox ON dox.GCN_SeqNo = mh.GCNSeqNo"
    )

    normalized = _normalize_missing_physical_table_hints(sql)

    assert "MEMBER_HISTORY mh WITH (NOLOCK)" not in normalized
    assert "DrugOverrides dox WITH (NOLOCK) ON" in normalized


def test_existing_physical_nolock_hint_is_not_duplicated():
    sql = "SELECT d.OverrideID FROM HRX.dbo.DrugOverrides d WITH (NOLOCK)"

    assert _normalize_missing_physical_table_hints(sql) == sql


def test_nonreserved_table_alias_is_unchanged():
    sql = "SELECT d.OverrideID FROM HRX.dbo.DrugOverrides AS d WITH (NOLOCK)"

    assert _normalize_reserved_table_aliases(sql) == sql


def test_generation_repairs_reserved_alias_then_runs_normal_validation():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[DrugOverrides] ("
        "[OverrideID] int NOT NULL, [NDCKey] char(11) NULL, "
        "[Type] varchar(50) NOT NULL, [EffDate] datetime NOT NULL, "
        "[TermDate] datetime NOT NULL);"
    )
    generated = (
        "SELECT DO.OverrideID AS OverrideId "
        "FROM HRX.dbo.DrugOverrides WITH (NOLOCK) AS DO "
        "WHERE DO.Type = 'PkgBilling_Bypass' "
        "AND DO.NDCKey = {{ClaimTransaction.Ndc}} "
        "AND {{DateOfService}} BETWEEN DO.EffDate AND DO.TermDate"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=generated),
        patch("inrules_data_agent.app.load_reuse_corpus", return_value={}),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "7239",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return the active package-billing override ID",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["step_queries"][0]
    assert result["query_generated"] is True
    assert "DrugOverrides AS [DO] WITH (NOLOCK)" in result["queries"][0]
    assert "[DO].OverrideID" in result["queries"][0]


def test_structured_model_response_parser_enforces_query_text_contract():
    assert _parse_model_query_response(
        '{"query_text":"SELECT 1 AS Value"}'
    ) == "SELECT 1 AS Value"
    assert _parse_model_query_response('{"query_text":null}') == "NO_SUPPORTED_QUERY"
    assert _parse_model_query_response("SELECT 1") == "INVALID_STRUCTURED_RESPONSE"
    assert _parse_model_query_response('{"sql":"SELECT 1"}') == "INVALID_STRUCTURED_RESPONSE"
    assert _parse_model_query_response(
        '{"query_text":"SELECT 1","reason":"extra"}'
    ) == "INVALID_STRUCTURED_RESPONSE"
    assert _parse_model_query_response('{"query_text":""}') == "INVALID_STRUCTURED_RESPONSE"


def test_generation_attempts_preserve_rejected_candidate_and_final_success():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    invalid = "SELECT MissingColumn FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    corrected = "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[invalid, corrected],
        ),
    ):
        result = generate_query_result_for_step("Return DrugOverrides NDCKey values")

    assert result["queries"] == [corrected]
    assert result["failure_category"] is None
    assert result["generation_attempts"] == [
        {
            "attempt": 1,
            "source": "model",
            "outcome": "rejected",
            "failure_category": "COLUMN_NOT_IN_DDL",
            "failure_reason": (
                "The generated SQL referenced columns outside the selected DDL context: "
                "MissingColumn"
            ),
            "candidate_query_text": invalid,
        },
        {
            "attempt": 2,
            "source": "model",
            "outcome": "accepted",
            "failure_category": None,
            "failure_reason": None,
            "candidate_query_text": corrected,
        },
    ]


def test_generate_queries_retries_invalid_structured_model_response():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    corrected = "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=["INVALID_STRUCTURED_RESPONSE", corrected],
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "invalid-json-envelope",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return DrugOverrides NDCKey values",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected]
    assert call_bedrock.call_count == 2
    assert "required JSON envelope" in call_bedrock.call_args_list[1].args[2]


def test_prompt_requires_structured_query_text_json():
    assert 'Return ONLY one JSON object' in SYSTEM_PROMPT
    assert '{"query_text": "SELECT ..."}' in SYSTEM_PROMPT
    assert '{"query_text": null}' in SYSTEM_PROMPT


def test_prompt_allows_any_explicit_runtime_input_to_become_a_query_param():
    assert "open-ended DataQuery contract, not a fixed whitelist" in SYSTEM_PROMPT
    assert "Rx Number:         {{RxNumber}}" in SYSTEM_PROMPT
    assert "{{AssociatedPrescriptionRefNumber}}" in SYSTEM_PROMPT
    assert "never a reason to reject an otherwise table-and-column-grounded query" in SYSTEM_PROMPT


def test_prompt_distinguishes_generic_scalar_and_collection_runtime_inputs():
    runtime_contract = SYSTEM_PROMPT.split(
        "4. Runtime inputs are an open-ended DataQuery contract", 1
    )[1].split("Canonical examples include:", 1)[0]
    runtime_contract = " ".join(runtime_contract.split())

    assert "scalar runtime business value" in runtime_contract
    assert "{{RuntimeInput}}" in runtime_contract
    assert "[[PascalCasePluralCollectionInput]]" in runtime_contract
    assert "IN ([[PascalCasePluralCollectionInput]])" in runtime_contract
    assert "Never use a scalar {{RuntimeInput}} placeholder for a collection" in runtime_contract
    assert "do not invent a collection unless multiplicity is explicit" in runtime_contract
    assert not any(
        term in runtime_contract.casefold()
        for term in ("ncpdp", "reject code", "edit")
    )


def test_model_path_preserves_explicit_collection_and_scalar_runtime_shapes(monkeypatch):
    ddl = "CREATE TABLE [HRX].[dbo].[KnownTable] ([Id] int);"
    collection_sql = (
        "SELECT k.Id FROM HRX.dbo.KnownTable k WITH (NOLOCK) "
        "WHERE k.Id IN ([[SubmittedItemIds]])"
    )
    scalar_sql = (
        "SELECT k.Id FROM HRX.dbo.KnownTable k WITH (NOLOCK) "
        "WHERE k.Id = {{ItemId}}"
    )
    responses = []
    for query in (collection_sql, scalar_sql):
        response = MagicMock()
        response.choices[0].message.content = json.dumps({"query_text": query})
        responses.append(response)
    client = MagicMock()
    client.chat.completions.create.side_effect = responses
    _configure_mock_completion_provider(monkeypatch, client)

    with patch(
        "inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]
    ):
        collection_result = generate_query_result_for_step(
            "Return KnownTable Id values filtered to the submitted list of item IDs."
        )
        scalar_result = generate_query_result_for_step(
            "Return the KnownTable Id value matching the current item ID."
        )

    assert collection_result["queries"] == [collection_sql]
    assert collection_result["validation_status"] == "VALIDATED"
    assert scalar_result["queries"] == [scalar_sql]
    assert scalar_result["validation_status"] == "VALIDATED"
    assert "[[" not in scalar_result["queries"][0]
    assert client.chat.completions.create.call_count == 2


def test_runtime_column_semantics_reject_unrelated_identifier_mapping():
    assert _find_runtime_column_mapping_artifacts(
        "SELECT COUNT(*) FROM InMemory.dbo.EO_HISTORY eh "
        "WHERE eh.RejectEdits_EditId = {{RxNumber}}"
    ) == [
        "column eh.RejectEdits_EditId is semantically incompatible with runtime input {{RxNumber}}"
    ]
    assert _find_runtime_column_mapping_artifacts(
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claimpharm cp "
        "WHERE cp.rxnumber = {{RxNumber}}"
    ) == []
    assert _find_runtime_column_mapping_artifacts(
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claim c "
        "WHERE RTRIM(c.referralid) = RTRIM({{RxNumber}})"
    ) == [
        "column c.referralid is semantically incompatible with runtime input {{RxNumber}}"
    ]
    assert _find_runtime_column_mapping_artifacts(
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claim c "
        "WHERE CAST({{RxNumber}} AS varchar(50)) = RTRIM(c.referralid)"
    ) == [
        "column c.referralid is semantically incompatible with runtime input {{RxNumber}}"
    ]
    assert _find_runtime_column_mapping_artifacts(
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claimpharm cp "
        "WHERE RTRIM(cp.rxnumber) = RTRIM({{RxNumber}})"
    ) == []


def test_generate_queries_repairs_semantically_incompatible_runtime_column():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[EO_HISTORY] "
        "([RejectEdits_EditId] nvarchar(max), [MemberId] nvarchar(max));\n"
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([rxnumber] char(50));"
    )
    wrong = (
        "SELECT COUNT(*) AS PaidClaimCount FROM InMemory.dbo.EO_HISTORY eh "
        "WHERE eh.RejectEdits_EditId = {{RxNumber}}"
    )
    corrected = (
        "SELECT COUNT(*) AS PaidClaimCount "
        "FROM plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "WHERE cp.rxnumber = {{RxNumber}}"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "semantic-runtime-mapping",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Count paid claims for the same Rx number",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected]
    assert call_bedrock.call_count == 2


def test_generate_queries_repairs_prescription_history_scope_and_ordering():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[MEMBER_HISTORY] "
        "([ProviderId] nvarchar(max), [RxNumber] nvarchar(max), "
        "[Fill_Date] datetime, [RxDateWritten] datetime, [ClaimId] bigint);"
    )
    wrong = (
        "SELECT TOP (1) h.RxDateWritten AS DatePrescriptionWritten "
        "FROM InMemory.dbo.MEMBER_HISTORY h "
        "WHERE h.RxNumber = {{RxNumber}} ORDER BY h.RxDateWritten ASC"
    )
    corrected = (
        "SELECT TOP (1) h.RxDateWritten AS DatePrescriptionWritten "
        "FROM InMemory.dbo.MEMBER_HISTORY h "
        "WHERE h.ProviderId = {{ProviderId}} AND h.RxNumber = {{RxNumber}} "
        "ORDER BY h.Fill_Date ASC, h.ClaimId ASC"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return the oldest prescription occurrence for the current provider and "
            "submitted Rx number, ordered by earliest Fill_Date."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "provider scope" in call_bedrock.call_args_list[1].args[2]


def test_generate_queries_repairs_reject_code_configuration_list_lookup():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[edi_pharm_universal] "
        "([OtherPayerRejects] char(3), [claimid] bigint);",
        "CREATE TABLE [HRX].[dbo].[NDCParameters] "
        "([PARAMETER_NAME] varchar(100), [PARAMETER_VALUE] varchar(100), "
        "[EFFDATE] datetime, [ENDDATE] datetime);",
    ]
    wrong = (
        "SELECT COUNT(*) AS MatchCount "
        "FROM plandata_rx_production.dbo.edi_pharm_universal e WITH (NOLOCK) "
        "JOIN HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "ON e.OtherPayerRejects = p.PARAMETER_VALUE "
        "WHERE p.PARAMETER_NAME = 'REJECT_CODE'"
    )
    corrected = (
        "SELECT p.PARAMETER_VALUE AS RejectCode "
        "FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'REJECT_CODE' "
        "AND {{DateOfService}} BETWEEN p.EFFDATE AND p.ENDDATE"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return the approved NDCParameters Reject_Code list for the submitted COB "
            "reject-code occurrence scope."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "configuration-list query" in call_bedrock.call_args_list[1].args[2]


def test_generate_queries_repairs_date_sensitive_parameter_effective_window():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDCParameters] "
        "([PARAMETER_NAME] varchar(100), [PARAMETER_VALUE] varchar(100), "
        "[EFFDATE] datetime, [ENDDATE] datetime);"
    )
    wrong = (
        "SELECT p.PARAMETER_VALUE AS RetentionDays "
        "FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'RetentionThreshold'"
    )
    corrected = (
        "SELECT p.PARAMETER_VALUE AS RetentionDays "
        "FROM HRX.dbo.NDCParameters p WITH (NOLOCK) "
        "WHERE p.PARAMETER_NAME = 'RetentionThreshold' "
        "AND {{EvaluationDate}} BETWEEN p.EFFDATE AND p.ENDDATE"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return the configured retention threshold used to evaluate the current "
            "transaction timestamp."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "EFFDATE/ENDDATE evaluation window" in call_bedrock.call_args_list[1].args[2]


def test_generate_queries_repairs_incomplete_drug_override_exclusion_lookup():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[DrugOverrides] ("
        "[OverrideID] int NOT NULL, [NDCKey] char(11), [GCN_SeqNo] char(6), "
        "[HIC3] char(3), [Type] varchar(50), [EffDate] smalldatetime, "
        "[TermDate] smalldatetime);"
    )
    wrong = (
        "SELECT COUNT(*) AS ExclusionCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = 'State_Exclusion_List' "
        "AND d.NDCKey = {{ClaimTransaction.Ndc}}"
    )
    corrected = (
        "SELECT COUNT(*) AS ExclusionCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = 'State_Exclusion_List' "
        "AND (d.NDCKey = {{ClaimTransaction.Ndc}} "
        "OR d.GCN_SeqNo = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}} "
        "OR d.HIC3 = {{ClaimRequest.DrugRequested.HIC3.Code}}) "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.TermDate"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Check that the current prescription is not on the configured exclusion list."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    repair_feedback = call_bedrock.call_args_list[1].args[2]
    assert "GCN_SeqNo, HIC3" in repair_feedback
    assert "DateOfService EffDate/TermDate" in repair_feedback


ORIGINAL_CLAIM_MEANING = "Return CreateDate from the matched original claim."
ORIGINAL_CLAIM_CRITERION = [
    "Use Rx/Service Reference Number, Product/Service ID (NDC), Date of Service, "
    "and Service Provider ID to find the original submission in claim history."
]
ORIGINAL_CLAIM_FROM = (
    "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
    "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
    "ON cp.claimid = c.claimid "
)
ORIGINAL_CLAIM_PREDICATES = (
    "cp.rxnumber = {{RxNumber}} AND cp.ndckey = {{ClaimTransaction.Ndc}} "
    "AND c.provid = {{ProviderId}} AND c.startdate = {{DateOfService}}"
)


def _original_claim_artifacts(sql, criteria=ORIGINAL_CLAIM_CRITERION):
    return _find_required_business_concept_artifacts(
        sql, ORIGINAL_CLAIM_MEANING, acceptance_criteria=criteria
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE "
        + ORIGINAL_CLAIM_PREDICATES,
        "SELECT c.createdate AS OriginalClaimCreateDate "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "WHERE c.claimid = {{OriginalClaimId}}",
    ],
    ids=["composite", "original-claim-id"],
)
def test_original_claim_match_accepts_owned_mandatory_runtime_predicates(sql):
    assert _original_claim_artifacts(sql) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE cp.rxnumber = {{RxNumber}}",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE ("
        + ORIGINAL_CLAIM_PREDICATES.replace(" AND ", " OR ")
        + ")",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE NOT ("
        + ORIGINAL_CLAIM_PREDICATES
        + ")",
        "SELECT CASE WHEN "
        + ORIGINAL_CLAIM_PREDICATES
        + " THEN c.createdate END AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM,
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "JOIN plandata_rx_production.dbo.unrelated u WITH (NOLOCK) "
        "ON u.otherid = c.claimid WHERE u.rxnumber = {{RxNumber}} "
        "AND u.ndckey = {{ClaimTransaction.Ndc}} AND u.provid = {{ProviderId}} "
        "AND u.startdate = {{DateOfService}}",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE EXISTS ("
        "SELECT 1 FROM plandata_rx_production.dbo.claim x "
        "JOIN plandata_rx_production.dbo.claimpharm xp ON xp.claimid = x.claimid "
        "WHERE xp.rxnumber = {{RxNumber}} "
        "AND xp.ndckey = {{ClaimTransaction.Ndc}} "
        "AND x.provid = {{ProviderId}} AND x.startdate = {{DateOfService}})",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE cp.rxnumber = {{DateOfService}} "
        "AND cp.ndckey = {{ProviderId}} AND c.provid = {{ClaimTransaction.Ndc}} "
        "AND c.startdate = {{RxNumber}}",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "WHERE NOT c.claimid = {{OriginalClaimId}}",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "WHERE c.claimid = {{OriginalClaimId}} OR c.claimid IS NULL",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "WHERE EXISTS (SELECT 1 FROM plandata_rx_production.dbo.claim x "
        "WHERE x.claimid = {{OriginalClaimId}})",
        "SELECT CASE WHEN c.claimid = {{OriginalClaimId}} THEN c.createdate END "
        "AS OriginalClaimCreateDate FROM plandata_rx_production.dbo.claim c WITH (NOLOCK)",
        "SELECT c.createdate AS OriginalClaimCreateDate "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON cp.claimid = c.claimid WHERE cp.claimid = {{OriginalClaimId}}",
    ],
    ids=[
        "partial",
        "or",
        "not",
        "projection",
        "unrelated-alias",
        "subquery",
        "wrong-runtime",
        "id-not",
        "id-or",
        "id-subquery",
        "id-projection",
        "id-wrong-owner",
    ],
)
def test_original_claim_match_rejects_nonmandatory_or_misowned_predicates(sql):
    assert _original_claim_artifacts(sql)


def test_original_claim_match_uses_only_one_selected_list_criterion():
    sql = "SELECT c.createdate FROM plandata_rx_production.dbo.claim c"
    complete = ["Match by Rx number, NDC, provider, and DOS."]
    incomplete = ["Match by Rx number, NDC, and provider."]

    assert _original_claim_artifacts(sql, ORIGINAL_CLAIM_CRITERION[0]) == []
    assert _original_claim_artifacts(sql, ORIGINAL_CLAIM_CRITERION * 2) == []
    assert _original_claim_artifacts(sql, incomplete) == []
    assert _original_claim_artifacts(sql, complete)


@pytest.mark.parametrize("draft_mode", [False, True], ids=["strict", "draft"])
def test_original_claim_match_integrates_with_strict_and_draft_validation(draft_mode):
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ("
        "[claimid] char(15), [createdate] datetime, [provid] char(15), "
        "[startdate] datetime);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ("
        "[claimid] char(15), [rxnumber] char(50), [ndckey] char(11));",
    ]
    candidate = (
        "SELECT c.createdate AS OriginalClaimCreateDate "
        + ORIGINAL_CLAIM_FROM
        + "WHERE cp.rxnumber = {{RxNumber}}"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=candidate,
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            ORIGINAL_CLAIM_MEANING,
            acceptance_criteria=ORIGINAL_CLAIM_CRITERION,
            draft_mode=draft_mode,
        )

    expected = "original-claim match is missing mandatory selected-criterion predicates"
    if draft_mode:
        assert result["queries"] == [candidate]
        assert result["validation_status"] == "DRAFT_REQUIRES_REVIEW"
        assert any(expected in warning for warning in result["review_warnings"])
    else:
        assert result["queries"] == []
        assert result["validation_status"] is None
        assert expected in call_bedrock.call_args_list[1].args[2]


def test_generate_queries_repairs_selected_row_to_use_stable_identifier():
    ddls = [
        "CREATE TABLE [InMemory].[dbo].[SCHEDULEII] "
        "([ClaimId] nvarchar(max), [MemberId] nvarchar(max), "
        "[ProviderId] nvarchar(max), [RXNumber] nvarchar(max), "
        "[QuantityPrescribed] decimal(29,9));",
        "CREATE TABLE [plandata_rx_production].[dbo].[ClaimPartial] "
        "([claimid] char(15), [AssociatedPrescriptionRefNumber] varchar(50), "
        "[IntendedQuantityToBeDispensed] decimal(29,9));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] "
        "([claimid] char(15), [memid] char(15), [provid] char(15));",
    ]
    wrong = (
        "SELECT cp.IntendedQuantityToBeDispensed AS OriginalQuantityPrescribed "
        "FROM plandata_rx_production.dbo.ClaimPartial cp WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "ON c.claimid = cp.claimid "
        "WHERE c.memid = {{MemberId}} AND c.provid = {{ProviderId}} "
        "AND cp.AssociatedPrescriptionRefNumber = {{RxNumber}}"
    )
    corrected = (
        "SELECT s.QuantityPrescribed AS OriginalQuantityPrescribed "
        "FROM InMemory.dbo.SCHEDULEII s "
        "WHERE s.ClaimId = {{OriginalClaimId}}"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return Quantity Prescribed from the selected original paid claim."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "stable claim identifier" in call_bedrock.call_args_list[1].args[2]


def test_generation_repairs_unordered_initial_partial_scalar_lookup():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[ClaimPartial] ("
        "[claimid] char(15), [DispensingStatus] char(1), "
        "[AssociatedPrescriptionRefNumber] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ("
        "[claimid] char(15), [startdate] smalldatetime);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ("
        "[claimid] char(15), [claimline] int, [rxdatewritten] char(10));",
    ]
    unordered = (
        "SELECT DISTINCT p.rxdatewritten AS InitialPartialRxWrittenDate "
        "FROM plandata_rx_production.dbo.ClaimPartial cp WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "ON c.claimid = cp.claimid "
        "JOIN plandata_rx_production.dbo.claimpharm p WITH (NOLOCK) "
        "ON p.claimid = cp.claimid"
    )
    corrected = (
        "SELECT TOP (1) p.rxdatewritten AS InitialPartialRxWrittenDate "
        "FROM plandata_rx_production.dbo.ClaimPartial cp WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "ON c.claimid = cp.claimid "
        "JOIN plandata_rx_production.dbo.claimpharm p WITH (NOLOCK) "
        "ON p.claimid = cp.claimid "
        "ORDER BY c.startdate ASC, c.claimid ASC, p.claimline ASC"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[unordered, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return the Rx Written Date from the qualifying initial partial claim."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "TOP (1)" in call_bedrock.call_args_list[1].args[2]


def test_generation_repairs_exact_icd10_diagnosis_match_to_four_characters():
    ddl = (
        "CREATE TABLE [IPA].[dbo].[DiagCode] ("
        "[codeid] char(8) NOT NULL, [IcdVersion] char(1) NOT NULL, "
        "[effdate] smalldatetime NOT NULL, [termdate] smalldatetime NOT NULL);"
    )
    wrong = (
        "SELECT COUNT(*) AS DiagnosisCodeReferenceCount "
        "FROM IPA.dbo.DiagCode d WITH (NOLOCK) "
        "WHERE d.codeid = {{DiagnosisCode}} AND d.IcdVersion = '0' "
        "AND {{DateOfService}} BETWEEN d.effdate AND d.termdate"
    )
    corrected = wrong.replace(
        "d.codeid = {{DiagnosisCode}}",
        "SUBSTRING(d.codeid, 1, 4) = SUBSTRING({{DiagnosisCode}}, 1, 4)",
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Count matching active ICD-10 diagnosis-code reference rows for the submitted "
            "diagnosis code and date of service."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "first four code characters" in call_bedrock.call_args_list[1].args[2]


def test_generation_repairs_edit_prefixed_package_billing_type():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[DrugOverrides] ("
        "[OverrideID] int NOT NULL, [NDCKey] char(11) NULL, "
        "[GCN_SeqNo] char(6) NULL, [HIC3] char(3) NULL, "
        "[Type] varchar(50) NOT NULL, [EffDate] datetime NOT NULL, "
        "[TermDate] datetime NOT NULL);"
    )
    wrong = (
        "SELECT COUNT(*) AS PackageBillingOverrideCount "
        "FROM HRX.dbo.DrugOverrides d WITH (NOLOCK) "
        "WHERE d.Type = '7239_PkgBilling_Bypass' "
        "AND {{DateOfService}} BETWEEN d.EffDate AND d.TermDate "
        "AND (d.NDCKey = {{ClaimTransaction.Ndc}} "
        "OR d.GCN_SeqNo = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}} "
        "OR d.HIC3 = {{ClaimRequest.DrugRequested.HIC3.Code}})"
    )
    corrected = wrong.replace("7239_PkgBilling_Bypass", "PkgBilling_Bypass")
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._grounded_business_pattern_candidate",
            return_value=None,
        ),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Return the active package-billing bypass DrugOverrides count for the current drug."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "PkgBilling_Bypass" in call_bedrock.call_args_list[1].args[2]


def test_generation_repairs_member_exclusion_gcn_type_literal():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[MemberExclusion] ("
        "[Memid] char(15) NOT NULL, [Type] varchar(15) NOT NULL, "
        "[Value] varchar(15) NOT NULL, [EffDate] smalldatetime NOT NULL, "
        "[TermDate] smalldatetime NOT NULL);"
    )
    wrong = (
        "SELECT COUNT(*) AS MemberExclusionCount "
        "FROM HRX.dbo.MemberExclusion m WITH (NOLOCK) "
        "WHERE m.Memid = {{MemberId}} AND m.Type = 'GCN_Seqno' "
        "AND m.Value = {{ClaimRequest.DrugRequested.GCNSeqNo.Code}} "
        "AND {{DateOfService}} BETWEEN m.EffDate AND m.TermDate"
    )
    corrected = wrong.replace("GCN_Seqno", "GCNSEQNO")
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Count active MemberExclusion rows for the current member and date of service "
            "where the exclusion is at the GCN sequence number level."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "GCNSEQNO" in call_bedrock.call_args_list[1].args[2]


def test_generation_repairs_incomplete_contract_term_drug_lookup():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[CONTRACT_TERM] ("
        "[ContractId] nvarchar(max) NOT NULL, [TermId] nvarchar(max) NOT NULL, "
        "[Status] nvarchar(max) NOT NULL, [ProvType] nvarchar(max) NOT NULL, "
        "[EffDate] datetime2 NOT NULL, [TermDate] datetime2 NOT NULL);"
    )
    wrong = (
        "SELECT ct.ContractId, ct.TermId, {{Ndc}} AS SubmittedNdc "
        "FROM InMemory.dbo.CONTRACT_TERM ct "
        "WHERE ct.ContractId = {{ContractId}} "
        "AND {{DateOfService}} BETWEEN ct.EffDate AND ct.TermDate"
    )
    corrected = (
        "SELECT COUNT(*) AS ContractTermCount "
        "FROM InMemory.dbo.CONTRACT_TERM ct "
        "WHERE RTRIM(ct.ContractId) <> ''"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._grounded_business_pattern_candidate",
            return_value=None,
        ),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[wrong, corrected],
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step(
            "Determine whether no valid direct NDC or GCN contract-term match exists "
            "for the submitted drug."
        )

    assert result["queries"] == [corrected]
    assert result["validation_status"] == "VALIDATED"
    assert call_bedrock.call_count == 2
    assert "nonblank ContractId" in call_bedrock.call_args_list[1].args[2]


def test_generation_converges_compound_max_day_dose_tasks_on_source_lookup():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDCMaintDetails] ("
        "[Planid] varchar(15), [EffDate] smalldatetime, [NDCKey] char(11), "
        "[GCN_SeqNo] char(6), [TC] char(3), [TermDate] smalldatetime, "
        "[MaxDayDose] varchar(15), [ChangedDate] smalldatetime);"
    )
    meanings = [
        "For the current compound ingredient occurrence, check that an applicable "
        "plan/date-effective MaxDayDose was found and is not zero.",
        "For the same current compound ingredient occurrence, compare daily quantity "
        "dispensed to the applicable MaxDayDose from step 1.",
    ]

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        results = [generate_query_result_for_step(meaning) for meaning in meanings]

    queries = [result["queries"][0] for result in results]
    assert len(set(queries)) == 1
    assert all(result["validation_status"] == "VALIDATED" for result in results)
    assert "FROM HRX.dbo.NDCMaintDetails" in queries[0]
    assert "nmd.NDCKey = {{IngredientNdc}}" in queries[0]
    assert "RTRIM(nmd.Planid) = RTRIM({{PlanId}})" in queries[0]
    assert "QuantityDispensed" not in queries[0]
    assert "DaysSupply" not in queries[0]
    call_bedrock.assert_not_called()


def test_generation_converges_effective_ingredient_desi_tasks_on_one_row():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDC_DESI_Mstr] ("
        "[NDCKey] char(11), [DESI] char(1), [DESIDate] datetime, "
        "[EffDate] datetime, [EndDate] datetime, "
        "CONSTRAINT [PK_NDC_DESI_Mstr] PRIMARY KEY ([NDCKey], [EffDate], [EndDate]));"
    )
    meanings = [
        "For the current compound ingredient, look up the date-effective "
        "NDC_DESI_Mstr row. The lookup should also return the row's DESI and DESI date.",
        "For the same effective NDC_DESI_Mstr row found for the current compound "
        "ingredient, return the DESI value for a downstream denial-value comparison.",
        "For the same effective NDC_DESI_Mstr row found for the current compound "
        "ingredient, return the DESI date for a downstream Date of Service comparison.",
    ]

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        results = [generate_query_result_for_step(meaning) for meaning in meanings]

    queries = [result["queries"][0] for result in results]
    assert len(set(queries)) == 1
    assert all(result["validation_status"] == "VALIDATED" for result in results)
    assert "1 AS RecordFound" in queries[0]
    assert "d.DESI AS Desi" in queries[0]
    assert "d.DESIDate AS DesiDate" in queries[0]
    assert "ORDER BY d.EffDate DESC, d.EndDate DESC" in queries[0]
    call_bedrock.assert_not_called()


def test_generation_converges_current_ndc_desi_tasks_on_one_effective_row():
    ddl = (
        "CREATE TABLE [HRX].[dbo].[NDC_DESI_Mstr] ("
        "[NDCKey] char(11), [DESI] char(1), [DESIDate] datetime, "
        "[EffDate] datetime, [EndDate] datetime, "
        "CONSTRAINT [PK_NDC_DESI_Mstr] PRIMARY KEY ([NDCKey], [EffDate], [EndDate]));"
    )
    meanings = [
        "No date-effective NDC_DESI_Mstr record exists for the current prescription NDC "
        "on the claim Date of Service.",
        "The DESI value on the same date-effective NDC_DESI_Mstr record for the current "
        "NDC and DOS is invalid value 5.",
        "The DESI value on the same active NDC_DESI_Mstr lookup row is invalid value 6.",
        "The DESI date on the same date-effective NDC_DESI_Mstr record is on or before "
        "the claim Date of Service.",
    ]

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        results = [generate_query_result_for_step(meaning) for meaning in meanings]

    queries = [result["queries"][0] for result in results]
    assert len(set(queries)) == 1
    assert all(result["validation_status"] == "VALIDATED" for result in results)
    assert "d.NDCKey = {{ClaimTransaction.Ndc}}" in queries[0]
    assert "1 AS RecordFound" in queries[0]
    assert "d.DESI AS Desi" in queries[0]
    assert "d.DESIDate AS DesiDate" in queries[0]
    assert "ORDER BY d.EffDate DESC, d.EndDate DESC" in queries[0]
    assert "{{IngredientNdc}}" not in queries[0]
    call_bedrock.assert_not_called()


def test_generation_converges_same_candidate_eo_tasks_on_one_count_query():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[EO_HISTORY] ("
        "[AuthorizationId] nvarchar(max), [CardHolderId] nvarchar(max), "
        "[StartDate] datetime2, [EndDate] datetime2, [Status] nvarchar(max), "
        "[GCNSeqNo] nvarchar(max), [IT_CNT] int, "
        "[RejectEdits_EditId] nvarchar(max));"
    )
    meanings = [
        "For the same candidate EO_history occurrence, the claim Date of Service is on "
        "or after the EO effective date.",
        "For the same candidate EO_history occurrence, the claim Date of Service is on "
        "or before the EO term date.",
        "For the same candidate EO_history occurrence, the EO_history GCN_SEQNO matches "
        "the current claim GCN.",
        "For the same candidate EO_history occurrence, the EO reject-edit list contains "
        "the requested edit.",
    ]

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        results = [generate_query_result_for_step(meaning) for meaning in meanings]

    queries = [result["queries"][0] for result in results]
    assert len(set(queries)) == 1
    assert all(result["validation_status"] == "VALIDATED" for result in results)
    assert "COUNT(DISTINCT eh.AuthorizationId)" in queries[0]
    assert "eh.Status = '1'" in queries[0]
    assert "eh.IT_CNT > 0" in queries[0]
    call_bedrock.assert_not_called()


def test_generation_converges_selected_partial_tasks_on_reusable_latest_row():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] "
        "([claimid] char(15), [memid] char(15), [provid] char(15), "
        "[startdate] datetime, [status] char(10), [resubclaimid] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([claimid] char(15), [claimline] int, [rxnumber] char(50), [ndckey] char(11));",
        "CREATE TABLE [plandata_rx_production].[dbo].[ClaimPartial] "
        "([claimid] char(15), [DispensingStatus] char(1), "
        "[AssociatedPrescriptionRefNumber] char(15));",
    ]
    meanings = [
        "The submitted Associated Prescription/Service Reference Number identifies the "
        "same selected prior partial-fill history occurrence.",
        "The same selected prior partial-fill history occurrence has an allowed payable "
        "claim status.",
        "Incoming claim date of service equals the date of service for the same selected "
        "prior partial-fill history occurrence.",
    ]

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch("inrules_data_agent.generator.generate._call_bedrock") as call_bedrock,
    ):
        results = [generate_query_result_for_step(meaning) for meaning in meanings]

    queries = [result["queries"][0] for result in results]
    assert len(set(queries)) == 1
    assert all(result["validation_status"] == "VALIDATED" for result in results)
    assert "c.claimid AS SelectedPartialClaimId" in queries[0]
    assert "ORDER BY c.startdate DESC, c.claimid DESC, p.claimline DESC" in queries[0]
    call_bedrock.assert_not_called()


def test_deterministic_column_repair_uses_unique_schema_owner():
    ddl = """
    CREATE TABLE [plandata_rx_production].[dbo].[claimpharm]
    ([metricqty] money, [dayssupply] int, [ndckey] char(11));
    CREATE TABLE [InMemory].[dbo].[MEMBER_HISTORY]
    ([GCNSeqNo] nvarchar(max), [Quantity] decimal(29,9));
    """
    sql = (
        "SELECT cp.QuantityDispensed, cp.DaysSupply, mh.GCNSeqNo_Code "
        "FROM plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "JOIN InMemory.dbo.MEMBER_HISTORY mh ON cp.ndckey = mh.GCNSeqNo"
    )

    repaired = _repair_invalid_column_references(
        sql,
        ddl,
        ["cp.QuantityDispensed", "cp.DaysSupply", "mh.GCNSeqNo_Code"],
    )

    assert "cp.metricqty" in repaired
    assert "cp.dayssupply" in repaired
    assert "mh.gcnseqno" in repaired


def test_deterministic_column_repair_strips_hallucinated_prefix_from_real_column():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([OverrideID] int);"
    sql = "SELECT d.OvrRuleMatchOverrideID FROM HRX.dbo.DrugOverrides d WITH (NOLOCK)"

    repaired = _repair_invalid_column_references(
        sql, ddl, ["d.OvrRuleMatchOverrideID"]
    )

    assert repaired == "SELECT d.overrideid FROM HRX.dbo.DrugOverrides d WITH (NOLOCK)"


def test_generate_queries_returns_deterministically_repaired_column_without_retry():
    ddl = (
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([metricqty] money);"
    )
    generated = (
        "SELECT cp.QuantityDispensed AS HistoryQuantity "
        "FROM plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK)"
    )
    corrected = (
        "SELECT cp.metricqty AS HistoryQuantity "
        "FROM plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK)"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=generated,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "deterministic-column-repair",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return historical quantity dispensed",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected]
    assert call_bedrock.call_count == 1


def test_column_repair_suggests_schema_owned_business_columns():
    ddl = """
    CREATE TABLE [plandata_rx_production].[dbo].[claimpharm]
    ([ndckey] char(11), [metricqty] money, [dayssupply] int);
    CREATE TABLE [InMemory].[dbo].[MEMBER_HISTORY]
    ([GCNSeqNo] nvarchar(max), [Quantity] decimal(29,9), [DaysSupply] int);
    """
    sql = (
        "SELECT cp.QuantityDispensed, cp.DaysSupply, mh.GCNSeqNo_Code "
        "FROM plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "JOIN InMemory.dbo.MEMBER_HISTORY mh ON cp.ndckey = mh.GCNSeqNo"
    )

    suggestions = _column_repair_suggestions(
        ["cp.QuantityDispensed", "cp.DaysSupply", "mh.GCNSeqNo_Code"],
        sql,
        ddl,
    )

    assert any("claimpharm.metricqty" in item for item in suggestions)
    assert any("claimpharm.dayssupply" in item for item in suggestions)
    assert any("member_history.gcnseqno" in item for item in suggestions)


def test_prompt_uses_nolock_only_for_physical_tables():
    assert "Never add NOLOCK to InMemory logical DTO table references." in SYSTEM_PROMPT
    assert (
        "Add WITH (NOLOCK) after every physical SQL Server table reference."
        in SYSTEM_PROMPT
    )


def test_generate_queries_repairs_count_when_values_are_requested():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[ENROLLMENT] "
        "([MemberId] nvarchar(max), [RateCode] nvarchar(max));"
    )
    corrected_sql = (
        "SELECT RateCode FROM InMemory.dbo.ENROLLMENT "
        "WHERE MemberId = {{MemberId}}"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[
                "SELECT COUNT(*) FROM InMemory.dbo.ENROLLMENT "
                "WHERE MemberId = {{MemberId}}",
                corrected_sql,
            ],
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "3018",
                "description": "CHIP eligibility rule",
                "acceptance_criteria": "Member must have active coverage",
                "steps": [
                    {
                        "step_number": 4,
                        "business_meaning": "Return active member rate-code values",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 2
    repair_feedback = call_bedrock.call_args_list[1].args[2]
    assert "COUNT(*) output does not match" in repair_feedback


def test_generate_queries_rejects_count_when_values_are_requested_after_repair():
    ddl = (
        "CREATE TABLE [InMemory].[dbo].[ENROLLMENT] "
        "([MemberId] nvarchar(max), [RateCode] nvarchar(max));"
    )
    count_sql = "SELECT COUNT(*) FROM InMemory.dbo.ENROLLMENT"

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=count_sql,
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "3018",
                "steps": [
                    {
                        "step_number": 4,
                        "business_meaning": "Return active member rate-code values",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_matched_true_when_openai_returns_sql():
    with patch("inrules_data_agent.generator.generate._call_bedrock", return_value=MOCK_SQL):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "3015",
                "steps": [
                    {
                        "step_number": 4,
                        "business_meaning": "Query DrugOverrides WHERE ndc = incoming_ndc AND type = '3013_Opioid'",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [MOCK_SQL]


def test_empty_model_completion_is_retried_before_failure():
    with patch(
        "inrules_data_agent.generator.generate._call_bedrock", return_value=None
    ) as call_bedrock:
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "3015",
                "steps": [
                    {
                        "step_number": 4,
                        "business_meaning": "Query DrugOverrides WHERE ndc = incoming_ndc",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert result["failure_category"] == "EMPTY_MODEL_COMPLETION"
    assert call_bedrock.call_count == 4


def test_repeated_rejected_candidate_stops_repairs_early():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    repeated = "SELECT MissingColumn FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=repeated,
        ) as call_bedrock,
    ):
        result = generate_query_result_for_step("Return DrugOverrides NDCKey values")

    assert result["queries"] == []
    assert result["failure_category"] == "COLUMN_NOT_IN_DDL"
    assert call_bedrock.call_count == 2
    assert [attempt["failure_category"] for attempt in result["generation_attempts"]] == [
        "COLUMN_NOT_IN_DDL",
        "REPEATED_MODEL_CANDIDATE",
    ]


def test_bulk_generate_queries_returns_result_per_item_in_order():
    with patch("inrules_data_agent.generator.generate._call_bedrock", return_value=MOCK_SQL):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries/bulk",
            json={"generation_mode": "strict",
                "items": [
                    {
                        "edit_id": "3015",
                        "steps": [
                            {
                                "step_number": 1,
                                "business_meaning": "global check only",
                                "requires_data_query": False,
                            },
                            {
                                "step_number": 4,
                                "business_meaning": "Query DrugOverrides WHERE ndc = incoming_ndc",
                                "requires_data_query": True,
                            },
                        ],
                    },
                    {
                        "edit_id": "3002",
                        "steps": [
                            {
                                "step_number": 3,
                                "business_meaning": "Query DrugOverrides WHERE hic3 = incoming_hic3",
                                "requires_data_query": True,
                            }
                        ],
                    },
                ]
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert [item["edit_id"] for item in body["items"]] == ["3015", "3002"]
    assert len(body["items"][0]["queries"]) == 1
    assert body["items"][0]["queries"][0]["step_number"] == 4
    assert body["items"][0]["queries"][0]["queries"] == [MOCK_SQL]
    assert len(body["items"][1]["queries"]) == 1
    assert body["items"][1]["queries"][0]["step_number"] == 3
    assert body["items"][1]["queries"][0]["queries"] == [MOCK_SQL]
    assert [item["generation_mode"] for item in body["items"]] == ["strict", "strict"]
    assert body["total_items"] == 2
    assert body["successful_items"] == 2
    assert body["failed_items"] == 0
    assert body["data_agent_status"] == "available"
    assert body["data_agent_runtime"]["implementation_path"]


def test_bulk_generate_queries_isolates_item_failures_and_preserves_order():
    first = {
        "edit_id": "1001",
        "description": None,
        "acceptance_criteria": None,
        "queries": [],
        "step_queries": [],
        "unmatched_steps": [],
        "inconclusive_steps": [],
        "data_agent_status": "available",
        "data_agent_mode": "in_process",
        "generation_mode": "strict",
        "data_agent_runtime": {},
    }
    with patch(
        "inrules_data_agent.app.build_generate_queries_response",
        side_effect=[first, RuntimeError("isolated generation failure")],
    ):
        response = TestClient(create_app()).post(
            "/generate_queries/bulk",
            json={
                "generation_mode": "strict",
                "items": [
                    {"edit_id": "1001", "steps": []},
                    {
                        "edit_id": "1002",
                        "steps": [
                            {
                                "step_number": 7,
                                "business_meaning": "Return an external configuration value.",
                                "requires_data_query": True,
                            }
                        ],
                    },
                ],
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert [item["edit_id"] for item in body["items"]] == ["1001", "1002"]
    assert body["items"][1]["data_agent_status"] == "unavailable"
    assert body["items"][1]["failure_category"] == "BULK_ITEM_FAILURE"
    assert body["items"][1]["failure_reason"] == "isolated generation failure"
    assert body["items"][1]["unmatched_steps"] == [7]
    assert body["items"][1]["generation_mode"] == "strict"
    assert body["successful_items"] == 1
    assert body["failed_items"] == 1
    assert body["data_agent_status"] == "partial"


def test_bulk_item_generation_mode_overrides_bulk_default_when_explicit():
    modes = []

    def capture_mode(request):
        modes.append(request.generation_mode)
        return {
            "edit_id": request.edit_id,
            "step_queries": [],
            "queries": [],
            "unmatched_steps": [],
        }

    with patch(
        "inrules_data_agent.app.build_generate_queries_response",
        side_effect=capture_mode,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries/bulk",
            json={
                "generation_mode": "strict",
                "items": [
                    {"edit_id": "1001", "steps": []},
                    {"edit_id": "1002", "generation_mode": "draft", "steps": []},
                ],
            },
        )

    assert response.status_code == 200
    assert modes == ["strict", "draft"]


def test_select_ddls_lists_in_memory_frontier_before_physical_fallback():
    ddls = select_ddls("Return active member rate-code values")

    assert "[InMemory].[dbo]" in ddls[0]
    first_physical = next(
        index for index, ddl in enumerate(ddls) if "[InMemory].[dbo]" not in ddl
    )
    assert all("[InMemory].[dbo]" in ddl for ddl in ddls[:first_physical])


def test_select_ddls_drugoverrides():
    ddls = select_ddls("Query DrugOverrides where NDC matches incoming ndc")
    assert any("DrugOverrides" in ddl for ddl in ddls)
    assert any("NDCKey" in ddl for ddl in ddls)


def test_select_ddls_claim_history():
    ddls = select_ddls("ClaimHistory where status is PAID")
    assert any("CREATE TABLE" in ddl and "claim" in ddl.lower() for ddl in ddls)
    assert any("status" in ddl.lower() for ddl in ddls)


def test_select_ddls_diagnosis_code_includes_complete_ipa_metadata():
    ddls = select_ddls("Query diagnosis code where code matches incoming diagnosis")
    diag_code_ddl = next(ddl for ddl in ddls if "[IPA].[dbo].[DiagCode]" in ddl)

    assert "Stores diagnosis-code reference data used for IPA processing" in diag_code_ddl
    assert "Diagnosis code identifier representing ICD value" in diag_code_ddl
    assert "Present on Admission (POA) value is required" in diag_code_ddl
    assert "Version of ICD coding standard associated with diagnosis code" in diag_code_ddl


def test_select_ddls_includes_enriched_plandata_metadata():
    ddls = select_ddls("Query active member coverage and associated claim")
    claim_ddl = next(
        ddl for ddl in ddls if "[plandata_rx_production].[dbo].[claim]" in ddl
    )
    coverage_ddl = next(
        ddl
        for ddl in ddls
        if "[plandata_rx_production].[dbo].[enrollcoverage]" in ddl
    )

    assert "Header-level claim records for pharmacy or medical services" in claim_ddl
    assert "Primary key of the claim table" in claim_ddl
    assert "Coverage elections for enrolled members" in coverage_ddl
    assert "Ratecode (group num) assigned for the coverage" in coverage_ddl


def test_live_schema_formats_numeric_metadata_from_mcp():
    rows = [
        ["Code", "varchar", "-1.0", None, None, "YES", "1"],
        ["Amount", "decimal", None, "18.0", "2.0", "NO", "2"],
        ["RecordedAt", "datetime2", None, None, "7.0", "YES", "3"],
    ]
    with patch("inrules_data_agent.sql_executor.get_sql_executor") as get_executor:
        get_executor.return_value.execute.return_value = SQLResult(columns=[], rows=rows, row_count=3)
        ddl = generate_module._read_live_schema_table("HRX", "dbo", "McpMetadataTest", "MO")

    assert "[Code] varchar(max) NULL" in ddl
    assert "[Amount] decimal(18,2) NOT NULL" in ddl
    assert "[RecordedAt] datetime2(7) NULL" in ddl


def test_select_ddls_adds_live_schema_for_history_support_tables():
    def fake_live_schema(database, schema, table, jurisdiction):
        assert jurisdiction == "MO"
        return f"CREATE TABLE [{database}].[{schema}].[{table}] ([id] int)"

    with patch(
        "inrules_data_agent.generator.generate._read_live_schema_table",
        side_effect=fake_live_schema,
        create=True,
    ) as read_live_schema:
        ddls = select_ddls(
            "Query claim JOIN claimpharm and enrollkeys LEFT JOIN member using "
            "NDC_Limits DaysTillRefill and NDCMaintDetails MaxScriptDays",
            jurisdiction="MO",
        )

    joined = "\n".join(ddls)
    assert "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm]" in joined
    assert "CREATE TABLE [plandata_rx_production].[dbo].[enrollkeys]" in joined
    assert "CREATE TABLE [plandata_rx_production].[dbo].[member]" in joined
    assert "CREATE TABLE [HRX].[dbo].[NDC_Limits]" in joined
    assert "CREATE TABLE [HRX].[dbo].[NDCMaintDetails]" in joined
    assert "CREATE TABLE [HRX].[dbo].[NDC_Mstr]" in joined
    assert read_live_schema.call_count == 6


def test_packaged_ndc_maintenance_schema_uses_verified_physical_columns():
    with (
        patch("inrules_data_agent.generator.generate.retrieve_schema_ddls", return_value=[]),
        patch("inrules_data_agent.generator.generate._read_live_schema_table", return_value=None),
    ):
        ddls = select_ddls("Read NDCMaintDetails for the current plan and date")

    ddl = next(ddl for ddl in ddls if "[HRX].[dbo].[NDCMaintDetails]" in ddl)
    assert "[Planid] varchar(15) NOT NULL" in ddl
    assert "[GCN_SeqNo] char(6) NOT NULL" in ddl
    assert "[TC] char(3) NOT NULL" in ddl
    assert "[EffDate] smalldatetime NOT NULL" in ddl
    assert "[TermDate] smalldatetime NOT NULL" in ddl
    assert "[MaxScriptDays]" not in ddl


def test_select_ddls_includes_verified_ndc_term_master_schema():
    meaning = (
        "For the current compound ingredient NDC, the effective NDC_Term_Mstr "
        "TermDate for the claim Date of Service is equal to or earlier than the "
        "claim Date of Service. A missing effective record or null TermDate should "
        "make this step false."
    )
    with patch(
        "inrules_data_agent.generator.generate.retrieve_schema_ddls", return_value=[]
    ):
        ddls = select_ddls(meaning)

    ddl = next(ddl for ddl in ddls if "[HRX].[dbo].[NDC_Term_Mstr]" in ddl)
    assert "[NDCKey] char(11) NOT NULL" in ddl
    assert "[TermDate] datetime NULL" in ddl
    assert "[EffDate] smalldatetime NOT NULL" in ddl
    assert "[EndDate] smalldatetime NOT NULL" in ddl
    assert "[ReactivationDate] smalldatetime NULL" in ddl
    assert "7161" not in ddl
    assert "7107" not in ddl


def test_select_ddls_includes_dto_derived_in_memory_tables():
    ddls = select_ddls("Query logical Rules Engine data")
    joined = "\n".join(ddls)

    assert "[InMemory].[dbo].[MEMBER_ATTRIBUTE]" in joined
    assert "[Address_CountryCode] nvarchar(max) NULL" in joined
    assert "[InMemory].[dbo].[DRUG]" in joined
    assert "[NDC_AttrDaysTillRefill] int NOT NULL" in joined
    assert "[InMemory].[dbo].[EO_HISTORY]" in joined
    assert "[RejectEdits_EditId] nvarchar(max) NOT NULL" in joined
    assert "[InMemory].[dbo].[EVENT]" in joined
    assert "[SeverityRankingCode] int NOT NULL" in joined
    assert "[SeverityLevel] nvarchar(max) NULL" in joined
    assert "[ConflictCode] nvarchar(max) NULL" in joined
    assert "[ICN] nvarchar(max) NULL" in joined
    assert "[PrevICN] nvarchar(max) NULL" in joined
    assert "[NdcIndex] int NOT NULL" in joined
    assert "[InMemory].[dbo].[PLAN_AFFILIATIONS]" in joined
    assert "[ContractTermDate] datetime2 NULL" in joined
    assert "[RateCode] nvarchar(max) NULL, -- Displays the rate code of the enrollment record" in joined
    assert "[EffectiveDate] datetime2 NOT NULL, -- Displays the effective date of the member's enrollment segment" in joined
    assert "[PDLStatus] nvarchar(max) NULL, -- PDLStatus represents the status of a drug on a Preferred Drug List" in joined
    assert "[NDC_Code] nvarchar(max) NOT NULL, -- Ndc code" in joined
    assert "Column description source: IR_DTO_schema.xlsx, DTO Schema tab" in joined


def test_select_ddls_without_table_keywords_returns_all_packaged_schemas():
    ddls = select_ddls("Completely unknown data requirement")

    assert len(ddls) == len(
        generate_module._read_all_in_memory_schema_files() + generate_module._read_all_schema_files()
    )
    joined = "\n".join(ddls)
    assert "[HRX].[dbo].[NCPDP_Reject_Codes]" in joined
    assert "[HRX].[dbo].[step_therapy_drug]" in joined
    assert "[HRX].[dbo].[step_therapy_level]" in joined
    assert "[plandata_rx_production].[dbo].[authservice]" in joined
    assert "[plandata_rx_production].[dbo].[enrollcoverage]" in joined
    assert "[plandata_rx_production].[dbo].[referral]" in joined
    assert "[plandata_rx_production].[dbo].[ClaimPartial]" in joined
    assert "[plandata_rx_production].[dbo].[claimpharm]" in joined
    assert "[HRX].[dbo].[DrugCoverage]" in joined
    assert "[HRX].[dbo].[FED_FIN_Participation]" in joined
    assert "[HRX].[dbo].[PA_master]" in joined
    assert "[HRX].[dbo].[NDC_DESI_Mstr]" in joined
    assert "[HRX].[dbo].[NDCMedicareCov]" in joined
    assert "[plandata_rx_production].[dbo].[MemberLockIn]" in joined
    assert "[HRX].[dbo].[PA_Gap]" in joined
    assert "[plandata_rx_production].[dbo].[provider]" in joined
    assert "[plandata_rx_production].[dbo].[planprovinfo]" in joined
    assert "[HRX].[dbo].[COMPOUND]" in joined
    assert "[plandata_rx_production].[dbo].[edi_pharm_universal]" in joined
    assert "[HRX].[dbo].[Covid_Config]" in joined
    assert "[HRX].[dbo].[re_group]" in joined
    assert "[HRX].[dbo].[Route_Desc]" in joined


def test_rejects_non_select_llm_output():
    with patch(
        "inrules_data_agent.generator.generate._call_bedrock",
        return_value="delete from HRX.dbo.DrugOverrides",
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "unsafe",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Query DrugOverrides where NDC matches incoming ndc",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []


def test_generate_queries_retries_when_sql_uses_table_outside_schema():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    corrected_sql = "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WITH (nolock)"

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[
                "SELECT COUNT(*) FROM HRX.dbo.HrxRequest WITH (nolock)",
                corrected_sql,
            ],
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "strict",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Query DrugOverrides",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 2


def test_generate_queries_retries_when_sql_has_junk_predicates():
    ddl = "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ([ndckey] int NULL);"
    corrected_sql = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claimpharm WITH (nolock) "
        "WHERE ndckey = {{ClaimTransaction.Ndc}}"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[
                "SELECT COUNT(*) FROM plandata_rx_production.dbo.claimpharm WITH (nolock) "
                "WHERE 1 = 0 AND ndckey = ndckey",
                corrected_sql,
            ],
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "strict",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Query claimpharm",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 2


def test_generate_queries_retries_when_sql_uses_join():
    ddl = (
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);"
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdetail] ([claimid] int NULL);"
    )
    corrected_sql = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claim WITH (nolock)"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[
                "SELECT COUNT(*) FROM plandata_rx_production.dbo.claim c WITH (nolock) "
                "JOIN plandata_rx_production.dbo.claimdetail cd WITH (nolock) "
                "ON cd.claimid = c.claimid",
                corrected_sql,
            ],
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "single-table",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Count matching claims using claim only",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 2


def test_generate_queries_accepts_grounded_physical_join_requested_by_business_meaning():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[enrollkeys] ([memid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[Member] ([memid] int NULL);",
    ]
    joined_sql = (
        "SELECT ek.memid FROM plandata_rx_production.dbo.enrollkeys ek WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.Member m WITH (NOLOCK) "
        "ON ek.memid = m.memid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=joined_sql,
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "grounded-join",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": (
                            "Return enrollkeys memid values that have a matching Member "
                            "using enrollkeys.memid = Member.memid"
                        ),
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [joined_sql]
    call_bedrock.assert_called_once()


def test_generate_queries_accepts_reviewed_member_history_drugoverride_gcn_join():
    ddls = [
        "CREATE TABLE [InMemory].[dbo].[MEMBER_HISTORY] "
        "([GCNSeqNo] nvarchar(6) NULL, [DateOfService] datetime2 NULL);",
        "CREATE TABLE [HRX].[dbo].[DrugOverrides] "
        "([GCN_SeqNo] varchar(6) NULL, [Type] varchar(50) NOT NULL, "
        "[EffDate] smalldatetime NOT NULL, [TermDate] smalldatetime NOT NULL);",
    ]
    joined_sql = (
        "SELECT mh.GCNSeqNo, mh.DateOfService "
        "FROM InMemory.dbo.MEMBER_HISTORY mh "
        "JOIN HRX.dbo.DrugOverrides dox WITH (NOLOCK) "
        "ON dox.GCN_SeqNo = mh.GCNSeqNo "
        "WHERE dox.Type LIKE '%FluVaccine%' "
        "AND {{DateOfService}} BETWEEN dox.EffDate AND dox.TermDate "
        "AND mh.DateOfService BETWEEN dox.EffDate AND dox.TermDate"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=joined_sql),
        patch("inrules_data_agent.app.load_reuse_corpus", return_value={}),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "7290",
                "steps": [{
                    "step_number": 2,
                    "business_meaning": (
                        "Return MEMBER_HISTORY GCNSeqNo and DateOfService rows in the same "
                        "vaccine season whose GCN matches DrugOverrides GCN_SeqNo where "
                        "Type LIKE '%FluVaccine%' and both incoming and history dates fall "
                        "within the same effective period"
                    ),
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["step_queries"][0]
    assert result["query_generated"] is True
    assert result["queries"] == [joined_sql]


def test_generate_queries_rejects_ungrounded_join_key_after_two_attempts():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[enrollkeys] "
        "([memid] int NULL, [familyid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[Member] "
        "([memid] int NULL, [familyid] int NULL);",
    ]
    ungrounded_join_sql = (
        "SELECT ek.memid FROM plandata_rx_production.dbo.enrollkeys ek WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.Member m WITH (NOLOCK) "
        "ON ek.familyid = m.familyid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=ungrounded_join_sql,
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "ungrounded-join",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": (
                            "Return enrollkeys memid values that have a matching Member"
                        ),
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2
    repair_feedback = call_bedrock.call_args_list[1].args[2].lower()
    assert "join key" in repair_feedback
    assert "ground" in repair_feedback
    assert "runtime placeholders" in repair_feedback
    assert "filter that target table directly" in repair_feedback


def test_generate_queries_rejects_join_that_does_not_connect_its_target():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdiag] ([claimid] int NULL);",
    ]
    disconnected_sql = (
        "SELECT c.claimid FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON c.claimid = cp.claimid "
        "JOIN plandata_rx_production.dbo.claimdiag cd WITH (NOLOCK) "
        "ON c.claimid = cp.claimid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=disconnected_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "disconnected-join",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": (
                            "Return claim values joined to claimpharm and claimdiag"
                        ),
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_rejects_repeated_table_join_with_disconnected_alias():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdiag] ([claimid] int NULL);",
    ]
    disconnected_sql = (
        "SELECT c.claimid FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimdiag cd1 WITH (NOLOCK) "
        "ON c.claimid = cd1.claimid "
        "JOIN plandata_rx_production.dbo.claimdiag cd2 WITH (NOLOCK) "
        "ON c.claimid = cd1.claimid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=disconnected_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "repeated-disconnected-join",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Return claim values joined to claimdiag",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_does_not_treat_table_name_substring_as_explicit_intent():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([claimid] int NULL, [metricqty] int NULL);",
    ]
    joined_sql = (
        "SELECT cp.metricqty FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON c.claimid = cp.claimid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=joined_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "atomic-table-intent",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Return claimpharm metricqty values",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_rejects_join_when_repair_still_uses_multiple_tables():
    ddl = (
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);"
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdetail] ([claimid] int NULL);"
    )
    joined_sql = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.claim c WITH (nolock) "
        "JOIN plandata_rx_production.dbo.claimdetail cd WITH (nolock) "
        "ON cd.claimid = c.claimid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=joined_sql,
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "single-table",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Count matching claims",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_repairs_inmemory_nolock_hint():
    ddl = "CREATE TABLE [InMemory].[dbo].[ENROLLMENT] ([MemberId] nvarchar(max));"
    corrected_sql = "SELECT MemberId FROM InMemory.dbo.ENROLLMENT"

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value="SELECT MemberId FROM InMemory.dbo.ENROLLMENT WITH (NOLOCK)",
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "inmemory-nolock",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Return MemberId values from ENROLLMENT",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 1


def test_generate_queries_normalizes_inmemory_nolock_after_alias():
    ddl = "CREATE TABLE [InMemory].[dbo].[MEMBER_HISTORY] ([MemberId] nvarchar(max));"
    generated = "SELECT mh.MemberId FROM InMemory.dbo.MEMBER_HISTORY AS mh WITH (NOLOCK)"
    corrected = "SELECT mh.MemberId FROM InMemory.dbo.MEMBER_HISTORY AS mh"

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=generated),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "inmemory-alias-nolock",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return MEMBER_HISTORY MemberId values",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected]


def test_generate_queries_repairs_missing_physical_nolock_hint():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    corrected_sql = "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value="SELECT NDCKey FROM HRX.dbo.DrugOverrides",
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "physical-nolock",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Return NDCKey values from DrugOverrides",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 1


def test_generate_queries_allows_sme_grounded_mixed_inmemory_and_physical_join():
    ddls = [
        "CREATE TABLE [InMemory].[dbo].[MEMBER] ([memid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[enrollkeys] ([memid] int NULL);",
    ]
    joined_sql = (
        "SELECT ek.memid FROM plandata_rx_production.dbo.enrollkeys ek WITH (NOLOCK) "
        "JOIN InMemory.dbo.MEMBER m ON ek.memid = m.memid"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=joined_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "mixed-source",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": (
                            "Return enrollkeys memid values matched to MEMBER memid"
                        ),
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [joined_sql]
    assert call_bedrock.call_count == 1


def test_generate_queries_allows_grounded_tables_implied_by_business_columns():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] "
        "([claimid] char(15), [memid] char(15), [provid] char(15), "
        "[status] char(10), [resubclaimid] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[ClaimPartial] "
        "([claimid] char(15), [DispensingStatus] char(1), "
        "[AssociatedPrescriptionRefNumber] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([claimid] char(15), [rxnumber] char(50));",
    ]
    sql = (
        "SELECT COUNT(*) AS PriorPartialCount "
        "FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.ClaimPartial p WITH (NOLOCK) "
        "ON p.claimid = c.claimid "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON cp.claimid = c.claimid "
        "WHERE c.memid = {{MemberId}} AND c.provid = {{ProviderId}} "
        "AND cp.rxnumber = {{RxNumber}} AND p.DispensingStatus = 'P'"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=sql),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "concept-grounded-tables",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": (
                        "Count prior P partial fills for the same member, provider, and Rx number"
                    ),
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [sql]


def test_generate_queries_extracts_single_fenced_select_from_model_prose():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    sql = "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    response_text = f"Here is the query:\n```sql\n{sql}\n```\n"
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=response_text,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "fenced-select",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return DrugOverrides NDCKey values",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [sql]
    assert call_bedrock.call_count == 1


def test_generate_queries_repairs_unparseable_or_multiple_statement_output():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    corrected = "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[
                "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK); SELECT 1",
                corrected,
            ],
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "repair-multiple-selects",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return DrugOverrides NDCKey values",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected]
    assert call_bedrock.call_count == 2
    assert "exactly one parseable T-SQL SELECT" in call_bedrock.call_args_list[1].args[2]


def test_generate_queries_allows_live_fk_claimdetail_claimpharm_relationships():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdetail] "
        "([claimid] char(15), [claimline] int);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] "
        "([claimid] char(15), [claimline] int, [metricqty] money);",
    ]
    sql = (
        "SELECT cp.metricqty FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimdetail cd WITH (NOLOCK) "
        "ON cd.claimid = c.claimid "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON cp.claimid = cd.claimid AND cp.claimline = cd.claimline"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=sql),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "live-claim-fks",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return claimpharm metric quantity through claim detail",
                    "requires_data_query": True,
                }],
            },
        )
    assert response.json()["queries"][0]["matched"] is True


def test_generate_queries_allows_live_fk_referral_authservice_relationship():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[referral] "
        "([referralid] char(30), [memid] char(15));",
        "CREATE TABLE [plandata_rx_production].[dbo].[authservice] "
        "([referralid] char(30), [status] char(10));",
    ]
    sql = (
        "SELECT r.referralid FROM plandata_rx_production.dbo.referral r WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.authservice a WITH (NOLOCK) "
        "ON a.referralid = r.referralid WHERE a.status = 'APPROVED'"
    )
    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=sql),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "live-referral-fk",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return approved authservice referral IDs",
                    "requires_data_query": True,
                }],
            },
        )
    assert response.json()["queries"][0]["matched"] is True


def test_generate_queries_rejects_multiple_select_statements():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    multiple_sql = (
        "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK); "
        "SELECT NDCKey FROM HRX.dbo.DrugOverrides WITH (NOLOCK)"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=multiple_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "multiple-statements",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Return NDCKey values from DrugOverrides",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_rejects_table_reading_exists_subquery():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdiag] "
        "([claimid] int NULL, [diagcode] nvarchar(max) NULL);",
    ]
    nested_sql = (
        "SELECT diagcode FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON c.claimid = cp.claimid WHERE EXISTS (SELECT 1 FROM "
        "plandata_rx_production.dbo.claimdiag cd WITH (NOLOCK))"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=nested_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "nested-scope",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": (
                            "Return claim diagcode using claimpharm and claimdiag"
                        ),
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_allows_grounded_correlated_exists_subquery():
    ddls = [
        "CREATE TABLE [plandata_rx_production].[dbo].[claim] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ([claimid] int NULL);",
        "CREATE TABLE [plandata_rx_production].[dbo].[claimdiag] "
        "([claimid] int NULL, [diagcode] nvarchar(max) NULL);",
    ]
    nested_sql = (
        "SELECT cp.claimid FROM plandata_rx_production.dbo.claim c WITH (NOLOCK) "
        "JOIN plandata_rx_production.dbo.claimpharm cp WITH (NOLOCK) "
        "ON c.claimid = cp.claimid WHERE EXISTS (SELECT 1 FROM "
        "plandata_rx_production.dbo.claimdiag cd WITH (NOLOCK) "
        "WHERE cd.claimid = c.claimid)"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=ddls),
        patch("inrules_data_agent.generator.generate._call_bedrock", return_value=nested_sql),
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "generation_mode": "strict",
                "edit_id": "grounded-subquery",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return claimpharm claim IDs for claim rows having claimdiag history",
                    "requires_data_query": True,
                }],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [nested_sql]


def test_generate_queries_rejects_commented_unknown_table_reference():
    ddl = "CREATE TABLE [HRX].[dbo].[DrugOverrides] ([NDCKey] int NULL);"
    unknown_sql = "SELECT * FROM /* generated */ Evil.dbo.Secrets"

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            return_value=unknown_sql,
        ) as call_bedrock,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "unknown-table",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Return values from Secrets",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is False
    assert result["queries"] == []
    assert call_bedrock.call_count == 2


def test_generate_queries_retries_when_sql_has_raw_request_object_references():
    ddl = "CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] ([metricqty] int NULL);"
    corrected_sql = (
        "SELECT SUM(metricqty) FROM plandata_rx_production.dbo.claimpharm WITH (nolock) "
        "HAVING SUM(metricqty) > {{QuantityDispensed}}"
    )

    with (
        patch("inrules_data_agent.generator.generate.select_ddls", return_value=[ddl]),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[
                "SELECT SUM(metricqty) FROM plandata_rx_production.dbo.claimpharm WITH (nolock) "
                "HAVING SUM(metricqty) > HrxRequest.ClaimDetail.ClaimSeg.qtyDispensed_442_E7",
                corrected_sql,
            ],
        ) as call_bedrock,
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "strict",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Query claimpharm",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == [corrected_sql]
    assert call_bedrock.call_count == 2


def test_execute_query_returns_results():
    cursor = MagicMock()
    cursor.description = [("n",)]
    cursor.fetchmany.return_value = [(42,)]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value = cursor

    with patch("inrules_data_agent.sql_executor.DirectSQLExecutor._connect", return_value=conn):
        client = TestClient(create_app())
        response = client.post(
            "/execute_query",
            json={"generation_mode": "strict",
                "sql": "select count(*) as n from HRX.dbo.DrugOverrides (nolock)",
                "params": {},
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["columns"] == ["n"]
    assert body["rows"] == [[42]]
    assert body["row_count"] == 1
    assert "execution_ms" in body


def test_execute_query_substitutes_placeholders():
    cursor = MagicMock()
    cursor.description = [("memid",)]
    cursor.fetchmany.return_value = [("TEST_MEMBER",)]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value = cursor

    with patch("inrules_data_agent.sql_executor.DirectSQLExecutor._connect", return_value=conn):
        client = TestClient(create_app())
        response = client.post(
            "/execute_query",
            json={"generation_mode": "strict",
                "sql": "select '{{MemberId}}' as memid",
                "params": {"memberid": "TEST_MEMBER"},
            },
        )

    assert response.status_code == 200
    cursor.execute.assert_called_once_with("select 'TEST_MEMBER' as memid")


def test_execute_query_quotes_unquoted_placeholders():
    cursor = MagicMock()
    cursor.description = [("dos",)]
    cursor.fetchmany.return_value = [("2026-07-09",)]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value = cursor

    with patch("inrules_data_agent.sql_executor.DirectSQLExecutor._connect", return_value=conn):
        client = TestClient(create_app())
        response = client.post(
            "/execute_query",
            json={"generation_mode": "strict",
                "sql": "select {{DateOfService}} as dos",
                "params": {"DateOfService": "2026-07-09"},
            },
        )

    assert response.status_code == 200
    cursor.execute.assert_called_once_with("select '2026-07-09' as dos")


def test_execute_query_rejects_inmemory_logical_table():
    client = TestClient(create_app())
    response = client.post(
        "/execute_query",
        json={"sql": "select * from InMemory.dbo.ENROLLMENT", "params": {}},
    )

    assert response.status_code == 400
    assert "InMemory logical queries" in response.json()["error"]


def test_execute_query_rejects_non_select():
    client = TestClient(create_app())
    response = client.post(
        "/execute_query",
        json={"sql": "delete from HRX.dbo.DrugOverrides", "params": {}},
    )

    assert response.status_code == 400
    assert "Only SELECT" in response.json()["error"]


def test_execute_query_db_error_returns_500():
    with patch("inrules_data_agent.sql_executor.DirectSQLExecutor._connect", side_effect=Exception("db down")):
        client = TestClient(create_app())
        response = client.post(
            "/execute_query",
            json={"sql": "select 1", "params": {}},
        )

    assert response.status_code == 500
    assert "db down" in response.json()["error"]


def test_cleans_sql_code_fence():
    with patch(
        "inrules_data_agent.generator.generate._call_bedrock",
        return_value="```sql\nselect count(*) from HRX.dbo.DrugOverrides (nolock)\n```",
    ):
        client = TestClient(create_app())
        response = client.post(
            "/generate_queries",
            json={"generation_mode": "strict",
                "edit_id": "clean",
                "steps": [
                    {
                        "step_number": 1,
                        "business_meaning": "Query DrugOverrides where NDC matches incoming ndc",
                        "requires_data_query": True,
                    }
                ],
            },
        )

    result = response.json()["queries"][0]
    assert result["matched"] is True
    assert result["queries"] == ["select count(*) from HRX.dbo.DrugOverrides (nolock)"]


# --- Input data query fit assessment API tests ---


def test_api_input_data_query_fit_skips_generation():
    fit_result = {
        "reuse_decision": "REUSE_INPUT_DATAQUERY",
        "data_query": {
            "data_query_id": 42,
            "data_query_name": "DQ_MedicareAge",
            "query_text": MOCK_SQL,
            "query_params": {},
            "return_vals": [],
        },
        "fit_assessment": {
            "verdict": "FIT",
            "reason": "Query matches.",
            "missing_params": [],
            "original_query": MOCK_SQL,
        },
        "queries": [MOCK_SQL],
        "matched": True,
    }
    with (
        patch(
            "inrules_data_agent.app.evaluate_input_data_query",
            return_value=fit_result,
        ),
        patch(
            "inrules_data_agent.app.generate_query_result_for_step",
        ) as generate_step,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "fit-test",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Return the configured Medicare age threshold.",
                    "requires_data_query": True,
                    "input_data_query": {"query_text": MOCK_SQL, "data_query_id": 42},
                }],
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["step_queries"][0]["reuse_decision"] == "REUSE_INPUT_DATAQUERY"
    assert body["step_queries"][0]["fit_assessment"]["verdict"] == "FIT"
    assert body["step_queries"][0]["data_query"]["data_query_id"] == 42
    assert body["step_queries"][0]["matched"] is True
    assert body["unmatched_steps"] == []
    generate_step.assert_not_called()


def test_api_input_data_query_not_fit_falls_through_to_generation():
    with (
        patch(
            "inrules_data_agent.app.evaluate_input_data_query",
            return_value=None,
        ),
        patch(
            "inrules_data_agent.app.generate_query_result_for_step",
            return_value={
                "queries": [MOCK_SQL],
                "failure_category": None,
                "failure_reason": None,
            },
        ) as generate_step,
    ):
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "not-fit-test",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Count enrollment segments.",
                    "requires_data_query": True,
                    "input_data_query": {"query_text": "SELECT 1"},
                }],
            },
        )

    assert response.status_code == 200
    generate_step.assert_called_once()
    assert response.json()["step_queries"][0]["queries"] == [MOCK_SQL]


def test_api_step_without_input_data_query_uses_current_path():
    with patch(
        "inrules_data_agent.app.generate_query_result_for_step",
        return_value={
            "queries": [MOCK_SQL],
            "failure_category": None,
            "failure_reason": None,
        },
    ) as generate_step:
        response = TestClient(create_app()).post(
            "/generate_queries",
            json={
                "edit_id": "no-input-test",
                "steps": [{
                    "step_number": 1,
                    "business_meaning": "Query DrugOverrides where NDC matches incoming ndc",
                    "requires_data_query": True,
                }],
            },
        )

    assert response.status_code == 200
    generate_step.assert_called_once()

@pytest.mark.parametrize("draft_mode", [False, True])
def test_generation_repairs_a_fixed_requested_count_next_to_real_data(draft_mode):
    source = "HRX.dbo.MemberExclusion"
    rejected = f"SELECT 0 AS MatchCount, m.Memid FROM {source} m"
    corrected = f"SELECT COUNT(*) AS MatchCount FROM {source} WITH (NOLOCK)"
    with (
        patch(
            "inrules_data_agent.generator.generate.select_ddls",
            return_value=[f"CREATE TABLE {source} ([Memid] int NOT NULL);"],
        ),
        patch(
            "inrules_data_agent.generator.generate._call_bedrock",
            side_effect=[rejected, corrected],
        ) as model_call,
    ):
        result = generate_query_result_for_step("Count member bypass entries.", draft_mode=draft_mode)
    assert result["queries"] == [corrected]
    assert "independent of its source rows" in model_call.call_args.args[2]

def test_ambiguous_configured_override_name_stops_generation():
    result = generate_query_result_for_step(
        "Check whether the incoming drug appears in the configured 7659_OBRA_Drugs list.",
        description="The list is named 7659_OBRA__Drugs.",
        draft_mode=True,
    )
    assert result["queries"] == []
    assert result["failure_category"] == "AMBIGUOUS_CONFIGURATION"
    assert "7659_OBRA_Drugs" in result["failure_reason"]
    assert "7659_OBRA__Drugs" in result["failure_reason"]

@pytest.mark.parametrize(("description", "fragment"), [
    ("The lookup is required.", "does not name"),
    ("Applicable override type 4321_OBRA_Drugs or override type 4321_SMI_Drugs.", "multiple"),
])
def test_generic_named_override_requires_unambiguous_configuration(description, fragment):
    result = generate_query_result_for_step(
        "Check whether the current drug is on the configured drug override list.",
        description=description,
        draft_mode=True,
    )
    assert result["queries"] == []
    assert result["failure_category"] == "AMBIGUOUS_CONFIGURATION"
    assert fragment in result["failure_reason"]


def test_only_current_explicit_override_name_can_conflict():
    from inrules_data_agent.sql_grounding import override_list_conflict

    meaning = "The claim drug must be on the configured 4321_OBRA_Drugs list."
    assert override_list_conflict(meaning, "Another step checks type 4321_SMI_Drugs.") is None
    assert override_list_conflict(meaning, "Uses override type 4321_OBRA__Drugs.")
