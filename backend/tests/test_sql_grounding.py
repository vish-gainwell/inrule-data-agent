import pytest

from inrules_data_agent.sql_grounding import lookup_grounding_issue


@pytest.mark.parametrize("meaning", [
    "Check whether the drug is rebate eligible",
    "Is the NDC rebate-eligible?",
    "Determine rebate eligibility for the submitted ingredient",
])
def test_rebate_eligibility_needs_rebate_data(meaning):
    assert lookup_grounding_issue("SELECT p.provid FROM plandata_rx_production.dbo.provider p", meaning)
    assert lookup_grounding_issue(
        "SELECT r.Rebate FROM HRX.dbo.NDC_Rebate_Mstr r", meaning
    ) is None


@pytest.mark.parametrize("sql", [
    "SELECT CAST(0 AS int) AS Found FROM HRX.dbo.MemberExclusion",
    "SELECT 0 AS MatchCount, {{MemberId}} AS MemberId FROM HRX.dbo.MemberExclusion",
    "SELECT d.v FROM (SELECT CAST(NULL AS int) AS v FROM HRX.dbo.MemberExclusion) d",
    "WITH t AS (SELECT 0 AS v FROM HRX.dbo.MemberExclusion) SELECT v FROM t",
    "SELECT 0 AS Found WHERE EXISTS(SELECT 1 FROM HRX.dbo.MemberExclusion)",
    "SELECT CASE WHEN [Type] = 'Bypass' THEN 0 ELSE 0 END AS Found FROM HRX.dbo.MemberExclusion",
])
def test_lookup_result_must_read_the_source(sql):
    assert lookup_grounding_issue(sql, "Return the active member bypass entry")


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM HRX.dbo.MemberExclusion WHERE [Type] = 'Bypass'",
    "SELECT 1 AS Found FROM HRX.dbo.MemberExclusion WHERE [Type] = 'Bypass'",
    "SELECT CASE WHEN EXISTS(SELECT 1 FROM HRX.dbo.MemberExclusion WHERE [Type] = 'Bypass') THEN 1 ELSE 0 END",
    "WITH t AS (SELECT [Type] AS v FROM HRX.dbo.MemberExclusion) SELECT COALESCE(v, '') FROM t",
])
def test_lookup_result_can_read_values_or_test_row_existence(sql):
    assert lookup_grounding_issue(sql, "Return the active member bypass entry") is None


@pytest.mark.parametrize("sql", [
    "SELECT {{DateOfService}} AS MemberId",
    "SELECT CAST({{Provider.ProviderId}} AS varchar(15)) AS MemberId",
])
def test_runtime_member_identifier_cannot_be_supplied_by_unrelated_input(sql):
    assert lookup_grounding_issue(sql, "Return the resolved member identifier")


def test_runtime_member_identifier_accepts_equivalent_paths():
    assert lookup_grounding_issue(
        "SELECT {{ClaimRequest.Member.MemberID}} AS Id", "Return the resolved member identifier"
    ) is None


def test_configured_provider_value_checks_dos_on_each_configuration_alias():
    meaning = (
        "No active providerattribute record exists on the claim date of service "
        "where Category_Service equals the configured Category_Service_Rx value."
    )
    query = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.providerattribute a "
        "JOIN HRX.dbo.NDCParameters p ON a.thevalue = p.PARAMETER_VALUE "
        "JOIN HRX.dbo.NDCParameters q ON a.attributeid = q.PARAMETER_VALUE "
        "WHERE p.PARAMETER_NAME = 'Category_Service_Rx' AND q.PARAMETER_NAME = 'Category_Service' "
        "AND {{DateOfService}} BETWEEN a.effdate AND a.termdate "
        "AND p.EFFDATE <= {{DateOfService}} AND {{DateOfService}} <= COALESCE(p.ENDDATE, {{MaxDate}})"
    )
    assert "q" in lookup_grounding_issue(query, meaning)
    assert lookup_grounding_issue(
        query + " AND {{DateOfService}} BETWEEN q.EFFDATE AND q.ENDDATE", meaning
    ) is None

@pytest.mark.parametrize(("meaning", "sql"), [
    ("Returns the current system date", "SELECT CONVERT(date, GETDATE())"),
    (
        "Returns the original transaction claim ID based on the provided historical claim ID for the date of service and GCN sequence number.",
        "SELECT '{{:Historyclaimidbydateofserviceandgcnseqno}}'",
    ),
    (
        "Checks the rebate eligibility of a previous claim using its historical drug data",
        "SELECT Rebateable FROM plandata_rx_production.dbo.claimdetail",
    ),
    (
        "Check whether the drug has a rebate-type override",
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE [Type] LIKE '%Rebate%'",
    ),
])
def test_approved_ground_truth_controls(meaning, sql):
    assert lookup_grounding_issue(sql, meaning) is None


def test_server_date_does_not_satisfy_a_database_lookup():
    assert lookup_grounding_issue(
        "SELECT CONVERT(date, GETDATE())", "Find the member's historical claim date"
    )

@pytest.mark.parametrize("field", ["NDC.Dea", "GCNSeqNo.Code"])
def test_legacy_nested_drug_fields_are_from_the_drug_dataset(field):
    assert lookup_grounding_issue(
        f"SELECT {field} FROM DRUG WHERE NDC.Code = '{{{{:Ndckey}}}}'",
        "Retrieve a stored field for the supplied NDC",
    ) is None


def test_unknown_drug_column_qualifier_is_not_grounded():
    assert lookup_grounding_issue(
        "SELECT unrelated.Dea FROM DRUG WHERE NDC.Code = '{{:Ndckey}}'",
        "Retrieve a stored field for the supplied NDC",
    )

def test_member_attribute_validation_accepts_unaliased_single_table():
    from inrules_data_agent.generator.generate import _find_required_business_concept_artifacts

    query = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.memberattribute "
        "WHERE memid = {{MemberId}} AND attributeid = {{AttributeId}} "
        "AND {{DateOfService}} BETWEEN effdate AND termdate"
    )
    meaning = "Count active member attribute records for the resolved member on the date of service."
    assert _find_required_business_concept_artifacts(query, meaning) == []


def test_member_attribute_validation_accepts_effective_windows_in_join_predicates():
    from inrules_data_agent.generator.generate import _find_required_business_concept_artifacts

    query = (
        "SELECT COUNT(*) FROM plandata_rx_production.dbo.memberattribute ma "
        "JOIN HRX.dbo.NDCParameters pac ON ma.attributeid = pac.PARAMETER_VALUE "
        "AND pac.PARAMETER_NAME = 'Limited' AND pac.EFFDATE <= {{DateOfService}} "
        "AND {{DateOfService}} <= COALESCE(pac.ENDDATE, {{MaxDate}}) "
        "JOIN HRX.dbo.NDCParameters pav ON ma.thevalue = pav.PARAMETER_VALUE "
        "AND pav.PARAMETER_NAME = 'Narcotic' "
        "AND {{DateOfService}} BETWEEN pav.EFFDATE AND pav.ENDDATE "
        "WHERE ma.memid = {{MemberId}} AND {{DateOfService}} BETWEEN ma.effdate AND ma.termdate"
    )
    meaning = "Count active member attribute records for the configured attribute ID and value on the date of service."
    assert _find_required_business_concept_artifacts(query, meaning) == []

def test_real_column_cannot_disguise_a_fixed_requested_count():
    sql = "SELECT 0 AS MatchCount, m.Memid FROM HRX.dbo.MemberExclusion m"
    assert lookup_grounding_issue(sql, "Count active member bypass entries for the current member")


def test_literal_metadata_can_accompany_a_real_count():
    sql = "SELECT COUNT(*) AS MatchCount, 'Member bypass' AS Description FROM HRX.dbo.MemberExclusion"
    assert lookup_grounding_issue(sql, "Count active member bypass entries for the current member") is None

@pytest.mark.parametrize("meaning", [
    "Is this product rebateable?",
    "Check whether the ingredient qualifies under a manufacturer rebate agreement",
    "Look up the CMS rebate indicator",
    "Is the drug covered by a CMS rebate program?",
    "Get the rebate status for this product",
])
def test_rebate_concept_requires_the_maintenance_source(meaning):
    assert lookup_grounding_issue("SELECT p.provid FROM plandata_rx_production.dbo.provider p", meaning)


@pytest.mark.parametrize(("sql", "meaning"), [
    ("SELECT {{Provider.Id}}", "Get the resolved member identifier"),
    ("SELECT {{MemberId}}", "Return the current claim NDC"),
    ("SELECT {{DateOfService}}", "Current claim NDC"),
    ("SELECT {{ClaimTransaction.Ndc}}", "Return the claim date of service"),
    ("SELECT {{Member.Id}}", "Return the billing provider ID"),
    ("SELECT {{DateOfService}} AS MemberId, {{MemberId}} AS Other", "Return the resolved member ID"),
])
def test_runtime_projections_reject_incompatible_entity_or_type(sql, meaning):
    assert lookup_grounding_issue(sql, meaning)


@pytest.mark.parametrize(("sql", "meaning"), [
    ("SELECT {{ClaimRequest.Member.Id}}", "Return the resolved member ID"),
    ("SELECT {{ClaimTransaction.DrugRequested.NDC.Code}}", "Return the current claim NDC"),
    ("SELECT {{ClaimRequest.Dates.DateOfService}}", "Return the claim date of service"),
    ("SELECT {{BillingProvider.Id}}", "Return the billing provider ID"),
    ("SELECT {{Id}}", "Return the resolved member ID"),
    ("SELECT {{OtherId}}", "Return the resolved member ID"),
    ("SELECT {{PrescriberIdQualifier}}", "Confirm the submitted Prescriber ID Qualifier indicates NPI."),
    ("SELECT {{MemberId}}", "Return the member ID using the current date of service"),
])
def test_runtime_projections_keep_compatible_or_untyped_values(sql, meaning):
    assert lookup_grounding_issue(sql, meaning) is None

@pytest.mark.parametrize(("sql", "meaning"), [
    (
        "SELECT 0 AS Bypass, m.Memid FROM HRX.dbo.MemberExclusion m WHERE m.Type = 'Bypass'",
        "Check for an active member bypass entry",
    ),
    (
        "SELECT 0 AS IsExcluded, m.Memid FROM HRX.dbo.MemberExclusion m",
        "Determine whether the member is excluded via member exclusion",
    ),
    (
        "SELECT {{Found}} AS Found, m.Memid FROM HRX.dbo.MemberExclusion m",
        "Check for an active member bypass entry",
    ),
])
def test_projection_check_matches_requested_fact_in_a_mixed_result(sql, meaning):
    assert lookup_grounding_issue(sql, meaning)


def test_fixed_label_can_accompany_the_requested_bypass_fact():
    sql = (
        "SELECT COUNT(*) AS BypassCount, 'Bypass' AS Type "
        "FROM HRX.dbo.MemberExclusion WHERE [Type] = 'Bypass'"
    )
    assert lookup_grounding_issue(sql, "Check for an active member bypass entry") is None


def test_requested_output_contract_checks_nonstandard_result_name():
    sql = "SELECT 0 AS Response, Memid FROM HRX.dbo.MemberExclusion"
    assert lookup_grounding_issue(sql, "Check for a member bypass entry", ["Response"])

@pytest.mark.parametrize(("alias", "meaning", "fields"), [
    ("MatchCount", "Count member bypass entries.", None),
    ("Response", "Check member bypass entries. Required result shape: count.", ["Response"]),
])
def test_filtered_row_indicator_cannot_be_a_requested_count(alias, meaning, fields):
    sql = f"SELECT 1 AS {alias} FROM HRX.dbo.MemberExclusion WHERE [Type] = 'Bypass'"
    assert lookup_grounding_issue(sql, meaning, fields)


def test_positive_existence_marker_can_accompany_real_values():
    sql = (
        "SELECT 1 AS RecordFound, m.Memid FROM HRX.dbo.MemberExclusion m "
        "WHERE m.[Type] = 'Bypass'"
    )
    assert lookup_grounding_issue(sql, "Check for an active member bypass entry") is None

@pytest.mark.parametrize(("sql", "meaning", "accepted"), [
    (
        "SELECT m.DeathDate FROM InMemory.dbo.MEMBER m WHERE m.MemberId = {{MemberId}}",
        "The current transaction is an E1 eligibility transaction.",
        False,
    ),
    (
        "SELECT {{TransactionType}} AS TransactionType",
        "The current transaction is an E1 eligibility transaction.",
        True,
    ),
    (
        "SELECT d.DESI FROM HRX.dbo.NDC_Desi_Mstr d WHERE d.NDCKey = {{ClaimTransaction.Ndc}}",
        "No NDC_Desi_Mstr record exists for the current secondary ingredient NDC.",
        False,
    ),
    (
        "SELECT {{IngredientNdc}}, d.DESI FROM HRX.dbo.NDC_Desi_Mstr d WHERE d.NDCKey = {{ClaimTransaction.Ndc}}",
        "Check the DESI value for the current secondary ingredient.",
        False,
    ),
    (
        "SELECT d.DESI FROM HRX.dbo.NDC_Desi_Mstr d WHERE d.NDCKey = {{IngredientNdc}}",
        "For the effective NDC_Desi_Mstr record selected by the current secondary ingredient NDC, the DESI value is 5 or 6.",
        True,
    ),
    (
        "SELECT d.DESI FROM HRX.dbo.NDC_Desi_Mstr d WHERE d.NDCKey = {{ClaimTransaction.Ndc}}",
        "Return DESI for the claim NDC before looking at secondary ingredients.",
        True,
    ),
    (
        "SELECT reject_code FROM HRX.dbo.NCPDP_Reject_Codes WHERE reject_code IN ([[SubmittedOtherPayerRejectCodes]])",
        "For the current COB Other Payer Reject Code occurrence, validate the submitted Other Payer Reject Code 472-6E.",
        False,
    ),
    (
        "SELECT reject_code FROM HRX.dbo.NCPDP_Reject_Codes WHERE reject_code = {{HrxTransaction.ClaimDetail.COBOtherPaymentsSeg.COBOtherPayments:$0.OtherPayerRejectCds:$1.otherPayerRejectCd_472_6E}}",
        "For the current COB Other Payer Reject Code occurrence, validate the submitted Other Payer Reject Code 472-6E.",
        True,
    ),
    (
        "SELECT reject_code FROM HRX.dbo.NCPDP_Reject_Codes WHERE reject_code IN ([[SubmittedOtherPayerRejectCodes]])",
        "Retrieve active reject codes for all submitted other payer reject codes.",
        True,
    ),
    (
        "SELECT pe.NPI FROM HRX.dbo.prescribrExclusion pe WHERE pe.NPI = {{ProviderId}}",
        "The claim prescriber's NPI is found on the Prescriber Exclusion List.",
        False,
    ),
    (
        "SELECT pe.NPI FROM HRX.dbo.prescribrExclusion pe WHERE pe.NPI = {{HrxTransaction.ClaimDetail.PrescriberSeg.prescriberID_411_DB}}",
        "The claim prescriber's NPI is found on the Prescriber Exclusion List.",
        True,
    ),
    (
        "SELECT p.ID FROM InMemory.dbo.PROVIDER p WHERE p.NPI = {{BillingProvider.NPI}}",
        "The incoming claim prescriber NPI resolves to an internal provider ID (ProvID).",
        False,
    ),
    (
        "SELECT p.ID FROM InMemory.dbo.PROVIDER p WHERE p.NPI = {{PrescriberNpi}}",
        "The incoming claim prescriber NPI resolves to an internal provider ID (ProvID).",
        True,
    ),
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type = '4321_OBRA__Drugs'",
        "The incoming claim drug is found in the configured 4321_OBRA_Drugs list for OBRA drugs requiring PA.",
        False,
    ),
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type = '4321_OBRA_Drugs'",
        "The incoming claim drug is found in the configured 4321_OBRA_Drugs list for OBRA drugs requiring PA.",
        True,
    ),
    (
        "SELECT CAST(NULLIF(r.Rebate, r.Rebate) AS INT) FROM HRX.dbo.NDC_Rebate_Mstr r",
        "Return the rebate indicator for the current NDC",
        False,
    ),
    (
        "SELECT COALESCE(r.Rebate, r.Rebate) FROM HRX.dbo.NDC_Rebate_Mstr r",
        "Return the rebate indicator for the current NDC",
        True,
    ),
])
def test_query_uses_the_current_steps_fact_and_runtime_input(sql, meaning, accepted):
    assert (lookup_grounding_issue(sql, meaning) is None) == accepted

@pytest.mark.parametrize("meaning", [
    "The current transaction is an E1 eligibility transaction and the member has a date of death.",
    "The current transaction is an E1 eligibility transaction. Return the member date of death.",
    "Submitted transaction code is B1 Billing, and the provider is active on DOS.",
    "ATOMIC DATA RETRIEVAL OBJECTIVE:\nGet the member date of death.\n\n"
    "CURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\n"
    "The current transaction is an E1 eligibility transaction. Check the member date of death.",
])
def test_transaction_condition_does_not_replace_a_combined_lookup(meaning):
    from inrules_data_agent.generator.generate import _grounded_business_pattern_candidate

    ddl = "CREATE TABLE InMemory.dbo.MEMBER (MemberId VARCHAR(20), DeathDate DATE);"
    sql = "SELECT m.DeathDate FROM InMemory.dbo.MEMBER m WHERE m.MemberId = {{MemberId}}"
    assert _grounded_business_pattern_candidate(meaning, ddl) is None
    assert lookup_grounding_issue(sql, meaning) is None


@pytest.mark.parametrize("meaning", [
    "The current transaction is an E1 eligibility transaction.",
    "Submitted transaction code is B1 Billing.",
    "Check whether the current transaction is an E1 eligibility transaction? Required result shape: scalar.",
    "ATOMIC DATA RETRIEVAL OBJECTIVE:\nReturn the transaction code. Required result shape: scalar.\n\n"
    "CURRENT BUSINESS FACT CONSTRAINTS AND REQUESTED OUTPUT:\n"
    "The current transaction is an E1 eligibility transaction.",
])
def test_standalone_transaction_condition_uses_the_submitted_code(meaning):
    from inrules_data_agent.generator.generate import _grounded_business_pattern_candidate

    sql = _grounded_business_pattern_candidate(meaning, "")
    assert sql == "SELECT {{HRXRequest.TransactionHdr.transactionCd_103_A3}} AS TransactionType"
    assert lookup_grounding_issue(sql, meaning) is None
    assert lookup_grounding_issue("SELECT m.DeathDate FROM InMemory.dbo.MEMBER m", meaning)

@pytest.mark.parametrize(("sql", "meaning", "accepted"), [
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type IN ('4321_OBRA_Drugs', 'OTHER')",
        "Check the configured 4321_OBRA_Drugs list.",
        False,
    ),
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type = '4321_OBRA_Drugs' OR Type = 'OTHER'",
        "Check the configured 4321_OBRA_Drugs list.",
        False,
    ),
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type = '4321_OBRA_Drugs' OR NDCKey = {{Ndc}}",
        "Check the configured 4321_OBRA_Drugs list.",
        False,
    ),
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type IN ('4321_OBRA_Drugs') AND (NDCKey = {{Ndc}} OR GCN_SeqNo = {{GcnSeqNo}})",
        "Check the configured 4321_OBRA_Drugs list.",
        True,
    ),
    (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type <> '4321_OBRA_Drugs'",
        "Check the configured 4321_OBRA_Drugs list.",
        False,
    ),
    (
        "SELECT p.NPI FROM HRX.dbo.prescriberAllowed p WHERE p.NPI = {{PrescriberNpiQualifier}}",
        "Check that the prescribing provider NPI is allowed.",
        False,
    ),
    (
        "SELECT p.NPI FROM HRX.dbo.prescriberAllowed p WHERE p.NPI = {{PharmacyPrescriberNpiOverride}}",
        "Check that the prescribing provider NPI is allowed.",
        False,
    ),
    (
        "SELECT p.NPI FROM HRX.dbo.prescriberAllowed p WHERE p.NPI = {{Prescriber.NPI}}",
        "Check that the prescribing provider NPI is allowed.",
        True,
    ),
    (
        "SELECT p.DESI FROM HRX.dbo.DrugFacts p WHERE p.NDC = {{ClaimTransaction.Ndc}}",
        "Check whether the secondary NDC is DESI.",
        False,
    ),
    (
        "SELECT p.DESI FROM HRX.dbo.DrugFacts p WHERE p.NDC = {{ClaimTransaction.Ndc}}",
        "Return this compound ingredient's NDC classification.",
        False,
    ),
    (
        "SELECT p.DESI FROM HRX.dbo.DrugFacts p WHERE p.NDC = {{IngredientNdc}}",
        "Check whether the secondary NDC is DESI.",
        True,
    ),
    (
        "SELECT reject_code FROM HRX.dbo.NCPDP_Reject_Codes WHERE reject_code IN ([[SubmittedOtherPayerRejectCodes]])",
        "Validate the current other payer's reject code.",
        False,
    ),
    (
        "SELECT r.Rebate FROM HRX.dbo.NDC_Rebate_Mstr r WHERE r.NDCKey = {{Ndc}}",
        "Return the rebate indicator for the current NDC",
        True,
    ),
    (
        "SELECT CAST(NULLIF(r.Rebate, Rebate) AS INT) FROM HRX.dbo.NDC_Rebate_Mstr r",
        "Return the rebate indicator for the current NDC",
        False,
    ),
])
def test_query_scope_paraphrases_and_predicates(sql, meaning, accepted):
    assert (lookup_grounding_issue(sql, meaning) is None) == accepted

def test_generic_override_scope_uses_the_single_configured_type():
    meaning = "Check whether the current drug is on the configured drug override list."
    context = "This step uses override type 4321_OBRA_Drugs."
    assert lookup_grounding_issue(
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type = 'OTHER'", meaning,
        supporting_context=context,
    )
    assert lookup_grounding_issue(
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE Type = '4321_OBRA_Drugs'", meaning,
        supporting_context=context,
    ) is None

def test_current_ingredient_accepts_ground_truth_current_iteration_path():
    sql = (
        "SELECT OverrideID FROM HRX.dbo.DrugOverrides WHERE (NDCKey = "
        "{{HrxTransaction.ClaimDetail.CompoundSeg.CompoundIngredients:$"
        ".compoundProductID_489_TE}} OR GCN_SeqNo = {{CompoundNdcGcnSeqNo}})"
    )
    assert lookup_grounding_issue(sql, "Find drug overrides for the primary ingredient NDC or GCNSeqNo.") is None

@pytest.mark.parametrize(("ndc", "gcn", "hic3", "accepted"), [
    ("IngredientNdc", "ClaimRequest.DrugRequested.GCNSeqNo.Code", "ClaimRequest.DrugRequested.HIC3.Code", False),
    ("IngredientNdc", "CompoundNdcGcnSeqNo", "ClaimRequest.DrugRequested.HIC3.Code", False),
    ("IngredientNdc", "ClaimRequest.DrugsRequested:$.HIC3.Code", "ClaimRequest.DrugsRequested:$.GCNSeqNo.Code", False),
    ("ClaimRequest.DrugsRequested:$.NDC.Code", "ClaimRequest.DrugsRequested:$.GCNSeqNo.Code", "ClaimRequest.DrugsRequested:$.HIC3.Code", True),
    ("IngredientNdc", "CompoundNdcGcnSeqNo", "ClaimRequest.DrugsRequested:$1.HIC3.Code", True),
])
def test_ingredient_override_alternatives_use_the_current_ingredient(ndc, gcn, hic3, accepted):
    sql = (
        "SELECT COUNT(*) FROM HRX.dbo.DrugOverrides WHERE ("
        f"NDCKey = {{{{{ndc}}}}} OR GCN_SeqNo = {{{{{gcn}}}}} OR HIC3 = {{{{{hic3}}}}}) "
        "AND Type LIKE '%Rebate%' AND Type NOT LIKE '%NonCompound%'"
    )
    meaning = (
        "No qualifying active DrugOverrides rebate override exists for the current secondary "
        "compound ingredient by NDC, GCNSeqNo, or HIC3."
    )
    assert (lookup_grounding_issue(sql, meaning) is None) == accepted
