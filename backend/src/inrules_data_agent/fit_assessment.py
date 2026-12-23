"""Lightweight LLM fit assessment for input data queries."""

from __future__ import annotations

from inrules_data_agent import runtime_config

import json
import os
import re
from typing import Any

import httpx
from openai import OpenAI
from sqlglot import exp
from openai.providers import bedrock

from .generator.generate import (
    _configured_environment,
    _find_invalid_table_refs,
    _find_invalid_column_refs,
    _find_invalid_sql_artifacts,
    _find_output_name_artifacts,
    _find_output_shape_artifacts,
    _find_required_business_concept_artifacts,
    _find_deterministic_selection_artifacts,
    _parse_generated_select,
    select_ddls,
)
from .retrieval.querytext_shadow import expand_query_contract
from .sql_grounding import lookup_grounding_issue, override_list_conflict, requested_output_fields

_FIT_SYSTEM_PROMPT = """\
You are a SQL fitness assessor for a pharmacy claims processing system.

IMPORTANT ARCHITECTURE CONTEXT:
Data queries are DATA FETCHERS ONLY. They retrieve values or rows from SQL Server \
tables. The business-logic layer (InRule expressions) separately evaluates the \
fetched data — comparisons, containment checks, threshold evaluations, and date \
arithmetic all happen OUTSIDE the SQL query. A query that fetches the right data \
from the right table is FIT even if the business meaning describes a comparison or \
containment check that the query does not perform.

When the input contains an "ATOMIC DATA RETRIEVAL OBJECTIVE" section and a \
"CURRENT BUSINESS FACT CONSTRAINTS" section, assess fitness against the RETRIEVAL \
OBJECTIVE only. The constraints section describes what the expression layer does \
with the fetched data — it is NOT a requirement for the SQL.

Given a business context and an existing production-approved SQL query, determine \
whether the query fetches the data needed by the step.

Return JSON with exactly these keys:
- verdict: "FIT" if the query fetches the right data from the right tables as-is.
           "PARTIAL_FIT" if the query targets the right tables but is missing \
parameters, filters, or output columns needed by the retrieval objective.
           "NOT_FIT" if the query fetches fundamentally different data from \
unrelated tables or for an unrelated purpose.
- reason: A one-sentence explanation of your verdict.
- missing_params: A list of the missing parameter descriptions (empty unless PARTIAL_FIT).\
"""

_AUGMENT_SYSTEM_PROMPT = """\
You are a SQL augmentation assistant for a pharmacy claims processing system (SQL Server / T-SQL).
Given an existing query, a list of missing parameters, and the relevant DDL schemas,
return the augmented query that adds the missing parameters while preserving the
original query structure and intent.
Use ONLY tables and columns that exist in the provided DDL schemas.

Return JSON with exactly these keys:
- query_text: The augmented SQL query, or null if augmentation is not possible.
- query_params: A dictionary of all parameter bindings in the augmented query
  (parameter name -> runtime value or source mapping), including both original and newly added ones.
- return_vals: A list of all output column names in the augmented query's SELECT clause.\
"""


def _build_llm_client(jurisdiction: str = "IL") -> tuple[OpenAI, str]:
    environment = _configured_environment()
    state = str(jurisdiction or "").strip().upper()
    timeout_seconds = float(runtime_config.get("OPENAI_TIMEOUT_SECONDS", "180"))

    if environment == "LOCAL":
        if runtime_config.get("KUBERNETES_SERVICE_HOST"):
            raise EnvironmentError(
                "ENVIRONMENT=LOCAL is not allowed inside Kubernetes"
            )
        if state not in {"IL", "MO", "LA", "BASE"}:
            raise EnvironmentError(
                f"ENVIRONMENT=LOCAL does not support {state}"
            )
        api_key = runtime_config.get("OPENAI_API_KEY")
        if not api_key:
            raise EnvironmentError("OPENAI_API_KEY is not set")
        model = runtime_config.get("OPENAI_MODEL", "gpt-5.6-luna")
        base_url = (
            runtime_config.get("OPENAI_BASE_URL")
            or runtime_config.get("OPENAI_API_BASE")
            or "https://us.api.openai.com/v1"
        )
        verify_ssl = runtime_config.get("OPENAI_VERIFY_SSL", "false").lower() in {
            "1", "true", "yes",
        }
        http_client = httpx.Client(verify=verify_ssl, timeout=timeout_seconds)
        client_kwargs: dict[str, Any] = {"api_key": api_key, "http_client": http_client}
        if base_url:
            client_kwargs["base_url"] = base_url
        return OpenAI(**client_kwargs), model

    project = runtime_config.get(f"BEDROCK_PROJECT_{state}")
    if not project:
        raise EnvironmentError(f"BEDROCK_PROJECT_{state} is not configured")
    model = runtime_config.get("BEDROCK_MODEL", "openai.gpt-5.5")
    region = runtime_config.get("BEDROCK_REGION", "us-east-1")
    client = OpenAI(
        provider=bedrock(region=region, api_key=None),
        project=project,
        timeout=timeout_seconds,
    )
    return client, model


def _call_llm(client: OpenAI, model: str, system_prompt: str, user_message: str) -> dict:
    request_kwargs: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
        "response_format": {"type": "json_object"},
    }
    if model.lower().startswith(("gpt-5", "openai.gpt-5", "o1", "o3", "o4")):
        request_kwargs["max_completion_tokens"] = 1000
    else:
        request_kwargs["temperature"] = 0
        request_kwargs["max_tokens"] = 1000

    response = client.chat.completions.create(**request_kwargs)
    content = response.choices[0].message.content
    return json.loads(content) if content else {}


def assess_fit(
    business_meaning: str,
    query_text: str,
    jurisdiction: str = "IL",
) -> dict | None:
    try:
        client, model = _build_llm_client(jurisdiction)
        user_message = (
            f"Business meaning: {business_meaning}\n\n"
            f"Existing SQL:\n{query_text}"
        )
        result = _call_llm(client, model, _FIT_SYSTEM_PROMPT, user_message)
        verdict = str(result.get("verdict", "")).upper()
        if verdict not in {"FIT", "PARTIAL_FIT", "NOT_FIT"}:
            verdict = "NOT_FIT"
        return {
            "verdict": verdict,
            "reason": str(result.get("reason", "")),
            "missing_params": list(result.get("missing_params", [])),
        }
    except Exception as exc:
        print(f"[fit_assessment] LLM call failed; falling through to generation: {exc}")
        return None


def augment_query(
    query_text: str,
    business_meaning: str,
    missing_params: list[str],
    ddl_context: str,
    jurisdiction: str = "IL",
) -> dict | None:
    try:
        client, model = _build_llm_client(jurisdiction)
        user_message = (
            f"Original SQL:\n{query_text}\n\n"
            f"Business meaning: {business_meaning}\n\n"
            f"Missing parameters:\n"
            + "\n".join(f"- {p}" for p in missing_params)
            + f"\n\nDDL schemas:\n{ddl_context}"
        )
        result = _call_llm(client, model, _AUGMENT_SYSTEM_PROMPT, user_message)
        augmented = result.get("query_text")
        if not augmented or not str(augmented).strip().upper().startswith("SELECT"):
            return None
        return {
            "query_text": str(augmented).strip(),
            "query_params": result.get("query_params", {}),
            "return_vals": result.get("return_vals", []),
        }
    except Exception as exc:
        print(f"[fit_assessment] augmentation failed: {exc}")
        return None


def evaluate_input_data_query(
    step: Any,
    business_meaning: str,
    jurisdiction: str = "IL",
    *,
    supporting_context: str = "",
) -> dict | None:
    if override_list_conflict(business_meaning, supporting_context):
        return None
    extras = step.model_extra or {}
    input_dq = extras.get("input_data_query")
    if not input_dq:
        return None

    query_text = (
        input_dq.get("query_text", "") if isinstance(input_dq, dict) else str(input_dq)
    )
    query_params = _deserialize_query_params(
        input_dq.get("query_params") if isinstance(input_dq, dict) else None
    )
    sql = expand_query_contract(query_text, query_params) or _resolve_output_projection(query_text, query_params)
    fields = extras.get("expected_return_fields")
    return_fields = requested_output_fields(
        fields if isinstance(fields, list) else None,
        extras.get("consumer_contract") or extras.get("expression"),
    )
    parsed = _parse_generated_select(sql)
    # A procedure call has no DDL to validate against, so it can never be reused.
    if parsed is None or isinstance(parsed, exp.Execute) or lookup_grounding_issue(
        sql, business_meaning, return_fields, supporting_context=supporting_context,
    ):
        return None

    fit = assess_fit(business_meaning, sql, jurisdiction)
    if fit is None:
        return None
    original_query = query_text

    if fit["verdict"] == "FIT":
        result = _build_result(
            reuse_decision="REUSE_INPUT_DATAQUERY",
            query_text=query_text,
            fit_assessment=fit,
            original_query=original_query,
            input_dq=input_dq,
            business_meaning=business_meaning,
            expected_return_fields=return_fields,
            supporting_context=supporting_context,
            jurisdiction=jurisdiction,
        )
        if result is not None:
            return result

    # Repair mechanical gaps in code first; the repaired query must still be a full FIT.
    if fit["verdict"] in ("FIT", "PARTIAL_FIT"):
        repaired = _repair_stored_query(query_text, query_params, business_meaning, jurisdiction)
        if repaired is not None:
            repaired_text, repaired_params = repaired
            repaired_fit = assess_fit(
                business_meaning, expand_query_contract(repaired_text, repaired_params) or repaired_text,
                jurisdiction,
            )
            if repaired_fit is not None and repaired_fit["verdict"] == "FIT":
                repaired_dq = dict(input_dq) if isinstance(input_dq, dict) else {}
                repaired_dq["query_params"] = repaired_params
                result = _build_result(
                    reuse_decision="REUSE_INPUT_DATAQUERY_AUGMENTED",
                    query_text=repaired_text,
                    fit_assessment=repaired_fit,
                    original_query=original_query,
                    input_dq=repaired_dq,
                    business_meaning=business_meaning,
                    expected_return_fields=return_fields,
                    supporting_context=supporting_context,
                    jurisdiction=jurisdiction,
                )
                if result is not None:
                    return result

    if fit["verdict"] == "PARTIAL_FIT":
        ddl_statements = select_ddls(business_meaning, jurisdiction=jurisdiction)
        ddl_context = "\n".join(ddl_statements) if ddl_statements else ""
        if ddl_context:
            augment_result = augment_query(
                query_text, business_meaning, fit["missing_params"], ddl_context, jurisdiction,
            )
            if augment_result:
                placeholders = set(
                    re.findall(r"\{\{:?([^{}]+)\}\}", augment_result["query_text"])
                )
                bound_params = {
                    k.lstrip(":").lower() for k in augment_result["query_params"]
                }
                unbound = {
                    p for p in placeholders
                    if p.lstrip(":").lower() not in bound_params
                    and p.lstrip(":").lower() != "output"
                }
                if unbound:
                    print(
                        f"[fit_assessment] augmented SQL has unbound placeholders: "
                        f"{', '.join(sorted(unbound))}"
                    )
                    return None
                augmented_dq = dict(input_dq) if isinstance(input_dq, dict) else {}
                augmented_dq["query_params"] = augment_result["query_params"]
                augmented_dq["return_vals"] = augment_result["return_vals"]
                return _build_result(
                    reuse_decision="REUSE_INPUT_DATAQUERY_AUGMENTED",
                    query_text=augment_result["query_text"],
                    fit_assessment=fit,
                    original_query=original_query,
                    input_dq=augmented_dq,
                    business_meaning=business_meaning,
                    expected_return_fields=return_fields,
                    supporting_context=supporting_context,
                    jurisdiction=jurisdiction,
                )

    return None


def _validate_fit_sql(
    sql: str, business_meaning: str, ddl_context: str,
) -> tuple[str | None, list[str]]:
    invalid_tables = _find_invalid_table_refs(sql, ddl_context)
    if invalid_tables:
        return "DRAFT_REQUIRES_REVIEW", [f"invalid table ref: {t}" for t in invalid_tables]

    invalid_columns = _find_invalid_column_refs(sql, ddl_context)
    if invalid_columns:
        return "DRAFT_REQUIRES_REVIEW", [f"invalid column ref: {c}" for c in invalid_columns]

    invalid_artifacts = _find_invalid_sql_artifacts(sql, ddl_context, business_meaning)
    invalid_artifacts.extend(
        _find_required_business_concept_artifacts(sql, business_meaning)
    )
    invalid_artifacts.extend(
        _find_deterministic_selection_artifacts(sql, business_meaning, ddl_context)
    )
    invalid_artifacts.extend(_find_output_shape_artifacts(sql, business_meaning))
    invalid_artifacts.extend(_find_output_name_artifacts(sql))
    if not invalid_artifacts:
        return "VALIDATED", []
    return "DRAFT_REQUIRES_REVIEW", invalid_artifacts


_NOLOCK_GAP_RE = re.compile(r"physical table (\w+) must use NOLOCK")
_PARAMETER_WINDOW_GAP = (
    "date-sensitive NDCParameters lookup is missing its EFFDATE/ENDDATE evaluation window"
)
_ALIAS_STOP_WORDS = r"(?:WHERE|JOIN|INNER|LEFT|RIGHT|FULL|CROSS|ON|GROUP|ORDER|WITH)\b"


def _repair_stored_query(
    query_text: str, query_params: dict, business_meaning: str, jurisdiction: str,
) -> tuple[str, dict] | None:
    """Fix a stored query whose only validation gaps are a missing NOLOCK or NDCParameters DOS window."""
    sql = expand_query_contract(query_text, query_params)
    if sql is None:
        return None
    ddl_context = "\n".join(select_ddls(business_meaning, jurisdiction=jurisdiction) or [])
    _, warnings = _validate_fit_sql(sql, business_meaning, ddl_context)
    if not warnings:
        return None
    text, params = query_text, dict(query_params)
    for warning in warnings:
        nolock = _NOLOCK_GAP_RE.fullmatch(warning)
        if nolock:
            # T-SQL puts the table hint after the optional alias.
            text, count = re.subn(
                rf"(\b(?:FROM|JOIN)\s+(?:\[?\w+\]?\s*\.\s*){{0,2}}\[?{re.escape(nolock.group(1))}\]?)"
                rf"(\s+(?:AS\s+)?(?!{_ALIAS_STOP_WORDS})[A-Za-z_]\w*)?",
                r"\1\2 WITH (NOLOCK)",
                text,
                flags=re.IGNORECASE,
            )
            if count == 0:
                return None
        elif warning == _PARAMETER_WINDOW_GAP:
            windowed = _add_parameter_dos_window(text, params)
            if windowed is None:
                return None
            text, params = windowed
        else:
            return None
    return text, params


def _add_parameter_dos_window(text: str, params: dict) -> tuple[str, dict] | None:
    """Add the DOS EFFDATE/ENDDATE window to a single-table NDCParameters query."""
    if len(re.findall(r"\bFROM\b", text, re.IGNORECASE)) != 1 or re.search(
        r"\bJOIN\b", text, re.IGNORECASE
    ):
        return None
    slot = next(
        (name for name, value in params.items() if value == "{{DateOfService}}"),
        ":fcDateOfService",
    )
    params = {**params, slot: "{{DateOfService}}"}
    window = f"'{{{{:{slot.lstrip(':')}}}}}' between EFFDATE and ENDDATE"
    clause_end = r"(?=\s+(?:GROUP|ORDER)\s+BY\b|\s*$)"
    where = re.search(rf"\bWHERE\b\s*(?P<cond>.+?){clause_end}", text, re.IGNORECASE | re.DOTALL)
    if where is None:
        return re.sub(clause_end, f" where {window}", text, count=1, flags=re.IGNORECASE), params
    cond = where.group("cond")
    cond = f"({cond})" if re.search(r"\bOR\b", cond, re.IGNORECASE) else cond
    return f"{text[:where.start()]}where {cond} and {window}{text[where.end():]}", params


def _deserialize_query_params(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def _resolve_output_projection(sql: str, raw_params: Any) -> str:
    """Expand the stored projection binding for analysis without changing QueryText."""
    for name, value in _deserialize_query_params(raw_params).items():
        if name.lstrip(":").casefold() == "output" and isinstance(value, str) and value.strip():
            return re.sub(r"\{\{:output\}\}", lambda _: value, sql, flags=re.I)
    return sql


def _build_result(
    *,
    reuse_decision: str,
    query_text: str,
    fit_assessment: dict,
    original_query: str,
    input_dq: Any,
    business_meaning: str,
    expected_return_fields: list[str] | None = None,
    skip_validation: bool = False,
    supporting_context: str = "",
    jurisdiction: str = "IL",
) -> dict | None:
    query_params = _deserialize_query_params(
        input_dq.get("query_params", {}) if isinstance(input_dq, dict) else {}
    )
    sql = expand_query_contract(query_text, query_params)
    if sql is None or lookup_grounding_issue(
        sql, business_meaning, expected_return_fields, supporting_context=supporting_context,
    ):
        return None
    if skip_validation:
        validation_status = "PRODUCTION_APPROVED"
        review_warnings: list[str] = []
    else:
        ddl_statements = select_ddls(business_meaning, jurisdiction=jurisdiction)
        ddl_context = "\n".join(ddl_statements) if ddl_statements else ""
        validation_status, review_warnings = _validate_fit_sql(
            sql, business_meaning, ddl_context,
        )
        if validation_status != "VALIDATED":
            print(
                f"[fit_assessment] input SQL failed validation: "
                f"{', '.join(review_warnings)}"
            )
            return None

    data_query_id = input_dq.get("data_query_id") if isinstance(input_dq, dict) else None
    data_query_name = input_dq.get("data_query_name") if isinstance(input_dq, dict) else None
    return_vals = input_dq.get("return_vals", []) if isinstance(input_dq, dict) else []
    return {
        "reuse_decision": reuse_decision,
        "data_query": {
            "data_query_id": data_query_id,
            "data_query_name": data_query_name,
            "query_text": query_text,
            "query_params": query_params,
            "return_vals": return_vals,
        },
        "fit_assessment": {
            "verdict": fit_assessment["verdict"],
            "reason": fit_assessment["reason"],
            "missing_params": fit_assessment["missing_params"],
            "original_query": original_query,
        },
        "validation_status": validation_status,
        "review_warnings": review_warnings,
        "queries": [query_text],
        "matched": True,
    }
