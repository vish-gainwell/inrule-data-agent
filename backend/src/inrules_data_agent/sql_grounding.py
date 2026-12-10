"""Check whether SQL proposals read data or project a runtime input."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.scope import Scope, build_scope


_RUNTIME_PLACEHOLDER = re.compile(r"'?(?:\{\{[^{}]+\}\}|\[\[[^\[\]]+\]\])'?")
_RUNTIME_PREFIX = "__INRULE_GROUNDING_INPUT_"
_OUTPUT_PLACEHOLDER = re.compile(r"'?\{\{:output\}\}'?", re.I)
_OUTPUT_LITERAL = "__INRULE_UNBOUND_OUTPUT__"
_DATABASE_LOOKUP = re.compile(
    r"\b(?:lookup|database|historical|match(?:ed|ing)? records?|active records?|source table)\b",
    re.I,
)
_REQUIRED_LOOKUP_SOURCES = (
    (re.compile(r"\bprovider[ _-]*attribute\b", re.I), ("providerattribute",)),
    (re.compile(r"\bmember[ _-]*attribute\b", re.I), ("memberattribute",)),
    (
        re.compile(r"\bmember[ _-]*exclusion\b|\bmember bypass (?:entry|record)\b", re.I),
        ("memberexclusion",),
    ),
    (
        re.compile(r"\bresolved member\b[^.]*\b(?:date of death|death date)\b", re.I),
        ("member", "member_attribute"),
    ),
)
_LOOKUP_FACT_COLUMNS = {
    "memberattribute": {"attributeid", "thevalue"},
    "providerattribute": {"attributeid", "thevalue"},
    "ndc_rebate_mstr": {"rebate"},
}
_CONFIGURED_ATTRIBUTE_VALUE = re.compile(r"\bconfigured\b[^.]*\bvalue\b", re.I)


def _needs_rebate_maintenance_source(meaning: str) -> bool:
    if re.search(r"\bndc_rebate_mstr\b", meaning, re.I):
        return True
    if re.search(
        r"\b(?:drug[ _-]*overrides?|rebate[ -](?:type[ -])?overrides?|"
        r"(?:historical|prior|previous|original|paid)[ -]+claims?|claimdetail)\b",
        meaning,
        re.I,
    ):
        return False
    rebate_intent = re.search(r"\brebat[a-z]*\b", meaning, re.I)
    drug_or_rebate_program = re.search(
        r"\b(?:ndcs?|drugs?|ingredients?|products?|cms|manufacturer|agreement|"
        r"eligibility|eligible|indicator|status)\b",
        meaning,
        re.I,
    )
    return bool(rebate_intent and drug_or_rebate_program)


def required_lookup_source_groups(business_meaning: str) -> list[tuple[str, ...]]:
    groups = [
        alternatives
        for pattern, alternatives in _REQUIRED_LOOKUP_SOURCES
        if pattern.search(business_meaning)
    ]
    if _needs_rebate_maintenance_source(business_meaning):
        groups.append(("ndc_rebate_mstr",))
    return groups


def query_source_tables(statement: exp.Expression) -> list[exp.Table]:
    """Find named tables used by the result, following CTE and subquery references."""
    scope = build_scope(statement)
    if scope is None:
        return []
    tables: list[exp.Table] = []
    scopes = [scope]
    seen: set[Scope] = set()
    while scopes:
        scope = scopes.pop()
        if scope in seen:
            continue
        seen.add(scope)
        scopes.extend(scope.subquery_scopes)
        # SQLGlot renamed this attribute when it unified set-operation handling.
        scopes.extend(getattr(scope, "set_operation_scopes", getattr(scope, "union_scopes", ())))
        for _, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                scopes.append(source)
            elif isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                tables.append(source)
    return tables


def _lookup_fact_is_used(table: exp.Table, fact_columns: set[str]) -> bool:
    select = table.find_ancestor(exp.Select)
    if select is None:
        return False

    def reads_fact(expression: exp.Expression) -> bool:
        return any(
            column.name.casefold() in fact_columns
            and column.find_ancestor(exp.Select) is select
            and (not column.table or column.table.casefold() == table.alias_or_name.casefold())
            for column in expression.find_all(exp.Column)
        )

    if any(reads_fact(item) for item in select.expressions):
        return True
    counts_matches = any(
        isinstance(aggregate, exp.Count) and aggregate.find_ancestor(exp.Select) is select
        for aggregate in select.find_all(exp.Count)
    )
    checks_existence = isinstance(select.find_ancestor(exp.Subquery, exp.Exists), exp.Exists)
    projections = [item.unalias().unnest() for item in select.expressions]
    selects_match_indicator = bool(projections) and all(
        isinstance(item, exp.Literal) and item.is_int and item.this == "1"
        for item in projections
    )
    if counts_matches or checks_existence or selects_match_indicator:
        predicates = [select.args.get("where")]
        predicates.extend(join.args.get("on") for join in select.args.get("joins", ()))
        return any(reads_fact(predicate) for predicate in predicates if predicate is not None)
    return False


def _has_literal_provider_attribute_value(table: exp.Table) -> bool:
    select = table.find_ancestor(exp.Select)
    if select is None:
        return False
    for equality in select.find_all(exp.EQ):
        if equality.find_ancestor(exp.Select) is not select:
            continue
        for field, value in ((equality.left, equality.right), (equality.right, equality.left)):
            if (
                isinstance(field, exp.Column)
                and field.name.casefold() == "thevalue"
                and (not field.table or field.table.casefold() == table.alias_or_name.casefold())
                and isinstance(value, exp.Literal)
                and not value.this.startswith(_RUNTIME_PREFIX)
            ):
                return True
    return False


def _branches(scope: Scope) -> list[Scope]:
    return getattr(scope, "set_operation_scopes", getattr(scope, "union_scopes", ()))


def _source_scopes(scope: Scope) -> list[Scope]:
    return [source for _, source in scope.selected_sources.values() if isinstance(source, Scope)]


def _scope_reads_rows(scope: Scope) -> bool:
    """An aggregate or EXISTS can depend on a row set with constant projections."""
    return bool(query_source_tables(scope.expression)) or any(
        _scope_reads_rows(source) for source in _source_scopes(scope)
    )


@lru_cache(maxsize=2)
def _logical_drug_fields(table_name: str) -> frozenset[str]:
    schema_path = Path(__file__).with_name("in_memory_schema") / f"InMemory.dbo.{table_name.upper()}.sql"
    return frozenset(re.findall(r"^\s*\[([a-z0-9_]+)\]", schema_path.read_text().casefold(), re.M))


def _is_logical_drug_column(column: exp.Column, source: exp.Expression) -> bool:
    return (
        isinstance(source, exp.Table)
        and source.name.casefold() in {"drug", "drug_attr"}
        and source.catalog.casefold() in {"", "inmemory"}
        and f"{column.table}_{column.name}".casefold() in _logical_drug_fields(source.name.casefold())
    )


def _projection_reads_source(expression: exp.Expression, scope: Scope) -> bool:
    if isinstance(expression, exp.Column):
        for alias, (_, source) in scope.selected_sources.items():
            if _is_logical_drug_column(expression, source):
                return True
            if expression.table and expression.table.casefold() != alias.casefold():
                continue
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                return True
            if isinstance(source, Scope) and _scope_projects_source(source, expression.name):
                return True
        return False
    if isinstance(expression, exp.Star):
        return any(
            isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier)
            or isinstance(source, Scope) and _scope_projects_source(source)
            for _, source in scope.selected_sources.values()
        )
    if isinstance(expression, (exp.Subquery, exp.Select)):
        inner_query = expression.this if isinstance(expression, exp.Subquery) else expression
        return any(
            inner.expression is inner_query and _scope_projects_source(inner)
            for inner in scope.subquery_scopes
        )
    if isinstance(expression, exp.Exists):
        return any(
            inner.expression is expression.this and _scope_reads_rows(inner)
            for inner in scope.subquery_scopes
        )
    if isinstance(expression, exp.Count):
        return _scope_reads_rows(scope)
    if isinstance(expression, exp.Case):
        branches = [item.args["true"] for item in expression.args["ifs"]]
        branches.append(expression.args.get("default") or exp.Null())
        if all(branch == branches[0] for branch in branches):
            return _projection_reads_source(branches[0], scope)
    if isinstance(expression, exp.Coalesce):
        first_value = expression.this.unnest()
        if isinstance(first_value, exp.Literal):
            return False
    return any(_projection_reads_source(child, scope) for child in expression.iter_expressions())


def _scope_projects_source(scope: Scope, column_name: str | None = None) -> bool:
    projections = list(enumerate(scope.expression.selects))
    if column_name is not None:
        names = scope.outer_columns or [item.alias_or_name for _, item in projections]
        positions = {index for index, name in enumerate(names) if name.casefold() == column_name.casefold()}
        projections = [(index, item) for index, item in projections if index in positions or item.is_star]
    if branches := _branches(scope):
        return any(
            index < len(branch.expression.selects)
            and _projection_reads_source(branch.expression.selects[index], branch)
            for index, _ in projections
            for branch in branches
        )
    return any(_projection_reads_source(item, scope) for _, item in projections)


def _marks_row_existence(
    projection: exp.Expression, scope: Scope, meaning: str, expected_fields: set[str]
) -> bool:
    value = projection.unalias().unnest()
    if not (isinstance(value, exp.Literal) and value.is_int and value.this == "1"):
        return False
    alias = projection.alias.casefold()
    if alias.endswith("count"):
        return False
    if _asks_for_count(meaning) and (alias in expected_fields or len(scope.expression.selects) == 1):
        return False
    if (
        len(scope.expression.selects) > 1
        and not (alias.endswith(("found", "exists")) or _is_result_alias(projection.alias, meaning, set()))
    ):
        return False

    # A scalar aggregate can emit a row even when its source filter matches nothing.
    if not scope.expression.args.get("group") and any(
        aggregate.find_ancestor(exp.Select) is scope.expression
        and aggregate.find_ancestor(exp.Window) is None
        for aggregate in scope.expression.find_all(exp.AggFunc)
    ):
        return False
    return any(
        _projection_reads_source(predicate, scope)
        for predicate in _row_predicates(scope.expression)
    )


def _row_predicates(select: exp.Expression):
    where = select.args.get("where")
    if where is not None:
        yield where.this
    for join in select.args.get("joins", ()):
        if join.args.get("on") is not None:
            yield join.args["on"]


def _runtime_names(expression: exp.Expression, runtime_inputs: dict[str, str]) -> set[str]:
    return {
        runtime_inputs[literal.this]
        for literal in expression.find_all(exp.Literal)
        if literal.this in runtime_inputs
    }


_IDENTIFIER_ENTITIES = {
    "member": ("member", "mem", "resolvedmember", "internalmember"),
    "provider": ("provider", "billingprovider", "serviceprovider", "prov", "pharmacy"),
    "prescriber": ("prescriber", "prescribingprovider"),
    "claim": ("claim", "historyclaim", "historicclaim", "historicalclaim", "transactionclaim"),
    "plan": ("plan", "benefitplan"),
}


def _runtime_type(name: str) -> str | None:
    components = [re.sub(r"[^a-z0-9]", "", part.casefold()) for part in name.split(".")]
    field = components[-1]
    if field in {"date", "dos", "timestamp", "fcdateofservice", "servicedate"} or field.endswith(
        ("dateofservice", "servicedate", "date", "timestamp")
    ):
        return "date"
    if field in {"ndc", "ndcid", "ndccode", "ndckey", "ingredientndc", "nationaldrugcode"} or (
        field in {"code", "id", "key", "value"} and len(components) > 1 and components[-2] == "ndc"
    ):
        return "ndc"
    for entity, names in _IDENTIFIER_ENTITIES.items():
        if any(field in {f"{prefix}id", f"{prefix}identifier"} for prefix in names):
            return f"{entity} ID"
    if field in {"id", "identifier"}:
        # Nested identifiers belong to their nearest named owner.
        for part in reversed(components[:-1]):
            for entity, names in _IDENTIFIER_ENTITIES.items():
                if part in names:
                    return f"{entity} ID"
    if field in {"npi", "billingprovidernpi", "pharmacynpi", "prescribernpi"}:
        return "NPI"
    return None


def _requested_runtime_type(business_meaning: str) -> str | None:
    subject = re.split(
        r"\b(?:for|from|using|based on|given|by|where|if|when|on)\b|[.!?]",
        business_meaning,
        maxsplit=1,
        flags=re.I,
    )[0]
    subject = re.sub(r"\s+", " ", subject.strip())
    families = {
        "date": r"\b(?:date of service|service date|dos|claim date|system date)\b",
        "ndc": r"\b(?:ndc(?:[ _-]?(?:code|key))?|national drug code)\b",
        **{
            f"{entity} ID": rf"\b(?:{'|'.join(names)})[ _-]*(?:id|identifier)\b(?!\s+qualifier\b)"
            for entity, names in _IDENTIFIER_ENTITIES.items()
        },
    }
    matching = {kind for kind, pattern in families.items() if re.search(pattern, subject, re.I)}
    if re.search(r"\b(?:attribute|bypass|counts?|status|flag|indicator|eligib\w*|qualification)\b", subject, re.I):
        return None
    return next(iter(matching)) if len(matching) == 1 else None


def _runtime_projection_mismatch(
    statement: exp.Expression, business_meaning: str, runtime_inputs: dict[str, str]
) -> str | None:
    expected = _requested_runtime_type(business_meaning)
    if expected is None:
        return None
    projected_inputs: set[str] = set()
    for item in statement.selects:
        inputs = _runtime_names(item, runtime_inputs)
        if inputs and _runtime_type(item.alias) == expected:
            if all(_runtime_type(name) not in {expected, None} for name in inputs):
                return expected
        projected_inputs.update(inputs)
    if projected_inputs and all(_runtime_type(name) not in {expected, None} for name in projected_inputs):
        return expected
    return None


def _asks_for_count(meaning: str) -> bool:
    return re.search(r"\b(?:count|how many|number of)\b", meaning, re.I) is not None


def _is_result_alias(name: str, meaning: str, expected_fields: set[str]) -> bool:
    alias = name.casefold()
    if alias in expected_fields:
        return True
    if alias.endswith("count") and _asks_for_count(meaning):
        return True
    if not re.search(r"\b(?:check|whether|bypass|exclu\w*|exists?|active|indicator|flag|status|eligib\w*)\b", meaning, re.I):
        return False
    return (
        alias.endswith(("flag", "indicator", "found", "exists", "status", "eligible"))
        or re.match(r"^(?:Has|Is)[A-Z_]", name) is not None
        or (alias in {"bypass", "excluded", "exclusion"} and re.search(r"\b(?:bypass|exclu\w*)\b", meaning, re.I))
        or (alias in {"rebate", "rebateable"} and _needs_rebate_maintenance_source(meaning))
    )


def requested_output_fields(
    expected_return_fields: list[str] | None, consumer_contract: str | None
) -> list[str]:
    names = [
        *(name for name in (expected_return_fields or ()) if isinstance(name, str)),
        *re.findall(r'FieldName\s*:\s*[\\"]+([A-Za-z][A-Za-z0-9]*)', consumer_contract or "", re.I),
    ]
    return list(dict.fromkeys(names))


def has_service_date_window(
    table: exp.Table,
    runtime_inputs: dict[str, str],
    start_names: set[str],
    end_names: set[str],
) -> bool:
    select = table.find_ancestor(exp.Select)
    if select is None:
        return False
    alias = table.alias_or_name.casefold()
    allow_unqualified = (
        not select.args.get("joins") and table.parent is select.args.get("from_")
    )

    def bound(expression: exp.Expression, names: set[str]) -> bool:
        return any(
            column.find_ancestor(exp.Select) is select
            and column.name.casefold() in names
            and (
                column.table.casefold() == alias
                or (not column.table and allow_unqualified)
            )
            for column in expression.find_all(exp.Column)
        )

    def service_date(expression: exp.Expression) -> set[str]:
        return {
            name for name in _runtime_names(expression, runtime_inputs)
            if re.fullmatch(r"(?:.*\.)?(?:fc)?date_?of_?service|dos", name.lstrip(":"), re.I)
        }

    starts: set[str] = set()
    ends: set[str] = set()
    for predicate in _row_predicates(select):
        for comparison in predicate.find_all(exp.Between, exp.LTE, exp.GTE, exp.LT, exp.GT):
            if comparison.find_ancestor(exp.Select) is not select or comparison.find_ancestor(exp.Or, exp.Not):
                continue
            if isinstance(comparison, exp.Between):
                if bound(comparison.args["low"], start_names) and bound(comparison.args["high"], end_names):
                    dates = service_date(comparison.this)
                    starts.update(name.casefold() for name in dates)
                    ends.update(name.casefold() for name in dates)
            else:
                left, right = comparison.left, comparison.right
                if isinstance(comparison, (exp.GTE, exp.GT)):
                    left, right = right, left
                if bound(left, start_names):
                    starts.update(name.casefold() for name in service_date(right))
                if bound(right, end_names):
                    ends.update(name.casefold() for name in service_date(left))
    return bool(starts & ends)


def lookup_grounding_issue(
    sql: str,
    business_meaning: str,
    expected_return_fields: list[str] | None = None,
) -> str | None:
    """Identify SELECT proposals missing a data source required by the business fact."""
    sanitized = _OUTPUT_PLACEHOLDER.sub(f"'{_OUTPUT_LITERAL}'", sql)
    runtime_inputs: dict[str, str] = {}

    def mark_runtime(match: re.Match[str]) -> str:
        name = match.group().strip("'{}[]: ")
        sentinel = f"{_RUNTIME_PREFIX}{len(runtime_inputs)}__"
        runtime_inputs[sentinel] = name
        return f"'{sentinel}'"

    sanitized = _RUNTIME_PLACEHOLDER.sub(mark_runtime, sanitized)
    sanitized = re.sub(r"(?<!WITH )\(\s*NOLOCK\s*\)", "WITH (NOLOCK)", sanitized, flags=re.I)
    try:
        statements = [item for item in sqlglot.parse(sanitized, read="tsql") if item is not None]
        if len(statements) != 1 or not isinstance(statements[0], exp.Query):
            return None
        statement = statements[0]
        tables = query_source_tables(statement)
    except (OptimizeError, ParseError, TokenError, ValueError):
        # Existing SQL validation reports malformed or unsupported statements.
        return None

    if any(literal.this == _OUTPUT_LITERAL for literal in statement.find_all(exp.Literal)):
        return "The SELECT has no binding for its output projection"
    for required_sources in required_lookup_source_groups(business_meaning):
        matching_tables = [table for table in tables if table.name.casefold() in required_sources]
        if not matching_tables:
            return "The lookup requires its data source: " + " or ".join(required_sources)
        if all(
            (fact_columns := _LOOKUP_FACT_COLUMNS.get(table.name.casefold()))
            and not _lookup_fact_is_used(table, fact_columns)
            for table in matching_tables
        ):
            return "The SELECT must retrieve or evaluate the requested fact from " + " or ".join(required_sources)
        if (
            required_sources == ("providerattribute",)
            and _CONFIGURED_ATTRIBUTE_VALUE.search(business_meaning)
            and any(_has_literal_provider_attribute_value(table) for table in matching_tables)
        ):
            return "The configured attribute value must come from configuration or a runtime input"
    if tables:
        scope = build_scope(statement)
        if scope is not None:
            expected_fields = {name.casefold() for name in expected_return_fields or ()}
            existence_projections = {
                projection
                for projection in statement.selects
                if _marks_row_existence(projection, scope, business_meaning, expected_fields)
            }
            if not _scope_projects_source(scope) and not existence_projections:
                return "The SELECT result does not retrieve or evaluate data from its source tables"
            for projection in statement.selects:
                if (
                    projection.alias
                    and projection not in existence_projections
                    and _is_result_alias(projection.alias, business_meaning, expected_fields)
                    and not _scope_projects_source(scope, projection.alias)
                ):
                    return f"The requested output {projection.alias} is independent of its source rows"
        if (
            re.search(r"\b(?:provider|member)[ _-]*attribute\b", business_meaning, re.I)
            and re.search(r"\b(?:configured|parameter(?:_name)?|ndcparameters)\b", business_meaning, re.I)
            and re.search(r"\b(?:date of service|dos|active)\b", business_meaning, re.I)
        ):
            parameters = [table for table in tables if table.name.casefold() == "ndcparameters"]
            for table in parameters:
                if not has_service_date_window(table, runtime_inputs, {"effdate"}, {"enddate"}):
                    return f"NDCParameters alias {table.alias_or_name} needs an EFFDATE/ENDDATE window on the claim DateOfService"
        return None
    names = set().union(*(_runtime_names(projection, runtime_inputs) for projection in statement.selects))
    if _DATABASE_LOOKUP.search(business_meaning):
        supplied_claim_id = (
            re.search(r"\b(?:provided|supplied) historical claim (?:id|identifier)\b", business_meaning, re.I)
            and re.search(r"\b(?:return|output)\w*[^.]{0,55}\bclaim (?:id|identifier)\b", business_meaning, re.I)
            and any(re.search(r"(?:history|historical)claimid", name, re.I) for name in names)
        )
        if not supplied_claim_id:
            return "The requested database lookup has no data source"
    if re.search(r"\bcurrent system date(?:time)?\b", business_meaning, re.I) and any(
        projection.find(exp.CurrentDate, exp.CurrentTimestamp) is not None
        for projection in statement.selects
    ):
        return None
    if names:
        if expected := _runtime_projection_mismatch(statement, business_meaning, runtime_inputs):
            return f"The projected runtime input does not supply the requested {expected}"
        return None
    return "The SELECT reads no source table and supplies no requested runtime input"
