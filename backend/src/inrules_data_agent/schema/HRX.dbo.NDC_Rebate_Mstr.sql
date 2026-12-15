/* Derived from HRX_DED_combined.xlsx, metadata and data sheets, for schema grounding. */
CREATE TABLE [HRX].[dbo].[NDC_Rebate_Mstr]
(
    [NDCKey] char(11) NOT NULL, -- NDC identifier for the drug product
    [Source] char(1) NOT NULL,
    [Rebate] char(1) NOT NULL,
    [RebateDate] datetime NULL, -- Date when the event or update occurred
    [EffDate] datetime NOT NULL, -- Date and time the record becomes effective
    [EndDate] datetime NOT NULL, -- Date when the event or update occurred
    [GCN_SeqNo] char(6) NULL, -- Generic code number sequence for drug grouping
    [HICL_SeqNo] char(6) NULL,
    [CreateDate] datetime NULL, -- Date and time the record was created
    [CreatedBY] char(15) NULL,
    [ChangedDate] datetime NULL, -- Date and time the record was changed
    [ChangedBy] char(15) NULL, -- Identifier of the user who changed the record
    [Flag] char(1) NULL,
    PRIMARY KEY ([NDCKey], [EffDate], [EndDate])
);
