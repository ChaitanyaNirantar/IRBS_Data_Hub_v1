/* =====================================================================
   50_source_coverage_views.sql            IRBS Data Hub v1.4.0
   ---------------------------------------------------------------------
   Two read-only summary views for the Data quality tab section
   "Access tables not in the master database":

     irbs.vw_etl_source_table_coverage   one row per table in the most
         recently imported Access file (raw_ac.platform_batch), with how
         many of its rows the importer marked CANDIDATE / SKIP / HOLD /
         REJECT / ARCHIVE. Counts only - no row contents.
     irbs.vw_etl_source_mapping_counts   how many distinct Access rows of
         each source table are linked to master rows (source_record_map).

   Needs the import platform tables (raw_ac.platform_batch,
   raw_ac.platform_row, stg.platform_row), created by the importer's
   "install" phase. Safe to re-run. Changes no data.

   Run in SSMS on Illinois_River_Biological_Station.
   ===================================================================== */
SET NOCOUNT ON;
GO

IF OBJECT_ID(N'raw_ac.platform_batch') IS NULL OR OBJECT_ID(N'stg.platform_row') IS NULL
BEGIN
    RAISERROR(N'The import platform tables are not installed yet (run the importer''s install phase first). Nothing was created.', 16, 1);
    SET NOEXEC ON;
END
GO

CREATE OR ALTER VIEW irbs.vw_etl_source_table_coverage
AS
WITH latest AS (
    SELECT TOP (1) batch_id, source_name, created_at, created_by, source_manifest
    FROM raw_ac.platform_batch
    ORDER BY created_at DESC
),
agg AS (
    SELECT r.source_table,
           COUNT_BIG(*)                                                   AS source_rows,
           SUM(CASE WHEN s.disposition = 'CANDIDATE' THEN 1 ELSE 0 END)   AS candidate_rows,
           SUM(CASE WHEN s.disposition = 'SKIP'      THEN 1 ELSE 0 END)   AS skip_rows,
           SUM(CASE WHEN s.disposition = 'HOLD'      THEN 1 ELSE 0 END)   AS hold_rows,
           SUM(CASE WHEN s.disposition = 'REJECT'    THEN 1 ELSE 0 END)   AS reject_rows,
           SUM(CASE WHEN s.disposition = 'ARCHIVE'   THEN 1 ELSE 0 END)   AS archive_rows,
           SUM(CASE WHEN s.row_number IS NULL        THEN 1 ELSE 0 END)   AS unstaged_rows,
           MAX(CASE WHEN s.disposition IN ('HOLD', 'ARCHIVE', 'REJECT') THEN s.reason END) AS example_reason
    FROM latest l
    JOIN raw_ac.platform_row r
      ON r.batch_id = l.batch_id
    LEFT JOIN stg.platform_row s
      ON s.batch_id = r.batch_id AND s.source_table = r.source_table AND s.row_number = r.row_number
    GROUP BY r.source_table
)
SELECT l.batch_id,
       l.source_name,
       l.created_at                     AS batch_created_at,
       l.created_by                     AS batch_created_by,
       j.[key]                          AS source_table,      -- every table in the file, including empty ones
       ISNULL(a.source_rows, 0)         AS source_rows,
       ISNULL(a.candidate_rows, 0)      AS candidate_rows,
       ISNULL(a.skip_rows, 0)           AS skip_rows,
       ISNULL(a.hold_rows, 0)           AS hold_rows,
       ISNULL(a.reject_rows, 0)         AS reject_rows,
       ISNULL(a.archive_rows, 0)        AS archive_rows,
       ISNULL(a.unstaged_rows, 0)       AS unstaged_rows,
       a.example_reason
FROM latest l
CROSS APPLY OPENJSON(l.source_manifest) j
LEFT JOIN agg a ON a.source_table = j.[key];
GO

CREATE OR ALTER VIEW irbs.vw_etl_source_mapping_counts
AS
SELECT source_database,
       source_table,
       target_table,
       COUNT(DISTINCT source_record_id) AS mapped_source_rows,
       COUNT_BIG(*)                     AS map_rows
FROM irbs.source_record_map
GROUP BY source_database, source_table, target_table;
GO

SET NOEXEC OFF;
GO

/* ---------------------------------------------------------------------
   Permissions
   Give these views to whoever can see the Data quality tab, e.g.:

   GRANT SELECT ON irbs.vw_etl_source_table_coverage TO [irbs-posit];
   GRANT SELECT ON irbs.vw_etl_source_mapping_counts TO [irbs-posit];

   (or to the irbs_data_reader role once 49_roles_and_permissions.sql is in use)

   Readers do NOT need access to raw_ac / stg themselves as long as the
   irbs, raw_ac and stg schemas have the same owner (ownership chaining).
   If they have different owners, the tab shows "not available" for
   people without read access to those schemas; administrators still see it.
   --------------------------------------------------------------------- */
