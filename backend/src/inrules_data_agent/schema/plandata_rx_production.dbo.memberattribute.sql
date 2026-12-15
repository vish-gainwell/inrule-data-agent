/* Derived from Plandata_Rx_Production_DED_combined.xlsx, Metadata and Data sheets.
   Additional member characteristics and flags. */
CREATE TABLE [plandata_rx_production].[dbo].[memberattribute]
(
    [memid] ident NOT NULL, -- Identifier for mem
    [attributeid] ident NOT NULL, -- Identifier for attribute
    [thevalue] varchar(60) NOT NULL, -- Value representing thevalue
    [createid] udtuserid NOT NULL, -- Identifier of the user who created the record
    [createdate] createdatetype NOT NULL, -- Date and time the record was created
    [updateid] udtuserid NOT NULL, -- Identifier of the user who last updated the record
    [lastupdate] lastupdatetype NOT NULL, -- Date and time of the last update
    [effdate] smalldatetime NOT NULL,
    [termdate] smalldatetime NOT NULL,
    PRIMARY KEY ([memid], [attributeid], [thevalue], [effdate])
);
