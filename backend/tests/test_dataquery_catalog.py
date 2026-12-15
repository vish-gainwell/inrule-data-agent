from unittest.mock import patch

from inrules_data_agent.retrieval.querytext_shadow import (
    DataQueryAssignmentExample,
    StoredQueryText,
    find_reuse_match,
    load_querytext_rows,
    load_reuse_corpus,
)


def _corpus():
    query = StoredQueryText(
        101,
        "NDCParams_ValueByName",
        1,
        "select {{:output}} from ndcparameters (nolock) "
        "where parameter_name = '{{:ParamName}}'",
    )
    assignment = DataQueryAssignmentExample(
        200,
        "Edit 7200",
        "ParamName=7200_LookBack_Days",
        "PARAMETER_VALUE",
        1,
        True,
        True,
    )
    return {101: (query, (assignment,))}


def test_load_reuse_corpus_from_claimengine():
    with patch(
        "inrules_data_agent.retrieval.querytext_shadow._load_reuse_corpus_from_claimengine",
        return_value=_corpus(),
    ) as live_loader:
        corpus = load_reuse_corpus("IL")

    live_loader.assert_called_once_with("IL")
    query, assignments = corpus[101]
    assert query.name == "NDCParams_ValueByName"
    assert assignments == _corpus()[101][1]

    generated = (
        "SELECT PARAMETER_VALUE FROM HRX.dbo.NDCParameters WITH (NOLOCK) "
        "WHERE PARAMETER_NAME = 'Medicare_Age_Years'"
    )
    match = find_reuse_match(generated, corpus)
    assert match is not None
    assert match.proposed_query_params == {"ParamName": "Medicare_Age_Years", ":output": "PARAMETER_VALUE"}


def test_load_querytext_rows_from_claimengine():
    with patch(
        "inrules_data_agent.retrieval.querytext_shadow._load_querytext_rows_from_claimengine",
        return_value=(_corpus()[101][0],),
    ) as live_loader:
        rows = load_querytext_rows("IL")

    live_loader.assert_called_once_with("IL")
    assert rows == (_corpus()[101][0],)
