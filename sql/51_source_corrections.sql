/* =====================================================================
   51_source_corrections.sql               IRBS Data Hub v1.5.0
   ---------------------------------------------------------------------
   The corrections log behind the Data upload tab section
   "Changes and corrections".

   Every fix to an imported value is recorded here IN ACCESS TERMS:
   Access table + Access ID + Access column, the value before and after,
   who decided, when and why. That way:

     * a fix made in the master database is never lost: the next upload
       of the same Access row is compared with it, value by value;
     * a change that arrives in a newer Access file (the importer holds
       it as HISTORICAL_PAYLOAD_CHANGED) can be accepted or rejected, and
       the decision is remembered for later uploads;
     * an up-to-date Access-shaped copy can be rebuilt from the stored
       raw rows plus these corrections (a later step).

     irbs.source_correction               the log (append-only)
     irbs.vw_source_correction_current    the value each corrected column
                                          has now (latest fix or accepted
                                          Access change per column)

   Values are stored as text, normalised the way the importer compares
   rows (dates as yyyy-mm-dd hh:mm:ss, numbers without trailing zeros);
   the text <NULL> means the Access cell is empty. A SQL NULL means the
   value does not apply (e.g. incoming_value on a master fix).

   Safe to re-run. Changes no existing data.
   Run in SSMS on Illinois_River_Biological_Station.
   ===================================================================== */
SET NOCOUNT ON;
GO

IF SCHEMA_ID(N'irbs') IS NULL
BEGIN
    RAISERROR(N'Schema irbs does not exist. Run this in the IRBS database after the Harvest ETL tables exist. Nothing was created.', 16, 1);
    SET NOEXEC ON;
END
GO

IF OBJECT_ID(N'irbs.source_correction', N'U') IS NULL
BEGIN
    CREATE TABLE irbs.source_correction (
        source_correction_id  INT IDENTITY(1, 1) NOT NULL
            CONSTRAINT PK_source_correction PRIMARY KEY,
        source_database       NVARCHAR(150)  NOT NULL,          -- 'AC Master / Fish Collection'
        source_table          NVARCHAR(150)  NOT NULL,          -- Access table, e.g. 'Net Data'
        source_record_id      NVARCHAR(150)  NOT NULL,          -- Access ID column
        column_name           NVARCHAR(150)  NOT NULL,          -- Access column
        access_value          NVARCHAR(MAX)  NULL,              -- value in the last loaded Access row
        incoming_value        NVARCHAR(MAX)  NULL,              -- value in the newer upload that was decided on
        master_value          NVARCHAR(MAX)  NULL,              -- value of record after this decision
        origin                VARCHAR(20)    NOT NULL
            CONSTRAINT CK_source_correction_origin
            CHECK (origin IN ('MASTER_FIX', 'ACCESS_ACCEPTED', 'ACCESS_REJECTED')),
        batch_id              VARCHAR(64)    NULL,              -- upload the decision was about
        master_status         VARCHAR(20)    NOT NULL
            CONSTRAINT CK_source_correction_master_status
            CHECK (master_status IN ('APPLIED', 'MANUAL', 'UNCHANGED')),
        master_note           NVARCHAR(1000) NULL,              -- which master record changed, or what to do by hand
        reason                NVARCHAR(2000) NOT NULL,
        decided_by            NVARCHAR(150)  NOT NULL,          -- name typed in the app
        decided_login         NVARCHAR(128)  NOT NULL
            CONSTRAINT DF_source_correction_login DEFAULT (SUSER_SNAME()),
        decided_at            DATETIME2(0)   NOT NULL
            CONSTRAINT DF_source_correction_at DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT CK_source_correction_values CHECK (
            (origin = 'MASTER_FIX'      AND master_value IS NOT NULL) OR
            (origin = 'ACCESS_ACCEPTED' AND master_value IS NOT NULL AND incoming_value IS NOT NULL AND batch_id IS NOT NULL) OR
            (origin = 'ACCESS_REJECTED' AND incoming_value IS NOT NULL AND batch_id IS NOT NULL AND master_status = 'UNCHANGED')
        )
    );
    CREATE INDEX IX_source_correction_row
        ON irbs.source_correction (source_database, source_table, source_record_id, column_name, source_correction_id);
    PRINT 'Created irbs.source_correction.';
END
ELSE
    PRINT 'irbs.source_correction already exists; left unchanged.';
GO

/* The log is append-only: a decision is changed by recording a new one. */
CREATE OR ALTER TRIGGER irbs.tr_source_correction_append_only
ON irbs.source_correction
AFTER UPDATE, DELETE
AS
BEGIN
    SET NOCOUNT ON;
    RAISERROR(N'irbs.source_correction is append-only. Record a new correction instead of changing or deleting one.', 16, 1);
    ROLLBACK TRANSACTION;
END
GO

CREATE OR ALTER VIEW irbs.vw_source_correction_current
AS
SELECT source_database, source_table, source_record_id, column_name,
       access_value, master_value, origin, master_status, master_note,
       reason, decided_by, decided_login, decided_at, source_correction_id
FROM (
    SELECT c.*,
           ROW_NUMBER() OVER (PARTITION BY c.source_database, c.source_table, c.source_record_id, c.column_name
                              ORDER BY c.source_correction_id DESC) AS rn
    FROM irbs.source_correction c
    WHERE c.origin IN ('MASTER_FIX', 'ACCESS_ACCEPTED')
) x
WHERE x.rn = 1;
GO

/* ---------------------------------------------------------------------
   Permissions
   Only the database administrators (IRBS_ADMIN_LOGINS) write here, from
   the Data upload tab, with the same login they import with. That login
   needs INSERT on irbs.source_correction and UPDATE on the Harvest
   tables (it already has it if it can run the importer).

   Let readers see the log (e.g. for the Database guide later):

   GRANT SELECT ON irbs.vw_source_correction_current TO [irbs-posit];
   GRANT SELECT ON irbs.source_correction            TO [irbs-posit];
   --------------------------------------------------------------------- */

SET NOEXEC OFF;
GO
