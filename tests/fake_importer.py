"""
A stand-in for IRBS_Import_Readable.py used by the tests (no SQL Server, no Access driver).

It has the same function names and arguments the Data upload tab calls, keeps a tiny in-memory "database",
and enforces the same rules the web layer relies on: phase order, approval phrase, production write flag,
retry only on TEST. It is NOT the importer: the real loaders are only exercised against a real database.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from dataclasses import dataclass

from portal_core import ACCESS_ARCHIVE, ACCESS_SOURCES, SOURCE_ORDER


@dataclass(frozen=True)
class Rule:
    logical: str
    baseline: str
    target: str
    adapter: str | None


routing_RULES = {s["access"]: Rule(s["logical"], s["baseline"], s["target"], s["adapter"]) for s in ACCESS_SOURCES}
routing_ORDER = list(SOURCE_ORDER)
routing_ARCHIVE = set(ACCESS_ARCHIVE)
INSTALL_SQL = "CREATE TABLE raw_ac.platform_batch (batch_id varchar(64) NOT NULL PRIMARY KEY);"
DELAY = float(os.environ.get("FAKE_IMPORTER_DELAY", "0"))
STATE = {"installed": False, "phases": {}, "batches": {}, "engines": []}


def reset(installed=False):
    STATE.update(installed=installed, phases={}, batches={}, engines=[])
    LOADER_CALLS.clear()
    SITE_EVENTS.clear()
    NET_SETS.clear()


def importer_dumps(value):
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def importer_digest(value):
    return hashlib.sha256(importer_dumps(value).encode()).hexdigest()


def importer_pack(value):
    return value


def importer_unpack(value):
    return value


def importer_read_access(path):
    data = open(path, "rb").read()
    print("Reading Access tables...")
    time.sleep(DELAY)
    rows = lambda n, **extra: [{"ID": i, "Site_Code": f"0601202{i % 3}.1A", **extra} for i in range(1, n + 1)]  # noqa: E731
    return {"batch_id": hashlib.sha256(data).hexdigest(), "source_name": os.path.basename(path), "tables": {
        "Site Data": {"columns": ["ID", "Site_Code"], "rows": rows(6)},
        "Net Data": {"columns": ["ID", "Site_Code"], "rows": rows(9)},
        "Fish Count": {"columns": ["ID", "Site_Code", "Species"], "rows": rows(14, Species="SVCP")},
        "VR100 Data": {"columns": ["ID", "Receiver"], "rows": [{"ID": 1, "Receiver": "R1"}, {"ID": 2, "Receiver": "R2"}]},
        "tblk_Species": {"columns": ["ID", "Code"], "rows": [{"ID": 1, "Code": "SVCP"}]},
    }}


class Conn:
    def __init__(self, cfg):
        self.cfg = cfg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def begin(self):
        return self


# ---- used by web/corrections.py (the loaders only record what they were given) ----
audit_SOURCE_DATABASE = "AC Master / Fish Collection"
LOADER_CALLS: list = []
SITE_EVENTS: dict = {}   # Site Data ID -> harvest_event_id the loader returns
NET_SETS: dict = {}      # Net Data ID -> harvest_net_set_id the loader returns


def site_net_normalize_scalar(value):
    if value is None:
        return "<NULL>"
    if isinstance(value, float):
        return ("%f" % value).rstrip("0").rstrip(".")
    return str(value).strip()


def clean_source_id_str(value):
    return None if value is None else str(value)


def importer_read_baseline(conn, rule, source):
    raise AssertionError("the tests use an in-memory corrections store")


def audit_load_one_site_event(conn, row):
    LOADER_CALLS.append(("site", dict(row)))
    return SITE_EVENTS[str(row["ID"])]


def audit_load_one_net(conn, row, harvest_event_id, site_date):
    LOADER_CALLS.append(("net", dict(row), harvest_event_id, site_date))
    return NET_SETS[str(row["ID"])], None, None


class Engine:
    def __init__(self, cfg, user):
        self.cfg, self.user = cfg, user

    def connect(self):
        return Conn(self.cfg)

    def dispose(self):
        pass


def importer_engine_from_config(config):
    user = None if config.get("trusted_connection", True) else os.environ["IRBS_SQL_USERNAME"]
    if user is not None:
        assert os.environ["IRBS_SQL_PASSWORD"]
    e = Engine(config, user)
    STATE["engines"].append((config["database"], config["environment"], user))
    return e


def importer_summarize(classification):
    return {s: dict(Counter(r["disposition"] for r in rows)) for s, rows in classification.items()}


def importer_approval_phrase(plan):
    return f"APPROVE {plan['target']['database']} {plan['phase']} {plan['plan_hash']}"


def _done(batch, phase):
    return (batch, phase) in STATE["phases"]


def _decisions(batch):
    tables = STATE["batches"][batch]["tables"]
    out = {}
    for name, t in tables.items():
        if name in routing_RULES:
            out[name] = [{"row_number": i, "source_id": str(r["ID"]), "payload_hash": "h",
                          "disposition": "HOLD" if i == 2 else "CANDIDATE",
                          "reason": "HISTORICAL_PAYLOAD_CHANGED" if i == 2 else "NEW_SOURCE_ID"}
                         for i, r in enumerate(t["rows"], 1)]
        else:
            arch = name in routing_ARCHIVE or name.lower().startswith(("tblk_", "tbllk_"))
            out[name] = [{"row_number": i, "source_id": str(r["ID"]), "payload_hash": "h",
                          "disposition": "ARCHIVE" if arch else "HOLD",
                          "reason": "ARCHIVE_ONLY" if arch else "UNKNOWN_SOURCE_TABLE"} for i, r in enumerate(t["rows"], 1)]
    return out


def importer_build_plan(conn, config, phase, snapshot):
    print("Fingerprinting the IRBS schema...")
    time.sleep(DELAY)
    batch = snapshot["batch_id"]
    if _done(batch, phase):
        raise ValueError("This phase is already committed for this file. Download its report instead.")
    if phase == "install":
        if STATE["installed"]:
            raise ValueError("Platform tables already exist; installation is not repeatable.")
        detail = {"migration_sha256": hashlib.sha256(INSTALL_SQL.encode()).hexdigest()}
    elif phase == "raw":
        if not STATE["installed"]:
            raise ValueError("Review and install the platform tables first.")
        detail = {"tables": {s: len(t["rows"]) for s, t in snapshot["tables"].items()}, "content_hash": importer_digest(snapshot)}
    else:
        if not _done(batch, "raw"):
            raise ValueError("Raw snapshot approval and commit must come first.")
        detail = _decisions(batch)
        if phase.startswith("final:"):
            if not _done(batch, "stage"):
                raise ValueError("Stage approval and commit must come first.")
            src = phase[6:]
            for pred in (routing_ORDER[: routing_ORDER.index(src)] if src in routing_ORDER else routing_ORDER):
                if pred in detail and not _done(batch, "final:" + pred):
                    raise ValueError("Complete the earlier phase: final:" + pred)
            detail = {src: detail[src]}
    plan = {"batch_id": batch, "phase": phase, "target": {"server": config["server"], "database": config["database"],
                                                          "environment": config["environment"]},
            "target_fingerprint": "f", "detail": detail, "code_hash": "c"}
    plan["plan_hash"] = importer_digest(plan)
    return plan


def importer_commit_phase(engine, config, plan, snapshot, phrase, approver):
    if phrase != importer_approval_phrase(plan):
        raise ValueError("Approval must match this exact database, phase and plan hash.")
    if config["environment"] == "production" and not config.get("allow_production_writes", False):
        raise ValueError("Production writes are disabled in configuration.")
    time.sleep(DELAY)
    batch, phase = plan["batch_id"], plan["phase"]
    result = {"phase": phase, "batch_id": batch, "plan_hash": plan["plan_hash"], "approved_by": approver, "target": plan["target"]}
    if phase == "install":
        STATE["installed"] = True
    elif phase == "raw":
        STATE["batches"][batch] = {"source_name": snapshot["source_name"], "tables": snapshot["tables"], "by": approver}
        result["tables"] = plan["detail"]["tables"]
    else:
        result["summary"] = importer_summarize(plan["detail"])
        if phase.startswith("final:"):
            src = phase[6:]
            cand = sum(1 for r in plan["detail"][src] if r["disposition"] == "CANDIDATE")
            result["loader"] = {"loaded": cand, "rejected": 0}
            result["rejects"], result["quality_issues"] = [], [{"source_record_id": "3", "issue_code": "SOAK_TIME_MISMATCH"}]
            result["reconciliation"] = {"input_rows": len(plan["detail"][src]), "candidate_rows": cand}
    STATE["phases"][(batch, phase)] = {"approved_by": approver, "completed_at": "2026-11-26 10:00:00", "report": result}
    print("Committed", phase)
    return result


def importer_report(engine, batch):
    return [v["report"] for (b, _), v in STATE["phases"].items() if b == batch]


def review_verify(conn, config, batch):
    time.sleep(DELAY)
    ok = all(_done(batch, "final:" + s) for s in STATE["batches"][batch]["tables"])
    return {"target": {"database": config["database"]}, "batch_id": batch, "passed": ok, "production_ready": False,
            "checks": [{"check": "all_source_phases_completed", "passed": ok, "detail": 0},
                       {"check": "unique_lineage:Site Data", "passed": True, "detail": {}}],
            "sources": {"Site Data": {"mapped_source_rows": 5, "unmapped_source_rows": 1}},
            "limitations": ["No pre-import database backup was provided."]}


def review_retry_plan(conn, config, batch, source):
    if not _done(batch, "final:" + source):
        raise ValueError("Finish the original source phase first.")
    detail = {source: [{"row_number": 2, "source_id": "2", "disposition": "CANDIDATE", "reason": "RETRY_UNCHANGED_HISTORICAL_ROW", "payload_hash": "h"}]}
    n = 1 + sum(1 for (b, p) in STATE["phases"] if b == batch and p.startswith("retry:" + source))
    plan = {"batch_id": batch, "phase": f"retry:{source}:{n}", "source": source,
            "target": {"server": config["server"], "database": config["database"], "environment": config["environment"]},
            "detail": detail, "target_fingerprint": "f", "code_hash": "c"}
    plan["plan_hash"] = importer_digest(plan)
    return plan


def review_apply_retry(engine, config, plan, phrase, approver):
    if config.get("environment") != "test":
        raise ValueError("Retry release is restricted to TEST until acceptance checks pass.")
    if phrase != importer_approval_phrase(plan):
        raise ValueError("Approval must match this exact database, phase and plan hash.")
    result = {"phase": plan["phase"], "batch_id": plan["batch_id"], "plan_hash": plan["plan_hash"], "approved_by": approver,
              "target": plan["target"], "attempted": 1, "loader": {"loaded": 1}, "rejects": [], "quality_issues": []}
    STATE["phases"][(plan["batch_id"], plan["phase"])] = {"approved_by": approver, "completed_at": "2026-11-26 11:00:00", "report": result}
    return result


class FakeQueries:
    """Stands in for import_service.PlatformQueries."""

    @staticmethod
    def installed(conn):
        return STATE["installed"]

    @staticmethod
    def batches(conn):
        return [{"batch_id": b, "source_name": v["source_name"], "created_at": "2026-11-26 09:00:00", "created_by": v["by"],
                 "rows": sum(len(t["rows"]) for t in v["tables"].values()),
                 "phases": [{"phase": p, **{k: x[k] for k in ("approved_by", "completed_at")}}
                            for (bb, p), x in STATE["phases"].items() if bb == b]} for b, v in STATE["batches"].items()]

    @staticmethod
    def issues(conn):
        out = Counter()
        for (b, p), v in STATE["phases"].items():
            if p.startswith("final:"):
                for src, rows in _decisions(b).items():
                    if p == "final:" + src:
                        for r in rows:
                            if r["disposition"] in ("HOLD", "REJECT"):
                                out[(src, r["disposition"], r["reason"])] += 1
        return [{"source_table": s, "disposition": d, "reason": r, "rows": n, "batches": 1} for (s, d, r), n in out.items()]

    @staticmethod
    def manifest(conn, batch):
        b = STATE["batches"].get(batch)
        return (b["source_name"], list(b["tables"])) if b else None

    @staticmethod
    def phases_done(conn, batch):
        return {p: {"approved_by": v["approved_by"], "completed_at": v["completed_at"]}
                for (b, p), v in STATE["phases"].items() if b == batch}

    @staticmethod
    def issue_rows(conn, source, reason, imp):
        return [{"batch_id": b, "row_number": r["row_number"], "source_id": r["source_id"], "disposition": r["disposition"],
                 "reason": r["reason"], "payload": STATE["batches"][b]["tables"][source]["rows"][r["row_number"] - 1]}
                for b in STATE["batches"] for r in _decisions(b).get(source, []) if r["reason"] == reason]
