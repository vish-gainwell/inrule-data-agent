"""Table-driven checks for the SQL validators shared by generation and fit assessment.

To try any SQL, append a ``Case`` to ``CASES``. Only the validators named in the
case are asserted; call ``run_validators`` directly to see every result.
"""
from dataclasses import dataclass, field

import pytest

from inrules_data_agent.fit_assessment import _validate_fit_sql
from inrules_data_agent.generator.generate import (
    _find_invalid_column_refs,
    _find_invalid_sql_artifacts,
    _find_invalid_table_refs,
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
UNPARSEABLE_TABLES = ["unparseable or multiple-statement T-SQL"]
UNPARSEABLE = ["unparseable T-SQL"]


def run_validators(sql: str, meaning: str = "", ddl: str = DDL) -> dict[str, object]:
    return {
        "tables": _find_invalid_table_refs(sql, ddl),
        "columns": _find_invalid_column_refs(sql, ddl),
        "artifacts": _find_invalid_sql_artifacts(sql, ddl, meaning),
        "concepts": _find_required_business_concept_artifacts(sql, meaning),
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
]


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_sql_validators(case: Case):
    results = run_validators(case.sql, case.meaning)
    for name, expected in case.expected.items():
        assert results[name] == expected, f"{name}: {results[name]!r}"
