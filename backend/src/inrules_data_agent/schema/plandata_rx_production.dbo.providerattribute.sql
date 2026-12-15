/* Derived from Plandata_Rx_Production_DED_combined.xlsx, Metadata and Data sheets.
   Extended attributes for providers. */
CREATE TABLE [plandata_rx_production].[dbo].[providerattribute]
(
    [provid] ident NOT NULL, -- Identifier for prov
    [attributeid] ident NOT NULL, -- Identifier for attribute
    [thevalue] varchar(60) NOT NULL, -- Value representing thevalue
    [effdate] smalldatetime NOT NULL,
    [termdate] smalldatetime NOT NULL,
    [createid] udtuserid NOT NULL, -- Identifier of the user who created the record
    [createdate] createdatetype NOT NULL, -- Date and time the record was created
    [updateid] udtuserid NOT NULL, -- Identifier of the user who last updated the record
    [lastupdate] lastupdatetype NOT NULL, -- Date and time of the last update
    PRIMARY KEY ([provid], [attributeid], [effdate])
);
