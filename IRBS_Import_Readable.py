"""IRBS Harvest importer — readable, single-file edition.

Run: python IRBS_Import_Readable.py
Dependencies: pip install pandas sqlalchemy pyodbc python-dotenv

All cleaning, routing, loaders, SQL, review, retry and console code is defined
directly below. No encoded code bundle or temporary module extraction is used.
Temporary copying of the Access database remains a source-file safety measure.

This is a direct-code conversion of the verified importer. It does not authorize
production writes: each write phase still requires explicit operator approval.
Existing SQL Server batch/phase checkpoints are preserved. Existing completed
phases are skipped. New previews are required because this script's hash differs.
Binary values in raw records retain their existing Base64 serialization format;
that is data compatibility, not encoded Python code.
"""

from __future__ import annotations

from urllib.parse import quote_plus
import pyodbc
from sqlalchemy import create_engine
from sqlalchemy import text
from sqlalchemy.engine import Engine
from datetime import date
from datetime import datetime
from datetime import time
import json
from typing import Any
from typing import Optional
import pandas as pd
from sqlalchemy.engine import Connection
from contextlib import contextmanager
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
import os
from datetime import timedelta
import math
import re
from datetime import timezone
import hashlib
from sqlalchemy import inspect
from collections import Counter
from decimal import Decimal
from decimal import InvalidOperation
from collections import defaultdict
import base64
import shutil
import tempfile
import sys
from importlib.metadata import version
import getpass

try:
    import tkinter as tk
    from tkinter import simpledialog
except ImportError:
    tk = None
    simpledialog = None


# Configuration / type: harvest_etl.loaders
audit_SOURCE_DATABASE = "AC Master / Fish Collection"


# Configuration / type: legacy.fish_weight
fish_weight_WEIGHT_GROUPS = [
    ("BHCP", "BHCP_Weight_kg", "BHCP_Weight_g", "species_total"),
    ("SVCP", "SVCP_Weight_kg", "SVCP_Weight_g", "species_total"),
    ("GSCP", "GSCP_Weight_kg", "GSCP_Weight_g", "species_total"),
    ("Hybrid", "Hybrid_Weight_kg", "Hybrid_Weight_g", "hybrid_total"),
    ("Unsorted", "Unsorted_spp_Weight_kg", "Unsorted_spp_Weight_g", "unsorted_total"),
    ("Total", "Total_Weight_kg", "Total_Weight_g", "event_total"),
]


# Configuration / type: legacy.jaw
jaw_SOURCE_DATABASE = "AC Master / Fish Collection"


# Configuration / type: legacy.jaw
jaw_SOURCE_TABLE = "Jaw Tags"


# Configuration / type: legacy.jaw
jaw_PHASE = "JAW_TAGS_PLATFORM"


# Configuration / type: legacy.recapture_profile
recapture_lookup_SOURCE_DATABASE = "AC Master / Fish Collection"


# Configuration / type: legacy.recaptured
recaptured_DB = "AC Master / Fish Collection"


# Configuration / type: legacy.recaptured
recaptured_SOURCE = "Recaptured Fish"


# Configuration / type: legacy.seacarp
seacarp_incremental_DB = "AC Master / Fish Collection"


# Configuration / type: legacy.seacarp
seacarp_incremental_SRC = "SeaCarp Updated 2020_09_24"


# Configuration / type: legacy.seacarp
seacarp_incremental_SNAP = "platform_row"


# Configuration / type: legacy.seacarp_full
seacarp_original_SOURCE_DATABASE = "AC Master / Fish Collection"


# Configuration / type: legacy.seacarp_full
seacarp_original_SOURCE_TABLE = "SeaCarp Updated 2020_09_24"


# Configuration / type: legacy.seacarp_full
seacarp_original_PHASE = "SEACARP_UPDATED_M4C"


# Configuration / type: legacy.site_net
site_net_HELPER_COLUMNS = {
    "_sid",
    "_payload_signature",
    "__snapshot_label",
    "__source_database",
    "__source_table",
    "__source_file_name",
    "__source_file_sha256",
    "__staged_at_utc",
    "__loaded_at_utc",
    "__source_row_number",
    "__source_row_hash",
    "__source_business_key",
    "__source_payload_hash",
    "__source_row_key",
}


# Configuration / type: rules
@dataclass(frozen=True)
class routing_Rule:
    logical: str
    baseline: str
    target: str
    adapter: str | None


# Configuration / type: rules
routing_RULES = {
    "Site Data": routing_Rule("Site Data", "snapshot_2024_site_data", "harvest_event", "site"),
    "Net Data": routing_Rule("Net Data", "snapshot_2024_net_data", "harvest_net_set", "net"),
    "Fish Count": routing_Rule(
        "Fish Count", "snapshot_2024_fish_count", "harvest_catch_summary", "fish"
    ),
    "Weight Data": routing_Rule(
        "Weight Data", "snapshot_2024_weight_data", "harvest_weight_record", "weight"
    ),
    "Bycatch Data": routing_Rule(
        "Bycatch Data", "snapshot_2024_bycatch_data", "harvest_individual_observation", "bycatch"
    ),
    "Acoustic Tags (OLD)": routing_Rule(
        "Acoustic Tags",
        "snapshot_2024_acoustic_tags_old",
        "harvest_individual_observation",
        "acoustic",
    ),
    "Jaw_Tag_Recaptures (OLD)": routing_Rule(
        "Jaw_Tag_Recaptures",
        "snapshot_2024_jaw_tag_recaptures_old",
        "harvest_tag_encounter",
        "recaptures",
    ),
    "Acoustic Tagging Info": routing_Rule(
        "Tagging Info",
        "snapshot_2024_acoustic_tagging_info",
        "harvest_translocation_summary",
        "tagging",
    ),
    "Jaw Tags": routing_Rule("Jaw Tags", "jaw_tags", "harvest_individual_observation", "jaw"),
    "Jaw Tagging Info": routing_Rule(
        "Jaw Tags", "snapshot_2024_jaw_tagging_info", "harvest_individual_observation", "jaw"
    ),
    "Recaptured Fish": routing_Rule(
        "Recaptured Fish", "snapshot_2024_recaptured_fish", "harvest_tag_encounter", "recaptured"
    ),
    "SeaCarp Updated 2020_09_24": routing_Rule(
        "SeaCarp Updated 2020_09_24",
        "snapshot_2024_seacarp_updated_2020_09_24",
        "harvest_individual_observation",
        "seacarp",
    ),
}


# Configuration / type: rules
routing_ARCHIVE = {"SeaCarp (OLD)", "VR100 Data", "Leading Edge Fish Demographics"}


# Configuration / type: rules
routing_ORDER = [
    "Site Data",
    "Net Data",
    "Fish Count",
    "Weight Data",
    "Bycatch Data",
    "Jaw Tags",
    "Jaw Tagging Info",
    "Acoustic Tags (OLD)",
    "Jaw_Tag_Recaptures (OLD)",
    "Acoustic Tagging Info",
    "Recaptured Fish",
    "SeaCarp Updated 2020_09_24",
]


# Configuration / type: migration
INSTALL_SQL = """-- Additive platform tables. Apply only through the explicit install approval.
CREATE TABLE raw_ac.platform_batch (
 batch_id varchar(64) NOT NULL PRIMARY KEY,
 source_name nvarchar(260) NOT NULL,
 created_at datetime2 NOT NULL DEFAULT SYSUTCDATETIME(),
 created_by nvarchar(128) NOT NULL,
 source_manifest nvarchar(max) NOT NULL
);
CREATE TABLE raw_ac.platform_row (
 batch_id varchar(64) NOT NULL REFERENCES raw_ac.platform_batch(batch_id),
 source_table nvarchar(150) NOT NULL,
 row_number int NOT NULL,
 payload nvarchar(max) NOT NULL,
 PRIMARY KEY(batch_id, source_table, row_number)
);
CREATE TABLE stg.platform_row (
 batch_id varchar(64) NOT NULL,
 source_table nvarchar(150) NOT NULL,
 row_number int NOT NULL,
 source_id nvarchar(150) NULL,
 disposition varchar(40) NOT NULL,
 reason nvarchar(1000) NOT NULL,
 payload_hash varchar(64) NOT NULL,
 staged_payload nvarchar(max) NOT NULL,
 PRIMARY KEY(batch_id, source_table, row_number),
 FOREIGN KEY(batch_id,source_table,row_number)
 REFERENCES raw_ac.platform_row(batch_id,source_table,row_number)
);
CREATE TABLE irbs.platform_phase (
 batch_id varchar(64) NOT NULL,
 phase nvarchar(180) NOT NULL,
 plan_hash varchar(64) NOT NULL,
 approved_by nvarchar(128) NOT NULL,
 completed_at datetime2 NOT NULL DEFAULT SYSUTCDATETIME(),
 report nvarchar(max) NOT NULL,
 PRIMARY KEY(batch_id, phase)
);
"""


# ============================================================================
# Data cleaning, dates, units and source identity
# ============================================================================


def clean_is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except Exception:
        return False


def clean_clean_str(value: Any) -> Optional[str]:
    if clean_is_missing(value):
        return None
    text = str(value).strip()
    return text or None


def clean_source_id_str(value: Any) -> Optional[str]:
    """
    Preserve Access IDs as stable text without turning 55 into '55.0'.
    """
    if clean_is_missing(value):
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    if re.fullmatch("-?\\d+\\.0", text):
        return text[:-2]
    return text or None


def clean_source_id_sort_key(value: Any) -> tuple[int, Any]:
    """
    Deterministically choose a canonical source ID.

    Numeric IDs sort numerically first; nonnumeric IDs sort lexically.
    """
    text = clean_source_id_str(value)
    if text is None:
        return (2, "")
    try:
        return (0, int(text))
    except ValueError:
        return (1, text)


def clean_to_number(value: Any) -> Optional[float]:
    if clean_is_missing(value):
        return None
    if isinstance(value, (int, float)) and (not isinstance(value, bool)):
        number = float(value)
        return None if math.isnan(number) else number
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def clean_to_int(value: Any) -> Optional[int]:
    number = clean_to_number(value)
    return int(number) if number is not None else None


def clean_to_bool(value: Any) -> Optional[bool]:
    """
    Convert common Access boolean representations.
    Access YES is often -1.
    """
    if clean_is_missing(value):
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (-1, 1):
            return True
        if value == 0:
            return False
    text = str(value).strip().lower()
    if text in {"y", "yes", "true", "t", "1", "-1", "checked"}:
        return True
    if text in {"n", "no", "false", "f", "0", "unchecked"}:
        return False
    return None


def clean_normalize_date(value: Any) -> Optional[date]:
    if clean_is_missing(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.date()


def clean_normalize_time(value: Any) -> Optional[time]:
    if clean_is_missing(value):
        return None
    if isinstance(value, datetime):
        return value.time().replace(tzinfo=None)
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if isinstance(value, (int, float)) and 0 <= float(value) < 1:
        seconds = round(float(value) * 86400)
        return (datetime.min + timedelta(seconds=seconds)).time()
    parsed = pd.to_datetime(str(value), errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.to_pydatetime().time().replace(tzinfo=None)


def clean_combine_date_time(
    date_value: Any, time_value: Any
) -> tuple[Optional[datetime], str, str]:
    """
    Combine Site Data.Date + Site Data.Time.

    If time is missing, midnight is only a technical placeholder and
    occurrence_precision records that only a date was observed.
    """
    sample_date = clean_normalize_date(date_value)
    sample_time = clean_normalize_time(time_value)
    if sample_date is None:
        return (None, "unknown", "unknown")
    if sample_time is None:
        return (datetime.combine(sample_date, time.min), "observed_approximate", "date_only")
    return (datetime.combine(sample_date, sample_time), "observed_exact", "minute")


def clean_combine_net_datetimes(
    site_date_value: Any, set_time_value: Any, pull_time_value: Any
) -> tuple[Optional[datetime], Optional[datetime]]:
    """
    Combine Site Data.Date with Net Data set/pull clock times.

    If pull clock time is earlier than set clock time, the pull is treated
    as occurring the next day.
    """
    sample_date = clean_normalize_date(site_date_value)
    if sample_date is None:
        return (None, None)
    set_time = clean_normalize_time(set_time_value)
    pull_time = clean_normalize_time(pull_time_value)
    set_dt = datetime.combine(sample_date, set_time) if set_time is not None else None
    pull_dt = datetime.combine(sample_date, pull_time) if pull_time is not None else None
    if set_dt is not None and pull_dt is not None and (pull_dt < set_dt):
        pull_dt += timedelta(days=1)
    return (set_dt, pull_dt)


def clean_slug_code(value: Any) -> Optional[str]:
    text = clean_clean_str(value)
    if not text:
        return None
    text = re.sub("\\s+", "_", text.upper())
    text = re.sub("[^A-Z0-9_.-]+", "_", text)
    return text[:150]


def clean_payload_signatures(df: pd.DataFrame, excluded_columns: list[str]) -> pd.Series:
    """
    Return a stable signature for each row's payload.

    Used only to identify source rows that are identical apart from fields
    such as the Access row ID.
    """
    payload_columns = [column for column in df.columns if column not in excluded_columns]
    normalized = df[payload_columns].copy()
    for column in normalized.columns:
        normalized[column] = normalized[column].astype("string").fillna("<NULL>").str.strip()
    return pd.util.hash_pandas_object(normalized, index=False).astype("uint64")


# ============================================================================
# Audit logging, source mappings and shared Site/Net row loaders
# ============================================================================


def audit_start_etl_run(engine: Engine, phase: str, source_row_count: int) -> int:
    with audit_platform_savepoint(engine) as conn:
        return int(
            conn.execute(
                text("""
                    INSERT INTO irbs.etl_run (
                        source_database,
                        module,
                        phase,
                        source_row_count
                    )
                    OUTPUT INSERTED.etl_run_id
                    VALUES (
                        :source_database,
                        N'HARVEST',
                        :phase,
                        :source_row_count
                    )
                """),
                {
                    "source_database": audit_SOURCE_DATABASE,
                    "phase": phase,
                    "source_row_count": source_row_count,
                },
            ).scalar_one()
        )


def audit_finish_etl_run(
    engine: Engine,
    etl_run_id: int,
    status: str,
    loaded_row_count: int,
    rejected_row_count: int,
    notes: Optional[str] = None,
) -> None:
    with audit_platform_savepoint(engine) as conn:
        conn.execute(
            text("""
                UPDATE irbs.etl_run
                SET
                    completed_at=SYSUTCDATETIME(),
                    status=:status,
                    loaded_row_count=:loaded_row_count,
                    rejected_row_count=:rejected_row_count,
                    notes=:notes
                WHERE etl_run_id=:etl_run_id
            """),
            {
                "status": status,
                "loaded_row_count": loaded_row_count,
                "rejected_row_count": rejected_row_count,
                "notes": notes,
                "etl_run_id": etl_run_id,
            },
        )


def audit__json_safe(record: dict[str, Any]) -> str:
    clean = {}
    for key, value in record.items():
        if value is None:
            clean[key] = None
        elif isinstance(value, (datetime, date, time)):
            clean[key] = value.isoformat()
        else:
            try:
                clean[key] = None if pd.isna(value) else value
            except Exception:
                clean[key] = value
    return json.dumps(clean, default=str, ensure_ascii=False)


def audit_quarantine_row(
    engine: Engine,
    etl_run_id: int,
    source_table: str,
    source_record_id: Optional[str],
    error_code: str,
    error_message: str,
    record: dict[str, Any],
) -> None:
    with audit_platform_savepoint(engine) as conn:
        conn.execute(
            text("""
                INSERT INTO irbs.etl_reject (
                    etl_run_id,
                    source_table,
                    source_record_id,
                    error_code,
                    error_message,
                    raw_record
                )
                VALUES (
                    :etl_run_id,
                    :source_table,
                    :source_record_id,
                    :error_code,
                    :error_message,
                    :raw_record
                )
            """),
            {
                "etl_run_id": etl_run_id,
                "source_table": source_table,
                "source_record_id": source_record_id,
                "error_code": error_code,
                "error_message": error_message,
                "raw_record": audit__json_safe(record),
            },
        )


def audit_add_quality_issue(
    conn: Connection,
    etl_run_id: int,
    severity: str,
    source_table: str,
    source_record_id: Optional[str],
    source_business_key: Optional[str],
    issue_code: str,
    issue_message: str,
    target_table: Optional[str] = None,
    target_record_id: Optional[int] = None,
) -> None:
    conn.execute(
        text("""
            INSERT INTO irbs.etl_quality_issue (
                etl_run_id,
                severity,
                source_table,
                source_record_id,
                source_business_key,
                issue_code,
                issue_message,
                target_table,
                target_record_id
            )
            VALUES (
                :etl_run_id,
                :severity,
                :source_table,
                :source_record_id,
                :source_business_key,
                :issue_code,
                :issue_message,
                :target_table,
                :target_record_id
            )
        """),
        {
            "etl_run_id": etl_run_id,
            "severity": severity,
            "source_table": source_table,
            "source_record_id": source_record_id,
            "source_business_key": source_business_key,
            "issue_code": issue_code,
            "issue_message": issue_message,
            "target_table": target_table,
            "target_record_id": target_record_id,
        },
    )


def audit_upsert_source_map(
    conn: Connection,
    source_table: str,
    source_record_id: str,
    source_business_key: Optional[str],
    target_table: str,
    target_record_id: int,
    resolution_type: str,
    notes: Optional[str] = None,
) -> None:
    existing = conn.execute(
        text("""
            SELECT source_record_map_id
            FROM irbs.source_record_map
            WHERE source_database=:source_database
              AND source_table=:source_table
              AND source_record_id=:source_record_id
              AND target_table=:target_table
        """),
        {
            "source_database": audit_SOURCE_DATABASE,
            "source_table": source_table,
            "source_record_id": source_record_id,
            "target_table": target_table,
        },
    ).scalar_one_or_none()
    params = {
        "source_database": audit_SOURCE_DATABASE,
        "source_table": source_table,
        "source_record_id": source_record_id,
        "source_business_key": source_business_key,
        "target_table": target_table,
        "target_record_id": target_record_id,
        "resolution_type": resolution_type,
        "notes": notes,
    }
    if existing is None:
        conn.execute(
            text("""
                INSERT INTO irbs.source_record_map (
                    source_database,
                    source_table,
                    source_record_id,
                    source_business_key,
                    target_table,
                    target_record_id,
                    resolution_type,
                    notes
                )
                VALUES (
                    :source_database,
                    :source_table,
                    :source_record_id,
                    :source_business_key,
                    :target_table,
                    :target_record_id,
                    :resolution_type,
                    :notes
                )
            """),
            params,
        )
    else:
        params["source_record_map_id"] = existing
        conn.execute(
            text("""
                UPDATE irbs.source_record_map
                SET
                    source_business_key=:source_business_key,
                    target_record_id=:target_record_id,
                    resolution_type=:resolution_type,
                    notes=:notes
                WHERE source_record_map_id=:source_record_map_id
            """),
            params,
        )


def audit_get_or_create_location(conn: Connection, row: pd.Series) -> int:
    source_record_id = clean_source_id_str(row.get("ID"))
    if not source_record_id:
        raise ValueError("Site Data.ID is required.")
    existing = conn.execute(
        text("""
            SELECT location_id
            FROM irbs.generated_location
            WHERE source_database=:source_database
              AND source_table=N'Site Data'
              AND source_record_id=:source_record_id
        """),
        {"source_database": audit_SOURCE_DATABASE, "source_record_id": source_record_id},
    ).scalar_one_or_none()
    sample_date = clean_normalize_date(row.get("Date"))
    year = sample_date.year if sample_date else clean_to_int(row.get("Year"))
    values = {
        "source_database": audit_SOURCE_DATABASE,
        "source_record_id": source_record_id,
        "location_code": clean_clean_str(row.get("Site_Code")),
        "year": year,
        "river_other": clean_clean_str(row.get("Reach")),
    }
    if existing is not None:
        values["location_id"] = existing
        conn.execute(
            text("""
                UPDATE irbs.generated_location
                SET
                    location_code=:location_code,
                    [year]=:year,
                    river_other=:river_other
                WHERE location_id=:location_id
            """),
            values,
        )
        return int(existing)
    return int(
        conn.execute(
            text("""
                INSERT INTO irbs.generated_location (
                    source_database,
                    source_table,
                    source_record_id,
                    location_code,
                    [year],
                    river_other
                )
                OUTPUT INSERTED.location_id
                VALUES (
                    :source_database,
                    N'Site Data',
                    :source_record_id,
                    :location_code,
                    :year,
                    :river_other
                )
            """),
            values,
        ).scalar_one()
    )


def audit_find_existing_event(conn: Connection, source_record_id: str) -> Optional[dict]:
    row = (
        conn.execute(
            text("""
            SELECT harvest_event_id, sampling_occurrence_id
            FROM irbs.harvest_event
            WHERE source_database=:source_database
              AND source_table=N'Site Data'
              AND source_record_id=:source_record_id
        """),
            {"source_database": audit_SOURCE_DATABASE, "source_record_id": source_record_id},
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def audit_get_or_create_gear(conn: Connection, raw_gear_type: Any) -> Optional[int]:
    gear_name = clean_clean_str(raw_gear_type)
    if not gear_name:
        return None
    gear_code = clean_slug_code(gear_name)
    existing = conn.execute(
        text("""
            SELECT gear_id
            FROM irbs.gear
            WHERE gear_code=:gear_code
        """),
        {"gear_code": gear_code},
    ).scalar_one_or_none()
    if existing is not None:
        conn.execute(
            text("""
                UPDATE irbs.gear
                SET gear_name=:gear_name
                WHERE gear_id=:gear_id
            """),
            {"gear_name": gear_name, "gear_id": existing},
        )
        return int(existing)
    return int(
        conn.execute(
            text("""
                INSERT INTO irbs.gear (
                    gear_code,
                    gear_name,
                    gear_category
                )
                OUTPUT INSERTED.gear_id
                VALUES (
                    :gear_code,
                    :gear_name,
                    N'net'
                )
            """),
            {"gear_code": gear_code, "gear_name": gear_name},
        ).scalar_one()
    )


def audit_resolve_unique_event_by_site_code(
    conn: Connection, site_code: str
) -> tuple[str, Optional[int], list[int]]:
    """
    Return:
        ("FOUND", event_id, [event_id])
        ("ORPHAN", None, [])
        ("AMBIGUOUS", None, [event ids...])
    """
    event_ids = [
        int(value)
        for value in conn.execute(
            text("""
                SELECT harvest_event_id
                FROM irbs.harvest_event
                WHERE source_database=:source_database
                  AND source_table=N'Site Data'
                  AND source_site_code=:site_code
                ORDER BY harvest_event_id
            """),
            {"source_database": audit_SOURCE_DATABASE, "site_code": site_code},
        )
        .scalars()
        .all()
    ]
    if not event_ids:
        return ("ORPHAN", None, [])
    if len(event_ids) == 1:
        return ("FOUND", event_ids[0], event_ids)
    return ("AMBIGUOUS", None, event_ids)


def audit_load_one_site_event(conn: Connection, row: pd.Series) -> int:
    source_record_id = clean_source_id_str(row.get("ID"))
    if not source_record_id:
        raise ValueError("Site Data.ID is required.")
    location_id = audit_get_or_create_location(conn, row)
    occurrence_dt, time_basis, precision = clean_combine_date_time(row.get("Date"), row.get("Time"))
    event = audit_find_existing_event(conn, source_record_id)
    site_values = {
        "source_site_code": clean_clean_str(row.get("Site_Code")),
        "source_site_name": clean_clean_str(row.get("Site_Name")),
        "source_site_description": clean_clean_str(row.get("Site_description")),
        "source_fishermen": clean_clean_str(row.get("Fishermen")),
        "data_collector": clean_clean_str(row.get("Data_Collector")),
        "tagging_activity": clean_to_bool(row.get("Tagging")),
        "data_taken_with_tablet": clean_to_bool(row.get("Data Taken With Tablet?")),
        "comments": clean_clean_str(row.get("Comments")),
    }
    occurrence_values = {
        "location_id": location_id,
        "occurrence_dt": occurrence_dt,
        "time_basis": time_basis,
        "precision": precision,
        "latitude": clean_to_number(row.get("Latitude")),
        "longitude": clean_to_number(row.get("Longitude")),
        "location_description": clean_clean_str(row.get("Site_description")),
    }
    if event is not None:
        harvest_event_id = int(event["harvest_event_id"])
        occurrence_id = int(event["sampling_occurrence_id"])
        occurrence_values["occurrence_id"] = occurrence_id
        conn.execute(
            text("""
                UPDATE irbs.sampling_occurrence
                SET
                    location_id=:location_id,
                    occurrence_start_datetime=:occurrence_dt,
                    occurrence_time_basis=:time_basis,
                    occurrence_precision=:precision,
                    is_time_inferred=0,
                    actual_latitude=:latitude,
                    actual_longitude=:longitude,
                    location_description=:location_description
                WHERE sampling_occurrence_id=:occurrence_id
            """),
            occurrence_values,
        )
        site_values["harvest_event_id"] = harvest_event_id
        conn.execute(
            text("""
                UPDATE irbs.harvest_event
                SET
                    source_site_code=:source_site_code,
                    source_site_name=:source_site_name,
                    source_site_description=:source_site_description,
                    source_fishermen=:source_fishermen,
                    data_collector=:data_collector,
                    tagging_activity=:tagging_activity,
                    data_taken_with_tablet=:data_taken_with_tablet,
                    comments=:comments
                WHERE harvest_event_id=:harvest_event_id
            """),
            site_values,
        )
    else:
        occurrence_id = int(
            conn.execute(
                text("""
                    INSERT INTO irbs.sampling_occurrence (
                        location_id,
                        occurrence_start_datetime,
                        occurrence_time_basis,
                        occurrence_precision,
                        is_time_inferred,
                        actual_latitude,
                        actual_longitude,
                        location_description
                    )
                    OUTPUT INSERTED.sampling_occurrence_id
                    VALUES (
                        :location_id,
                        :occurrence_dt,
                        :time_basis,
                        :precision,
                        0,
                        :latitude,
                        :longitude,
                        :location_description
                    )
                """),
                occurrence_values,
            ).scalar_one()
        )
        event_insert_values = {
            **site_values,
            "sampling_occurrence_id": occurrence_id,
            "source_database": audit_SOURCE_DATABASE,
            "source_record_id": source_record_id,
        }
        harvest_event_id = int(
            conn.execute(
                text("""
                    INSERT INTO irbs.harvest_event (
                        sampling_occurrence_id,
                        source_database,
                        source_table,
                        source_record_id,
                        source_site_code,
                        source_site_name,
                        source_site_description,
                        source_fishermen,
                        data_collector,
                        tagging_activity,
                        data_taken_with_tablet,
                        comments
                    )
                    OUTPUT INSERTED.harvest_event_id
                    VALUES (
                        :sampling_occurrence_id,
                        :source_database,
                        N'Site Data',
                        :source_record_id,
                        :source_site_code,
                        :source_site_name,
                        :source_site_description,
                        :source_fishermen,
                        :data_collector,
                        :tagging_activity,
                        :data_taken_with_tablet,
                        :comments
                    )
                """),
                event_insert_values,
            ).scalar_one()
        )
    env_exists = conn.execute(
        text("""
            SELECT 1
            FROM irbs.harvest_environment
            WHERE harvest_event_id=:harvest_event_id
        """),
        {"harvest_event_id": harvest_event_id},
    ).scalar_one_or_none()
    env = {
        "harvest_event_id": harvest_event_id,
        "water_depth_m": clean_to_number(row.get("Depth")),
        "secchi_depth_cm": clean_to_number(row.get("Secchi_CM")),
        "water_temp_c": clean_to_number(row.get("Water_Temp")),
        "dissolved_oxygen": clean_to_number(row.get("DO")),
        "specific_conductivity": clean_to_number(row.get("Conductivity")),
    }
    if env_exists is None:
        conn.execute(
            text("""
                INSERT INTO irbs.harvest_environment (
                    harvest_event_id,
                    water_depth_m,
                    secchi_depth_cm,
                    water_temp_c,
                    dissolved_oxygen,
                    specific_conductivity
                )
                VALUES (
                    :harvest_event_id,
                    :water_depth_m,
                    :secchi_depth_cm,
                    :water_temp_c,
                    :dissolved_oxygen,
                    :specific_conductivity
                )
            """),
            env,
        )
    else:
        conn.execute(
            text("""
                UPDATE irbs.harvest_environment
                SET
                    water_depth_m=:water_depth_m,
                    secchi_depth_cm=:secchi_depth_cm,
                    water_temp_c=:water_temp_c,
                    dissolved_oxygen=:dissolved_oxygen,
                    specific_conductivity=:specific_conductivity
                WHERE harvest_event_id=:harvest_event_id
            """),
            env,
        )
    return harvest_event_id


def audit_find_existing_net(conn: Connection, source_record_id: str) -> Optional[int]:
    result = conn.execute(
        text("""
            SELECT harvest_net_set_id
            FROM irbs.harvest_net_set
            WHERE source_database=:source_database
              AND source_table=N'Net Data'
              AND source_record_id=:source_record_id
        """),
        {"source_database": audit_SOURCE_DATABASE, "source_record_id": source_record_id},
    ).scalar_one_or_none()
    return int(result) if result is not None else None


def audit_load_one_net(
    conn: Connection, row: pd.Series, harvest_event_id: int, site_date: Any
) -> tuple[int, Optional[float], Optional[float]]:
    source_record_id = clean_source_id_str(row.get("ID"))
    if not source_record_id:
        raise ValueError("Net Data.ID is required.")
    gear_id = audit_get_or_create_gear(conn, row.get("Gear_Type"))
    set_dt, pull_dt = clean_combine_net_datetimes(
        site_date, row.get("Set_Time"), row.get("Pull_Time")
    )
    source_soak = clean_to_number(row.get("Soak_Time"))
    derived_soak = None
    if set_dt is not None and pull_dt is not None:
        derived_soak = round((pull_dt - set_dt).total_seconds() / 3600.0, 2)
    soak_time_hours = source_soak if source_soak is not None else derived_soak
    values = {
        "harvest_event_id": harvest_event_id,
        "gear_id": gear_id,
        "source_database": audit_SOURCE_DATABASE,
        "source_record_id": source_record_id,
        "source_net_number_code": clean_clean_str(row.get("Net_Number_Code")),
        "net_number": clean_to_int(row.get("Net_Number")),
        "set_datetime": set_dt,
        "pull_datetime": pull_dt,
        "soak_time_hours": soak_time_hours,
        "mesh_size": clean_to_number(row.get("Mesh_Size")),
        "yardage": clean_to_number(row.get("Yardage")),
        "net_depth": clean_to_number(row.get("Net_Depth")),
        "twine": clean_clean_str(row.get("Twine")),
        "twine_diameter_mm": clean_to_number(row.get("Twine_Dia_(mm)")),
        "ply": clean_clean_str(row.get("Ply")),
        "color": clean_clean_str(row.get("Color")),
        "set_type": clean_clean_str(row.get("Set_Type")),
        "comments": clean_clean_str(row.get("Comments")),
    }
    existing = audit_find_existing_net(conn, source_record_id)
    if existing is None:
        net_id = int(
            conn.execute(
                text("""
                    INSERT INTO irbs.harvest_net_set (
                        harvest_event_id,
                        gear_id,
                        source_database,
                        source_table,
                        source_record_id,
                        source_net_number_code,
                        net_number,
                        set_datetime,
                        pull_datetime,
                        soak_time_hours,
                        mesh_size,
                        yardage,
                        net_depth,
                        twine,
                        twine_diameter_mm,
                        ply,
                        color,
                        set_type,
                        comments
                    )
                    OUTPUT INSERTED.harvest_net_set_id
                    VALUES (
                        :harvest_event_id,
                        :gear_id,
                        :source_database,
                        N'Net Data',
                        :source_record_id,
                        :source_net_number_code,
                        :net_number,
                        :set_datetime,
                        :pull_datetime,
                        :soak_time_hours,
                        :mesh_size,
                        :yardage,
                        :net_depth,
                        :twine,
                        :twine_diameter_mm,
                        :ply,
                        :color,
                        :set_type,
                        :comments
                    )
                """),
                values,
            ).scalar_one()
        )
    else:
        net_id = existing
        values["harvest_net_set_id"] = net_id
        conn.execute(
            text("""
                UPDATE irbs.harvest_net_set
                SET
                    harvest_event_id=:harvest_event_id,
                    gear_id=:gear_id,
                    source_net_number_code=:source_net_number_code,
                    net_number=:net_number,
                    set_datetime=:set_datetime,
                    pull_datetime=:pull_datetime,
                    soak_time_hours=:soak_time_hours,
                    mesh_size=:mesh_size,
                    yardage=:yardage,
                    net_depth=:net_depth,
                    twine=:twine,
                    twine_diameter_mm=:twine_diameter_mm,
                    ply=:ply,
                    color=:color,
                    set_type=:set_type,
                    comments=:comments
                WHERE harvest_net_set_id=:harvest_net_set_id
            """),
            values,
        )
    return (net_id, source_soak, derived_soak)


@contextmanager
def audit_platform_savepoint(connection):
    with connection.begin_nested():
        yield connection


# ============================================================================
# Incremental Site and Net loading
# ============================================================================


def site_net_normalize_scalar(value: Any) -> str:
    if value is None:
        return "<NULL>"
    try:
        if pd.isna(value):
            return "<NULL>"
    except Exception:
        pass
    if isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, Decimal)) and (not isinstance(value, bool)):
        try:
            d = Decimal(str(value))
            if d.is_finite():
                s = format(d.normalize(), "f")
                if "." in s:
                    s = s.rstrip("0").rstrip(".")
                return "0" if s in {"", "-0"} else s
        except (InvalidOperation, ValueError):
            pass
    return str(value).strip()


def site_net_source_ids(df: pd.DataFrame, id_col: str = "ID") -> set[str]:
    return {sid for sid in df[id_col].map(clean_source_id_str).tolist() if sid is not None}


def site_net_common_payload_columns(
    left: pd.DataFrame, right: pd.DataFrame, id_col: str = "ID"
) -> list[str]:
    return [
        c
        for c in left.columns
        if c in right.columns
        and c != id_col
        and (c not in site_net_HELPER_COLUMNS)
        and (not c.startswith("__"))
    ]


def site_net_rows_equal(left_row: pd.Series, right_row: pd.Series, columns: list[str]) -> bool:
    return all(
        (
            site_net_normalize_scalar(left_row.get(c))
            == site_net_normalize_scalar(right_row.get(c))
            for c in columns
        )
    )


def site_net_get_source_map(engine, source_table: str) -> pd.DataFrame:
    return pd.read_sql_query(
        text("""
            SELECT
                source_record_map_id,
                source_record_id,
                source_business_key,
                target_table,
                target_record_id,
                resolution_type,
                notes
            FROM irbs.source_record_map
            WHERE source_database=:source_database
              AND source_table=:source_table
        """),
        engine,
        params={"source_database": audit_SOURCE_DATABASE, "source_table": source_table},
    )


def site_net_get_rejected_ids(engine, source_table: str) -> set[str]:
    df = pd.read_sql_query(
        text("""
            SELECT DISTINCT r.source_record_id
            FROM irbs.etl_reject AS r
            LEFT JOIN irbs.etl_run AS e
              ON e.etl_run_id=r.etl_run_id
            WHERE r.source_table=:source_table
              AND r.source_record_id IS NOT NULL
              AND (
                    e.source_database=:source_database
                    OR r.etl_run_id IS NULL
                  )
        """),
        engine,
        params={"source_database": audit_SOURCE_DATABASE, "source_table": source_table},
    )
    return {
        sid for sid in df["source_record_id"].map(clean_source_id_str).tolist() if sid is not None
    }


def site_net_classify_site_new_rows(
    new_site_df: pd.DataFrame, old_site_df: pd.DataFrame, site_map_df: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Find baseline-new Site IDs and classify exact aliases to old source rows.

    Returns:
        baseline_new_rows
        exact_old_alias_plan
    """
    old_ids = site_net_source_ids(old_site_df)
    work = new_site_df.copy()
    work["_sid"] = work["ID"].map(clean_source_id_str)
    baseline_new = work[work["_sid"].notna() & ~work["_sid"].isin(old_ids)].copy()
    old = old_site_df.copy()
    old["_sid"] = old["ID"].map(clean_source_id_str)
    old["_site_code_clean"] = old["Site_Code"].map(clean_clean_str)
    map_lookup: dict[str, list[int]] = defaultdict(list)
    for _, row in site_map_df.iterrows():
        if str(row["target_table"]).casefold() != "harvest_event":
            continue
        sid = clean_source_id_str(row["source_record_id"])
        if sid:
            map_lookup[sid].append(int(row["target_record_id"]))
    columns = site_net_common_payload_columns(baseline_new, old)
    old_by_site: dict[str, list[pd.Series]] = defaultdict(list)
    for _, row in old.iterrows():
        site_code = clean_clean_str(row.get("Site_Code"))
        if site_code:
            old_by_site[site_code].append(row)
    alias_rows = []
    for _, row in baseline_new.iterrows():
        sid = row["_sid"]
        site_code = clean_clean_str(row.get("Site_Code"))
        if not site_code:
            continue
        exact_old = [
            old_row
            for old_row in old_by_site.get(site_code, [])
            if site_net_rows_equal(row, old_row, columns)
        ]
        if not exact_old:
            continue
        target_ids = set()
        for old_row in exact_old:
            old_sid = old_row["_sid"]
            target_ids.update(map_lookup.get(old_sid, []))
        alias_rows.append(
            {
                "new_source_record_id": sid,
                "site_code": site_code,
                "exact_old_source_ids": "|".join(
                    sorted(
                        {str(old_row["_sid"]) for old_row in exact_old},
                        key=lambda x: clean_source_id_sort_key(x),
                    )
                ),
                "target_count": len(target_ids),
                "target_record_id": next(iter(target_ids)) if len(target_ids) == 1 else None,
            }
        )
    return (baseline_new, pd.DataFrame(alias_rows))


def site_net_site_payload_signature(df: pd.DataFrame) -> pd.Series:
    source_cols = [
        c
        for c in df.columns
        if c != "ID"
        and c != "_sid"
        and (c not in site_net_HELPER_COLUMNS)
        and (not c.startswith("__"))
    ]
    normalized = df[source_cols].copy()
    for col in source_cols:
        normalized[col] = normalized[col].map(site_net_normalize_scalar)
    return pd.util.hash_pandas_object(normalized, index=False).astype("uint64")


def site_net_apply_incremental_sites(
    engine,
    baseline_new_site_rows: pd.DataFrame,
    exact_old_alias_plan: pd.DataFrame,
    old_site_df: pd.DataFrame,
) -> dict[str, int]:
    current_map = site_net_get_source_map(engine, "Site Data")
    mapped_ids = {
        sid for sid in current_map["source_record_id"].map(clean_source_id_str).tolist() if sid
    }
    work = baseline_new_site_rows.copy()
    work = work[~work["_sid"].isin(mapped_ids)].copy()
    if work.empty:
        print("\nSITE APPLY: all baseline-new Site IDs are already mapped.")
        return {
            "remaining_source_rows": 0,
            "mapped": 0,
            "rejected": 0,
            "new_events": 0,
            "aliases": 0,
        }
    alias_lookup = {}
    if not exact_old_alias_plan.empty:
        for _, row in exact_old_alias_plan.iterrows():
            sid = clean_source_id_str(row["new_source_record_id"])
            if sid and pd.notna(row.get("target_record_id")):
                alias_lookup[sid] = int(row["target_record_id"])
    ambiguous_alias_ids = set()
    if not exact_old_alias_plan.empty:
        ambiguous_alias_ids = {
            clean_source_id_str(row["new_source_record_id"])
            for _, row in exact_old_alias_plan.iterrows()
            if int(row.get("target_count") or 0) != 1
        }
    etl_run_id = audit_start_etl_run(engine, "SITE_PLATFORM", len(work))
    mapped = 0
    rejected = 0
    new_events = 0
    aliases = 0
    old_site_codes = {
        clean_clean_str(v) for v in old_site_df["Site_Code"].tolist() if clean_clean_str(v)
    }
    for _, row in work[work["_sid"].isin(set(alias_lookup))].iterrows():
        sid = row["_sid"]
        site_code = clean_clean_str(row.get("Site_Code"))
        target_id = alias_lookup[sid]
        try:
            with site_net_platform_savepoint(engine) as conn:
                audit_upsert_source_map(
                    conn,
                    "Site Data",
                    sid,
                    site_code,
                    "harvest_event",
                    target_id,
                    "INCREMENTAL_EXACT_OLD_ALIAS",
                    "Newer snapshot source ID exactly matches an older Site Data payload.",
                )
                audit_add_quality_issue(
                    conn,
                    etl_run_id,
                    "warning",
                    "Site Data",
                    sid,
                    site_code,
                    "INCREMENTAL_SITE_SOURCE_ID_ALIAS",
                    "New source ID matched an older Site Data payload exactly and was mapped to the existing Harvest event.",
                    "harvest_event",
                    target_id,
                )
            mapped += 1
            aliases += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                etl_run_id,
                "Site Data",
                sid,
                "INCREMENTAL_SITE_ALIAS_ERROR",
                str(exc),
                row.to_dict(),
            )
    for _, row in work[work["_sid"].isin(ambiguous_alias_ids)].iterrows():
        sid = row["_sid"]
        rejected += 1
        audit_quarantine_row(
            engine,
            etl_run_id,
            "Site Data",
            sid,
            "AMBIGUOUS_INCREMENTAL_SITE_ALIAS",
            "New source row exactly matched historical Site Data payload(s), but those historical rows did not resolve to one unique target event.",
            row.to_dict(),
        )
    create_work = work[
        ~work["_sid"].isin(set(alias_lookup)) & ~work["_sid"].isin(ambiguous_alias_ids)
    ].copy()
    create_work["_site_code_clean"] = create_work["Site_Code"].map(clean_clean_str)
    create_work["_payload_signature"] = site_net_site_payload_signature(create_work)
    blank = create_work[create_work["_site_code_clean"].isna()]
    for _, row in blank.iterrows():
        sid = row["_sid"]
        try:
            with site_net_platform_savepoint(engine) as conn:
                event_id = audit_load_one_site_event(conn, row)
                audit_upsert_source_map(
                    conn,
                    "Site Data",
                    sid,
                    None,
                    "harvest_event",
                    event_id,
                    "INCREMENTAL_DIRECT_MISSING_BUSINESS_KEY",
                )
                audit_add_quality_issue(
                    conn,
                    etl_run_id,
                    "warning",
                    "Site Data",
                    sid,
                    None,
                    "MISSING_SITE_CODE",
                    "Incremental Site Data row loaded by source ID, but Site_Code is blank.",
                    "harvest_event",
                    event_id,
                )
            mapped += 1
            new_events += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                etl_run_id,
                "Site Data",
                sid,
                "INCREMENTAL_SITE_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    grouped = create_work[create_work["_site_code_clean"].notna()].groupby(
        "_site_code_clean", sort=False
    )
    for site_code, group in grouped:
        signatures = list(group["_payload_signature"].unique())
        differing_duplicate = len(signatures) > 1 or site_code in old_site_codes
        for signature in signatures:
            sig_group = group[group["_payload_signature"] == signature].copy()
            sorted_indices = sorted(
                sig_group.index, key=lambda idx: clean_source_id_sort_key(sig_group.loc[idx, "ID"])
            )
            canonical = sig_group.loc[sorted_indices[0]]
            canonical_sid = canonical["_sid"]
            try:
                with site_net_platform_savepoint(engine) as conn:
                    event_id = audit_load_one_site_event(conn, canonical)
                    audit_upsert_source_map(
                        conn,
                        "Site Data",
                        canonical_sid,
                        site_code,
                        "harvest_event",
                        event_id,
                        (
                            "INCREMENTAL_DIFFERING_DUPLICATE_SITE_CODE"
                            if differing_duplicate
                            else (
                                "INCREMENTAL_EXACT_DUPLICATE_CANONICAL"
                                if len(sorted_indices) > 1
                                else "INCREMENTAL_DIRECT"
                            )
                        ),
                    )
                    if differing_duplicate:
                        audit_add_quality_issue(
                            conn,
                            etl_run_id,
                            "warning",
                            "Site Data",
                            canonical_sid,
                            site_code,
                            "DUPLICATE_SITE_CODE_DIFFERING_PAYLOAD",
                            "Incremental Site Data row shares Site_Code with another source payload. A separate Harvest event was preserved.",
                            "harvest_event",
                            event_id,
                        )
                    for alias_idx in sorted_indices[1:]:
                        alias = sig_group.loc[alias_idx]
                        alias_sid = alias["_sid"]
                        audit_upsert_source_map(
                            conn,
                            "Site Data",
                            alias_sid,
                            site_code,
                            "harvest_event",
                            event_id,
                            "INCREMENTAL_EXACT_DUPLICATE_ALIAS",
                            f"Exact incremental duplicate mapped to Site Data.ID={canonical_sid}.",
                        )
                        audit_add_quality_issue(
                            conn,
                            etl_run_id,
                            "warning",
                            "Site Data",
                            alias_sid,
                            site_code,
                            "EXACT_DUPLICATE_SITE_RECORD",
                            "Incremental source row is identical to another Site Data row except for source ID and maps to the same Harvest event.",
                            "harvest_event",
                            event_id,
                        )
                mapped += len(sorted_indices)
                new_events += 1
                aliases += max(0, len(sorted_indices) - 1)
            except Exception as exc:
                for idx in sorted_indices:
                    source_row = sig_group.loc[idx]
                    rejected += 1
                    audit_quarantine_row(
                        engine,
                        etl_run_id,
                        "Site Data",
                        source_row["_sid"],
                        "INCREMENTAL_SITE_GROUP_LOAD_ERROR",
                        str(exc),
                        source_row.to_dict(),
                    )
    status = "completed" if rejected == 0 else "completed_with_rejects"
    audit_finish_etl_run(
        engine,
        etl_run_id,
        status,
        mapped,
        rejected,
        notes=f"new_events={new_events}; aliases={aliases}; existing changed Site IDs intentionally held for review",
    )
    return {
        "etl_run_id": etl_run_id,
        "remaining_source_rows": len(work),
        "mapped": mapped,
        "rejected": rejected,
        "new_events": new_events,
        "aliases": aliases,
    }


def site_net_business_key(row: pd.Series) -> tuple[str | None, str | None]:
    return (clean_clean_str(row.get("Site_Code")), clean_clean_str(row.get("Net_Number_Code")))


def site_net_build_site_dates(site_df: pd.DataFrame) -> dict[str, Any]:
    work = site_df.copy()
    work["_site_code_clean"] = work["Site_Code"].map(clean_clean_str)
    site_dates = {}
    for site_code, group in work[work["_site_code_clean"].notna()].groupby(
        "_site_code_clean", sort=False
    ):
        normalized_dates = [clean_normalize_date(value) for value in group["Date"].tolist()]
        distinct = {d.isoformat() for d in normalized_dates if d is not None}
        if len(distinct) == 1:
            site_dates[site_code] = group.iloc[0]["Date"]
    return site_dates


def site_net_build_net_key_profile(net_df: pd.DataFrame) -> dict[tuple[str, str], tuple[int, int]]:
    work = net_df.copy()
    work["_site_code_clean"] = work["Site_Code"].map(clean_clean_str)
    work["_net_code_clean"] = work["Net_Number_Code"].map(clean_clean_str)
    payload_df = net_df[
        [c for c in net_df.columns if c not in site_net_HELPER_COLUMNS and (not c.startswith("__"))]
    ].copy()
    work["_payload_signature"] = clean_payload_signatures(
        payload_df, excluded_columns=["ID"]
    ).values
    profile = {}
    valid = work[work["_site_code_clean"].notna() & work["_net_code_clean"].notna()]
    for key, group in valid.groupby(["_site_code_clean", "_net_code_clean"], sort=False):
        if len(group) > 1:
            profile[key] = (len(group), int(group["_payload_signature"].nunique()))
    return profile


def site_net_apply_incremental_nets(
    engine, candidate_net_rows: pd.DataFrame, full_site_df: pd.DataFrame, full_net_df: pd.DataFrame
) -> dict[str, int]:
    current_map = site_net_get_source_map(engine, "Net Data")
    mapped_ids = {
        sid for sid in current_map["source_record_id"].map(clean_source_id_str).tolist() if sid
    }
    work = candidate_net_rows.copy()
    work["_sid"] = work["ID"].map(clean_source_id_str)
    work = work[~work["_sid"].isin(mapped_ids)].copy()
    if work.empty:
        print("\nNET APPLY: all candidate Net IDs are already mapped.")
        return {"remaining_source_rows": 0, "loaded": 0, "rejected": 0}
    site_dates = site_net_build_site_dates(full_site_df)
    key_profile = site_net_build_net_key_profile(full_net_df)
    etl_run_id = audit_start_etl_run(engine, "NET_PLATFORM", len(work))
    loaded = 0
    rejected = 0
    recovered_previous_rejects = 0
    previous_rejected_ids = site_net_get_rejected_ids(engine, "Net Data")
    for _, row in work.iterrows():
        source_id = row["_sid"]
        site_code = clean_clean_str(row.get("Site_Code"))
        net_code = clean_clean_str(row.get("Net_Number_Code"))
        if not site_code:
            rejected += 1
            audit_quarantine_row(
                engine,
                etl_run_id,
                "Net Data",
                source_id,
                "MISSING_SITE_CODE",
                "Incremental Net Data row has no Site_Code, so its parent event cannot be resolved.",
                row.to_dict(),
            )
            continue
        with site_net_platform_lookup(engine) as conn:
            parent_status, event_id, candidate_ids = audit_resolve_unique_event_by_site_code(
                conn, site_code
            )
        if parent_status == "ORPHAN":
            rejected += 1
            audit_quarantine_row(
                engine,
                etl_run_id,
                "Net Data",
                source_id,
                "ORPHAN_SITE_CODE",
                f"No loaded Harvest event matches Site_Code={site_code!r} after the incremental Site load.",
                row.to_dict(),
            )
            continue
        if parent_status == "AMBIGUOUS":
            rejected += 1
            audit_quarantine_row(
                engine,
                etl_run_id,
                "Net Data",
                source_id,
                "AMBIGUOUS_SITE_CODE",
                f"Site_Code={site_code!r} resolves to multiple Harvest events {candidate_ids}. The row was not assigned arbitrarily.",
                row.to_dict(),
            )
            continue
        try:
            with site_net_platform_savepoint(engine) as conn:
                net_id, source_soak, derived_soak = audit_load_one_net(
                    conn, row, int(event_id), site_dates.get(site_code)
                )
                business = f"{site_code}|{net_code}" if net_code is not None else site_code
                audit_upsert_source_map(
                    conn,
                    "Net Data",
                    source_id,
                    business,
                    "harvest_net_set",
                    net_id,
                    (
                        "RETRIED_PREVIOUS_REJECT_2024"
                        if source_id in previous_rejected_ids
                        else "PLATFORM_DIRECT"
                    ),
                    (
                        "Previously rejected source row became loadable after incremental parent data was added."
                        if source_id in previous_rejected_ids
                        else None
                    ),
                )
                if source_id in previous_rejected_ids:
                    audit_add_quality_issue(
                        conn,
                        etl_run_id,
                        "info",
                        "Net Data",
                        source_id,
                        business,
                        "PREVIOUS_REJECT_RECOVERED",
                        "A historically rejected Net Data row successfully resolved and loaded during the 2024 incremental import.",
                        "harvest_net_set",
                        net_id,
                    )
                if net_code is None:
                    audit_add_quality_issue(
                        conn,
                        etl_run_id,
                        "warning",
                        "Net Data",
                        source_id,
                        site_code,
                        "MISSING_NET_NUMBER_CODE",
                        "Incremental net row loaded by source ID, but Net_Number_Code is blank.",
                        "harvest_net_set",
                        net_id,
                    )
                key = (site_code, net_code)
                if net_code is not None and key in key_profile:
                    row_count, distinct_payloads = key_profile[key]
                    issue_code = (
                        "DUPLICATE_NET_BUSINESS_KEY_EXACT"
                        if distinct_payloads == 1
                        else "DUPLICATE_NET_BUSINESS_KEY_DIFFERING"
                    )
                    audit_add_quality_issue(
                        conn,
                        etl_run_id,
                        "warning",
                        "Net Data",
                        source_id,
                        business,
                        issue_code,
                        f"{row_count} rows in the 2024 source snapshot share this Site_Code + Net_Number_Code; distinct payloads={distinct_payloads}. Source ID remains the stable source identity.",
                        "harvest_net_set",
                        net_id,
                    )
                if (
                    source_soak is not None
                    and derived_soak is not None
                    and (abs(source_soak - derived_soak) > 0.1)
                ):
                    audit_add_quality_issue(
                        conn,
                        etl_run_id,
                        "warning",
                        "Net Data",
                        source_id,
                        business,
                        "SOAK_TIME_MISMATCH",
                        f"Source Soak_Time={source_soak}, but set/pull imply {derived_soak} hours. The source value was preserved.",
                        "harvest_net_set",
                        net_id,
                    )
            loaded += 1
            if source_id in previous_rejected_ids:
                recovered_previous_rejects += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                etl_run_id,
                "Net Data",
                source_id,
                "NET_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    status = "completed" if rejected == 0 else "completed_with_rejects"
    audit_finish_etl_run(
        engine,
        etl_run_id,
        status,
        loaded,
        rejected,
        notes=f"recovered_previous_rejects={recovered_previous_rejects}",
    )
    return {
        "etl_run_id": etl_run_id,
        "remaining_source_rows": len(work),
        "loaded": loaded,
        "rejected": rejected,
        "recovered_previous_rejects": recovered_previous_rejects,
    }


@contextmanager
def site_net_platform_savepoint(connection):
    with connection.begin_nested():
        yield connection


def site_net_platform_lookup(connection):
    """Borrow the caller transaction without opening or closing its connection."""
    return nullcontext(connection)


# ============================================================================
# Fish Count and Weight loading
# ============================================================================


def fish_weight_get_mapped_ids(engine, source_table: str, target_table: str) -> set[str]:
    df = pd.read_sql_query(
        text("""
            SELECT source_record_id
            FROM irbs.source_record_map
            WHERE source_database=:db
              AND source_table=:source_table
              AND target_table=:target_table
        """),
        engine,
        params={
            "db": audit_SOURCE_DATABASE,
            "source_table": source_table,
            "target_table": target_table,
        },
    )
    return {
        sid for sid in df["source_record_id"].map(clean_source_id_str).tolist() if sid is not None
    }


def fish_weight_decimal_or_raise(value: Any, field_name: str) -> Decimal | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    s = str(value).strip()
    if not s or s.casefold() in {"nan", "none", "null", "<null>"}:
        return None
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} contains non-numeric value {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{field_name} contains non-finite value {value!r}")
    return d


def fish_weight_int_or_raise(value: Any, field_name: str) -> int:
    d = fish_weight_decimal_or_raise(value, field_name)
    if d is None:
        raise ValueError(f"{field_name} is missing.")
    if d != d.to_integral_value():
        raise ValueError(f"{field_name} must be an integer count, got {value!r}.")
    return int(d)


def fish_weight_safe_bool(value: Any) -> bool | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    s = str(value).strip().casefold()
    if not s:
        return None
    if s in {"1", "true", "t", "yes", "y", "-1"}:
        return True
    if s in {"0", "false", "f", "no", "n"}:
        return False
    return None


def fish_weight_load_event_lookup(engine) -> dict[str, list[int]]:
    df = pd.read_sql_query(
        text("""
            SELECT source_site_code, harvest_event_id
            FROM irbs.harvest_event
            WHERE source_database=:db
        """),
        engine,
        params={"db": audit_SOURCE_DATABASE},
    )
    out: dict[str, list[int]] = {}
    for _, row in df.iterrows():
        site = clean_clean_str(row["source_site_code"])
        if site is None:
            continue
        out.setdefault(site, []).append(int(row["harvest_event_id"]))
    return out


def fish_weight_load_net_lookup(engine) -> dict[tuple[int, str], list[int]]:
    df = pd.read_sql_query(
        text("""
            SELECT
                harvest_event_id,
                source_net_number_code,
                harvest_net_set_id
            FROM irbs.harvest_net_set
            WHERE source_database=:db
              AND source_table=N'Net Data'
        """),
        engine,
        params={"db": audit_SOURCE_DATABASE},
    )
    out: dict[tuple[int, str], list[int]] = {}
    for _, row in df.iterrows():
        net_code = clean_clean_str(row["source_net_number_code"])
        if net_code is None:
            continue
        key = (int(row["harvest_event_id"]), net_code)
        out.setdefault(key, []).append(int(row["harvest_net_set_id"]))
    return out


def fish_weight_load_source_net_keys(snapshot_net: pd.DataFrame) -> set[tuple[str, str]]:
    keys = set()
    for _, row in snapshot_net.iterrows():
        site = clean_clean_str(row.get("Site_Code"))
        net = clean_clean_str(row.get("Net_Number_Code"))
        if site is not None and net is not None:
            keys.add((site, net))
    return keys


def fish_weight_resolve_fish_parent(
    site_code: str | None,
    net_code: str | None,
    event_lookup: dict[str, list[int]],
    net_lookup: dict[tuple[int, str], list[int]],
    source_net_keys: set[tuple[str, str]],
) -> dict[str, Any]:
    if site_code is None:
        return {
            "event_status": "ORPHAN",
            "event_id": None,
            "event_candidates": [],
            "net_id": None,
            "parent_resolution_level": None,
            "net_resolution_status": None,
        }
    event_candidates = event_lookup.get(site_code, [])
    if len(event_candidates) == 0:
        return {
            "event_status": "ORPHAN",
            "event_id": None,
            "event_candidates": [],
            "net_id": None,
            "parent_resolution_level": None,
            "net_resolution_status": None,
        }
    if len(event_candidates) > 1:
        return {
            "event_status": "AMBIGUOUS",
            "event_id": None,
            "event_candidates": event_candidates,
            "net_id": None,
            "parent_resolution_level": None,
            "net_resolution_status": None,
        }
    event_id = event_candidates[0]
    if net_code is None:
        return {
            "event_status": "SAFE",
            "event_id": event_id,
            "event_candidates": event_candidates,
            "net_id": None,
            "parent_resolution_level": "EVENT",
            "net_resolution_status": "SOURCE_NET_KEY_MISSING",
        }
    net_candidates = net_lookup.get((event_id, net_code), [])
    if len(net_candidates) == 1:
        return {
            "event_status": "SAFE",
            "event_id": event_id,
            "event_candidates": event_candidates,
            "net_id": net_candidates[0],
            "parent_resolution_level": "NET",
            "net_resolution_status": "RESOLVED",
        }
    if len(net_candidates) > 1:
        return {
            "event_status": "SAFE",
            "event_id": event_id,
            "event_candidates": event_candidates,
            "net_id": None,
            "parent_resolution_level": "EVENT",
            "net_resolution_status": "AMBIGUOUS_NET_PARENT",
        }
    status = (
        "SOURCE_NET_EXISTS_NOT_LOADED"
        if (site_code, net_code) in source_net_keys
        else "NET_PARENT_NOT_FOUND"
    )
    return {
        "event_status": "SAFE",
        "event_id": event_id,
        "event_candidates": event_candidates,
        "net_id": None,
        "parent_resolution_level": "EVENT",
        "net_resolution_status": status,
    }


def fish_weight_insert_fish_row(conn, row: pd.Series, resolution: dict[str, Any]) -> int:
    source_id = row["_sid"]
    site_code = clean_clean_str(row.get("Site_Code"))
    net_code = clean_clean_str(row.get("Net_Number_Code"))
    species = clean_clean_str(row.get("Species"))
    if species is None:
        raise ValueError("Fish Count.Species is blank.")
    catch_count = fish_weight_int_or_raise(row.get("Catch"), "Fish Count.Catch")
    source_removed = clean_clean_str(row.get("Removed"))
    removed = fish_weight_safe_bool(row.get("Removed"))
    spawning_scars = (
        clean_clean_str(row.get("Spawning_Scars")) if "Spawning_Scars" in row.index else None
    )
    condition = clean_clean_str(row.get("Condition"))
    catch_id = conn.execute(
        text("""
            INSERT INTO irbs.harvest_catch_summary (
                harvest_event_id,
                harvest_net_set_id,
                species_id,
                source_species_code,
                catch_count,
                source_removed,
                removed,
                spawning_scars,
                condition,
                parent_resolution_level,
                net_resolution_status,
                source_database,
                source_table,
                source_record_id,
                source_site_code,
                source_net_number_code,
                comments
            )
            OUTPUT INSERTED.harvest_catch_summary_id
            VALUES (
                :event_id,
                :net_id,
                NULL,
                :species,
                :catch_count,
                :source_removed,
                :removed,
                :spawning_scars,
                :condition,
                :parent_resolution_level,
                :net_resolution_status,
                :source_database,
                N'Fish Count',
                :source_record_id,
                :source_site_code,
                :source_net_number_code,
                NULL
            )
        """),
        {
            "event_id": int(resolution["event_id"]),
            "net_id": resolution["net_id"],
            "species": species,
            "catch_count": catch_count,
            "source_removed": source_removed,
            "removed": removed,
            "spawning_scars": spawning_scars,
            "condition": condition,
            "parent_resolution_level": resolution["parent_resolution_level"],
            "net_resolution_status": resolution["net_resolution_status"],
            "source_database": audit_SOURCE_DATABASE,
            "source_record_id": source_id,
            "source_site_code": site_code,
            "source_net_number_code": net_code,
        },
    ).scalar_one()
    return int(catch_id)


def fish_weight_apply_fish(
    engine,
    fish_candidates: pd.DataFrame,
    event_lookup,
    net_lookup,
    source_net_keys,
    historical_reject_ids: set[str],
) -> dict[str, Any]:
    currently_mapped = fish_weight_get_mapped_ids(engine, "Fish Count", "harvest_catch_summary")
    work = fish_candidates[~fish_candidates["_sid"].isin(currently_mapped)].copy()
    if work.empty:
        return {
            "remaining_candidates": 0,
            "loaded": 0,
            "rejected": 0,
            "recovered_previous_rejects": 0,
        }
    run_id = audit_start_etl_run(engine, "FISH_COUNT_PLATFORM", len(work))
    loaded = 0
    rejected = 0
    recovered = 0
    resolution_counts = Counter()
    for _, row in work.iterrows():
        source_id = row["_sid"]
        site = clean_clean_str(row.get("Site_Code"))
        net = clean_clean_str(row.get("Net_Number_Code"))
        business = "|".join([x for x in [site, net, clean_clean_str(row.get("Species"))] if x])
        resolution = fish_weight_resolve_fish_parent(
            site, net, event_lookup, net_lookup, source_net_keys
        )
        if resolution["event_status"] == "ORPHAN":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Fish Count",
                source_id,
                "NO_EVENT_PARENT",
                f"No unique Harvest Event exists for Site_Code={site!r}.",
                row.to_dict(),
            )
            continue
        if resolution["event_status"] == "AMBIGUOUS":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Fish Count",
                source_id,
                "AMBIGUOUS_EVENT_PARENT",
                f"Site_Code={site!r} resolves to multiple Harvest events {resolution['event_candidates']}; no arbitrary parent chosen.",
                row.to_dict(),
            )
            continue
        try:
            with fish_weight_platform_savepoint(engine) as conn:
                catch_id = fish_weight_insert_fish_row(conn, row, resolution)
                resolution_counts[
                    resolution["parent_resolution_level"], resolution["net_resolution_status"]
                ] += 1
                audit_upsert_source_map(
                    conn,
                    "Fish Count",
                    source_id,
                    business,
                    "harvest_catch_summary",
                    catch_id,
                    (
                        "RETRIED_PREVIOUS_REJECT_2024"
                        if source_id in historical_reject_ids
                        else "PLATFORM_DIRECT"
                    ),
                    (
                        "Previously rejected Fish Count row became loadable during the 2024 incremental import."
                        if source_id in historical_reject_ids
                        else None
                    ),
                )
                if resolution["net_resolution_status"] != "RESOLVED":
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "warning",
                        "Fish Count",
                        source_id,
                        business,
                        resolution["net_resolution_status"],
                        "Catch loaded at Harvest Event level because a unique Net parent could not be defensibly resolved.",
                        "harvest_catch_summary",
                        catch_id,
                    )
                if source_id in historical_reject_ids:
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "info",
                        "Fish Count",
                        source_id,
                        business,
                        "PREVIOUS_REJECT_RECOVERED",
                        "Historical Fish Count reject successfully loaded.",
                        "harvest_catch_summary",
                        catch_id,
                    )
            loaded += 1
            if source_id in historical_reject_ids:
                recovered += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Fish Count",
                source_id,
                "FISH_COUNT_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    audit_finish_etl_run(
        engine,
        run_id,
        "completed" if rejected == 0 else "completed_with_rejects",
        loaded,
        rejected,
        notes=f"recovered_previous_rejects={recovered}; resolution_counts={dict(resolution_counts)}",
    )
    return {
        "etl_run_id": run_id,
        "remaining_candidates": len(work),
        "loaded": loaded,
        "rejected": rejected,
        "recovered_previous_rejects": recovered,
        "resolution_counts": {f"{k[0]}|{k[1]}": v for k, v in resolution_counts.items()},
    }


def fish_weight_insert_weight_record(
    conn, row: pd.Series, event_id: int
) -> tuple[int, int, list[str]]:
    source_id = row["_sid"]
    site_code = clean_clean_str(row.get("Site_Code"))
    comments = clean_clean_str(row.get("Comments"))
    record_id = conn.execute(
        text("""
            INSERT INTO irbs.harvest_weight_record (
                harvest_event_id,
                source_database,
                source_table,
                source_record_id,
                source_site_code,
                comments
            )
            OUTPUT INSERTED.harvest_weight_record_id
            VALUES (
                :event_id,
                :source_database,
                N'Weight Data',
                :source_record_id,
                :source_site_code,
                :comments
            )
        """),
        {
            "event_id": event_id,
            "source_database": audit_SOURCE_DATABASE,
            "source_record_id": source_id,
            "source_site_code": site_code,
            "comments": comments,
        },
    ).scalar_one()
    record_id = int(record_id)
    summary_count = 0
    qa_messages = []
    parsed_kg: dict[str, Decimal | None] = {}
    for group, kg_field, g_field, weight_type in fish_weight_WEIGHT_GROUPS:
        kg = fish_weight_decimal_or_raise(row.get(kg_field), kg_field)
        parsed_kg[group] = kg
        if kg is not None:
            conn.execute(
                text("""
                    INSERT INTO irbs.harvest_weight_summary (
                        harvest_weight_record_id,
                        species_id,
                        source_species_or_group,
                        weight_kg,
                        weight_type,
                        source_field_name
                    )
                    VALUES (
                        :record_id,
                        NULL,
                        :group_name,
                        :weight_kg,
                        :weight_type,
                        :source_field_name
                    )
                """),
                {
                    "record_id": record_id,
                    "group_name": group,
                    "weight_kg": kg,
                    "weight_type": weight_type,
                    "source_field_name": kg_field,
                },
            )
            summary_count += 1
        if g_field in row.index:
            grams = fish_weight_decimal_or_raise(row.get(g_field), g_field)
            if kg is not None and grams is not None:
                if abs(grams - kg * Decimal("1000")) > Decimal("1"):
                    qa_messages.append(f"{g_field} differs from {kg_field}*1000 by >1 g.")
    component_names = ["BHCP", "SVCP", "GSCP", "Hybrid", "Unsorted"]
    if parsed_kg.get("Total") is not None and all(
        (parsed_kg.get(x) is not None for x in component_names)
    ):
        component_sum = sum((parsed_kg[x] for x in component_names), Decimal("0"))
        if abs(parsed_kg["Total"] - component_sum) > Decimal("0.01"):
            qa_messages.append("Total_Weight_kg differs from component sum by >0.01 kg.")
    return (record_id, summary_count, qa_messages)


def fish_weight_apply_weight(
    engine, weight_candidates: pd.DataFrame, event_lookup, historical_reject_ids: set[str]
) -> dict[str, Any]:
    currently_mapped = fish_weight_get_mapped_ids(engine, "Weight Data", "harvest_weight_record")
    work = weight_candidates[~weight_candidates["_sid"].isin(currently_mapped)].copy()
    if work.empty:
        return {
            "remaining_candidates": 0,
            "loaded_records": 0,
            "loaded_summaries": 0,
            "rejected": 0,
            "recovered_previous_rejects": 0,
        }
    run_id = audit_start_etl_run(engine, "WEIGHT_DATA_PLATFORM", len(work))
    loaded_records = 0
    loaded_summaries = 0
    rejected = 0
    recovered = 0
    for _, row in work.iterrows():
        source_id = row["_sid"]
        site = clean_clean_str(row.get("Site_Code"))
        events = event_lookup.get(site, []) if site else []
        if len(events) == 0:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Weight Data",
                source_id,
                "NO_EVENT_PARENT",
                f"No Harvest Event exists for Site_Code={site!r}.",
                row.to_dict(),
            )
            continue
        if len(events) > 1:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Weight Data",
                source_id,
                "AMBIGUOUS_EVENT_PARENT",
                f"Site_Code={site!r} resolves to multiple Harvest events {events}; no arbitrary parent chosen.",
                row.to_dict(),
            )
            continue
        event_id = events[0]
        try:
            with fish_weight_platform_savepoint(engine) as conn:
                record_id, summary_count, qa_messages = fish_weight_insert_weight_record(
                    conn, row, event_id
                )
                audit_upsert_source_map(
                    conn,
                    "Weight Data",
                    source_id,
                    site,
                    "harvest_weight_record",
                    record_id,
                    (
                        "RETRIED_PREVIOUS_REJECT_2024"
                        if source_id in historical_reject_ids
                        else "PLATFORM_DIRECT"
                    ),
                    (
                        "Previously rejected Weight Data row became loadable during the 2024 incremental import."
                        if source_id in historical_reject_ids
                        else None
                    ),
                )
                for message in qa_messages:
                    issue_code = (
                        "WEIGHT_TOTAL_COMPONENT_MISMATCH"
                        if message.startswith("Total_Weight")
                        else "WEIGHT_KG_G_MISMATCH"
                    )
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "warning",
                        "Weight Data",
                        source_id,
                        site,
                        issue_code,
                        message,
                        "harvest_weight_record",
                        record_id,
                    )
                if source_id in historical_reject_ids:
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "info",
                        "Weight Data",
                        source_id,
                        site,
                        "PREVIOUS_REJECT_RECOVERED",
                        "Historical Weight Data reject successfully loaded.",
                        "harvest_weight_record",
                        record_id,
                    )
            loaded_records += 1
            loaded_summaries += summary_count
            if source_id in historical_reject_ids:
                recovered += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Weight Data",
                source_id,
                "WEIGHT_DATA_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    audit_finish_etl_run(
        engine,
        run_id,
        "completed" if rejected == 0 else "completed_with_rejects",
        loaded_records,
        rejected,
        notes=f"weight_summary_rows_inserted={loaded_summaries}; recovered_previous_rejects={recovered}",
    )
    return {
        "etl_run_id": run_id,
        "remaining_candidates": len(work),
        "loaded_records": loaded_records,
        "loaded_summaries": loaded_summaries,
        "rejected": rejected,
        "recovered_previous_rejects": recovered,
    }


@contextmanager
def fish_weight_platform_savepoint(connection):
    with connection.begin_nested():
        yield connection


# ============================================================================
# Bycatch, Acoustic Tags, Jaw Recaptures and translocation loading
# ============================================================================


def individual_tags_read_df(engine, sql: str, params: dict | None = None) -> pd.DataFrame:
    return pd.read_sql_query(text(sql), engine, params=params or {})


def individual_tags_normalize_tag_code(value: Any) -> str | None:
    s = clean_clean_str(value)
    if s is None:
        return None
    if re.fullmatch("\\d+\\.0+", s):
        return s.split(".", 1)[0]
    return s


def individual_tags_decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    s = str(value).strip()
    if not s or s.casefold() in {"nan", "none", "null", "<null>"}:
        return None
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def individual_tags_int_or_none(value: Any) -> int | None:
    d = individual_tags_decimal_or_none(value)
    if d is None:
        return None
    if d != d.to_integral_value():
        raise ValueError(f"Expected integer value, got {value!r}.")
    return int(d)


def individual_tags_source_weight_to_grams(row: pd.Series) -> Decimal | None:
    kg = individual_tags_decimal_or_none(row.get("Weight_kg"))
    if kg is None:
        return None
    return kg * Decimal("1000")


def individual_tags_normalize_yes_no(value: Any) -> bool | None:
    s = clean_clean_str(value)
    if s is None:
        return None
    v = s.strip().upper()
    if v in {"Y", "YES", "TRUE", "1", "-1"}:
        return True
    if v in {"N", "NO", "FALSE", "0"}:
        return False
    return None


def individual_tags_normalize_sex(value: Any) -> str | None:
    s = clean_clean_str(value)
    if s is None:
        return None
    v = s.strip().upper()
    return v if v in {"F", "M"} else None


def individual_tags_normalize_disposition(value: Any) -> str | None:
    s = clean_clean_str(value)
    if s is None:
        return None
    v = s.strip().upper()
    if v in {"RELEASE", "R"}:
        return "RELEASE"
    if v in {"KILL", "K"}:
        return "KILL"
    if v == "UNKNOWN":
        return "UNKNOWN"
    return None


def individual_tags_combine_comments(*pairs: tuple[str, Any]) -> str | None:
    parts = []
    for label, value in pairs:
        s = clean_clean_str(value)
        if s is not None:
            parts.append(f"{label}: {s}")
    return " | ".join(parts) if parts else None


def individual_tags_mapped_ids(engine, source_table: str, target_table: str) -> set[str]:
    df = individual_tags_read_df(
        engine,
        """
        SELECT source_record_id
        FROM irbs.source_record_map
        WHERE source_database=:db
          AND source_table=:tbl
          AND target_table=:target
        """,
        {"db": audit_SOURCE_DATABASE, "tbl": source_table, "target": target_table},
    )
    return {
        sid for sid in df["source_record_id"].map(clean_source_id_str).tolist() if sid is not None
    }


def individual_tags_load_event_lookup(engine):
    df = individual_tags_read_df(
        engine,
        """
        SELECT source_site_code, harvest_event_id
        FROM irbs.harvest_event
        WHERE source_database=:db
        """,
        {"db": audit_SOURCE_DATABASE},
    )
    out = defaultdict(list)
    for _, row in df.iterrows():
        site = clean_clean_str(row["source_site_code"])
        if site:
            out[site].append(int(row["harvest_event_id"]))
    return out


def individual_tags_load_net_lookup(engine):
    df = individual_tags_read_df(
        engine,
        """
        SELECT
            harvest_event_id,
            source_net_number_code,
            harvest_net_set_id
        FROM irbs.harvest_net_set
        WHERE source_database=:db
          AND source_table=N'Net Data'
        """,
        {"db": audit_SOURCE_DATABASE},
    )
    out = defaultdict(list)
    for _, row in df.iterrows():
        net = clean_clean_str(row["source_net_number_code"])
        if net:
            out[int(row["harvest_event_id"]), net].append(int(row["harvest_net_set_id"]))
    return out


def individual_tags_resolve_event(site: str | None, events) -> dict[str, Any]:
    ids = events.get(site, []) if site else []
    if len(ids) == 0:
        return {"event_status": "NO_EVENT_PARENT", "event_id": None, "event_candidates": []}
    if len(ids) > 1:
        return {"event_status": "AMBIGUOUS_EVENT_PARENT", "event_id": None, "event_candidates": ids}
    return {"event_status": "RESOLVED", "event_id": ids[0], "event_candidates": ids}


def individual_tags_resolve_bycatch_parent(site, net, events, nets, source_net_keys):
    ev = individual_tags_resolve_event(site, events)
    if ev["event_status"] != "RESOLVED":
        return {**ev, "parent_resolution_level": None, "net_status": None, "net_id": None}
    event_id = ev["event_id"]
    if net is None:
        return {
            **ev,
            "parent_resolution_level": "EVENT",
            "net_status": "SOURCE_NET_KEY_MISSING",
            "net_id": None,
        }
    net_ids = nets.get((event_id, net), [])
    if len(net_ids) == 1:
        return {
            **ev,
            "parent_resolution_level": "NET",
            "net_status": "RESOLVED",
            "net_id": net_ids[0],
        }
    if len(net_ids) > 1:
        return {
            **ev,
            "parent_resolution_level": "EVENT",
            "net_status": "AMBIGUOUS_NET_PARENT",
            "net_id": None,
        }
    status = (
        "SOURCE_NET_EXISTS_NOT_LOADED"
        if (site, net) in source_net_keys
        else "TRUE_SOURCE_NET_ORPHAN"
    )
    return {**ev, "parent_resolution_level": "EVENT", "net_status": status, "net_id": None}


def individual_tags_load_jaw_deployment_lookup(engine):
    df = individual_tags_read_df(
        engine,
        """
        SELECT
            d.harvest_tag_deployment_id,
            d.tag_id,
            d.source_tag_number,
            t.tag_code,
            t.tag_type
        FROM irbs.harvest_tag_deployment d
        INNER JOIN irbs.tag t
          ON t.tag_id=d.tag_id
        WHERE d.source_database=:db
          AND d.source_table=N'Jaw Tags'
          AND t.tag_type=N'JAW'
        """,
        {"db": audit_SOURCE_DATABASE},
    )
    out = defaultdict(list)
    for _, row in df.iterrows():
        code = individual_tags_normalize_tag_code(row["source_tag_number"])
        if code is None:
            code = individual_tags_normalize_tag_code(row["tag_code"])
        if code is None:
            continue
        out[code].append(
            {"deployment_id": int(row["harvest_tag_deployment_id"]), "tag_id": int(row["tag_id"])}
        )
    return out


def individual_tags_resolve_recapture_tag(tag_number, jaw_deployments):
    code = individual_tags_normalize_tag_code(tag_number)
    if code is None:
        return {
            "tag_number": None,
            "tag_resolution_status": "MISSING_TAG_NUMBER",
            "tag_id": None,
            "deployment_id": None,
            "candidate_count": 0,
        }
    matches = jaw_deployments.get(code, [])
    if len(matches) == 1:
        return {
            "tag_number": code,
            "tag_resolution_status": "RESOLVED_DEPLOYMENT",
            "tag_id": matches[0]["tag_id"],
            "deployment_id": matches[0]["deployment_id"],
            "candidate_count": 1,
        }
    if len(matches) == 0:
        return {
            "tag_number": code,
            "tag_resolution_status": "DEPLOYMENT_NOT_FOUND",
            "tag_id": None,
            "deployment_id": None,
            "candidate_count": 0,
        }
    return {
        "tag_number": code,
        "tag_resolution_status": "AMBIGUOUS_DEPLOYMENT",
        "tag_id": None,
        "deployment_id": None,
        "candidate_count": len(matches),
    }


def individual_tags_resolve_unique_jaw_tag_without_deployment(conn, tag_code: str):
    rows = conn.execute(
        text("""
            SELECT tag_id
            FROM irbs.tag
            WHERE tag_type=N'JAW'
              AND tag_code=:code
        """),
        {"code": tag_code},
    ).fetchall()
    if len(rows) == 1:
        return int(rows[0][0])
    return None


def individual_tags_insert_individual(
    conn,
    *,
    event_id,
    net_id,
    source_species_code,
    observation_role,
    source_individual_id,
    length_mm,
    length_etf_mm,
    weight_g,
    gonad_weight_g,
    source_sex,
    sex,
    source_removed,
    removed,
    spawning_scars,
    gonad_stage,
    fin_clip,
    source_disposition,
    disposition,
    parent_resolution_level,
    event_resolution_status,
    net_resolution_status,
    source_table,
    source_record_id,
    source_site_code,
    source_net_number_code,
    comments,
):
    return int(
        conn.execute(
            text("""
                INSERT INTO irbs.harvest_individual_observation (
                    harvest_event_id,
                    harvest_net_set_id,
                    harvest_catch_summary_id,
                    included_in_catch_count,
                    species_id,
                    source_species_code,
                    observation_role,
                    source_individual_id,
                    length_mm,
                    fork_length_mm,
                    length_etf_mm,
                    girth_mm,
                    weight_g,
                    gonad_weight_g,
                    source_sex,
                    sex,
                    source_removed,
                    removed,
                    spawning_scars,
                    gonad_stage,
                    fin_clip,
                    source_disposition,
                    disposition,
                    parent_resolution_level,
                    event_resolution_status,
                    net_resolution_status,
                    source_database,
                    source_table,
                    source_record_id,
                    source_site_code,
                    source_net_number_code,
                    comments
                )
                OUTPUT INSERTED.harvest_individual_observation_id
                VALUES (
                    :event_id,
                    :net_id,
                    NULL,
                    NULL,
                    NULL,
                    :source_species_code,
                    :observation_role,
                    :source_individual_id,
                    :length_mm,
                    NULL,
                    :length_etf_mm,
                    NULL,
                    :weight_g,
                    :gonad_weight_g,
                    :source_sex,
                    :sex,
                    :source_removed,
                    :removed,
                    :spawning_scars,
                    :gonad_stage,
                    :fin_clip,
                    :source_disposition,
                    :disposition,
                    :parent_resolution_level,
                    :event_resolution_status,
                    :net_resolution_status,
                    :source_database,
                    :source_table,
                    :source_record_id,
                    :source_site_code,
                    :source_net_number_code,
                    :comments
                )
            """),
            {
                "event_id": event_id,
                "net_id": net_id,
                "source_species_code": source_species_code,
                "observation_role": observation_role,
                "source_individual_id": source_individual_id,
                "length_mm": individual_tags_decimal_or_none(length_mm),
                "length_etf_mm": individual_tags_decimal_or_none(length_etf_mm),
                "weight_g": weight_g,
                "gonad_weight_g": individual_tags_decimal_or_none(gonad_weight_g),
                "source_sex": source_sex,
                "sex": sex,
                "source_removed": source_removed,
                "removed": removed,
                "spawning_scars": spawning_scars,
                "gonad_stage": gonad_stage,
                "fin_clip": fin_clip,
                "source_disposition": source_disposition,
                "disposition": disposition,
                "parent_resolution_level": parent_resolution_level,
                "event_resolution_status": event_resolution_status,
                "net_resolution_status": net_resolution_status,
                "source_database": audit_SOURCE_DATABASE,
                "source_table": source_table,
                "source_record_id": source_record_id,
                "source_site_code": source_site_code,
                "source_net_number_code": source_net_number_code,
                "comments": comments,
            },
        ).scalar_one()
    )


def individual_tags_apply_bycatch(engine, work, events, nets, source_net_keys, historical_rejects):
    currently_mapped = individual_tags_mapped_ids(
        engine, "Bycatch Data", "harvest_individual_observation"
    )
    work = work[~work["_sid"].isin(currently_mapped)].copy()
    if work.empty:
        return {"remaining_candidates": 0, "loaded": 0, "rejected": 0}
    run_id = audit_start_etl_run(engine, "BYCATCH_PLATFORM", len(work))
    loaded = rejected = recovered = 0
    resolutions = Counter()
    for i, (_, row) in enumerate(work.iterrows(), start=1):
        if i == 1 or i % 250 == 0 or i == len(work):
            print(f"  Bycatch progress: {i:,}/{len(work):,}", flush=True)
        sid = row["_sid"]
        site = clean_clean_str(row.get("Site_Code"))
        net = clean_clean_str(row.get("Net_Number_Code"))
        res = individual_tags_resolve_bycatch_parent(site, net, events, nets, source_net_keys)
        if res["event_status"] != "RESOLVED":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Bycatch Data",
                sid,
                res["event_status"],
                f"Cannot resolve a unique Harvest Event for Site_Code={site!r}.",
                row.to_dict(),
            )
            continue
        if net is not None and len(net) > 100:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Bycatch Data",
                sid,
                "SOURCE_NET_CODE_TOO_LONG",
                f"Net_Number_Code length {len(net)} exceeds canonical nvarchar(100).",
                row.to_dict(),
            )
            continue
        business = "|".join((x for x in [site, net, clean_clean_str(row.get("Species"))] if x))
        try:
            with individual_tags_platform_savepoint(engine) as conn:
                obs_id = individual_tags_insert_individual(
                    conn,
                    event_id=res["event_id"],
                    net_id=res["net_id"],
                    source_species_code=clean_clean_str(row.get("Species")),
                    observation_role="bycatch",
                    source_individual_id=None,
                    length_mm=row.get("Length_mm"),
                    length_etf_mm=row.get("Length_ETF_mm"),
                    weight_g=individual_tags_source_weight_to_grams(row),
                    gonad_weight_g=row.get("Gonad_Weight_g"),
                    source_sex=clean_clean_str(row.get("Sex")),
                    sex=individual_tags_normalize_sex(row.get("Sex")),
                    source_removed=clean_clean_str(row.get("Removed")),
                    removed=individual_tags_normalize_yes_no(row.get("Removed")),
                    spawning_scars=clean_clean_str(row.get("Spawning_Scars")),
                    gonad_stage=clean_clean_str(row.get("Gonad_Stage")),
                    fin_clip=None,
                    source_disposition=None,
                    disposition=None,
                    parent_resolution_level=res["parent_resolution_level"],
                    event_resolution_status="RESOLVED",
                    net_resolution_status=res["net_status"],
                    source_table="Bycatch Data",
                    source_record_id=sid,
                    source_site_code=site,
                    source_net_number_code=net,
                    comments=None,
                )
                resolution_type = (
                    "NET_RESOLVED" if res["parent_resolution_level"] == "NET" else "EVENT_FALLBACK"
                )
                audit_upsert_source_map(
                    conn,
                    "Bycatch Data",
                    sid,
                    business,
                    "harvest_individual_observation",
                    obs_id,
                    resolution_type,
                    None,
                )
                if res["parent_resolution_level"] == "EVENT":
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "warning",
                        "Bycatch Data",
                        sid,
                        business,
                        res["net_status"],
                        "Individual preserved at Event level because a unique canonical Net parent could not be resolved.",
                        "harvest_individual_observation",
                        obs_id,
                    )
                if sid in historical_rejects:
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "info",
                        "Bycatch Data",
                        sid,
                        business,
                        "PREVIOUS_REJECT_RECOVERED",
                        "Historical Bycatch reject successfully loaded.",
                        "harvest_individual_observation",
                        obs_id,
                    )
            loaded += 1
            resolutions[res["parent_resolution_level"], res["net_status"]] += 1
            if sid in historical_rejects:
                recovered += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Bycatch Data",
                sid,
                "BYCATCH_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    audit_finish_etl_run(
        engine,
        run_id,
        "completed" if rejected == 0 else "completed_with_rejects",
        loaded,
        rejected,
        notes=f"recovered_previous_rejects={recovered}; resolution_counts={dict(resolutions)}",
    )
    return {
        "etl_run_id": run_id,
        "remaining_candidates": len(work),
        "loaded": loaded,
        "rejected": rejected,
        "recovered_previous_rejects": recovered,
        "resolution_counts": {f"{k[0]}|{k[1]}": v for k, v in resolutions.items()},
    }


def individual_tags_apply_acoustic(engine, work, events, historical_rejects):
    currently_mapped = individual_tags_mapped_ids(
        engine, "Acoustic Tags", "harvest_individual_observation"
    )
    work = work[~work["_sid"].isin(currently_mapped)].copy()
    if work.empty:
        return {
            "remaining_candidates": 0,
            "loaded_individuals": 0,
            "deployments_created": 0,
            "rejected": 0,
        }
    run_id = audit_start_etl_run(engine, "ACOUSTIC_TAGS_PLATFORM", len(work))
    loaded = rejected = deployments = recovered = 0
    for i, (_, row) in enumerate(work.iterrows(), start=1):
        print(f"  Acoustic progress: {i:,}/{len(work):,}", flush=True)
        sid = row["_sid"]
        site = clean_clean_str(row.get("Site_Code"))
        ev = individual_tags_resolve_event(site, events)
        if ev["event_status"] != "RESOLVED":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Acoustic Tags",
                sid,
                ev["event_status"],
                f"Cannot resolve a unique Harvest Event for Site_Code={site!r}.",
                row.to_dict(),
            )
            continue
        tag_code = individual_tags_normalize_tag_code(row.get("Acoustic_Tag_Number"))
        if tag_code is not None and len(tag_code) > 100:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Acoustic Tags",
                sid,
                "SOURCE_TAG_CODE_TOO_LONG",
                f"Acoustic tag code length {len(tag_code)} exceeds nvarchar(100).",
                row.to_dict(),
            )
            continue
        source_disposition = clean_clean_str(row.get("Release_or_Kill"))
        disposition = individual_tags_normalize_disposition(row.get("Release_or_Kill"))
        business = "|".join(
            (x for x in [site, tag_code, clean_clean_str(row.get("ID_Number"))] if x)
        )
        try:
            with individual_tags_platform_savepoint(engine) as conn:
                obs_id = individual_tags_insert_individual(
                    conn,
                    event_id=ev["event_id"],
                    net_id=None,
                    source_species_code=clean_clean_str(row.get("Species")),
                    observation_role="tagged",
                    source_individual_id=clean_clean_str(row.get("ID_Number")),
                    length_mm=row.get("Length_mm"),
                    length_etf_mm=None,
                    weight_g=individual_tags_source_weight_to_grams(row),
                    gonad_weight_g=None,
                    source_sex=None,
                    sex=None,
                    source_removed=None,
                    removed=None,
                    spawning_scars=None,
                    gonad_stage=None,
                    fin_clip=None,
                    source_disposition=source_disposition,
                    disposition=disposition,
                    parent_resolution_level="EVENT",
                    event_resolution_status="RESOLVED",
                    net_resolution_status="NOT_APPLICABLE",
                    source_table="Acoustic Tags",
                    source_record_id=sid,
                    source_site_code=site,
                    source_net_number_code=None,
                    comments=clean_clean_str(row.get("Comments")),
                )
                if tag_code is not None:
                    tag_id = int(
                        conn.execute(
                            text("""
                                INSERT INTO irbs.tag (
                                    tag_code,
                                    tag_type,
                                    manufacturer,
                                    purchase_date,
                                    notes
                                )
                                OUTPUT INSERTED.tag_id
                                VALUES (
                                    :tag_code,
                                    N'ACOUSTIC',
                                    NULL,
                                    NULL,
                                    NULL
                                )
                            """),
                            {"tag_code": tag_code},
                        ).scalar_one()
                    )
                    conn.execute(
                        text("""
                            INSERT INTO irbs.harvest_tag_deployment (
                                harvest_individual_observation_id,
                                tag_id,
                                source_tag_number,
                                deployment_role,
                                deployment_datetime,
                                deployment_time_basis,
                                status,
                                source_database,
                                source_table,
                                source_record_id,
                                comments
                            )
                            VALUES (
                                :obs_id,
                                :tag_id,
                                :tag_code,
                                N'PRIMARY',
                                NULL,
                                N'UNKNOWN',
                                :status,
                                :db,
                                N'Acoustic Tags',
                                :sid,
                                :comments
                            )
                        """),
                        {
                            "obs_id": obs_id,
                            "tag_id": tag_id,
                            "tag_code": tag_code,
                            "status": disposition or "UNKNOWN",
                            "db": audit_SOURCE_DATABASE,
                            "sid": sid,
                            "comments": clean_clean_str(row.get("Comments")),
                        },
                    )
                    deployments += 1
                else:
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "warning",
                        "Acoustic Tags",
                        sid,
                        business,
                        "MISSING_ACOUSTIC_TAG_NUMBER",
                        "Tagged individual preserved, but no TAG/deployment was created because Acoustic_Tag_Number is missing.",
                        "harvest_individual_observation",
                        obs_id,
                    )
                audit_upsert_source_map(
                    conn,
                    "Acoustic Tags",
                    sid,
                    business,
                    "harvest_individual_observation",
                    obs_id,
                    "EVENT_RESOLVED",
                    None,
                )
                if sid in historical_rejects:
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "info",
                        "Acoustic Tags",
                        sid,
                        business,
                        "PREVIOUS_REJECT_RECOVERED",
                        "Historical Acoustic Tags reject successfully loaded.",
                        "harvest_individual_observation",
                        obs_id,
                    )
            loaded += 1
            if sid in historical_rejects:
                recovered += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Acoustic Tags",
                sid,
                "ACOUSTIC_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    audit_finish_etl_run(
        engine,
        run_id,
        "completed" if rejected == 0 else "completed_with_rejects",
        loaded,
        rejected,
        notes=f"deployments_created={deployments}; recovered_previous_rejects={recovered}",
    )
    return {
        "etl_run_id": run_id,
        "remaining_candidates": len(work),
        "loaded_individuals": loaded,
        "deployments_created": deployments,
        "rejected": rejected,
        "recovered_previous_rejects": recovered,
    }


def individual_tags_apply_recaptures(engine, work, events, jaw_deployments):
    currently_mapped = individual_tags_mapped_ids(
        engine, "Jaw_Tag_Recaptures", "harvest_tag_encounter"
    )
    work = work[~work["_sid"].isin(currently_mapped)].copy()
    if work.empty:
        return {"remaining_candidates": 0, "loaded_encounters": 0, "rejected": 0}
    run_id = audit_start_etl_run(engine, "JAW_RECAPTURES_PLATFORM", len(work))
    loaded = rejected = 0
    tag_status_counts = Counter()
    for i, (_, row) in enumerate(work.iterrows(), start=1):
        print(f"  Recapture progress: {i:,}/{len(work):,}", flush=True)
        sid = row["_sid"]
        site = clean_clean_str(row.get("Site_Code"))
        ev = individual_tags_resolve_event(site, events)
        tr = individual_tags_resolve_recapture_tag(row.get("Tag_Number"), jaw_deployments)
        if tr["tag_resolution_status"] == "AMBIGUOUS_DEPLOYMENT":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Jaw_Tag_Recaptures",
                sid,
                "AMBIGUOUS_TAG_DEPLOYMENT",
                f"Tag_Number={tr['tag_number']!r} resolves to {tr['candidate_count']} JAW deployments; no arbitrary link chosen.",
                row.to_dict(),
            )
            continue
        if ev["event_status"] == "AMBIGUOUS_EVENT_PARENT":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Jaw_Tag_Recaptures",
                sid,
                "AMBIGUOUS_EVENT_PARENT",
                f"Site_Code={site!r} resolves to multiple Harvest events.",
                row.to_dict(),
            )
            continue
        event_id = ev["event_id"]
        event_status = ev["event_status"]
        parent_level = "EVENT" if event_status == "RESOLVED" else "TAG_ONLY"
        source_removed = clean_clean_str(row.get("Removed"))
        removed = individual_tags_normalize_yes_no(row.get("Removed"))
        source_status = clean_clean_str(row.get("Status"))
        comments = individual_tags_combine_comments(
            ("Comments", row.get("Comments")), ("Comments1", row.get("Comments1"))
        )
        business = "|".join(
            (x for x in [site, tr["tag_number"], clean_clean_str(row.get("ID_Number"))] if x)
        )
        try:
            with individual_tags_platform_savepoint(engine) as conn:
                tag_id = tr["tag_id"]
                deployment_id = tr["deployment_id"]
                if (
                    tr["tag_resolution_status"] == "DEPLOYMENT_NOT_FOUND"
                    and tr["tag_number"] is not None
                ):
                    tag_id = individual_tags_resolve_unique_jaw_tag_without_deployment(
                        conn, tr["tag_number"]
                    )
                obs_id = individual_tags_insert_individual(
                    conn,
                    event_id=event_id,
                    net_id=None,
                    source_species_code=None,
                    observation_role="tag_recapture",
                    source_individual_id=clean_clean_str(row.get("ID_Number")),
                    length_mm=row.get("Length_mm"),
                    length_etf_mm=None,
                    weight_g=individual_tags_source_weight_to_grams(row),
                    gonad_weight_g=None,
                    source_sex=None,
                    sex=None,
                    source_removed=source_removed,
                    removed=removed,
                    spawning_scars=None,
                    gonad_stage=None,
                    fin_clip=None,
                    source_disposition=None,
                    disposition=None,
                    parent_resolution_level=parent_level,
                    event_resolution_status=event_status,
                    net_resolution_status="NOT_APPLICABLE",
                    source_table="Jaw_Tag_Recaptures",
                    source_record_id=sid,
                    source_site_code=site,
                    source_net_number_code=None,
                    comments=comments,
                )
                encounter_id = int(
                    conn.execute(
                        text("""
                            INSERT INTO irbs.harvest_tag_encounter (
                                harvest_event_id,
                                harvest_individual_observation_id,
                                tag_id,
                                harvest_tag_deployment_id,
                                source_tag_number,
                                encounter_type,
                                source_removed,
                                tag_removed,
                                source_status,
                                tag_status,
                                event_resolution_status,
                                tag_resolution_status,
                                source_database,
                                source_table,
                                source_record_id,
                                source_site_code,
                                comments
                            )
                            OUTPUT INSERTED.harvest_tag_encounter_id
                            VALUES (
                                :event_id,
                                :obs_id,
                                :tag_id,
                                :deployment_id,
                                :source_tag_number,
                                N'RECAPTURE',
                                :source_removed,
                                :tag_removed,
                                :source_status,
                                NULL,
                                :event_status,
                                :tag_resolution_status,
                                :db,
                                N'Jaw_Tag_Recaptures',
                                :sid,
                                :site,
                                :comments
                            )
                        """),
                        {
                            "event_id": event_id,
                            "obs_id": obs_id,
                            "tag_id": tag_id,
                            "deployment_id": deployment_id,
                            "source_tag_number": tr["tag_number"],
                            "source_removed": source_removed,
                            "tag_removed": removed,
                            "source_status": source_status,
                            "event_status": event_status,
                            "tag_resolution_status": tr["tag_resolution_status"],
                            "db": audit_SOURCE_DATABASE,
                            "sid": sid,
                            "site": site,
                            "comments": comments,
                        },
                    ).scalar_one()
                )
                fully_resolved = (
                    event_status == "RESOLVED"
                    and tr["tag_resolution_status"] == "RESOLVED_DEPLOYMENT"
                )
                audit_upsert_source_map(
                    conn,
                    "Jaw_Tag_Recaptures",
                    sid,
                    business,
                    "harvest_tag_encounter",
                    encounter_id,
                    "EVENT_AND_TAG_RESOLVED" if fully_resolved else "PARTIAL_PARENT_RESOLUTION",
                    None,
                )
                if not fully_resolved:
                    audit_add_quality_issue(
                        conn,
                        run_id,
                        "warning",
                        "Jaw_Tag_Recaptures",
                        sid,
                        business,
                        "PARTIAL_PARENT_RESOLUTION",
                        f"event_status={event_status}; tag_status={tr['tag_resolution_status']}.",
                        "harvest_tag_encounter",
                        encounter_id,
                    )
            loaded += 1
            tag_status_counts[tr["tag_resolution_status"]] += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Jaw_Tag_Recaptures",
                sid,
                "JAW_RECAPTURE_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    audit_finish_etl_run(
        engine,
        run_id,
        "completed" if rejected == 0 else "completed_with_rejects",
        loaded,
        rejected,
        notes=f"tag_resolution_counts={dict(tag_status_counts)}",
    )
    return {
        "etl_run_id": run_id,
        "remaining_candidates": len(work),
        "loaded_encounters": loaded,
        "rejected": rejected,
        "tag_resolution_counts": dict(tag_status_counts),
    }


def individual_tags_apply_tagging(engine, work, events):
    currently_mapped = individual_tags_mapped_ids(
        engine, "Tagging Info", "harvest_translocation_summary"
    )
    work = work[~work["_sid"].isin(currently_mapped)].copy()
    if work.empty:
        return {"remaining_candidates": 0, "loaded": 0, "rejected": 0}
    run_id = audit_start_etl_run(engine, "TAGGING_INFO_PLATFORM", len(work))
    loaded = rejected = 0
    for i, (_, row) in enumerate(work.iterrows(), start=1):
        if i == 1 or i % 25 == 0 or i == len(work):
            print(f"  Tagging Info progress: {i:,}/{len(work):,}", flush=True)
        sid = row["_sid"]
        site = clean_clean_str(row.get("Site_Code"))
        ev = individual_tags_resolve_event(site, events)
        if ev["event_status"] != "RESOLVED":
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Tagging Info",
                sid,
                ev["event_status"],
                f"Cannot resolve a unique Harvest Event for Site_Code={site!r}.",
                row.to_dict(),
            )
            continue
        business = "|".join(
            (
                x
                for x in [
                    site,
                    clean_clean_str(row.get("Species")),
                    clean_clean_str(row.get("Agency")),
                    clean_clean_str(row.get("Release Pool")),
                ]
                if x
            )
        )
        try:
            fish_count = individual_tags_int_or_none(row.get("Count"))
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine, run_id, "Tagging Info", sid, "INVALID_FISH_COUNT", str(exc), row.to_dict()
            )
            continue
        try:
            with individual_tags_platform_savepoint(engine) as conn:
                summary_id = int(
                    conn.execute(
                        text("""
                            INSERT INTO irbs.harvest_translocation_summary (
                                harvest_event_id,
                                agency,
                                source_translocated,
                                translocated,
                                release_area_id,
                                source_release_pool,
                                species_id,
                                source_species_code,
                                fish_count,
                                weight_kg,
                                source_database,
                                source_table,
                                source_record_id,
                                source_site_code,
                                comments
                            )
                            OUTPUT INSERTED.harvest_translocation_summary_id
                            VALUES (
                                :event_id,
                                :agency,
                                :source_translocated,
                                :translocated,
                                NULL,
                                :source_release_pool,
                                NULL,
                                :source_species_code,
                                :fish_count,
                                :weight_kg,
                                :db,
                                N'Tagging Info',
                                :sid,
                                :site,
                                NULL
                            )
                        """),
                        {
                            "event_id": ev["event_id"],
                            "agency": clean_clean_str(row.get("Agency")),
                            "source_translocated": clean_clean_str(row.get("Translocated")),
                            "translocated": individual_tags_normalize_yes_no(
                                row.get("Translocated")
                            ),
                            "source_release_pool": clean_clean_str(row.get("Release Pool")),
                            "source_species_code": clean_clean_str(row.get("Species")),
                            "fish_count": fish_count,
                            "weight_kg": individual_tags_decimal_or_none(row.get("Weight_kg")),
                            "db": audit_SOURCE_DATABASE,
                            "sid": sid,
                            "site": site,
                        },
                    ).scalar_one()
                )
                audit_upsert_source_map(
                    conn,
                    "Tagging Info",
                    sid,
                    business,
                    "harvest_translocation_summary",
                    summary_id,
                    "EVENT_RESOLVED",
                    None,
                )
            loaded += 1
        except Exception as exc:
            rejected += 1
            audit_quarantine_row(
                engine,
                run_id,
                "Tagging Info",
                sid,
                "TAGGING_INFO_INCREMENTAL_LOAD_ERROR",
                str(exc),
                row.to_dict(),
            )
    audit_finish_etl_run(
        engine,
        run_id,
        "completed" if rejected == 0 else "completed_with_rejects",
        loaded,
        rejected,
        notes="release_area_id intentionally left NULL to match historical convention",
    )
    return {
        "etl_run_id": run_id,
        "remaining_candidates": len(work),
        "loaded": loaded,
        "rejected": rejected,
    }


@contextmanager
def individual_tags_platform_savepoint(connection):
    with connection.begin_nested():
        yield connection


# ============================================================================
# Jaw tagging observations and deployments
# ============================================================================


def jaw_numeric(value):
    """
    Safely convert a source value to float.

    Returns None for:
    - NULL
    - NaN
    - non-numeric text
    - infinity
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def jaw_normalize_sex(value):
    """
    Normalize only values whose meaning is defensible.

    F -> F
    M -> M

    Anything else remains unresolved in the normalized field,
    while source_sex preserves the raw value.
    """
    raw = clean_clean_str(value)
    if raw is None:
        return None
    upper = raw.upper()
    if upper == "F":
        return "F"
    if upper == "M":
        return "M"
    return None


def jaw_normalize_tag_code(value):
    """
    Convert source Jaw_Tag_Number into a stable textual representation.

    Examples:
        1428.0 -> "1428"
        1428   -> "1428"
        "1428" -> "1428"

    We preserve tag identity as text because tag codes are identifiers,
    not quantities.
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
    if isinstance(value, int):
        return str(value)
    text_value = str(value).strip()
    if not text_value:
        return None
    try:
        numeric_value = float(text_value)
        if numeric_value.is_integer():
            return str(int(numeric_value))
    except ValueError:
        pass
    return text_value


def jaw_quality_message_for_net(net_status: str, net_code: str | None) -> str:
    """
    Human-readable explanation for a loaded row whose Net parent
    could not be resolved.
    """
    if net_status == "SOURCE_NET_KEY_MISSING":
        return "Jaw Tags row has a valid Harvest Event but no Net_Number_Code. Individual was loaded at event level."
    if net_status == "TRUE_SOURCE_NET_ORPHAN":
        return f"Jaw Tags row has a valid Harvest Event and Net_Number_Code {net_code!r}, but no matching Net Data source row exists. Individual was loaded at event level."
    if net_status == "SOURCE_NET_EXISTS_NOT_LOADED":
        return "A matching source Net Data row exists, but no normalized HARVEST_NET_SET could be resolved. Individual was loaded at event level."
    if net_status == "AMBIGUOUS_TARGET_NET":
        return "Multiple normalized HARVEST_NET_SET rows match the Jaw Tags source net key. No arbitrary net was selected; individual was loaded at event level."
    return f"Jaw Tags net could not be resolved safely. Resolution status={net_status}."


def jaw_apply(engine, raw, raw_nets):
    source_count = len(raw)
    print(f"\nRaw Jaw Tags rows: {source_count:,}")
    if source_count == 0:
        raise RuntimeError("raw_ac.jaw_tags is empty. Run Step 16 before Step 19.")
    required = [
        "ID",
        "Site_Code",
        "Net_Number_Code",
        "Jaw_Tag_Number",
        "Species",
        "Sex",
        "Length_mm",
        "Weight_kg",
        "Fin_Clip",
    ]
    missing = [column for column in required if column not in raw.columns]
    if missing:
        raise RuntimeError(
            f"Missing required Jaw Tags columns: {missing}\nActual columns: {raw.columns.tolist()}"
        )
    missing_ids = int(raw["ID"].isna().sum())
    duplicate_ids = int(raw["ID"].duplicated(keep=False).sum())
    print(f"Missing source IDs   : {missing_ids:,}")
    print(f"Duplicate source IDs : {duplicate_ids:,}")
    if missing_ids != 0 or duplicate_ids != 0:
        raise RuntimeError(
            "Jaw Tags.ID is not a complete unique source-row identity. Do not continue until source identity is reviewed."
        )
    events = pd.read_sql_query(
        text("""
            SELECT
                harvest_event_id,
                source_site_code
            FROM irbs.harvest_event
            WHERE source_database=:source_database
            """),
        engine,
        params={"source_database": jaw_SOURCE_DATABASE},
    )
    event_map: dict[str, list[int]] = {}
    for _, event_row in events.iterrows():
        site = clean_clean_str(event_row["source_site_code"])
        if site is None:
            continue
        event_map.setdefault(site, []).append(int(event_row["harvest_event_id"]))
    nets = pd.read_sql_query(
        text("""
            SELECT
                harvest_net_set_id,
                harvest_event_id,
                source_net_number_code
            FROM irbs.harvest_net_set
            WHERE source_database=:source_database
            """),
        engine,
        params={"source_database": jaw_SOURCE_DATABASE},
    )
    net_map: dict[tuple[int, str], list[int]] = {}
    for _, net_row in nets.iterrows():
        net_code = clean_clean_str(net_row["source_net_number_code"])
        if net_code is None:
            continue
        key = (int(net_row["harvest_event_id"]), net_code)
        net_map.setdefault(key, []).append(int(net_row["harvest_net_set_id"]))
    source_net_keys: set[tuple[str, str]] = set()
    for _, net_row in raw_nets.iterrows():
        site = clean_clean_str(net_row["Site_Code"])
        net_code = clean_clean_str(net_row["Net_Number_Code"])
        if site is not None and net_code is not None:
            source_net_keys.add((site, net_code))
    raw["_normalized_tag_code"] = raw["Jaw_Tag_Number"].map(jaw_normalize_tag_code)
    tag_number_counts = (
        raw.loc[raw["_normalized_tag_code"].notna(), "_normalized_tag_code"]
        .value_counts()
        .to_dict()
    )
    duplicate_tag_codes = {tag_code for tag_code, count in tag_number_counts.items() if count > 1}
    existing_codes = engine.execute(
        text("SELECT tag_code FROM irbs.tag WHERE tag_type=N'JAW'")
    ).scalars()
    duplicate_tag_codes.update((jaw_normalize_tag_code(code) for code in existing_codes))
    duplicate_tag_rows = int(raw["_normalized_tag_code"].isin(duplicate_tag_codes).sum())
    print(f"Repeated Jaw Tag values : {len(duplicate_tag_codes):,}")
    print(f"Rows using repeated tags : {duplicate_tag_rows:,}")
    loaded_individuals = 0
    tags_created = 0
    deployments_created = 0
    rejected = 0
    quality_count = 0
    missing_tag_number = 0
    resolution_counts = {
        "RESOLVED": 0,
        "SOURCE_NET_KEY_MISSING": 0,
        "TRUE_SOURCE_NET_ORPHAN": 0,
        "SOURCE_NET_EXISTS_NOT_LOADED": 0,
        "AMBIGUOUS_TARGET_NET": 0,
    }
    with audit_platform_savepoint(engine) as conn:
        etl_run_id = conn.execute(
            text("""
                INSERT INTO irbs.etl_run
                (
                    source_database,
                    module,
                    phase,
                    started_at,
                    status,
                    source_row_count,
                    loaded_row_count,
                    rejected_row_count,
                    notes
                )
                OUTPUT INSERTED.etl_run_id
                VALUES
                (
                    :source_database,
                    N'HARVEST',
                    :phase,
                    SYSUTCDATETIME(),
                    N'RUNNING',
                    :source_count,
                    0,
                    0,
                    N'Milestone 3 Jaw Tags load'
                )
                """),
            {
                "source_database": jaw_SOURCE_DATABASE,
                "phase": jaw_PHASE,
                "source_count": source_count,
            },
        ).scalar_one()
        print(f"ETL run ID: {etl_run_id}")
        for _, row in raw.iterrows():
            source_record_id = clean_source_id_str(row["ID"])
            site_code = clean_clean_str(row["Site_Code"])
            net_code = clean_clean_str(row["Net_Number_Code"])
            species_code = clean_clean_str(row["Species"])
            jaw_tag_code = jaw_normalize_tag_code(row["Jaw_Tag_Number"])
            event_ids = event_map.get(site_code, [])
            if len(event_ids) == 0:
                conn.execute(
                    text("""
                        INSERT INTO irbs.etl_reject
                        (
                            etl_run_id,
                            source_table,
                            source_record_id,
                            error_code,
                            error_message
                        )
                        VALUES
                        (
                            :etl_run_id,
                            :source_table,
                            :source_record_id,
                            N'NO_EVENT_PARENT',
                            :error_message
                        )
                        """),
                    {
                        "etl_run_id": etl_run_id,
                        "source_table": jaw_SOURCE_TABLE,
                        "source_record_id": source_record_id,
                        "error_message": f"Jaw Tags Site_Code {site_code!r} does not resolve to a HARVEST_EVENT.",
                    },
                )
                rejected += 1
                continue
            if len(event_ids) > 1:
                conn.execute(
                    text("""
                        INSERT INTO irbs.etl_reject
                        (
                            etl_run_id,
                            source_table,
                            source_record_id,
                            error_code,
                            error_message
                        )
                        VALUES
                        (
                            :etl_run_id,
                            :source_table,
                            :source_record_id,
                            N'AMBIGUOUS_EVENT_PARENT',
                            :error_message
                        )
                        """),
                    {
                        "etl_run_id": etl_run_id,
                        "source_table": jaw_SOURCE_TABLE,
                        "source_record_id": source_record_id,
                        "error_message": f"Jaw Tags Site_Code {site_code!r} resolves to {len(event_ids)} HARVEST_EVENT rows. No arbitrary event was selected.",
                    },
                )
                rejected += 1
                continue
            harvest_event_id = event_ids[0]
            harvest_net_set_id = None
            if net_code is None:
                parent_level = "EVENT"
                net_status = "SOURCE_NET_KEY_MISSING"
            else:
                candidate_nets = net_map.get((harvest_event_id, net_code), [])
                if len(candidate_nets) == 1:
                    harvest_net_set_id = candidate_nets[0]
                    parent_level = "NET"
                    net_status = "RESOLVED"
                elif len(candidate_nets) > 1:
                    parent_level = "EVENT"
                    net_status = "AMBIGUOUS_TARGET_NET"
                elif (site_code, net_code) in source_net_keys:
                    parent_level = "EVENT"
                    net_status = "SOURCE_NET_EXISTS_NOT_LOADED"
                else:
                    parent_level = "EVENT"
                    net_status = "TRUE_SOURCE_NET_ORPHAN"
            source_sex = clean_clean_str(row["Sex"])
            sex = jaw_normalize_sex(row["Sex"])
            length_mm = jaw_numeric(row["Length_mm"])
            weight_kg = jaw_numeric(row["Weight_kg"])
            weight_g = weight_kg * 1000 if weight_kg is not None else None
            fin_clip = clean_clean_str(row["Fin_Clip"])
            source_comments = (
                clean_clean_str(row["Comments"]) if "Comments" in raw.columns else None
            )
            individual_id = conn.execute(
                text("""
                    INSERT INTO
                        irbs.harvest_individual_observation
                    (
                        harvest_event_id,
                        harvest_net_set_id,

                        harvest_catch_summary_id,
                        included_in_catch_count,

                        species_id,
                        source_species_code,

                        observation_role,
                        source_individual_id,

                        length_mm,
                        weight_g,

                        source_sex,
                        sex,

                        fin_clip,

                        parent_resolution_level,
                        event_resolution_status,
                        net_resolution_status,

                        source_database,
                        source_table,
                        source_record_id,
                        source_site_code,
                        source_net_number_code,

                        comments
                    )
                    OUTPUT
                        INSERTED.harvest_individual_observation_id
                    VALUES
                    (
                        :harvest_event_id,
                        :harvest_net_set_id,

                        NULL,
                        NULL,

                        NULL,
                        :source_species_code,

                        N'TAGGED',
                        NULL,

                        :length_mm,
                        :weight_g,

                        :source_sex,
                        :sex,

                        :fin_clip,

                        :parent_resolution_level,
                        N'RESOLVED',
                        :net_resolution_status,

                        :source_database,
                        :source_table,
                        :source_record_id,
                        :source_site_code,
                        :source_net_number_code,

                        :comments
                    )
                    """),
                {
                    "harvest_event_id": harvest_event_id,
                    "harvest_net_set_id": harvest_net_set_id,
                    "source_species_code": species_code,
                    "length_mm": length_mm,
                    "weight_g": weight_g,
                    "source_sex": source_sex,
                    "sex": sex,
                    "fin_clip": fin_clip,
                    "parent_resolution_level": parent_level,
                    "net_resolution_status": net_status,
                    "source_database": jaw_SOURCE_DATABASE,
                    "source_table": jaw_SOURCE_TABLE,
                    "source_record_id": source_record_id,
                    "source_site_code": site_code,
                    "source_net_number_code": net_code,
                    "comments": source_comments,
                },
            ).scalar_one()
            loaded_individuals += 1
            conn.execute(
                text("""
                    INSERT INTO irbs.source_record_map
                    (
                        source_database,
                        source_table,
                        source_record_id,
                        target_table,
                        target_record_id,
                        resolution_type
                    )
                    VALUES
                    (
                        :source_database,
                        :source_table,
                        :source_record_id,
                        N'harvest_individual_observation',
                        :target_record_id,
                        :resolution_type
                    )
                    """),
                {
                    "source_database": jaw_SOURCE_DATABASE,
                    "source_table": jaw_SOURCE_TABLE,
                    "source_record_id": source_record_id,
                    "target_record_id": int(individual_id),
                    "resolution_type": (
                        "NET_RESOLVED" if net_status == "RESOLVED" else "EVENT_FALLBACK"
                    ),
                },
            )
            if net_status != "RESOLVED":
                issue_message = jaw_quality_message_for_net(net_status, net_code)
                business_key = f"{site_code}|{net_code}" if net_code is not None else site_code
                conn.execute(
                    text("""
                        INSERT INTO irbs.etl_quality_issue
                        (
                            etl_run_id,
                            severity,
                            source_table,
                            source_record_id,
                            source_business_key,
                            issue_code,
                            issue_message,
                            target_table,
                            target_record_id
                        )
                        VALUES
                        (
                            :etl_run_id,
                            N'WARNING',
                            :source_table,
                            :source_record_id,
                            :source_business_key,
                            :issue_code,
                            :issue_message,
                            N'harvest_individual_observation',
                            :target_record_id
                        )
                        """),
                    {
                        "etl_run_id": etl_run_id,
                        "source_table": jaw_SOURCE_TABLE,
                        "source_record_id": source_record_id,
                        "source_business_key": business_key,
                        "issue_code": net_status,
                        "issue_message": issue_message,
                        "target_record_id": int(individual_id),
                    },
                )
                quality_count += 1
            resolution_counts[net_status] += 1
            if jaw_tag_code is None:
                missing_tag_number += 1
                conn.execute(
                    text("""
                        INSERT INTO irbs.etl_quality_issue
                        (
                            etl_run_id,
                            severity,
                            source_table,
                            source_record_id,
                            source_business_key,
                            issue_code,
                            issue_message,
                            target_table,
                            target_record_id
                        )
                        VALUES
                        (
                            :etl_run_id,
                            N'WARNING',
                            :source_table,
                            :source_record_id,
                            :source_business_key,
                            N'MISSING_TAG_NUMBER',
                            :issue_message,
                            N'harvest_individual_observation',
                            :target_record_id
                        )
                        """),
                    {
                        "etl_run_id": etl_run_id,
                        "source_table": jaw_SOURCE_TABLE,
                        "source_record_id": source_record_id,
                        "source_business_key": site_code,
                        "issue_message": "Jaw Tags source row has no Jaw_Tag_Number. Individual was preserved but no TAG or HARVEST_TAG_DEPLOYMENT was created.",
                        "target_record_id": int(individual_id),
                    },
                )
                quality_count += 1
                continue
            tag_id = conn.execute(
                text("""
                    INSERT INTO irbs.tag
                    (
                        tag_code,
                        tag_type,
                        notes
                    )
                    OUTPUT
                        INSERTED.tag_id
                    VALUES
                    (
                        :tag_code,
                        N'JAW',
                        :notes
                    )
                    """),
                {
                    "tag_code": jaw_tag_code,
                    "notes": f"Created from Jaw Tags source row {source_record_id}. Jaw tag-number uniqueness/reuse remains under source review.",
                },
            ).scalar_one()
            tags_created += 1
            deployment_id = conn.execute(
                text("""
                    INSERT INTO irbs.harvest_tag_deployment
                    (
                        harvest_individual_observation_id,
                        tag_id,

                        source_tag_number,
                        deployment_role,

                        deployment_datetime,
                        deployment_time_basis,

                        status,

                        source_database,
                        source_table,
                        source_record_id,

                        comments
                    )
                    OUTPUT
                        INSERTED.harvest_tag_deployment_id
                    VALUES
                    (
                        :individual_id,
                        :tag_id,

                        :source_tag_number,
                        N'PRIMARY',

                        NULL,
                        N'UNKNOWN',

                        NULL,

                        :source_database,
                        :source_table,
                        :source_record_id,

                        :comments
                    )
                    """),
                {
                    "individual_id": int(individual_id),
                    "tag_id": int(tag_id),
                    "source_tag_number": jaw_tag_code,
                    "source_database": jaw_SOURCE_DATABASE,
                    "source_table": jaw_SOURCE_TABLE,
                    "source_record_id": source_record_id,
                    "comments": source_comments,
                },
            ).scalar_one()
            deployments_created += 1
            if jaw_tag_code in duplicate_tag_codes:
                conn.execute(
                    text("""
                        INSERT INTO irbs.etl_quality_issue
                        (
                            etl_run_id,
                            severity,
                            source_table,
                            source_record_id,
                            source_business_key,
                            issue_code,
                            issue_message,
                            target_table,
                            target_record_id
                        )
                        VALUES
                        (
                            :etl_run_id,
                            N'WARNING',
                            :source_table,
                            :source_record_id,
                            :source_business_key,
                            N'DUPLICATE_JAW_TAG_NUMBER',
                            :issue_message,
                            N'harvest_tag_deployment',
                            :target_record_id
                        )
                        """),
                    {
                        "etl_run_id": etl_run_id,
                        "source_table": jaw_SOURCE_TABLE,
                        "source_record_id": source_record_id,
                        "source_business_key": jaw_tag_code,
                        "issue_message": f"Jaw tag number {jaw_tag_code!r} occurs in {tag_number_counts[jaw_tag_code]} Jaw Tags source rows. Source rows were preserved as separate tag deployments pending confirmation of physical tag-number reuse.",
                        "target_record_id": int(deployment_id),
                    },
                )
                quality_count += 1
        if loaded_individuals + rejected != source_count:
            raise RuntimeError(
                f"\nJaw Tags reconciliation failed.\nSource     : {source_count:,}\nLoaded     : {loaded_individuals:,}\nRejected   : {rejected:,}\nAccounted  : {loaded_individuals + rejected:,}"
            )
        if deployments_created + missing_tag_number != loaded_individuals:
            raise RuntimeError(
                f"\nJaw Tags deployment reconciliation failed.\nIndividuals       : {loaded_individuals:,}\nDeployments       : {deployments_created:,}\nMissing tag number: {missing_tag_number:,}"
            )
        if tags_created != deployments_created:
            raise RuntimeError(
                f"\nJaw Tags TAG/deployment reconciliation failed.\nTAG rows    : {tags_created:,}\nDeployments : {deployments_created:,}"
            )
        conn.execute(
            text("""
                UPDATE irbs.etl_run
                SET
                    completed_at =
                        SYSUTCDATETIME(),

                    status =
                        N'SUCCESS',

                    loaded_row_count =
                        :loaded,

                    rejected_row_count =
                        :rejected,

                    notes =
                        :notes

                WHERE
                    etl_run_id =
                        :etl_run_id
                """),
            {
                "loaded": loaded_individuals,
                "rejected": rejected,
                "notes": f"Milestone 3 Jaw Tags load complete. TAG rows created={tags_created}; deployments created={deployments_created}; missing tag numbers={missing_tag_number}; quality issues={quality_count}.",
                "etl_run_id": etl_run_id,
            },
        )
    return {
        "loaded": loaded_individuals,
        "rejected": rejected,
        "quality_issues": quality_count,
        "tags": tags_created,
        "deployments": deployments_created,
    }


# ============================================================================
# Event and tag deployment lookups
# ============================================================================


def recapture_lookup_read_df(engine, sql: str, params: dict | None = None) -> pd.DataFrame:
    return pd.read_sql_query(text(sql), engine, params=params or {})


def recapture_lookup_norm_tag(v: Any) -> str | None:
    s = clean_clean_str(v)
    if s is None:
        return None
    if re.fullmatch("\\d+\\.0+", s):
        return s.split(".", 1)[0]
    return s


def recapture_lookup_load_events(engine):
    df = recapture_lookup_read_df(
        engine,
        """
        SELECT source_site_code, harvest_event_id
        FROM irbs.harvest_event
        WHERE source_database=:db
        """,
        {"db": recapture_lookup_SOURCE_DATABASE},
    )
    out = defaultdict(list)
    for _, r in df.iterrows():
        site = clean_clean_str(r["source_site_code"])
        if site:
            out[site].append(int(r["harvest_event_id"]))
    return out


def recapture_lookup_load_deployments(engine):
    df = recapture_lookup_read_df(
        engine,
        """
        SELECT
            d.harvest_tag_deployment_id,
            d.tag_id,
            d.source_tag_number,
            d.source_table,
            t.tag_code,
            t.tag_type
        FROM irbs.harvest_tag_deployment d
        JOIN irbs.tag t ON t.tag_id=d.tag_id
        WHERE d.source_database=:db
        """,
        {"db": recapture_lookup_SOURCE_DATABASE},
    )
    out = defaultdict(list)
    for _, r in df.iterrows():
        code = recapture_lookup_norm_tag(r["source_tag_number"]) or recapture_lookup_norm_tag(
            r["tag_code"]
        )
        ttype = clean_clean_str(r["tag_type"])
        if code and ttype:
            out[ttype.upper(), code].append(
                {
                    "deployment_id": int(r["harvest_tag_deployment_id"]),
                    "tag_id": int(r["tag_id"]),
                    "source_table": clean_clean_str(r["source_table"]),
                }
            )
    return out


# ============================================================================
# Recaptured Fish identity checks and inserts
# ============================================================================


def recaptured_value(x):
    try:
        if x is None or pd.isna(x):
            return None
    except (TypeError, ValueError):
        pass
    return clean_clean_str(x)


def recaptured_as_int(x):
    """Parse SQL integer IDs exported through pandas CSV (e.g. '1.0').

    Never silently truncate a fractional ID, which could link to the wrong row.
    """
    v = recaptured_value(x)
    if v is None:
        return None
    try:
        n = Decimal(v)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid SQL integer ID {v!r}") from exc
    if not n.is_finite() or n != n.to_integral_value():
        raise ValueError(f"Non-integral SQL integer ID {v!r}")
    return int(n)


def recaptured_decimal(x):
    v = recaptured_value(x)
    if v is None:
        return None
    try:
        n = Decimal(v)
    except (InvalidOperation, ValueError):
        raise ValueError(f"Invalid numeric measurement {v!r}")
    if not n.is_finite():
        raise ValueError(f"Non-finite measurement {v!r}")
    return n


def recaptured_removed_value(released):
    """Map Released to Removed only when the inference is justified.

    Y -> not removed; N -> removed. Unknown and empty are SQL NULL,
    never an invented Y/N decision. The original Released value is
    preserved in comments when it is nonbinary.
    """
    v = (recaptured_value(released) or "").strip().upper()
    if v == "Y":
        return ("N", False)
    if v == "N":
        return ("Y", True)
    if v in {"", "UNKNOWN"}:
        return (None, None)
    raise ValueError(f"Unexpected Released value: {released!r}")


def recaptured_one(conn, sql, params):
    return int(conn.execute(text(sql), params).scalar_one())


def recaptured_count(conn, sql, params):
    return int(conn.execute(text(sql), params).scalar_one())


def recaptured_assure_fresh(conn, m):
    """Fail closed if source or relationships changed after preflight."""
    sid = recaptured_value(m["source_record_id"])
    base = {"db": recaptured_DB, "src": recaptured_SOURCE, "sid": sid}
    if recaptured_count(
        conn,
        """SELECT COUNT(*) FROM irbs.source_record_map
        WHERE source_database=:db AND source_table=:src AND source_record_id=:sid""",
        base,
    ):
        raise RuntimeError(f"{sid}: source mapping appeared since preflight")
    if recaptured_count(
        conn,
        """SELECT COUNT(*) FROM irbs.harvest_tag_encounter
        WHERE source_database=:db AND source_table=:src AND source_record_id=:sid""",
        base,
    ):
        raise RuntimeError(f"{sid}: encounter appeared since preflight")
    if recaptured_count(
        conn,
        """SELECT COUNT(*) FROM irbs.harvest_individual_observation
        WHERE source_database=:db AND source_table=:src AND source_record_id=:sid""",
        base,
    ):
        raise RuntimeError(f"{sid}: individual observation appeared since preflight")
    if m["action"] == "READY_ALIAS":
        target = recaptured_as_int(m["canonical_encounter_id"])
        if target is None:
            raise RuntimeError(f"{sid}: missing canonical alias target")
        matches = recaptured_count(
            conn,
            """SELECT COUNT(*) FROM irbs.harvest_tag_encounter e
            JOIN irbs.source_record_map sm
              ON sm.target_table=N'harvest_tag_encounter'
             AND sm.target_record_id=e.harvest_tag_encounter_id
             AND sm.source_database=:db
             AND sm.source_table=N'Jaw_Tag_Recaptures'
            WHERE e.harvest_tag_encounter_id=:target""",
            {"target": target, "db": recaptured_DB},
        )
        if matches != 1:
            raise RuntimeError(f"{sid}: historical alias lineage is no longer exactly one-to-one")
        return
    ev = recaptured_as_int(m["harvest_event_id"])
    dep = recaptured_as_int(m["harvest_tag_deployment_id"])
    tag = recaptured_as_int(m["tag_id"])
    if any((v is None for v in (ev, dep, tag))):
        raise RuntimeError(f"{sid}: missing required parent ID")
    if (
        recaptured_count(
            conn,
            """SELECT COUNT(*) FROM irbs.harvest_event
        WHERE harvest_event_id=:ev AND source_database=:db AND source_site_code=:site""",
            {"ev": ev, "db": recaptured_DB, "site": recaptured_value(m["site_code"])},
        )
        != 1
    ):
        raise RuntimeError(f"{sid}: event parent changed")
    dep_rows = conn.execute(
        text("""SELECT d.source_tag_number, t.tag_code, t.tag_type
        FROM irbs.harvest_tag_deployment d JOIN irbs.tag t ON t.tag_id=d.tag_id
        WHERE d.harvest_tag_deployment_id=:dep AND d.tag_id=:tag
          AND d.source_database=:db"""),
        {"dep": dep, "tag": tag, "db": recaptured_DB},
    ).fetchall()
    if len(dep_rows) != 1:
        raise RuntimeError(f"{sid}: deployment identity changed")
    dep_row = dep_rows[0]

    def norm_tag(x):
        s = recaptured_value(x)
        return s[:-2] if s is not None and s.endswith(".0") and s[:-2].isdigit() else s

    resolved_code = norm_tag(dep_row[0]) or norm_tag(dep_row[1])
    if (recaptured_value(dep_row[2]) or "").upper() != (
        recaptured_value(m["primary_tag_type"]) or ""
    ).upper() or resolved_code != norm_tag(m["primary_tag_number"]):
        raise RuntimeError(f"{sid}: deployment tag code/type changed")
    if recaptured_count(
        conn,
        """SELECT COUNT(*) FROM irbs.harvest_tag_encounter
        WHERE harvest_event_id=:ev AND harvest_tag_deployment_id=:dep""",
        {"ev": ev, "dep": dep},
    ):
        raise RuntimeError(f"{sid}: matching event/deployment encounter already exists")


def recaptured_insert_map(conn, m, encounter_id, resolution):
    sid = recaptured_value(m["source_record_id"])
    business = "|".join(
        filter(
            None,
            [
                recaptured_value(m["site_code"]),
                recaptured_value(m["primary_tag_number"]),
                recaptured_value(m.get("source_individual_id")),
            ],
        )
    )
    conn.execute(
        text("""INSERT INTO irbs.source_record_map
        (source_database, source_table, source_record_id, source_business_key,
         target_table, target_record_id, resolution_type, notes)
        VALUES (:db, :src, :sid, :business, N'harvest_tag_encounter',
                :target, :resolution, NULL)"""),
        {
            "db": recaptured_DB,
            "src": recaptured_SOURCE,
            "sid": sid,
            "business": business or None,
            "target": encounter_id,
            "resolution": resolution,
        },
    )


def recaptured_insert_new(conn, m, raw):
    sid = recaptured_value(m["source_record_id"])
    site = recaptured_value(raw["Site_Code"])
    if site != recaptured_value(m["site_code"]):
        raise RuntimeError(f"{sid}: site code changed")
    released = recaptured_value(raw["Released"])
    if released != recaptured_value(m.get("released")):
        raise RuntimeError(f"{sid}: release status changed")
    source_removed, removed = recaptured_removed_value(released)
    length = recaptured_decimal(raw["Length"])
    weight_kg = recaptured_decimal(raw["Weight"])
    if length != recaptured_decimal(m.get("length")) or weight_kg != recaptured_decimal(
        m.get("weight")
    ):
        raise RuntimeError(f"{sid}: measurements changed")
    if recaptured_value(raw["Species"]) != recaptured_value(m.get("species")):
        raise RuntimeError(f"{sid}: species changed")
    source_comments = recaptured_value(raw["Comments"])
    if released and released.strip().upper() not in {"Y", "N"}:
        source_comments = f"Source Released: {released}" + (
            f" | {source_comments}" if source_comments else ""
        )
    params = {
        "ev": recaptured_as_int(m["harvest_event_id"]),
        "db": recaptured_DB,
        "src": recaptured_SOURCE,
        "sid": sid,
        "site": site,
        "species": recaptured_value(raw["Species"]),
        "id_number": recaptured_value(raw["ID_Number"]),
        "length": length,
        "weight_g": None if weight_kg is None else weight_kg * Decimal("1000"),
        "source_removed": source_removed,
        "removed": removed,
        "comments": source_comments,
        "tag": recaptured_as_int(m["tag_id"]),
        "dep": recaptured_as_int(m["harvest_tag_deployment_id"]),
        "tag_number": recaptured_value(m["primary_tag_number"]),
    }
    obs_id = recaptured_one(
        conn,
        """INSERT INTO irbs.harvest_individual_observation (
        harvest_event_id, harvest_net_set_id, harvest_catch_summary_id,
        included_in_catch_count, species_id, source_species_code,
        observation_role, source_individual_id, length_mm, fork_length_mm,
        length_etf_mm, girth_mm, weight_g, gonad_weight_g, source_sex,
        sex, source_removed, removed, spawning_scars, gonad_stage, fin_clip,
        source_disposition, disposition, parent_resolution_level,
        event_resolution_status, net_resolution_status, source_database,
        source_table, source_record_id, source_site_code, source_net_number_code,
        comments)
        OUTPUT INSERTED.harvest_individual_observation_id
        VALUES (:ev, NULL, NULL, NULL, NULL, :species,
        N'tag_recapture', :id_number, :length, NULL, NULL, NULL,
        :weight_g, NULL, NULL, NULL, :source_removed, :removed,
        NULL, NULL, NULL, NULL, NULL, N'EVENT', N'RESOLVED',
        N'NOT_APPLICABLE', :db, :src, :sid, :site, NULL, :comments)""",
        params,
    )
    params["obs"] = obs_id
    encounter_id = recaptured_one(
        conn,
        """INSERT INTO irbs.harvest_tag_encounter (
        harvest_event_id, harvest_individual_observation_id, tag_id,
        harvest_tag_deployment_id, source_tag_number, encounter_type,
        source_removed, tag_removed, source_status, tag_status,
        event_resolution_status, tag_resolution_status, source_database,
        source_table, source_record_id, source_site_code, comments)
        OUTPUT INSERTED.harvest_tag_encounter_id
        VALUES (:ev, :obs, :tag, :dep, :tag_number, N'RECAPTURE',
        :source_removed, :removed, NULL, NULL, N'RESOLVED',
        N'RESOLVED_DEPLOYMENT', :db, :src, :sid, :site, :comments)""",
        params,
    )
    recaptured_insert_map(conn, m, encounter_id, "EVENT_AND_TAG_RESOLVED")
    return encounter_id


# ============================================================================
# Strict incremental SeaCarp rules
# ============================================================================


def seacarp_incremental_val(x):
    try:
        if x is None or pd.isna(x):
            return None
    except (TypeError, ValueError):
        pass
    return clean_clean_str(x)


def seacarp_incremental_numeric(x):
    s = seacarp_incremental_val(x)
    if s is None:
        return None
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid numeric value: {s!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Nonfinite numeric value: {s!r}")
    return d


def seacarp_incremental_integral(x):
    d = seacarp_incremental_numeric(x)
    if d is None or d != d.to_integral_value():
        raise ValueError(f"Nonintegral or missing integer ID: {x!r}")
    return int(d)


def seacarp_incremental_num_string(x):
    d = seacarp_incremental_numeric(x)
    return None if d is None else format(d.normalize(), "f")


def seacarp_incremental_prepared_params(row, conventions):
    """Prepare native Python/SQL Server bind values; reject nonfinite values.

    Pandas turns optional None values into float('nan') during DataFrame
    construction / iterrows(). SQL Server pyodbc rejects NaN, so every
    OPTIONAL source field is explicitly converted to None (SQL NULL).
    Required fields must remain populated. Decimal values are kept finite.
    """

    def required_text(name):
        x = seacarp_incremental_val(row[name])
        if x is None:
            raise ValueError(f"{row['source_record_id']}: required {name} is missing")
        return x

    def required_number(name):
        x = seacarp_incremental_numeric(row[name])
        if x is None:
            raise ValueError(f"{row['source_record_id']}: required {name} is missing")
        return x

    params = {
        "ev": seacarp_incremental_integral(row["harvest_event_id"]),
        "site": required_text("site_code"),
        "db": seacarp_incremental_DB,
        "src": seacarp_incremental_SRC,
        "sid": required_text("source_record_id"),
        "ident": required_text("source_individual_id"),
        "species": required_text("species"),
        "src_sex": required_text("source_sex"),
        "sex": required_text("sex"),
        "length": required_number("length_mm"),
        "weight": required_number("weight_g"),
        "gonad_weight": required_number("gonad_weight_g"),
        "gonad_stage": seacarp_incremental_val(row["gonad_stage"]),
        "comments": seacarp_incremental_val(row["comments"]),
        "role": seacarp_incremental_val(conventions["observation_role"]),
        "parent": seacarp_incremental_val(conventions["parent_resolution_level"]),
        "event_status": seacarp_incremental_val(conventions["event_resolution_status"]),
        "net_status": seacarp_incremental_val(conventions["net_resolution_status"]),
        "resolution": seacarp_incremental_val(conventions["resolution_type"]),
    }
    for field, value in params.items():
        if value is None:
            continue
        try:
            missing = pd.isna(value)
        except (TypeError, ValueError):
            missing = False
        if missing or (isinstance(value, Decimal) and (not value.is_finite())):
            raise ValueError(f"{params['sid']}: invalid SQL bind value for {field}: {value!r}")
    return params


def seacarp_incremental_insert_one(conn, row, params):
    obs_id = seacarp_incremental_integral(
        conn.execute(
            text("""INSERT INTO irbs.harvest_individual_observation
      (harvest_event_id, harvest_net_set_id, harvest_catch_summary_id,
       included_in_catch_count, species_id, source_species_code,
       observation_role, source_individual_id, length_mm, fork_length_mm,
       length_etf_mm, girth_mm, weight_g, gonad_weight_g, source_sex,
       sex, source_removed, removed, spawning_scars, gonad_stage, fin_clip,
       source_disposition, disposition, parent_resolution_level,
       event_resolution_status, net_resolution_status, source_database,
       source_table, source_record_id, source_site_code, source_net_number_code,
       comments)
      OUTPUT INSERTED.harvest_individual_observation_id
      VALUES (:ev, NULL, NULL, NULL, NULL, :species,
       :role, :ident, :length, NULL, NULL, NULL,
       :weight, :gonad_weight, :src_sex,
       :sex, NULL, NULL, NULL, :gonad_stage, NULL,
       NULL, NULL, :parent, :event_status, :net_status, :db,
       :src, :sid, :site, NULL, :comments)"""),
            params,
        ).scalar_one()
    )
    business_key = "|".join(
        [row["site_code"], row["source_individual_id"], row["source_record_id"]]
    )
    conn.execute(
        text("""INSERT INTO irbs.source_record_map
      (source_database, source_table, source_record_id, source_business_key,
       target_table, target_record_id, resolution_type, notes)
      VALUES (:db,:src,:sid,:business, N'harvest_individual_observation',
              :target,:resolution,:note)"""),
        {
            **params,
            "business": business_key,
            "target": obs_id,
            "note": f"Platform immutable Access snapshot; source context in raw_ac.{seacarp_incremental_SNAP} ID={row['source_record_id']}.",
        },
    )
    return obs_id


# ============================================================================
# Original full SeaCarp rules for separately approved test retries
# ============================================================================


def seacarp_original_numeric(value):
    """
    Return finite Python float or None.
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def seacarp_original_identifier(value):
    """
    Normalize identifier-like Access values without adding '.0'.
    """
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
    value_text = str(value).strip()
    if not value_text:
        return None
    try:
        number = float(value_text)
        if number.is_integer():
            return str(int(number))
    except ValueError:
        pass
    return value_text


def seacarp_original_normalize_sex(value):
    """
    Only normalize semantics that are certain.

    F/f -> F
    M/m -> M

    Other values such as:
        .
        I
        IF
        IM
        NA

    remain preserved in source_sex and yield sex=NULL.
    """
    raw = clean_clean_str(value)
    if raw is None:
        return None
    upper = raw.upper()
    if upper == "F":
        return "F"
    if upper == "M":
        return "M"
    return None


def seacarp_original_valid_measurement(value):
    """
    Optional biological measurement.

    Missing -> None.

    Nonnumeric/negative values return None and are separately
    captured as QA when a source value was actually present.
    """
    number = seacarp_original_numeric(value)
    if number is None:
        return None
    if number < 0:
        return None
    return number


def seacarp_original_source_value_present(value):
    if value is None:
        return False
    try:
        if pd.isna(value):
            return False
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        return bool(value.strip())
    return True


def seacarp_original_insert_quality_issue(
    conn,
    *,
    etl_run_id,
    source_record_id,
    source_business_key,
    issue_code,
    issue_message,
    target_record_id,
):
    """
    Add a non-blocking quality/integration warning.
    """
    conn.execute(
        text("""
            INSERT INTO irbs.etl_quality_issue
            (
                etl_run_id,
                severity,
                source_table,
                source_record_id,
                source_business_key,
                issue_code,
                issue_message,
                target_table,
                target_record_id
            )
            VALUES
            (
                :etl_run_id,
                N'WARNING',
                :source_table,
                :source_record_id,
                :source_business_key,
                :issue_code,
                :issue_message,
                N'harvest_individual_observation',
                :target_record_id
            )
            """),
        {
            "etl_run_id": etl_run_id,
            "source_table": seacarp_original_SOURCE_TABLE,
            "source_record_id": source_record_id,
            "source_business_key": source_business_key,
            "issue_code": issue_code,
            "issue_message": issue_message,
            "target_record_id": int(target_record_id),
        },
    )


def seacarp_original_insert_reject(
    conn, *, etl_run_id, source_record_id, error_code, error_message
):
    conn.execute(
        text("""
            INSERT INTO irbs.etl_reject
            (
                etl_run_id,
                source_table,
                source_record_id,
                error_code,
                error_message
            )
            VALUES
            (
                :etl_run_id,
                :source_table,
                :source_record_id,
                :error_code,
                :error_message
            )
            """),
        {
            "etl_run_id": etl_run_id,
            "source_table": seacarp_original_SOURCE_TABLE,
            "source_record_id": source_record_id,
            "error_code": error_code,
            "error_message": error_message,
        },
    )


def seacarp_original_apply(engine, raw):
    source_count = len(raw)
    print(f"\nRaw SeaCarp Updated rows: {source_count:,}")
    if source_count == 0:
        raise RuntimeError("raw_ac.seacarp_updated is empty. Run Step 34 first.")
    required = [
        "ID",
        "Site_Code",
        "ID_Number",
        "ID_Number_Standardized",
        "Species",
        "Sex",
        "Length_mm",
        "Weight_g",
        "Gonad_Weight_g",
        "Gonad_Stage",
        "Age_PS",
        "Age_PC",
        "Age_PS_PC_Combined",
        "Jaw_Tag",
    ]
    missing_columns = [column for column in required if column not in raw.columns]
    if missing_columns:
        raise RuntimeError(
            f"Missing required SeaCarp columns: {missing_columns}\nActual columns: {raw.columns.tolist()}"
        )
    missing_ids = int(raw["ID"].isna().sum())
    duplicate_ids = int(raw["ID"].duplicated(keep=False).sum())
    print(f"Missing source IDs   : {missing_ids:,}")
    print(f"Duplicate source IDs : {duplicate_ids:,}")
    if missing_ids or duplicate_ids:
        raise RuntimeError("SeaCarp Updated.ID is not a complete unique source identity.")
    events = pd.read_sql_query(
        text("""
            SELECT
                harvest_event_id,
                source_site_code
            FROM irbs.harvest_event
            WHERE source_database=:source_database
            """),
        engine,
        params={"source_database": seacarp_original_SOURCE_DATABASE},
    )
    event_map = {}
    for _, event_row in events.iterrows():
        site_code = clean_clean_str(event_row["source_site_code"])
        if site_code is None:
            continue
        event_map.setdefault(site_code, []).append(int(event_row["harvest_event_id"]))
    species = pd.read_sql_query(
        text("""
            SELECT
                species_id,
                fishcode_4,
                fishcode_3
            FROM irbs.species
            """),
        engine,
    )
    species_map = {}
    for _, species_row in species.iterrows():
        species_id = int(species_row["species_id"])
        for column in ["fishcode_4", "fishcode_3"]:
            code = clean_clean_str(species_row[column])
            if code is None:
                continue
            code = code.upper()
            species_map.setdefault(code, set()).add(species_id)
    loaded = 0
    rejected = 0
    no_site_code = 0
    no_event_parent = 0
    ambiguous_event_parent = 0
    age_ps_count = 0
    age_pc_count = 0
    age_combined_count = 0
    quality_count = 0
    species_resolved = 0
    species_deferred = 0
    species_ambiguous = 0
    unresolved_sex = 0
    jaw_tag_deferred = 0
    invalid_measurements = 0
    invalid_age_values = 0
    with audit_platform_savepoint(engine) as conn:
        etl_run_id = conn.execute(
            text("""
                INSERT INTO irbs.etl_run
                (
                    source_database,
                    module,
                    phase,
                    started_at,
                    status,
                    source_row_count,
                    loaded_row_count,
                    rejected_row_count,
                    notes
                )
                OUTPUT INSERTED.etl_run_id
                VALUES
                (
                    :source_database,
                    N'HARVEST',
                    :phase,
                    SYSUTCDATETIME(),
                    N'RUNNING',
                    :source_count,
                    0,
                    0,
                    N'Milestone 4C SeaCarp Updated load'
                )
                """),
            {
                "source_database": seacarp_original_SOURCE_DATABASE,
                "phase": seacarp_original_PHASE,
                "source_count": source_count,
            },
        ).scalar_one()
        print(f"ETL run ID: {etl_run_id}")
        for _, row in raw.iterrows():
            source_record_id = clean_source_id_str(row["ID"])
            site_code = clean_clean_str(row["Site_Code"])
            if site_code is None:
                seacarp_original_insert_reject(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    error_code="NO_EVENT_PARENT",
                    error_message="SeaCarp Updated row has no Site_Code, so a required HARVEST_EVENT parent cannot be established without inference.",
                )
                no_site_code += 1
                rejected += 1
                continue
            event_ids = event_map.get(site_code, [])
            if len(event_ids) == 0:
                seacarp_original_insert_reject(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    error_code="NO_EVENT_PARENT",
                    error_message=f"SeaCarp Updated Site_Code {site_code!r} does not resolve to an existing HARVEST_EVENT. No legacy event was fabricated.",
                )
                no_event_parent += 1
                rejected += 1
                continue
            if len(event_ids) > 1:
                seacarp_original_insert_reject(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    error_code="AMBIGUOUS_EVENT_PARENT",
                    error_message=f"SeaCarp Updated Site_Code {site_code!r} resolves to {len(event_ids)} HARVEST_EVENT rows. No arbitrary parent was selected.",
                )
                ambiguous_event_parent += 1
                rejected += 1
                continue
            harvest_event_id = event_ids[0]
            standardized_id = seacarp_original_identifier(row["ID_Number_Standardized"])
            source_id_number = seacarp_original_identifier(row["ID_Number"])
            source_individual_id = (
                standardized_id if standardized_id is not None else source_id_number
            )
            source_species_code = clean_clean_str(row["Species"])
            species_id = None
            species_resolution = None
            if source_species_code is not None:
                candidate_species = species_map.get(source_species_code.upper(), set())
                if len(candidate_species) == 1:
                    species_id = int(next(iter(candidate_species)))
                    species_resolution = "RESOLVED"
                    species_resolved += 1
                elif len(candidate_species) == 0:
                    species_resolution = "NOT_FOUND"
                    species_deferred += 1
                else:
                    species_resolution = "AMBIGUOUS"
                    species_ambiguous += 1
            source_sex = clean_clean_str(row["Sex"])
            sex = seacarp_original_normalize_sex(row["Sex"])
            length_mm = seacarp_original_valid_measurement(row["Length_mm"])
            weight_g = seacarp_original_valid_measurement(row["Weight_g"])
            gonad_weight_g = seacarp_original_valid_measurement(row["Gonad_Weight_g"])
            gonad_stage = clean_clean_str(row["Gonad_Stage"])
            individual_id = conn.execute(
                text("""
                    INSERT INTO
                        irbs.harvest_individual_observation
                    (
                        harvest_event_id,
                        harvest_net_set_id,
                        harvest_catch_summary_id,
                        included_in_catch_count,

                        species_id,
                        source_species_code,

                        observation_role,
                        source_individual_id,

                        length_mm,
                        fork_length_mm,
                        length_etf_mm,
                        girth_mm,
                        weight_g,

                        gonad_weight_g,

                        source_sex,
                        sex,

                        source_removed,
                        removed,
                        spawning_scars,
                        gonad_stage,
                        fin_clip,

                        source_disposition,
                        disposition,

                        parent_resolution_level,
                        event_resolution_status,
                        net_resolution_status,

                        source_database,
                        source_table,
                        source_record_id,
                        source_site_code,
                        source_net_number_code,

                        comments
                    )
                    OUTPUT
                        INSERTED.harvest_individual_observation_id
                    VALUES
                    (
                        :harvest_event_id,
                        NULL,
                        NULL,
                        NULL,

                        :species_id,
                        :source_species_code,

                        N'WORKED_UP',
                        :source_individual_id,

                        :length_mm,
                        NULL,
                        NULL,
                        NULL,
                        :weight_g,

                        :gonad_weight_g,

                        :source_sex,
                        :sex,

                        NULL,
                        NULL,
                        NULL,
                        :gonad_stage,
                        NULL,

                        NULL,
                        NULL,

                        N'EVENT',
                        N'RESOLVED',
                        N'NOT_APPLICABLE',

                        :source_database,
                        :source_table,
                        :source_record_id,
                        :source_site_code,
                        NULL,

                        NULL
                    )
                    """),
                {
                    "harvest_event_id": harvest_event_id,
                    "species_id": species_id,
                    "source_species_code": source_species_code,
                    "source_individual_id": source_individual_id,
                    "length_mm": length_mm,
                    "weight_g": weight_g,
                    "gonad_weight_g": gonad_weight_g,
                    "source_sex": source_sex,
                    "sex": sex,
                    "gonad_stage": gonad_stage,
                    "source_database": seacarp_original_SOURCE_DATABASE,
                    "source_table": seacarp_original_SOURCE_TABLE,
                    "source_record_id": source_record_id,
                    "source_site_code": site_code,
                },
            ).scalar_one()
            loaded += 1
            conn.execute(
                text("""
                    INSERT INTO irbs.source_record_map
                    (
                        source_database,
                        source_table,
                        source_record_id,
                        target_table,
                        target_record_id,
                        resolution_type
                    )
                    VALUES
                    (
                        :source_database,
                        :source_table,
                        :source_record_id,
                        N'harvest_individual_observation',
                        :target_record_id,
                        N'EVENT_RESOLVED'
                    )
                    """),
                {
                    "source_database": seacarp_original_SOURCE_DATABASE,
                    "source_table": seacarp_original_SOURCE_TABLE,
                    "source_record_id": source_record_id,
                    "target_record_id": int(individual_id),
                },
            )
            if source_species_code is not None and species_resolution == "NOT_FOUND":
                seacarp_original_insert_quality_issue(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    source_business_key=source_species_code,
                    issue_code="SPECIES_REFERENCE_DEFERRED",
                    issue_message=f"SeaCarp source species code {source_species_code!r} was preserved, but no exact unique fishcode_4/fishcode_3 reference currently resolves it.",
                    target_record_id=individual_id,
                )
                quality_count += 1
            elif source_species_code is not None and species_resolution == "AMBIGUOUS":
                seacarp_original_insert_quality_issue(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    source_business_key=source_species_code,
                    issue_code="AMBIGUOUS_SPECIES_REFERENCE",
                    issue_message=f"SeaCarp source species code {source_species_code!r} matches multiple species references. species_id was left NULL.",
                    target_record_id=individual_id,
                )
                quality_count += 1
            if source_sex is not None and sex is None:
                seacarp_original_insert_quality_issue(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    source_business_key=source_sex,
                    issue_code="UNRESOLVED_SEX_CODE",
                    issue_message=f"SeaCarp Sex value {source_sex!r} was preserved in source_sex but was not normalized because its meaning is not sufficiently established.",
                    target_record_id=individual_id,
                )
                quality_count += 1
                unresolved_sex += 1
            measurement_checks = [
                ("Length_mm", row["Length_mm"], length_mm),
                ("Weight_g", row["Weight_g"], weight_g),
                ("Gonad_Weight_g", row["Gonad_Weight_g"], gonad_weight_g),
            ]
            for field_name, source_value, normalized_value in measurement_checks:
                if seacarp_original_source_value_present(source_value) and normalized_value is None:
                    seacarp_original_insert_quality_issue(
                        conn,
                        etl_run_id=etl_run_id,
                        source_record_id=source_record_id,
                        source_business_key=field_name,
                        issue_code="INVALID_OPTIONAL_MEASUREMENT",
                        issue_message=f"SeaCarp {field_name} value {source_value!r} could not be safely loaded as a nonnegative numeric measurement. Raw value remains preserved.",
                        target_record_id=individual_id,
                    )
                    quality_count += 1
                    invalid_measurements += 1
            jaw_tag = seacarp_original_identifier(row["Jaw_Tag"])
            if jaw_tag is not None:
                seacarp_original_insert_quality_issue(
                    conn,
                    etl_run_id=etl_run_id,
                    source_record_id=source_record_id,
                    source_business_key=jaw_tag,
                    issue_code="SEACARP_JAW_TAG_RELATIONSHIP_DEFERRED",
                    issue_message=f"SeaCarp contains Jaw_Tag {jaw_tag!r}. The value is preserved in the raw source, but SeaCarp does not establish a new deployment or recapture relationship, so no tag link was created automatically.",
                    target_record_id=individual_id,
                )
                quality_count += 1
                jaw_tag_deferred += 1
            age_specs = [
                ("Age_PS", "PS", False),
                ("Age_PC", "PC", False),
                ("Age_PS_PC_Combined", "PS_PC_COMBINED", True),
            ]
            for source_field, method_code, is_combined in age_specs:
                source_age = row[source_field]
                if not seacarp_original_source_value_present(source_age):
                    continue
                age_value = seacarp_original_numeric(source_age)
                if age_value is None or age_value < 0:
                    seacarp_original_insert_quality_issue(
                        conn,
                        etl_run_id=etl_run_id,
                        source_record_id=source_record_id,
                        source_business_key=source_field,
                        issue_code="INVALID_AGE_ESTIMATE",
                        issue_message=f"SeaCarp {source_field} value {source_age!r} could not be loaded as a nonnegative age estimate.",
                        target_record_id=individual_id,
                    )
                    quality_count += 1
                    invalid_age_values += 1
                    continue
                conn.execute(
                    text("""
                        INSERT INTO irbs.harvest_age_estimate
                        (
                            harvest_individual_observation_id,

                            age_value,
                            age_unit,
                            aging_method_code,
                            is_combined_estimate,

                            source_field_name,
                            source_database,
                            source_table,
                            source_record_id,

                            comments
                        )
                        VALUES
                        (
                            :individual_id,

                            :age_value,
                            NULL,
                            :method_code,
                            :is_combined,

                            :source_field_name,
                            :source_database,
                            :source_table,
                            :source_record_id,

                            NULL
                        )
                        """),
                    {
                        "individual_id": int(individual_id),
                        "age_value": age_value,
                        "method_code": method_code,
                        "is_combined": bool(is_combined),
                        "source_field_name": source_field,
                        "source_database": seacarp_original_SOURCE_DATABASE,
                        "source_table": seacarp_original_SOURCE_TABLE,
                        "source_record_id": source_record_id,
                    },
                )
                if source_field == "Age_PS":
                    age_ps_count += 1
                elif source_field == "Age_PC":
                    age_pc_count += 1
                elif source_field == "Age_PS_PC_Combined":
                    age_combined_count += 1
        if loaded + rejected != source_count:
            raise RuntimeError(
                f"\nSeaCarp source reconciliation failed.\nSource    : {source_count:,}\nLoaded    : {loaded:,}\nRejected  : {rejected:,}\nAccounted : {loaded + rejected:,}"
            )
        age_total = age_ps_count + age_pc_count + age_combined_count
        conn.execute(
            text("""
                UPDATE irbs.etl_run
                SET
                    completed_at =
                        SYSUTCDATETIME(),

                    status =
                        N'SUCCESS',

                    loaded_row_count =
                        :loaded,

                    rejected_row_count =
                        :rejected,

                    notes =
                        :notes

                WHERE etl_run_id =
                    :etl_run_id
                """),
            {
                "loaded": loaded,
                "rejected": rejected,
                "notes": f"Milestone 4C SeaCarp Updated load complete. age rows={age_total}; quality issues={quality_count}; no_site_code={no_site_code}; no_event_parent={no_event_parent}; ambiguous_event_parent={ambiguous_event_parent}.",
                "etl_run_id": etl_run_id,
            },
        )
    return {
        "loaded": loaded,
        "rejected": rejected,
        "quality_issues": quality_count,
        "age_rows": age_ps_count + age_pc_count + age_combined_count,
    }


# ============================================================================
# Access table reading and numeric-conversion fallback
# ============================================================================


def access_quote_access_name(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def access_list_access_tables(conn: pyodbc.Connection) -> list[str]:
    cursor = conn.cursor()
    names = []
    for row in cursor.tables(tableType="TABLE"):
        name = str(row.table_name)
        if not name.startswith("MSys"):
            names.append(name)
    return sorted(set(names), key=str.casefold)


def access_access_column_metadata(conn: pyodbc.Connection, table_name: str) -> list[dict]:
    cursor = conn.cursor()
    rows = []
    for row in cursor.columns(table=table_name):
        rows.append({"name": str(row.column_name), "type_name": str(row.type_name or "").upper()})
    return rows


def access_read_access_table(conn: pyodbc.Connection, table_name: str) -> pd.DataFrame:
    """
    Prefer SELECT *.

    A few Access numeric fields in this database cause pyodbc Decimal
    ConversionSyntax errors. If that happens, numeric fields are represented
    as text in the raw snapshot rather than losing the row.
    """
    direct_sql = f"SELECT * FROM {access_quote_access_name(table_name)}"
    try:
        return pd.read_sql_query(direct_sql, conn)
    except Exception as direct_exc:
        msg = str(direct_exc)
        decimal_problem = "ConversionSyntax" in msg or "decimal.InvalidOperation" in msg
        if not decimal_problem:
            raise
        print(
            f"    NOTE: {table_name}: Access numeric conversion problem; retrying numeric fields as text."
        )
    metadata = access_access_column_metadata(conn, table_name)
    numeric_types = {
        "BYTE",
        "SHORT",
        "LONG",
        "INTEGER",
        "SMALLINT",
        "BIGINT",
        "SINGLE",
        "DOUBLE",
        "FLOAT",
        "REAL",
        "DECIMAL",
        "NUMERIC",
        "CURRENCY",
        "MONEY",
    }
    select_parts = []
    original_names = []
    for i, meta in enumerate(metadata):
        col = meta["name"]
        type_name = meta["type_name"]
        source_ref = f"src.{access_quote_access_name(col)}"
        alias = f"__c{i:03d}"
        original_names.append(col)
        if type_name in numeric_types and col.casefold() != "id":
            select_parts.append(f"IIf(IsNull({source_ref}), Null, CStr({source_ref})) AS [{alias}]")
        else:
            select_parts.append(f"{source_ref} AS [{alias}]")
    sql = (
        "SELECT " + ", ".join(select_parts) + f" FROM {access_quote_access_name(table_name)} AS src"
    )
    df = pd.read_sql_query(sql, conn)
    df.columns = original_names
    return df


# ============================================================================
# Specialist preflight checks
# ============================================================================


def specialist_number(value):
    s = clean_clean_str(value)
    if s is None:
        return None
    try:
        n = Decimal(s)
    except InvalidOperation:
        return None
    return n if n.is_finite() else None


def specialist_sea_values(row, used_ids, batch_counts):
    """Step 65 accepted only matching original/standardized IDs and F/M sex."""
    ident = clean_clean_str(row.get("ID_Number_Standardized"))
    if not ident or ident != clean_clean_str(row.get("ID_Number")):
        raise ValueError("SEACARP_IDENTIFIER_REQUIRES_REVIEW")
    if ident.casefold() in used_ids or batch_counts[ident.casefold()] > 1:
        raise ValueError("SEACARP_POSSIBLE_EXISTING_INDIVIDUAL")
    sex = clean_clean_str(row.get("Sex"))
    if (sex or "").upper() not in ("F", "M"):
        raise ValueError("SEACARP_SEX_REQUIRES_REVIEW")
    if any(
        (
            clean_clean_str(row.get(k)) is not None
            for k in ("Age_PS", "Age_PC", "Age_PS_PC_Combined", "Jaw_Tag", "Comments")
        )
    ):
        raise ValueError("SEACARP_AGE_TAG_OR_COMMENTS_REQUIRES_REVIEW")
    species = clean_clean_str(row.get("Species"))
    if not species:
        raise ValueError("SEACARP_MISSING_SPECIES")
    result = {
        "source_record_id": clean_source_id_str(row.get("ID")),
        "site_code": clean_clean_str(row.get("Site_Code")),
        "source_individual_id": ident,
        "species": species,
        "source_sex": sex,
        "sex": sex.upper(),
        "gonad_stage": seacarp_incremental_num_string(row.get("Gonad_Stage")),
        "comments": "Source context retained in raw_ac.platform_row for this source record.",
    }
    for src, dst in [
        ("Length_mm", "length_mm"),
        ("Weight_g", "weight_g"),
        ("Gonad_Weight_g", "gonad_weight_g"),
    ]:
        n = specialist_number(row.get(src))
        if n is None or n < 0:
            raise ValueError("SEACARP_INVALID_" + src.upper())
        result[dst] = n
    return result


def specialist_prepare(conn, source, rows):
    events = recapture_lookup_load_events(conn)
    result = {}
    if source == "SeaCarp Updated 2020_09_24":
        used = {
            str(x).casefold()
            for x in conn.execute(
                text(
                    "SELECT source_individual_id FROM irbs.harvest_individual_observation WHERE source_database=:db AND source_individual_id IS NOT NULL"
                ),
                {"db": audit_SOURCE_DATABASE},
            ).scalars()
        }
        counts = Counter(
            ((clean_clean_str(r.get("ID_Number_Standardized")) or "").casefold() for r in rows)
        )
        conventions = (
            conn.execute(
                text(
                    "SELECT DISTINCT observation_role,parent_resolution_level,event_resolution_status,net_resolution_status FROM irbs.harvest_individual_observation WHERE source_database=:db AND source_table=:src"
                ),
                {"db": audit_SOURCE_DATABASE, "src": source},
            )
            .mappings()
            .all()
        )
        if (
            len(conventions) != 1
            or conventions[0]["observation_role"] != "WORKED_UP"
            or conventions[0]["parent_resolution_level"] != "EVENT"
            or (conventions[0]["event_resolution_status"] != "RESOLVED")
        ):
            return {
                clean_source_id_str(r["ID"]): {
                    "reason": "SEACARP_HISTORICAL_CONVENTIONS_REQUIRE_REVIEW"
                }
                for r in rows
            }
        convention = dict(conventions[0], resolution_type="PLATFORM_DIRECT")
        schema = {
            r["COLUMN_NAME"]: dict(r)
            for r in conn.execute(
                text(
                    "SELECT COLUMN_NAME,NUMERIC_PRECISION,NUMERIC_SCALE,CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='irbs' AND TABLE_NAME='harvest_individual_observation'"
                )
            ).mappings()
        }
        for row in rows:
            sid = clean_source_id_str(row["ID"])
            try:
                p = specialist_sea_values(row, used, counts)
                parents = events.get(p["site_code"], [])
                if len(parents) != 1:
                    raise ValueError("NO_UNIQUE_EVENT_PARENT")
                p["harvest_event_id"] = parents[0]
                for column in ("length_mm", "weight_g", "gonad_weight_g"):
                    scale = int(schema[column]["NUMERIC_SCALE"])
                    precision = int(schema[column]["NUMERIC_PRECISION"])
                    n = p[column]
                    if n != n.quantize(Decimal(1).scaleb(-scale)) or abs(n) >= Decimal(10) ** (
                        precision - scale
                    ):
                        raise ValueError("SEACARP_NUMERIC_PRECISION_REQUIRES_REVIEW")
                for column, val in [
                    ("source_individual_id", p["source_individual_id"]),
                    ("source_species_code", p["species"]),
                    ("source_sex", p["source_sex"]),
                    ("source_site_code", p["site_code"]),
                    ("gonad_stage", p["gonad_stage"]),
                ]:
                    maxlen = schema[column]["CHARACTER_MAXIMUM_LENGTH"]
                    if maxlen is not None and maxlen >= 0 and (len(val or "") > maxlen):
                        raise ValueError("SEACARP_TEXT_EXCEEDS_TARGET_CAPACITY")
                result[sid] = {
                    "row": p,
                    "params": seacarp_incremental_prepared_params(p, convention),
                }
            except (ValueError, InvalidOperation) as exc:
                result[sid] = {"reason": str(exc)}
        return result
    deployments = recapture_lookup_load_deployments(conn)
    old = pd.read_sql_query(
        text("SELECT * FROM raw_ac.snapshot_2024_jaw_tag_recaptures_old"), conn
    ).to_dict("records")
    oldtags = {recapture_lookup_norm_tag(r.get("Tag_Number")) for r in old}
    oldids = {
        (clean_clean_str(r.get("Site_Code")), clean_clean_str(r.get("ID_Number"))) for r in old
    }
    proposed = {}
    for row in rows:
        sid = clean_source_id_str(row["ID"])
        site = clean_clean_str(row.get("Site_Code"))
        try:
            ext = recapture_lookup_norm_tag(row.get("External_Tag_Number"))
            ident = clean_clean_str(row.get("ID_Number"))
            if ext and ext in oldtags or (ident and (site, ident) in oldids):
                raise ValueError("RECAPTURE_POSSIBLE_HISTORICAL_ALIAS_REQUIRES_REVIEW")
            typ = (clean_clean_str(row.get("Tag_Type")) or "").upper()
            if typ == "ACOUSTIC":
                typ = "ACOUSTIC"
                code = recapture_lookup_norm_tag(row.get("Acoustic_Tag_Number"))
            elif typ == "POPULATION ESTIMATE":
                typ = "JAW"
                code = ext
            else:
                raise ValueError("RECAPTURE_UNKNOWN_TAG_TYPE")
            parent = events.get(site, [])
            matches = deployments.get((typ, code), []) if code else []
            if len(parent) != 1:
                raise ValueError("NO_UNIQUE_EVENT_PARENT")
            if len(matches) != 1:
                raise ValueError("RECAPTURE_NO_UNIQUE_DEPLOYMENT")
            for field in ("Length", "Weight"):
                n = specialist_number(row.get(field))
                if clean_clean_str(row.get(field)) is not None and (n is None or n < 0):
                    raise ValueError("RECAPTURE_INVALID_MEASUREMENT")
            m = {
                "action": "READY_NEW",
                "source_record_id": sid,
                "site_code": site,
                "source_individual_id": ident,
                "harvest_event_id": parent[0],
                "harvest_tag_deployment_id": matches[0]["deployment_id"],
                "tag_id": matches[0]["tag_id"],
                "primary_tag_type": typ,
                "primary_tag_number": code,
                "length": row.get("Length"),
                "weight": row.get("Weight"),
                "released": clean_clean_str(row.get("Released")),
                "species": clean_clean_str(row.get("Species")),
            }
            recaptured_assure_fresh(conn, m)
            proposed[sid] = m
            result[sid] = {"row": m}
        except (ValueError, RuntimeError) as exc:
            result[sid] = {"reason": str(exc)}
    keys = Counter(
        ((m["harvest_event_id"], m["harvest_tag_deployment_id"]) for m in proposed.values())
    )
    for sid, m in proposed.items():
        if keys[m["harvest_event_id"], m["harvest_tag_deployment_id"]] > 1:
            result[sid] = {"reason": "DUPLICATE_RECAPTURE_EVENT_DEPLOYMENT"}
    return result


# ============================================================================
# Snapshot preservation, classification, approvals and transactions
# ============================================================================


def importer_pack(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(k): importer_pack(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [importer_pack(v) for v in value]
    if pd.isna(value):
        return None
    if isinstance(value, (datetime, date, time, Decimal, bytes)):
        kind = "datetime" if isinstance(value, datetime) else type(value).__name__
        return {
            "$type": kind,
            "value": base64.b64encode(value).decode() if isinstance(value, bytes) else str(value),
        }
    if hasattr(value, "item"):
        return importer_pack(value.item())
    return value


def importer_unpack(value):
    if isinstance(value, dict):
        if set(value) == {"$type", "value"}:
            constructors = {
                "datetime": datetime.fromisoformat,
                "Timestamp": datetime.fromisoformat,
                "date": date.fromisoformat,
                "time": time.fromisoformat,
                "Decimal": Decimal,
                "bytes": base64.b64decode,
            }
            return constructors[value["$type"]](value["value"])
        return {k: importer_unpack(v) for k, v in value.items()}
    if isinstance(value, list):
        return [importer_unpack(v) for v in value]
    return value


def importer_dumps(value):
    return json.dumps(
        importer_pack(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def importer_digest(value):
    return hashlib.sha256(importer_dumps(value).encode()).hexdigest()


def importer_file_hash(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def importer_quote(name):
    return "[" + name.replace("]", "]]") + "]"


def importer_payload(row):
    return {
        k: site_net_normalize_scalar(v)
        for k, v in row.items()
        if not k.startswith("_") and k != "ID"
    }


def importer_read_access(path):
    """Read a temporary, hash-verified copy; never open the original for writes."""
    path = Path(path).resolve()
    before = importer_file_hash(path)
    with tempfile.TemporaryDirectory(prefix="irbs-access-") as td:
        copy = Path(td) / "source.accdb"
        shutil.copyfile(path, copy)
        if importer_file_hash(copy) != before or importer_file_hash(path) != before:
            raise ValueError("Source changed during copying. Close Access and retry.")
        conn = pyodbc.connect(
            "DRIVER={Microsoft Access Driver (*.mdb, *.accdb)};DBQ=" + str(copy) + ";ReadOnly=1;"
        )
        try:
            frames = {
                name: access_read_access_table(conn, name)
                for name in access_list_access_tables(conn)
            }
        finally:
            conn.close()
    if importer_file_hash(path) != before:
        raise ValueError("Source changed during inspection. Retry with a closed snapshot.")
    return {
        "batch_id": before,
        "source_name": path.name,
        "tables": {
            name: {"columns": list(frame.columns), "rows": frame.to_dict("records")}
            for name, frame in frames.items()
        },
    }


def importer_engine_from_config(config):
    required = ("server", "database", "production_database", "environment")
    if any((not config.get(k) for k in required)):
        raise ValueError(
            "Explicit server, database, production_database and environment are required."
        )
    if config["environment"] not in ("test", "production"):
        raise ValueError("Environment must be test or production.")
    endpoint = config["server"].strip().casefold().split("\\", 1)[0].split(",", 1)[0]
    local_endpoint = endpoint in {"localhost", "127.0.0.1", "::1", ".", "(local)"}
    if (
        config["environment"] == "test"
        and config["database"].casefold() == config["production_database"].casefold()
        and (not local_endpoint)
    ):
        raise ValueError("Production database cannot be labelled as test.")

    def esc(v):
        return "{" + str(v).replace("}", "}}") + "}"

    parts = {
        "DRIVER": config.get("driver", "ODBC Driver 18 for SQL Server"),
        "SERVER": config["server"],
        "DATABASE": config["database"],
        "Encrypt": "yes",
        "TrustServerCertificate": "yes" if config.get("trust_server_certificate", False) else "no",
    }
    if config.get("trusted_connection", True):
        parts["Trusted_Connection"] = "yes"
    else:
        parts.update(UID=os.environ["IRBS_SQL_USERNAME"], PWD=os.environ["IRBS_SQL_PASSWORD"])
    return create_engine(
        "mssql+pyodbc:///?odbc_connect="
        + quote_plus(";".join((k + "=" + esc(v) for k, v in parts.items()))),
        connect_args={"timeout": 15},
        pool_pre_ping=True,
    )


def importer_identity(conn, config):
    actual = conn.execute(text("SELECT DB_NAME()")).scalar_one()
    if actual.casefold() != config["database"].casefold():
        raise ValueError("Connected database differs from the configured database.")
    return {"server": config["server"], "database": actual, "environment": config["environment"]}


def importer_fingerprint(conn):
    """Bind approval to IRBS data and schema, including parent and lineage changes."""
    result = {}
    inspector = inspect(conn)
    for schema in ("irbs", "raw_ac", "stg"):
        for table in sorted(inspector.get_table_names(schema=schema)):
            name = schema + "." + table
            cols = inspector.get_columns(table, schema=schema)
            result[name + ":schema"] = [(c["name"], str(c["type"]), c["nullable"]) for c in cols]
            if schema == "irbs" or schema == "raw_ac" or table.startswith("platform_"):
                count = 0
                total = 0
                squared = 0
                modulus = 1 << 256
                query = text(
                    f"SELECT * FROM {importer_quote(schema)}.{importer_quote(table)}"
                ).execution_options(stream_results=True, max_row_buffer=128)
                cursor = conn.execute(query).mappings()
                try:
                    for row in cursor:
                        h = int(importer_digest(dict(row)), 16)
                        count += 1
                        total = (total + h) % modulus
                        squared = (squared + h * h) % modulus
                finally:
                    cursor.close()
                result[name + ":data"] = (count, total, squared)
    return importer_digest(result)


def importer_read_baseline(conn, rule, source):
    if not inspect(conn).has_table(rule.baseline, schema="raw_ac"):
        raise ValueError(f"{source}: required reviewed baseline raw_ac.{rule.baseline} is missing.")
    rows = pd.read_sql_query(text(f"SELECT * FROM raw_ac.{importer_quote(rule.baseline)}"), conn)
    rows = rows[[c for c in rows if not c.startswith("__")]]
    if inspect(conn).has_table("platform_row", schema="stg"):
        previous = conn.execute(
            text(
                "SELECT r.payload FROM raw_ac.platform_row r JOIN stg.platform_row s ON s.batch_id=r.batch_id AND s.source_table=r.source_table AND s.row_number=r.row_number JOIN irbs.platform_phase p ON p.batch_id=r.batch_id AND p.phase=:p WHERE r.source_table=:s AND s.disposition='CANDIDATE' ORDER BY p.completed_at"
            ),
            {"p": "final:" + source, "s": source},
        ).scalars()
        history = [importer_unpack(json.loads(r)) for r in previous]
        if history:
            rows = pd.concat([rows, pd.DataFrame(history)], ignore_index=True).drop_duplicates(
                subset=["ID"], keep="last"
            )
    return rows


def importer_classify(rows, columns, baseline, mapped, adapter, prior=None):
    """Stable IDs + payloads; missing or duplicate IDs cannot become final rows."""
    prior = prior or {}
    ids = [clean_source_id_str(r.get("ID")) for r in rows]
    counts = Counter(ids)
    old = {}
    for row in baseline.to_dict("records"):
        old.setdefault(clean_source_id_str(row.get("ID")), []).append(row)
    expected = {c for c in baseline.columns if not c.startswith("_")}
    drift = set(columns) != expected
    result = []
    for number, (sid, row) in enumerate(zip(ids, rows), 1):
        h = importer_digest(importer_payload(row))
        if sid is not None and len(sid) > 150:
            sid = None
            disposition, reason = ("REJECT", "SOURCE_ID_EXCEEDS_TARGET_CAPACITY")
        elif sid is None or counts[sid] > 1:
            disposition, reason = ("REJECT", "MISSING_OR_DUPLICATE_SOURCE_ID")
        elif drift:
            disposition, reason = ("HOLD", "SOURCE_SCHEMA_CHANGED")
        elif sid in prior:
            disposition, reason = (
                ("SKIP", "PREVIOUSLY_PROCESSED")
                if prior[sid] == h
                else ("HOLD", "HISTORICAL_PAYLOAD_CHANGED")
            )
        elif sid in mapped:
            originals = old.get(sid, [])
            if len(originals) == 1 and importer_payload(originals[0]) == importer_payload(row):
                disposition, reason = ("SKIP", "ALREADY_MAPPED")
            else:
                disposition, reason = ("HOLD", "HISTORICAL_PAYLOAD_CHANGED_OR_BASELINE_UNAVAILABLE")
        elif sid in old:
            disposition, reason = ("HOLD", "UNMAPPED_HISTORICAL_ROW_REQUIRES_RETRY_REVIEW")
        elif adapter is None:
            disposition, reason = ("HOLD", "SPECIALIST_ADAPTER_NOT_RELEASED")
        else:
            disposition, reason = ("CANDIDATE", "NEW_SOURCE_ID")
        result.append(
            {
                "row_number": number,
                "source_id": sid,
                "disposition": disposition,
                "reason": reason,
                "payload_hash": h,
            }
        )
    return result


def importer_phase_done(conn, batch, phase):
    if not inspect(conn).has_table("platform_phase", schema="irbs"):
        return False
    return (
        conn.execute(
            text("SELECT COUNT(*) FROM irbs.platform_phase WHERE batch_id=:b AND phase=:p"),
            {"b": batch, "p": phase},
        ).scalar_one()
        > 0
    )


def importer_raw_snapshot(conn, batch):
    manifest = (
        conn.execute(
            text("SELECT source_name,source_manifest FROM raw_ac.platform_batch WHERE batch_id=:b"),
            {"b": batch},
        )
        .mappings()
        .one()
    )
    tables = json.loads(manifest["source_manifest"])
    for t in tables.values():
        t["rows"] = []
    for row in conn.execute(
        text(
            "SELECT source_table,payload FROM raw_ac.platform_row WHERE batch_id=:b ORDER BY source_table,row_number"
        ),
        {"b": batch},
    ).mappings():
        tables[row["source_table"]]["rows"].append(importer_unpack(json.loads(row["payload"])))
    return {"batch_id": batch, "source_name": manifest["source_name"], "tables": tables}


def importer_staged_frames(conn, batch, snapshot):
    """Final loaders consume the approved staging payload, never the input file."""
    records = {source: [] for source in snapshot["tables"]}
    for row in conn.execute(
        text(
            "SELECT source_table,row_number,staged_payload,payload_hash FROM stg.platform_row WHERE batch_id=:b ORDER BY source_table,row_number"
        ),
        {"b": batch},
    ).mappings():
        data = importer_unpack(json.loads(row["staged_payload"]))
        if importer_digest(importer_payload(data)) != row["payload_hash"]:
            raise ValueError("Staging payload integrity check failed.")
        original = snapshot["tables"][row["source_table"]]["rows"][row["row_number"] - 1]
        if importer_dumps(data) != importer_dumps(original):
            raise ValueError("Staging identity or payload differs from the immutable raw record.")
        records[row["source_table"]].append(data)
    for source, table in snapshot["tables"].items():
        if len(records[source]) != len(table["rows"]):
            raise ValueError("Staging row count does not match the raw snapshot.")
    return {
        s: pd.DataFrame(rows, columns=snapshot["tables"][s]["columns"])
        for s, rows in records.items()
    }


def importer_decisions(conn, snapshot):
    result = {}
    logicals = Counter((routing_RULES[s].logical for s in snapshot["tables"] if s in routing_RULES))
    if any((count > 1 for count in logicals.values())):
        raise ValueError(
            "Multiple Access tables map to the same logical source. Resolve the source version explicitly."
        )
    for source, table in snapshot["tables"].items():
        rule = routing_RULES.get(source)
        if not rule:
            archive = source in routing_ARCHIVE or source.lower().startswith(("tblk_", "tbllk_"))
            result[source] = [
                {
                    "row_number": i,
                    "source_id": clean_source_id_str(r.get("ID")),
                    "disposition": "ARCHIVE" if archive else "HOLD",
                    "reason": "ARCHIVE_ONLY" if archive else "UNKNOWN_SOURCE_TABLE",
                    "payload_hash": importer_digest(importer_payload(r)),
                }
                for i, r in enumerate(table["rows"], 1)
            ]
            continue
        baseline = importer_read_baseline(conn, rule, source)
        mapped = set(
            conn.execute(
                text(
                    "SELECT source_record_id FROM irbs.source_record_map WHERE source_database=:db AND source_table=:src AND target_table=:target"
                ),
                {"db": audit_SOURCE_DATABASE, "src": rule.logical, "target": rule.target},
            ).scalars()
        )
        prior = {}
        if inspect(conn).has_table("platform_row", schema="stg"):
            old = conn.execute(
                text(
                    "SELECT s.source_id,s.payload_hash FROM stg.platform_row s JOIN irbs.platform_phase p ON p.batch_id=s.batch_id AND p.phase=:phase WHERE s.source_table=:src AND s.disposition='CANDIDATE' ORDER BY p.completed_at"
                ),
                {"phase": "final:" + source, "src": source},
            ).mappings()
            prior = {r["source_id"]: r["payload_hash"] for r in old}
        result[source] = importer_classify(
            table["rows"], table["columns"], baseline, mapped, rule.adapter, prior
        )
        if rule.adapter in ("seacarp", "recaptured"):
            selected = [
                r for r, d in zip(table["rows"], result[source]) if d["disposition"] == "CANDIDATE"
            ]
            prepared = specialist_prepare(conn, source, selected) if selected else {}
            for decision in result[source]:
                special = prepared.get(decision["source_id"], {})
                if special.get("reason"):
                    decision.update(disposition="HOLD", reason=special["reason"][:1000])
        if rule.adapter == "net":
            oldkeys = {site_net_business_key(pd.Series(r)) for r in baseline.to_dict("records")}
            for row, decision in zip(table["rows"], result[source]):
                key = site_net_business_key(pd.Series(row))
                if decision["disposition"] == "CANDIDATE" and all(key) and (key in oldkeys):
                    decision.update(disposition="HOLD", reason="POSSIBLE_NET_REKEY_REQUIRES_REVIEW")
    return result


def importer_summarize(classification):
    return {
        source: dict(Counter((r["disposition"] for r in rows)))
        for source, rows in classification.items()
    }


def importer_build_plan(conn, config, phase, snapshot):
    batch = snapshot["batch_id"]
    target = importer_identity(conn, config)
    if importer_phase_done(conn, batch, phase):
        raise ValueError(
            "This phase is already committed for this file. Download its report instead."
        )
    if phase == "install":
        if inspect(conn).has_table("platform_batch", schema="raw_ac"):
            raise ValueError("Platform tables already exist; installation is not repeatable.")
        detail = {"migration_sha256": hashlib.sha256(INSTALL_SQL.encode("utf-8")).hexdigest()}
    elif phase == "raw":
        if not inspect(conn).has_table("platform_batch", schema="raw_ac"):
            raise ValueError("Review and install the platform tables first.")
        detail = {
            "tables": {s: len(t["rows"]) for s, t in snapshot["tables"].items()},
            "content_hash": importer_digest(snapshot),
        }
    elif phase == "stage" or phase.startswith("final:"):
        if not importer_phase_done(conn, batch, "raw"):
            raise ValueError("Raw snapshot approval and commit must come first.")
        snapshot = importer_raw_snapshot(conn, batch)
        detail = importer_decisions(conn, snapshot)
        if phase.startswith("final:"):
            source = phase[6:]
            if source not in snapshot["tables"]:
                raise ValueError("Source table is not present in this snapshot.")
            if not importer_phase_done(conn, batch, "stage"):
                raise ValueError("Stage approval and commit must come first.")
            for predecessor in (
                routing_ORDER[: routing_ORDER.index(source)]
                if source in routing_ORDER
                else routing_ORDER
            ):
                if predecessor in snapshot["tables"] and (
                    not importer_phase_done(conn, batch, "final:" + predecessor)
                ):
                    raise ValueError("Complete the earlier phase: final:" + predecessor)
            detail = {source: detail[source]}
    else:
        raise ValueError("Unknown phase.")
    plan = {
        "batch_id": batch,
        "phase": phase,
        "target": target,
        "target_fingerprint": importer_fingerprint(conn),
        "detail": detail,
        "code_hash": importer_code_hash(),
    }
    plan["plan_hash"] = importer_digest(plan)
    return plan


def importer_code_hash():
    return importer_digest(
        {
            "script": importer_file_hash(Path(__file__).resolve()),
            "migration": hashlib.sha256(INSTALL_SQL.encode("utf-8")).hexdigest(),
            "python": sys.version,
            "dependencies": {m: version(m) for m in ("pandas", "sqlalchemy", "pyodbc")},
        }
    )


def importer_approval_phrase(plan):
    return f"APPROVE {plan['target']['database']} {plan['phase']} {plan['plan_hash']}"


def importer_validate_approval(config, plan, phrase, approver):
    if not approver.strip() or len(approver) > 128:
        raise ValueError("An approver name of 1–128 characters is required.")
    if phrase != importer_approval_phrase(plan):
        raise ValueError("Approval must match this exact database, phase and plan hash.")
    if config["environment"] == "production" and (not config.get("allow_production_writes", False)):
        raise ValueError("Production writes are disabled in configuration.")


def importer_apply_adapter(conn, source, work, frames):
    rule = routing_RULES[source]
    if work.empty:
        return {"candidates": 0}
    work = work.copy()
    work["_sid"] = work["ID"].map(clean_source_id_str)
    if rule.adapter == "site":
        old = importer_read_baseline(conn, rule, source)
        _, aliases = site_net_classify_site_new_rows(
            work, old, site_net_get_source_map(conn, rule.logical)
        )
        return site_net_apply_incremental_sites(conn, work, aliases, old)
    if rule.adapter == "net":
        return site_net_apply_incremental_nets(conn, work, frames["Site Data"], frames["Net Data"])
    if rule.adapter == "jaw":
        return jaw_apply(conn, work, frames["Net Data"])
    if rule.adapter in ("seacarp", "recaptured"):
        prepared = specialist_prepare(conn, source, work.to_dict("records"))
        run = audit_start_etl_run(conn, "PLATFORM_" + rule.adapter.upper(), len(work))
        loaded = 0
        for row in work.to_dict("records"):
            p = prepared[row["_sid"]]
            if "reason" in p:
                raise ValueError("Specialist preflight changed: " + p["reason"])
            if rule.adapter == "seacarp":
                seacarp_incremental_insert_one(conn, p["row"], p["params"])
            else:
                recaptured_assure_fresh(conn, p["row"])
                target = recaptured_insert_new(conn, p["row"], row)
                released = (clean_clean_str(row.get("Released")) or "").upper()
                if released not in ("", "Y", "N"):
                    audit_add_quality_issue(
                        conn,
                        run,
                        "warning",
                        source,
                        row["_sid"],
                        None,
                        "UNRECOGNIZED_RELEASED",
                        "Source Released retained in comments; removed remains NULL.",
                        "harvest_tag_encounter",
                        target,
                    )
            loaded += 1
        audit_finish_etl_run(conn, run, "COMPLETED", loaded, 0, "Reviewed specialist rules")
        return {"loaded": loaded, "rejected": 0}
    if rule.adapter in ("fish", "weight"):
        events = fish_weight_load_event_lookup(conn)
        if rule.adapter == "weight":
            return fish_weight_apply_weight(conn, work, events, set())
        markers = (
            work["Species"].map(clean_clean_str).eq("NONE")
            & work["Catch"].map(clean_clean_str).isna()
        )
        work.loc[markers, "Catch"] = 0
        result = fish_weight_apply_fish(
            conn,
            work,
            events,
            fish_weight_load_net_lookup(conn),
            fish_weight_load_source_net_keys(frames["Net Data"]),
            set(),
        )
        if markers.any():
            run = audit_start_etl_run(conn, "PLATFORM_NO_CATCH_NORMALIZATION", 0)
            count = 0
            for sid in work.loc[markers, "_sid"]:
                target = conn.execute(
                    text(
                        "SELECT target_record_id FROM irbs.source_record_map WHERE source_database=:db AND source_table='Fish Count' AND target_table='harvest_catch_summary' AND source_record_id=:sid"
                    ),
                    {"db": audit_SOURCE_DATABASE, "sid": sid},
                ).scalar_one_or_none()
                if target is not None:
                    audit_add_quality_issue(
                        conn,
                        run,
                        "info",
                        "Fish Count",
                        sid,
                        None,
                        "NO_CATCH_MARKER_NORMALIZED",
                        "Species NONE with missing Catch normalized to zero; raw value retained.",
                        "harvest_catch_summary",
                        int(target),
                    )
                    count += 1
            audit_finish_etl_run(
                conn,
                run,
                "COMPLETED",
                0,
                0,
                f"Quality annotations for {count} successfully loaded no-catch rows.",
            )
        return result
    events = individual_tags_load_event_lookup(conn)
    if rule.adapter == "bycatch":
        return individual_tags_apply_bycatch(
            conn,
            work,
            events,
            individual_tags_load_net_lookup(conn),
            fish_weight_load_source_net_keys(frames["Net Data"]),
            set(),
        )
    if rule.adapter == "acoustic":
        return individual_tags_apply_acoustic(conn, work, events, set())
    if rule.adapter == "recaptures":
        return individual_tags_apply_recaptures(
            conn, work, events, individual_tags_load_jaw_deployment_lookup(conn)
        )
    if rule.adapter == "tagging":
        return individual_tags_apply_tagging(conn, work, events)
    raise ValueError("No released adapter for " + source)


def importer_commit_phase(engine, config, plan, snapshot, phrase, approver):
    importer_validate_approval(config, plan, phrase, approver)
    claimed = dict(plan)
    claimed_hash = claimed.pop("plan_hash", None)
    if importer_digest(claimed) != claimed_hash:
        raise ValueError("Plan file was edited or corrupted. Preview again.")
    with engine.connect().execution_options(isolation_level="SERIALIZABLE") as conn:
        with conn.begin():
            locked = conn.execute(
                text(
                    "DECLARE @r int; EXEC @r=sys.sp_getapplock @Resource='IRBS_PLATFORM_IMPORT',@LockMode='Exclusive',@LockOwner='Transaction',@LockTimeout=0; SELECT @r;"
                )
            ).scalar_one()
            if locked < 0:
                raise ValueError("Another import is running; retry after it completes.")
            current = importer_build_plan(conn, config, plan["phase"], snapshot)
            if current["plan_hash"] != plan["plan_hash"]:
                raise ValueError(
                    "Source, code, schema or target changed. Preview and approve again."
                )
            plan = current
            phase = plan["phase"]
            batch = plan["batch_id"]
            result = {
                "phase": phase,
                "batch_id": batch,
                "plan_hash": plan["plan_hash"],
                "approved_by": approver,
                "target": plan["target"],
            }
            if phase == "install":
                for statement in INSTALL_SQL.split(";"):
                    if statement.strip():
                        conn.execute(text(statement))
            elif phase == "raw":
                manifest = {s: {"columns": t["columns"]} for s, t in snapshot["tables"].items()}
                conn.execute(
                    text(
                        "INSERT INTO raw_ac.platform_batch(batch_id,source_name,created_by,source_manifest) VALUES(:b,:n,:a,:m)"
                    ),
                    {
                        "b": batch,
                        "n": snapshot["source_name"],
                        "a": approver,
                        "m": importer_dumps(manifest),
                    },
                )
                for source, table in snapshot["tables"].items():
                    values = [
                        {"b": batch, "s": source, "i": i, "p": importer_dumps(r)}
                        for i, r in enumerate(table["rows"], 1)
                    ]
                    for offset in range(0, len(values), 500):
                        conn.execute(
                            text(
                                "INSERT INTO raw_ac.platform_row(batch_id,source_table,row_number,payload) VALUES(:b,:s,:i,:p)"
                            ),
                            values[offset : offset + 500],
                        )
                result["tables"] = plan["detail"]["tables"]
            elif phase == "stage":
                snapshot = importer_raw_snapshot(conn, batch)
                for source, rows in plan["detail"].items():
                    for offset in range(0, len(rows), 500):
                        conn.execute(
                            text(
                                "INSERT INTO stg.platform_row(batch_id,source_table,row_number,source_id,disposition,reason,payload_hash,staged_payload) VALUES(:batch,:source,:row_number,:source_id,:disposition,:reason,:payload_hash,:staged_payload)"
                            ),
                            [
                                dict(
                                    r,
                                    batch=batch,
                                    source=source,
                                    staged_payload=importer_dumps(
                                        snapshot["tables"][source]["rows"][r["row_number"] - 1]
                                    ),
                                )
                                for r in rows[offset : offset + 500]
                            ],
                        )
                result["summary"] = importer_summarize(plan["detail"])
            else:
                source = phase[6:]
                snapshot = importer_raw_snapshot(conn, batch)
                audit_start = conn.execute(
                    text("SELECT COALESCE(MAX(etl_run_id),0) FROM irbs.etl_run")
                ).scalar_one()
                frames = importer_staged_frames(conn, batch, snapshot)
                rows = plan["detail"][source]
                candidates = [r["row_number"] - 1 for r in rows if r["disposition"] == "CANDIDATE"]
                result["summary"] = importer_summarize(plan["detail"])
                for row in rows:
                    conn.execute(
                        text(
                            "UPDATE stg.platform_row SET disposition=:disposition,reason=:reason WHERE batch_id=:b AND source_table=:s AND row_number=:row_number"
                        ),
                        dict(row, b=batch, s=source),
                    )
                issues = [r for r in rows if r["disposition"] in ("HOLD", "REJECT")]
                if issues:
                    run = audit_start_etl_run(conn, "PLATFORM_REVIEW", len(issues))
                    logical = routing_RULES[source].logical if source in routing_RULES else source
                    for row in issues:
                        audit_quarantine_row(
                            conn,
                            run,
                            logical,
                            row["source_id"],
                            row["reason"][:100],
                            row["reason"],
                            snapshot["tables"][source]["rows"][row["row_number"] - 1],
                        )
                        audit_add_quality_issue(
                            conn,
                            run,
                            "warning",
                            logical,
                            row["source_id"],
                            None,
                            row["reason"][:100],
                            row["reason"],
                        )
                    audit_finish_etl_run(
                        conn, run, "COMPLETED", 0, len(issues), "Platform holds and rejects"
                    )
                if candidates:
                    result["loader"] = importer_apply_adapter(
                        conn, source, frames[source].iloc[candidates].copy(), frames
                    )
                result["etl_runs"] = [
                    dict(r)
                    for r in conn.execute(
                        text(
                            "SELECT etl_run_id,phase,status,source_row_count,loaded_row_count,rejected_row_count,notes FROM irbs.etl_run WHERE etl_run_id>:start"
                        ),
                        {"start": audit_start},
                    ).mappings()
                ]
                result["rejects"] = [
                    dict(r)
                    for r in conn.execute(
                        text(
                            "SELECT etl_run_id,source_record_id,error_code,error_message FROM irbs.etl_reject WHERE etl_run_id>:start"
                        ),
                        {"start": audit_start},
                    ).mappings()
                ]
                result["quality_issues"] = [
                    dict(r)
                    for r in conn.execute(
                        text(
                            "SELECT etl_run_id,source_record_id,severity,issue_code,issue_message FROM irbs.etl_quality_issue WHERE etl_run_id>:start"
                        ),
                        {"start": audit_start},
                    ).mappings()
                ]
                result["reconciliation"] = {
                    "input_rows": len(rows),
                    "classified_rows": sum(result["summary"][source].values()),
                    "candidate_rows": len(candidates),
                    "reject_entries": len(result["rejects"]),
                    "quality_issue_entries": len(result["quality_issues"]),
                }
            conn.execute(
                text(
                    "INSERT INTO irbs.platform_phase(batch_id,phase,plan_hash,approved_by,report) VALUES(:b,:p,:h,:a,:r)"
                ),
                {
                    "b": batch,
                    "p": phase,
                    "h": plan["plan_hash"],
                    "a": approver,
                    "r": importer_dumps(result),
                },
            )
    return result


def importer_report(engine, batch):
    with engine.connect() as conn:
        return [
            json.loads(r)
            for r in conn.execute(
                text(
                    "SELECT report FROM irbs.platform_phase WHERE batch_id=:b ORDER BY completed_at,phase"
                ),
                {"b": batch},
            ).scalars()
        ]


# ============================================================================
# Read-only database verification and controlled test retries
# ============================================================================


def review_verify(conn, config, batch):
    snapshot = importer_raw_snapshot(conn, batch)
    frames = importer_staged_frames(conn, batch, snapshot)
    result = {
        "target": importer_identity(conn, config),
        "batch_id": batch,
        "checks": [],
        "limitations": [
            "No pre-import database backup was provided; historical values and exact table deltas cannot be independently reconstructed."
        ],
    }

    def check(name, passed, detail):
        result["checks"].append({"check": name, "passed": bool(passed), "detail": detail})

    phases = (
        conn.execute(
            text("SELECT phase,report FROM irbs.platform_phase WHERE batch_id=:b"), {"b": batch}
        )
        .mappings()
        .all()
    )
    saved = {r["phase"]: json.loads(r["report"]) for r in phases}
    check(
        "all_source_phases_completed",
        all(("final:" + s in saved for s in snapshot["tables"])),
        len(saved),
    )
    check("raw_staging_payloads_match", True, sum((len(f) for f in frames.values())))
    source_results = {}
    inspector = inspect(conn)
    for source, frame in frames.items():
        phase = saved.get("final:" + source, {})
        counts = phase.get("summary", {}).get(source, {})
        check("source_classification:" + source, sum(counts.values()) == len(frame), counts)
        rule = routing_RULES.get(source)
        if not rule:
            continue
        mappings = (
            conn.execute(
                text(
                    "SELECT source_record_id,target_record_id FROM irbs.source_record_map WHERE source_database=:db AND source_table=:src AND target_table=:t"
                ),
                {"db": audit_SOURCE_DATABASE, "src": rule.logical, "t": rule.target},
            )
            .mappings()
            .all()
        )
        ids = {clean_source_id_str(r.get("ID")) for r in frame.to_dict("records")}
        matches = [dict(r) for r in mappings if r["source_record_id"] in ids]
        copies = Counter((r["source_record_id"] for r in matches))
        loader = phase.get("loader", {})
        loaded = loader.get("mapped", loader.get("loaded_records", loader.get("loaded", 0)))
        expected = counts.get("SKIP", 0) + loaded
        check(
            "reported_loads_have_lineage:" + source,
            len(copies) >= expected,
            {"minimum_expected": expected, "actual": len(copies)},
        )
        check(
            "unique_lineage:" + source,
            all((n == 1 for n in copies.values())),
            {k: n for k, n in copies.items() if n != 1},
        )
        pk = inspector.get_pk_constraint(rule.target, schema="irbs")["constrained_columns"]
        if len(pk) != 1:
            raise ValueError("Target primary key requires review: " + rule.target)
        targets = set(
            conn.execute(
                text(f"SELECT {importer_quote(pk[0])} FROM irbs.{importer_quote(rule.target)}")
            ).scalars()
        )
        missing = [r for r in matches if r["target_record_id"] not in targets]
        check("lineage_targets_exist:" + source, not missing, missing)
        direct = (
            conn.execute(
                text(
                    f"SELECT source_record_id,COUNT_BIG(*) AS copies FROM irbs.{importer_quote(rule.target)} WHERE source_database=:db AND source_table=:src GROUP BY source_record_id HAVING COUNT_BIG(*)>1"
                ),
                {"db": audit_SOURCE_DATABASE, "src": rule.logical},
            )
            .mappings()
            .all()
        )
        check("unique_direct_identity:" + source, not direct, [dict(r) for r in direct])
        source_results[source] = {
            "mapped_source_rows": len(copies),
            "unmapped_source_rows": len(ids - set(copies)),
            "reported_classification": counts,
            "reported_loader": phase.get("loader", {}),
        }
    for table in inspector.get_table_names(schema="irbs"):
        for fk in inspector.get_foreign_keys(table, schema="irbs"):
            local = fk["constrained_columns"]
            remote = fk["referred_columns"]
            present = " AND ".join(("c." + importer_quote(c) + " IS NOT NULL" for c in local))
            join = " AND ".join(
                (
                    "p." + importer_quote(r) + "=c." + importer_quote(c)
                    for c, r in zip(local, remote)
                )
            )
            sql = f"SELECT COUNT_BIG(*) FROM irbs.{importer_quote(table)} c WHERE {present} AND NOT EXISTS (SELECT 1 FROM {importer_quote(fk.get('referred_schema') or 'irbs')}.{importer_quote(fk['referred_table'])} p WHERE {join})"
            n = conn.execute(text(sql)).scalar_one()
            check("foreign_key:" + str(fk["name"]), n == 0, n)
    result["sources"] = source_results
    for table in ("harvest_catch_summary", "harvest_individual_observation"):
        n = conn.execute(
            text(
                f"SELECT COUNT_BIG(*) FROM irbs.{importer_quote(table)} c JOIN irbs.harvest_net_set n ON n.harvest_net_set_id=c.harvest_net_set_id WHERE c.harvest_net_set_id IS NOT NULL AND (c.harvest_event_id IS NULL OR c.harvest_event_id<>n.harvest_event_id)"
            )
        ).scalar_one()
        check("net_event_consistency:" + table, n == 0, n)
    constraints = (
        conn.execute(
            text(
                "SELECT name,is_disabled,is_not_trusted FROM sys.foreign_keys WHERE schema_id=SCHEMA_ID('irbs') AND (is_disabled=1 OR is_not_trusted=1)"
            )
        )
        .mappings()
        .all()
    )
    check("foreign_keys_enabled_and_trusted", not constraints, [dict(r) for r in constraints])
    result["passed"] = all((c["passed"] for c in result["checks"]))
    result["production_ready"] = False
    return result


def review_retry_plan(conn, config, batch, source):
    importer_identity(conn, config)
    if source not in routing_RULES:
        raise ValueError("Archive-only sources have no retry loader.")
    if not importer_phase_done(conn, batch, "final:" + source):
        raise ValueError("Finish the original source phase first.")
    snapshot = importer_raw_snapshot(conn, batch)
    frames = importer_staged_frames(conn, batch, snapshot)
    rule = routing_RULES[source]
    frame = frames[source]
    baseline = importer_read_baseline(conn, rule, source)
    if set(frame.columns) != set(baseline.columns):
        raise ValueError("Source schema differs from reviewed baseline.")
    old = {}
    for r in baseline.to_dict("records"):
        old.setdefault(clean_source_id_str(r.get("ID")), []).append(r)
    mapped = set(
        conn.execute(
            text(
                "SELECT source_record_id FROM irbs.source_record_map WHERE source_database=:db AND source_table=:src AND target_table=:target"
            ),
            {"db": audit_SOURCE_DATABASE, "src": rule.logical, "target": rule.target},
        ).scalars()
    )
    direct = set(
        conn.execute(
            text(
                f"SELECT source_record_id FROM irbs.{importer_quote(rule.target)} WHERE source_database=:db AND source_table=:src"
            ),
            {"db": audit_SOURCE_DATABASE, "src": rule.logical},
        ).scalars()
    )
    current = importer_decisions(conn, snapshot)[source]
    counts = Counter((clean_source_id_str(r.get("ID")) for r in frame.to_dict("records")))
    if rule.adapter == "seacarp":
        events = recapture_lookup_load_events(conn)
        used = {
            str(x).casefold()
            for x in conn.execute(
                text(
                    "SELECT source_individual_id FROM irbs.harvest_individual_observation WHERE source_database=:db AND source_individual_id IS NOT NULL"
                ),
                {"db": audit_SOURCE_DATABASE},
            ).scalars()
        }
        ident_counts = Counter(
            (
                (
                    clean_clean_str(r.get("ID_Number_Standardized"))
                    or clean_clean_str(r.get("ID_Number"))
                    or ""
                ).casefold()
                for r in frame.to_dict("records")
                if clean_source_id_str(r.get("ID")) not in mapped
            )
        )
    for row, d in zip(frame.to_dict("records"), current):
        sid = clean_source_id_str(row.get("ID"))
        if sid in mapped:
            d.update(disposition="SKIP", reason="ALREADY_MAPPED")
            continue
        if sid is None or len(sid) > 150 or counts[sid] != 1:
            d.update(disposition="HOLD", reason="INVALID_SOURCE_ID")
            continue
        if sid in direct:
            d.update(disposition="HOLD", reason="CANONICAL_ROW_WITHOUT_LINEAGE_REQUIRES_REPAIR")
            continue
        originals = old.get(sid, [])
        if originals and (
            len(originals) != 1 or importer_payload(originals[0]) != importer_payload(row)
        ):
            d.update(disposition="HOLD", reason="HISTORICAL_PAYLOAD_CHANGED")
            continue
        if d["reason"] == "UNMAPPED_HISTORICAL_ROW_REQUIRES_RETRY_REVIEW":
            d.update(disposition="CANDIDATE", reason="RETRY_UNCHANGED_HISTORICAL_ROW")
        elif d["disposition"] == "SKIP":
            d.update(disposition="CANDIDATE", reason="RETRY_PREVIOUS_LOADER_REJECT")
        if rule.adapter == "net" and d["disposition"] == "CANDIDATE":
            key = site_net_business_key(pd.Series(row))
            conflicts = [
                r
                for r in baseline.to_dict("records")
                if clean_source_id_str(r.get("ID")) in mapped
                and site_net_business_key(pd.Series(r)) == key
            ]
            if all(key) and conflicts:
                d.update(disposition="HOLD", reason="POSSIBLE_NET_REKEY_REQUIRES_REVIEW")
        if rule.adapter == "recaptured":
            continue
        if rule.adapter == "seacarp":
            ident = clean_clean_str(row.get("ID_Number_Standardized")) or clean_clean_str(
                row.get("ID_Number")
            )
            if len(events.get(clean_clean_str(row.get("Site_Code")), [])) != 1:
                d.update(disposition="HOLD", reason="NO_UNIQUE_EVENT_PARENT")
            elif ident and (ident.casefold() in used or ident_counts[ident.casefold()] > 1):
                d.update(disposition="HOLD", reason="SEACARP_POSSIBLE_EXISTING_INDIVIDUAL")
            else:
                d.update(disposition="CANDIDATE", reason="RETRY_ORIGINAL_FULL_SEACARP_RULES")
    if rule.adapter == "recaptured":
        eligible = [
            r for r, d in zip(frame.to_dict("records"), current) if d["disposition"] == "CANDIDATE"
        ]
        prepared = specialist_prepare(conn, source, eligible) if eligible else {}
        for d in current:
            if prepared.get(d["source_id"], {}).get("reason"):
                d.update(disposition="HOLD", reason=prepared[d["source_id"]]["reason"])
    previous = conn.execute(
        text("SELECT phase FROM irbs.platform_phase WHERE batch_id=:b"), {"b": batch}
    ).scalars()
    prefix = "retry:" + source + ":"
    nums = [
        int(p[len(prefix) :])
        for p in previous
        if p.startswith(prefix) and p[len(prefix) :].isdigit()
    ]
    phase = prefix + str(max(nums, default=0) + 1)
    plan = {
        "batch_id": batch,
        "phase": phase,
        "source": source,
        "target": importer_identity(conn, config),
        "detail": {source: current},
        "target_fingerprint": importer_fingerprint(conn),
        "code_hash": importer_code_hash(),
    }
    plan["plan_hash"] = importer_digest(plan)
    return plan


def review_apply_retry(engine, config, plan, phrase, approver):
    if config.get("environment") != "test":
        raise ValueError("Retry release is restricted to TEST until acceptance checks pass.")
    importer_validate_approval(config, plan, phrase, approver)
    original = dict(plan)
    claimed = original.pop("plan_hash")
    if importer_digest(original) != claimed:
        raise ValueError("Retry plan was edited.")
    with engine.connect().execution_options(isolation_level="SERIALIZABLE") as conn:
        with conn.begin():
            n = conn.execute(
                text(
                    "DECLARE @r int; EXEC @r=sys.sp_getapplock @Resource='IRBS_PLATFORM_IMPORT',@LockMode='Exclusive',@LockOwner='Transaction',@LockTimeout=0; SELECT @r;"
                )
            ).scalar_one()
            if n < 0:
                raise ValueError("Another import is running.")
            fresh = review_retry_plan(conn, config, plan["batch_id"], plan["source"])
            if fresh["plan_hash"] != claimed:
                raise ValueError("Retry state changed. Review a fresh plan.")
            source = fresh["source"]
            snapshot = importer_raw_snapshot(conn, plan["batch_id"])
            frames = importer_staged_frames(conn, plan["batch_id"], snapshot)
            selected = [
                d["row_number"] - 1
                for d in fresh["detail"][source]
                if d["disposition"] == "CANDIDATE"
            ]
            if not selected:
                raise ValueError("No eligible unmapped rows to retry.")
            work = frames[source].iloc[selected].copy()
            before = conn.execute(
                text("SELECT COALESCE(MAX(etl_run_id),0) FROM irbs.etl_run")
            ).scalar_one()
            if routing_RULES[source].adapter == "seacarp":
                outcome = seacarp_original_apply(conn, work)
            else:
                outcome = importer_apply_adapter(conn, source, work, frames)
            result = {
                "phase": fresh["phase"],
                "batch_id": fresh["batch_id"],
                "plan_hash": claimed,
                "approved_by": approver,
                "target": fresh["target"],
                "attempted": len(work),
                "loader": outcome,
                "rejects": [
                    dict(r)
                    for r in conn.execute(
                        text(
                            "SELECT source_table,source_record_id,error_code,error_message FROM irbs.etl_reject WHERE etl_run_id>:n"
                        ),
                        {"n": before},
                    ).mappings()
                ],
                "quality_issues": [
                    dict(r)
                    for r in conn.execute(
                        text(
                            "SELECT source_table,source_record_id,issue_code,issue_message FROM irbs.etl_quality_issue WHERE etl_run_id>:n"
                        ),
                        {"n": before},
                    ).mappings()
                ],
            }
            conn.execute(
                text(
                    "INSERT INTO irbs.platform_phase(batch_id,phase,plan_hash,approved_by,report) VALUES(:b,:p,:h,:a,:r)"
                ),
                {
                    "b": fresh["batch_id"],
                    "p": fresh["phase"],
                    "h": claimed,
                    "a": approver,
                    "r": importer_dumps(result),
                },
            )
    return result


def review_console(engine, config, batch, output, mode, ask):
    """Run on the PC hosting the test DB. REVIEW performs SELECTs only."""
    tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    with engine.connect() as conn:
        validation = review_verify(conn, config, batch)
    destination = output / ("validation_" + tag + ".json")
    destination.write_text(importer_dumps(validation), encoding="utf-8")
    print("Validation report:", destination)
    print("Database checks passed:", validation["passed"])
    for c in validation["checks"]:
        if not c["passed"]:
            print("FAILED:", c["check"], c["detail"])
    if mode == "REVIEW":
        print("Read-only review finished. No database writes performed.")
        return
    if not validation["passed"]:
        raise ValueError("Retry blocked by validation failures. Review the report first.")
    if config.get("environment") != "test":
        raise ValueError("Retry is currently restricted to your local TEST database.")
    with engine.connect() as conn:
        snapshot = importer_raw_snapshot(conn, batch)
    choices = [s for s in routing_RULES if s in snapshot["tables"]]
    for i, s in enumerate(choices, 1):
        print(str(i) + ". " + s)
    selection = ask("Source number to preview for retry; Enter stops")
    if not selection:
        return
    if not selection.isdigit() or not 1 <= int(selection) <= len(choices):
        raise ValueError("Invalid source number.")
    source = choices[int(selection) - 1]
    with engine.connect() as conn:
        plan = review_retry_plan(conn, config, batch, source)
    path = output / ("retry_" + tag + "_plan.json")
    path.write_text(importer_dumps(plan), encoding="utf-8")
    print(json.dumps(importer_summarize(plan["detail"]), indent=2))
    print("Review every row decision in:", path)
    if not any((d["disposition"] == "CANDIDATE" for d in plan["detail"][source])):
        print("No eligible unmapped rows. No database changes.")
        return
    if routing_RULES[source].adapter == "seacarp":
        print(
            "SeaCarp uses original Step 36 rules: optional measures, sex QA, separate age estimates; no tag invented."
        )
    if (
        ask("Type APPLY to approve this retry on " + config["database"] + "; Enter stops").upper()
        != "APPLY"
    ):
        print("Cancelled. No database writes.")
        return
    result = review_apply_retry(
        engine, config, plan, importer_approval_phrase(plan), getpass.getuser()
    )
    (output / ("retry_" + tag + "_result.json")).write_text(
        importer_dumps(result), encoding="utf-8"
    )
    (output / "report.json").write_text(
        importer_dumps(importer_report(engine, batch)), encoding="utf-8"
    )
    with engine.connect() as conn:
        after = review_verify(conn, config, batch)
    (output / ("validation_after_" + tag + ".json")).write_text(
        importer_dumps(after), encoding="utf-8"
    )
    print("Retry committed:", result["phase"])
    print("Loader totals:", result["loader"])
    print("Post-retry checks passed:", after["passed"])
    print(
        "Old audit entries are retained as history. Current source mappings show which rows are now loaded."
    )


# ============================================================================
# Interactive console and masked SQL password entry
# ============================================================================


def ask(label, default=""):
    answer = input(label + (" [" + default + "]" if default else "") + ": ").strip()
    return answer or default


def sql_password():
    """Avoid getpass stalling in Windows IDE consoles; never echo the secret."""
    if sys.platform != "win32" and sys.stdin.isatty():
        return getpass.getpass("SQL password: ")
    print("Opening the SQL password dialog. Check behind PyCharm if needed.", flush=True)
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            secret = simpledialog.askstring(
                "SQL Server authentication",
                "Enter your SQL Server password:",
                show="*",
                parent=root,
            )
        finally:
            root.destroy()
    except Exception as exc:
        raise RuntimeError(
            "Password dialog is unavailable. Run this script in PowerShell with --terminal-password."
        ) from exc
    if secret is None:
        raise KeyboardInterrupt
    if not secret:
        raise ValueError("Password cannot be empty.")
    return secret


def run():
    if "--check" in sys.argv:
        compile(Path(__file__).read_text(encoding="utf-8"), __file__, "exec")
        print("Readable Python syntax verified. No database connection made.")
        return
    print("IRBS Access import — raw -> staging -> final")
    print("Use a restored local test database before production.")
    source = Path(ask("Access file path").strip('"')).expanduser().resolve()
    if not source.is_file():
        raise ValueError("Access file does not exist.")
    production = (
        ask("Is this PRODUCTION? Type PRODUCTION, otherwise Enter for local test", "TEST")
        == "PRODUCTION"
    )
    server = ask("SQL Server", "pri-peanuts.prairie.illinois.edu" if production else "localhost")
    database = ask(
        "Database name", "Illinois_River_Biological_Station" if production else "IRBS_ETL_Test"
    )
    trusted = ask("Use Windows authentication?", "yes").lower() in ("yes", "y")
    if not trusted:
        os.environ["IRBS_SQL_USERNAME"] = ask("SQL username")
        os.environ["IRBS_SQL_PASSWORD"] = (
            getpass.getpass("SQL password: ")
            if "--terminal-password" in sys.argv
            else sql_password()
        )
    trust_cert = ask(
        "Trust the server certificate without validating it?", "no" if production else "yes"
    ).lower() in ("yes", "y")
    config = {
        "server": server,
        "database": database,
        "production_database": "Illinois_River_Biological_Station",
        "environment": "production" if production else "test",
        "trusted_connection": trusted,
        "trust_server_certificate": trust_cert,
        "allow_production_writes": production,
    }
    if production and ask("Type the production database name to confirm the target") != database:
        print("Cancelled.")
        return
    engine = importer_engine_from_config(config)
    try:
        with engine.connect() as conn:
            print("Connected:", importer_identity(conn, config))
        print("Reading Access snapshot...")
        snapshot = importer_read_access(source)
        batch = snapshot["batch_id"]
        output = Path(__file__).resolve().parent / "IRBS_reports" / batch
        output.mkdir(parents=True, exist_ok=True)
        print("Read", sum((len(t["rows"]) for t in snapshot["tables"].values())), "rows.")
        mode = ask(
            "Mode: REVIEW (read-only), RETRY (reviewed unmapped rows), or IMPORT", "REVIEW"
        ).upper()
        if mode in ("REVIEW", "RETRY"):
            review_console(engine, config, batch, output, mode, ask)
            return
        if mode != "IMPORT":
            raise ValueError("Choose REVIEW, RETRY, or IMPORT.")
        phases = ["raw", "stage"] + ["final:" + s for s in routing_ORDER if s in snapshot["tables"]]
        phases += ["final:" + s for s in sorted(set(snapshot["tables"]) - set(routing_ORDER))]
        with engine.connect() as conn:
            if not inspect(conn).has_table("platform_batch", schema="raw_ac"):
                phases.insert(0, "install")
        for index, phase in enumerate(phases, 1):
            with engine.connect() as conn:
                if importer_phase_done(conn, batch, phase):
                    print("Already completed:", phase)
                    continue
                plan = importer_build_plan(conn, config, phase, snapshot)
            print("\nPHASE:", phase)
            if phase == "stage" or phase.startswith("final:"):
                print(json.dumps(importer_summarize(plan["detail"]), indent=2))
                print("CANDIDATE = loader will validate; HOLD/REJECT = audit, no canonical insert.")
            else:
                print(json.dumps(plan["detail"], indent=2))
            plan_file = output / (str(index) + "_plan.json")
            plan_file.write_text(importer_dumps(plan), encoding="utf-8")
            print("Full preview:", plan_file)
            if (
                ask("Type APPLY to approve this phase on " + database + "; Enter stops").upper()
                != "APPLY"
            ):
                print("Stopped. Earlier completed phases remain committed.")
                break
            result = importer_commit_phase(
                engine, config, plan, snapshot, importer_approval_phrase(plan), getpass.getuser()
            )
            (output / (str(index) + "_result.json")).write_text(
                importer_dumps(result), encoding="utf-8"
            )
            (output / "report.json").write_text(
                importer_dumps(importer_report(engine, batch)), encoding="utf-8"
            )
            print("Committed:", phase)
        print("\nReports:", output)
        print("Review all holds and rejects. They require separate correction/retry review.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        run()
    except (EOFError, KeyboardInterrupt):
        print("\nStopped.")
    except Exception as exc:
        print("IMPORT STOPPED:", exc)
        print(
            "A failed phase rolls back; earlier committed phases remain. Check reports before retrying."
        )
        sys.exit(1)
