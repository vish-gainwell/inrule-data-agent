"""Table-driven checks for the SQL validators shared by generation and fit assessment.

To try any SQL, append a ``Case`` to ``CASES``. Only the validators named in the
case are asserted; call ``run_validators`` directly to see every result.
"""
from dataclasses import dataclass, field

import pytest

from inrules_data_agent.fit_assessment import _validate_fit_sql
from inrules_data_agent.generator.generate import (
    _find_deterministic_selection_artifacts,
    _find_invalid_column_refs,
    _find_invalid_sql_artifacts,
    _find_invalid_table_refs,
    _find_output_shape_artifacts,
    _find_required_business_concept_artifacts,
)

DDL = """
CREATE TABLE [HRX].[dbo].[NCPDP_Reject_Codes] (
    [reject_code] varchar(10) NOT NULL,
    [effdate] datetime NULL,
    [termdate] datetime NULL
);
CREATE TABLE [plandata_rx_production].[dbo].[claim] (
    [claimid] varchar(20) NOT NULL,
    [memid] varchar(20) NULL,
    [status] char(10) NULL
);
CREATE TABLE [plandata_rx_production].[dbo].[claimpharm] (
    [claimid] varchar(20) NOT NULL,
    [ndckey] varchar(11) NULL
);
CREATE TABLE [InMemory].[dbo].[DRUG] (
    [Ndc] varchar(11) NULL
);
CREATE TABLE [HRX].[dbo].[member] ([memid] varchar(20) NULL);
CREATE TABLE [plandata_rx_production].[dbo].[member] ([memid] varchar(20) NULL);
CREATE TABLE [plandata_rx_production].[dbo].[MemberLockIn] (
    [MemId] varchar(20) NULL,
    [LockInTypeId] int NULL,
    [provid] varchar(20) NULL,
    [effdate] datetime NULL,
    [termdate] datetime NULL
);
CREATE TABLE [HRX].[dbo].[DrugOverrides] (
    [Type] varchar(50) NULL,
    [NDCKey] varchar(11) NULL,
    [GCN_SeqNo] varchar(10) NULL,
    [HIC3] varchar(5) NULL,
    [EffDate] datetime NULL,
    [TermDate] datetime NULL
);
CREATE TABLE [HRX].[dbo].[NDCParameters] (
    [PARAM_ID] numeric(16,0) NOT NULL,
    [PARAMETER_NAME] nvarchar(50) NOT NULL,
    [PARAMETER_VALUE] nvarchar(100) NOT NULL,
    [EFFDATE] datetime NULL,
    [ENDDATE] datetime NULL
);
"""

NCPDP_MEANING = (
    "Validate each submitted Other Payer Reject Code occurrence against the effective "
    "NCPDP reject-code master list."
)
NCPDP_SQL = (
    "SELECT RTRIM(rc.reject_code) AS NcpdpRejectCode "
    "FROM NCPDP_Reject_Codes rc WITH (NOLOCK) "
    "WHERE rc.reject_code IN ([[SubmittedOtherPayerRejectCodes]]) "
    "AND {{DateOfService}} BETWEEN rc.effdate AND rc.termdate"
)
# Edit 7046: production Ncpdp_reject_codesByTermdate_20 expanded with its QueryParams.
EDIT_7046_MEANING = (
    "For the current submitted Other Payer Reject Code occurrence for the current COB payer, "
    "when the occurrence index is within the first five submitted reject-code occurrences, "
    "the submitted Other Payer Reject Code is not found as a valid date-effective NCPDP reject code."
)
EDIT_7046_SQL = (
    "select reject_code from NCPDP_Reject_Codes (nolock) where (reject_code = "
    "'{{HrxTransaction.ClaimDetail.COBOtherPaymentsSeg.COBOtherPayments:$0."
    "OtherPayerRejectCds:$1.otherPayerRejectCd_472_6E}}')  "
    "and ('{{DateOfService}}' between effdate and termdate)"
)
# Edit 7146 step 2: "oldest allowed date" is a computed cutoff, not a row selection.
EDIT_7146_MEANING = (
    "For the current compound ingredient selected by the compound-ingredient loop, the claim "
    "Date Prescription Written is older than the oldest allowed prescription-written date. "
    "The oldest allowed date is ClaimRequest.DateOfService minus the ingredient allowed "
    "script-age days."
)
EDIT_7146_SQL = (
    "select parameter_value from NDCParameters (nolock) "
    "where parameter_name = '{{CompoundDeaTag_:$$0}}'"
)


def data_agent_task(objective: str, constraints: str) -> str:
    """Mirror the Data Agent query task built from analyzer instruction and meaning."""
    return (
        f"ATOMIC DATA RETRIEVAL OBJECTIVE:\n{objective}\n\n"
        f"CURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\n{constraints}"
    )


def generic_objective(result: str, shape: str) -> str:
    return (
        f"Locate the approved external source for {result}. Return only the required "
        "external value or values; do not evaluate the final business condition. "
        f"Required result shape: {shape}."
    )


# Edit 7121 / 7242 production DataQueries expanded with their stored QueryParams.
LOCKIN_COUNT_SQL = (
    "select count(*) from MemberLockIn (nolock) where MemId = '{{MemberId}}' and "
    "LockInTypeId = '1' and ('{{DateOfService}}' between effdate and termdate)"
)
LOCKIN_COUNT_TASK = data_agent_task(
    generic_objective("MemberLockinProviderIdCount", "count"),
    "The current member has at least one active MemberLockIn record with LockInTypeId = 1 "
    "for the claim date of service.",
)
LOCKIN_PROVIDERS_SQL = LOCKIN_COUNT_SQL.replace("count(*)", "provid")
LOCKIN_PROVIDERS_TASK = data_agent_task(
    generic_objective("DataQuery_MemberLockinProviderId", "value_set"),
    "The current claim provider is not one of the member's active lock-in providers for "
    "LockInTypeId = 1 on the claim date of service.",
)
EXCLUSION_SQL = (
    "select count(*) from drugoverrides (nolock) where type = '7121_Exclusion_List' and "
    "(ndckey = '{{ClaimTransaction.Ndc}}' or GCN_SeqNo = '{{ClaimRequest.DrugRequested.GCNSeqNo.Code}}' "
    "or HIC3 = '{{ClaimRequest.DrugRequested.HIC3.Code}}') and "
    "'{{DateOfService}}' between effdate and termdate"
)
EXCLUSION_TASK = data_agent_task(
    generic_objective("7121Exclusion", "count"),
    "No active DrugOverrides exclusion exists for this claim date of service where "
    "Type = '7121_Exclusion_List' and the current drug matches by NDC, GCN sequence number, or HIC3.",
)
PRESCRIBER_TYPES_SQL = (
    "select parameter_value from NDCParameters (nolock) where parameter_name = 'PrescriberTypes' "
    "and '{{DateOfService}}' between EffDate and EndDate"
)
PRESCRIBER_TYPES_TASK = data_agent_task(
    'Retrieve the string set of NDCParameters.parameter_value values from HRX.dbo.NDCParameters '
    'where parameter_name = "PrescriberTypes" and ClaimRequest.DateOfService is within the '
    "parameter effective/end date range. Required result shape: value_set.",
    "The current prescriber's provider type code is not in the configured valid prescriber "
    'type list from NDCParameters parameter_name = "PrescriberTypes" for the claim date of service.',
)
REBATE_EXCLUSION_SQL = (
    "select OverrideID from DrugOverrides (nolock) where (NDCKey = '{{ClaimTransaction.Ndc}}' "
    "or GCN_SeqNo = '{{ClaimRequest.DrugRequested.GCNSeqNo.Code}}') and [Type] like '%Rebate%' "
    "and '{{DateOfService}}' between EffDate and TermDate"
)
REBATE_EXCLUSION_TASK = data_agent_task(
    generic_objective("NdcRebateExcluded", "scalar"),
    "No active DrugOverrides rebate exclusion exists for the current NDC or current GCN "
    "sequence number on the claim date of service.",
)
PHARMACIST_OVERRIDE_SQL = (
    "select OverrideID from DrugOverrides (nolock) where NDCKey = '{{ClaimTransaction.Ndc}}' "
    "and [Type] = 'Pharmacists_drugs' and EffDate <= '{{DateOfService}}' "
    "and TermDate >= '{{DateOfService}}'"
)
PHARMACIST_OVERRIDE_TASK = (
    "Retrieve the first matching OverrideID as a string result named NdcPharmacistExcluded "
    "from DrugOverrides where NDCKey equals ClaimRequest.DrugRequested.NDC.Code. "
    "Return an empty string when no record matches."
)
DEA_DAYS_SQL = "select parameter_value from ndcparameters (nolock) where parameter_name = 'DEA_Days_{{NdcDea}}'"
DEA_DAYS_TASK = (
    "The claim's Date Prescription Written is older than the oldest allowed prescription-written "
    "date, calculated from ClaimRequest.DateOfService minus the allowed oldest-script age in days."
)
EDIT_7146_TASK = data_agent_task(
    "Use the existing indexed data-query contract for result OldestCompoundScriptAgeDeaInDays, "
    "existing query NdcparametersByParameter_name_91, for the current compound ingredient index. "
    "Return the integer NDCParameters parameter_value for the appropriate DEA_DAYS_0, DEA_DAYS_2, "
    "DEA_DAYS_3, DEA_DAYS_4, or DEA_DAYS_5 parameter determined from the current compound "
    "ingredient DEA/state-schedule classification. Required result shape: scalar.",
    EDIT_7146_MEANING,
)
DEA_DAYS_PARAMETER_TASK = (
    "Return the configured DEA days parameter used to compare the Date Prescription Written. "
    "Required result shape: scalar."
)
WINDOW_MISSING = ["date-sensitive NDCParameters lookup is missing its EFFDATE/ENDDATE evaluation window"]
PROVIDER_SCOPE_MISSING = ["required business concept 'provider scope' is absent from the SQL"]
UNPARSEABLE_TABLES = ["unparseable or multiple-statement T-SQL"]
UNPARSEABLE = ["unparseable T-SQL"]


def run_validators(sql: str, meaning: str = "", ddl: str = DDL) -> dict[str, object]:
    return {
        "tables": _find_invalid_table_refs(sql, ddl),
        "columns": _find_invalid_column_refs(sql, ddl),
        "artifacts": _find_invalid_sql_artifacts(sql, ddl, meaning),
        "concepts": _find_required_business_concept_artifacts(sql, meaning),
        "selection": _find_deterministic_selection_artifacts(sql, meaning, ddl),
        "shape": _find_output_shape_artifacts(sql, meaning),
        "fit": _validate_fit_sql(sql, meaning, ddl),
    }


@dataclass(frozen=True)
class Case:
    id: str
    sql: str
    meaning: str = ""
    expected: dict[str, object] = field(default_factory=dict)


CASES = [
    # Table-name forms that resolve to one DDL table.
    Case("qualified", "SELECT reject_code FROM HRX.dbo.NCPDP_Reject_Codes WITH (NOLOCK)",
         expected={"tables": [], "columns": [], "artifacts": []}),
    Case("unqualified_with_nolock",
         "SELECT reject_code FROM NCPDP_Reject_Codes WITH (NOLOCK) "
         "WHERE (reject_code = 'NULL') AND ('NULL' BETWEEN effdate AND termdate)",
         expected={"tables": [], "columns": [], "artifacts": []}),
    Case("two_part", "SELECT reject_code FROM dbo.NCPDP_Reject_Codes WITH (NOLOCK)",
         expected={"tables": [], "columns": [], "artifacts": []}),
    Case("bracketed", "SELECT [reject_code] FROM [HRX].[dbo].[NCPDP_Reject_Codes] WITH (NOLOCK)",
         expected={"tables": [], "columns": [], "artifacts": []}),
    Case("table_name_qualified_column",
         "SELECT NCPDP_Reject_Codes.reject_code FROM NCPDP_Reject_Codes WITH (NOLOCK)",
         expected={"tables": [], "columns": []}),
    Case("unqualified_alias_columns", NCPDP_SQL,
         expected={"tables": [], "columns": [], "artifacts": []}),

    # Table names that must stay invalid.
    Case("unknown_table", "SELECT x FROM FakeTable WITH (NOLOCK)",
         expected={"tables": ["FakeTable WITH (NOLOCK)"], "columns": ["x"],
                   "artifacts": ["table FakeTable is not grounded by the DDL context"]}),
    Case("wrong_database", "SELECT claimid FROM HRX.dbo.claim WITH (NOLOCK)",
         expected={"tables": ["HRX.dbo.claim WITH (NOLOCK)"], "columns": ["claimid"]}),
    Case("ambiguous_short_name", "SELECT memid FROM member WITH (NOLOCK)",
         expected={"tables": ["member WITH (NOLOCK)"], "columns": ["memid"],
                   "artifacts": ["table member is not grounded by the DDL context"]}),

    # Column checks.
    Case("unknown_column", "SELECT rc.bogus FROM NCPDP_Reject_Codes rc WITH (NOLOCK)",
         expected={"tables": [], "columns": ["rc.bogus"]}),
    Case("ambiguous_bare_column",
         "SELECT claimid FROM claim c WITH (NOLOCK) "
         "JOIN claimpharm p WITH (NOLOCK) ON p.claimid = c.claimid",
         expected={"columns": ["claimid"]}),

    # Hint rules apply to unqualified tables too.
    Case("physical_without_nolock", "SELECT reject_code FROM NCPDP_Reject_Codes",
         expected={"artifacts": ["physical table NCPDP_Reject_Codes must use NOLOCK"]}),
    Case("inmemory_with_hint", "SELECT Ndc FROM DRUG WITH (NOLOCK)",
         expected={"tables": [], "artifacts": ["InMemory table DRUG must not use table hints"]}),
    Case("inmemory_without_hint", "SELECT Ndc FROM DRUG",
         expected={"tables": [], "columns": [], "artifacts": []}),

    # Multi-table rules apply to unqualified tables too.
    Case("reviewed_join",
         "SELECT c.claimid, p.ndckey FROM claim c WITH (NOLOCK) "
         "JOIN claimpharm p WITH (NOLOCK) ON p.claimid = c.claimid",
         expected={"tables": [], "columns": [], "artifacts": []}),
    Case("comma_join_without_on",
         "SELECT c.claimid FROM claim c WITH (NOLOCK), claimpharm p WITH (NOLOCK)",
         expected={"artifacts": [
             "JOIN to claimpharm AS p WITH (NOLOCK) has no resolvable ON relationship",
             "table claimpharm contributes no requested output or filter",
         ]}),

    # Parse failures.
    Case("multiple_statements", "SELECT 1 FROM claim; SELECT 2 FROM claim",
         expected={"tables": UNPARSEABLE_TABLES, "columns": UNPARSEABLE, "artifacts": UNPARSEABLE}),
    Case("not_sql", "SELEC FROM WHERE",
         expected={"tables": UNPARSEABLE_TABLES, "columns": UNPARSEABLE, "artifacts": UNPARSEABLE}),

    # Business-concept table checks with unqualified names.
    Case("ncpdp_master_unqualified", NCPDP_SQL, NCPDP_MEANING,
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("ncpdp_master_unqualified_extra_table",
         NCPDP_SQL.replace(
             "WHERE", "JOIN claim c WITH (NOLOCK) ON c.claimid = rc.reject_code WHERE"
         ),
         NCPDP_MEANING,
         expected={"concepts": [
             "submitted NCPDP reject validation re-queries transaction/history data: claim"
         ]}),
    Case("ncpdp_master_wrong_table",
         "SELECT c.claimid FROM claim c WITH (NOLOCK)", NCPDP_MEANING,
         expected={"fit": ("DRAFT_REQUIRES_REVIEW", [
             "submitted NCPDP reject validation is missing NCPDP_Reject_Codes",
             "submitted NCPDP reject validation re-queries transaction/history data: claim",
             "NCPDP reject master lookup does not return reject_code values",
             "NCPDP reject master lookup is not scoped to submitted reject codes",
             "NCPDP reject master lookup is missing its DOS effective window",
         ])}),

    # Stored production SQL with quoted placeholders and an indexed submitted occurrence.
    Case("edit_7046_production_query", EDIT_7046_SQL, EDIT_7046_MEANING,
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("edit_7046_selected_occurrence", EDIT_7046_SQL,
         EDIT_7046_MEANING.replace("For the current submitted", "For the selected submitted"),
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("quoted_placeholder_wrong_date", EDIT_7046_SQL.replace("DateOfService", "PaidDate"),
         EDIT_7046_MEANING,
         expected={"concepts": ["NCPDP reject master lookup is missing its DOS effective window"]}),
    Case("indexed_path_other_occurrence",
         EDIT_7046_SQL.replace("COBOtherPayments:$0", "COBOtherPayments:$2"),
         EDIT_7046_MEANING,
         expected={"concepts": ["NCPDP reject master lookup is not scoped to submitted reject codes"]}),

    # Row-selection wording: computed limits are not row selections; real selections still are.
    Case("edit_7146_oldest_allowed_cutoff", EDIT_7146_SQL, EDIT_7146_MEANING,
         expected={"selection": []}),
    Case("latest_permitted_fill_date_cutoff",
         "SELECT c.claimid FROM claim c WITH (NOLOCK) WHERE c.memid = {{MemberId}}",
         "Return the claim when the fill date is after the latest permitted fill date.",
         expected={"selection": []}),
    Case("oldest_claim_still_requires_top_one",
         "SELECT c.claimid FROM claim c WITH (NOLOCK) WHERE c.memid = {{MemberId}}",
         "Return the claim ID of the oldest paid claim for the member.",
         expected={"selection": ["business-defined scalar row selection must use TOP (1)"]}),
    Case("cutoff_and_real_selection_together",
         "SELECT c.claimid FROM claim c WITH (NOLOCK) WHERE c.memid = {{MemberId}}",
         "Return the earliest claim whose fill date is on or after the earliest allowed fill date.",
         expected={"selection": ["business-defined scalar row selection must use TOP (1)"]}),
    Case("most_recent_claim_still_requires_top_one",
         "SELECT c.claimid FROM claim c WITH (NOLOCK) WHERE c.memid = {{MemberId}}",
         "Return the most recent claim for the member.",
         expected={"selection": ["business-defined scalar row selection must use TOP (1)"]}),
    Case("edit_7214_allowed_oldest_script_age", DEA_DAYS_SQL, DEA_DAYS_TASK,
         expected={"selection": []}),
    Case("edit_7091_first_matching_is_any_match", PHARMACIST_OVERRIDE_SQL, PHARMACIST_OVERRIDE_TASK,
         expected={"selection": []}),
    Case("first_fill_still_requires_top_one",
         "SELECT c.claimid FROM claim c WITH (NOLOCK) WHERE c.memid = {{MemberId}}",
         "Return the claim ID of the first fill for the member's prescription.",
         expected={"selection": ["business-defined scalar row selection must use TOP (1)"]}),

    # DEA_Days_ names have one row effective for every date; other parameters still need a window.
    Case("edit_7146_runtime_dea_days_name", EDIT_7146_SQL, EDIT_7146_TASK,
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("edit_7214_dea_days_literal_name", DEA_DAYS_SQL, DEA_DAYS_PARAMETER_TASK,
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("runtime_name_without_dea_days_still_needs_window", EDIT_7146_SQL,
         EDIT_7146_TASK.replace("DEA_DAYS_", "MAX_DAYS_"),
         expected={"concepts": WINDOW_MISSING}),
    Case("other_parameter_still_needs_window",
         "select parameter_value from NDCParameters (nolock) where parameter_name = 'Default_MaxRefills'",
         DEA_DAYS_PARAMETER_TASK,
         expected={"concepts": WINDOW_MISSING}),
    Case("dea_days_with_other_parameter_still_needs_window",
         "select parameter_value from NDCParameters (nolock) "
         "where parameter_name = 'DEA_Days_2' or parameter_name = 'Default_MaxRefills'",
         DEA_DAYS_PARAMETER_TASK,
         expected={"concepts": WINDOW_MISSING}),
    Case("dea_days_joined_to_claim_still_needs_window",
         "select p.parameter_value from NDCParameters p (nolock) join claim c (nolock) "
         "on c.claimid = p.param_id where p.parameter_name = 'DEA_Days_2'",
         DEA_DAYS_PARAMETER_TASK,
         expected={"concepts": WINDOW_MISSING}),

    # Generic analyzer instruction is shape-neutral; explicit value requests still flag COUNT.
    Case("edit_7121_lockin_count", LOCKIN_COUNT_SQL, LOCKIN_COUNT_TASK,
         expected={"shape": [], "concepts": [], "fit": ("VALIDATED", [])}),
    Case("explicit_value_request_rejects_count", LOCKIN_COUNT_SQL,
         "Return the lock-in provider ID values for the current member.",
         expected={"shape": ["COUNT(*) output does not match requested values/identifiers/records"]}),

    # Provider scope: a returned provider set satisfies it only for value_set results.
    Case("edit_7121_lockin_provider_set", LOCKIN_PROVIDERS_SQL, LOCKIN_PROVIDERS_TASK,
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("provider_set_requires_value_set_shape", LOCKIN_PROVIDERS_SQL,
         LOCKIN_PROVIDERS_TASK.replace("value_set", "scalar"),
         expected={"concepts": PROVIDER_SCOPE_MISSING}),
    Case("value_set_without_provider_column",
         LOCKIN_PROVIDERS_SQL.replace("select provid", "select MemId"), LOCKIN_PROVIDERS_TASK,
         expected={"concepts": PROVIDER_SCOPE_MISSING}),

    # Provider scope: skipped only when the query reads nothing but the configuration table.
    Case("edit_7242_prescriber_type_list", PRESCRIBER_TYPES_SQL, PRESCRIBER_TYPES_TASK,
         expected={"concepts": [], "fit": ("VALIDATED", [])}),
    Case("configuration_join_still_requires_provider_scope",
         "select p.parameter_value from NDCParameters p (nolock) join claim c (nolock) "
         "on c.claimid = p.parameter_name where '{{DateOfService}}' between p.EffDate and p.EndDate",
         PRESCRIBER_TYPES_TASK,
         expected={"concepts": PROVIDER_SCOPE_MISSING}),

    # DrugOverrides exclusion with quoted placeholders; missing parts still fail.
    Case("edit_7121_drug_exclusion", EXCLUSION_SQL, EXCLUSION_TASK,
         expected={"concepts": [], "shape": [], "fit": ("VALIDATED", [])}),
    Case("exclusion_missing_hic3",
         EXCLUSION_SQL.replace(" or HIC3 = '{{ClaimRequest.DrugRequested.HIC3.Code}}'", ""),
         EXCLUSION_TASK,
         expected={"concepts": [
             "DrugOverrides lookup is missing matching-runtime alternatives: HIC3",
             "DrugOverrides exclusion lookup is missing current-drug alternatives: HIC3",
         ]}),
    Case("exclusion_missing_date_window",
         EXCLUSION_SQL.replace(" and '{{DateOfService}}' between effdate and termdate", ""),
         EXCLUSION_TASK,
         expected={"concepts": [
             "DrugOverrides exclusion lookup is missing its DateOfService EffDate/TermDate window"
         ]}),
    # Only the identifiers the meaning names are required; unnamed means all three.
    Case("edit_7104_rebate_exclusion_ndc_or_gcn", REBATE_EXCLUSION_SQL, REBATE_EXCLUSION_TASK,
         expected={"concepts": []}),
    Case("named_ndc_or_gcn_still_requires_gcn",
         REBATE_EXCLUSION_SQL.replace(
             " or GCN_SeqNo = '{{ClaimRequest.DrugRequested.GCNSeqNo.Code}}'", ""),
         REBATE_EXCLUSION_TASK,
         expected={"concepts": [
             "required business concept 'GCN' is absent from the SQL",
             "DrugOverrides exclusion lookup is missing current-drug alternatives: GCN_SeqNo"]}),
    Case("named_ndc_or_gcn_requires_or",
         REBATE_EXCLUSION_SQL.replace(") and [Type]", " and [Type]").replace(" or GCN", ") and GCN"),
         REBATE_EXCLUSION_TASK,
         expected={"concepts": [
             "DrugOverrides exclusion identifiers are not combined as NDC/GCN/HIC3 alternatives"]}),
    Case("unnamed_identifiers_require_all_three", REBATE_EXCLUSION_SQL,
         data_agent_task(generic_objective("RebateExcluded", "scalar"),
                         "No active DrugOverrides rebate exclusion exists for the current drug."),
         expected={"concepts": [
             "DrugOverrides exclusion lookup is missing current-drug alternatives: HIC3"]}),
]


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_sql_validators(case: Case):
    results = run_validators(case.sql, case.meaning)
    for name, expected in case.expected.items():
        assert results[name] == expected, f"{name}: {results[name]!r}"
