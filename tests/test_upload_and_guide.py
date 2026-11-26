"""
Tests for v1.4.0: the Data upload tab (admins only, wraps the importer), the Database guide
and the Data quality "Access tables not in the master database" section.
The importer is replaced by tests/fake_importer.py (no SQL Server, no Access driver).
"""
from __future__ import annotations

import importlib
import os
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_importer as FI  # noqa: E402
from test_app import HDR, FakeRepo  # noqa: E402

ACCESS_BYTES = b"\x00\x01\x00\x00Standard ACE DB\x00" + b"x" * 200


class GuideRepo(FakeRepo):
    PASSWORDS = {**FakeRepo.PASSWORDS, "chaitanya": "pw", "TOBY": "pw"}  # SQL logins are case-insensitive

    def source_coverage(self):
        rows = [{"batch_id": "b" * 64, "source_name": "AC Master.accdb", "batch_created_at": "2026-11-20 10:00:00",
                 "batch_created_by": "chaitanya", "source_table": t, "source_rows": n, "candidate_rows": 0, "skip_rows": n,
                 "hold_rows": h, "reject_rows": 0, "archive_rows": a, "unstaged_rows": 0, "example_reason": None}
                for t, n, h, a in [("Site Data", 10, 1, 0), ("VR100 Data", 500, 0, 500), ("tblk_Pool", 8, 0, 8),
                                   ("New Survey", 3, 3, 0)]]
        return {"available": True, "tables": rows,
                "mapped": [{"source_table": "Site Data", "target_table": "harvest_event", "mapped_source_rows": 9}]}

    def guide_tables(self):
        return [{"name": "irbs.harvest_event", "schema": "irbs", "kind": "table", "rows": 10,
                 "columns": [["harvest_event_id", "int", False]]}]

    def trace_source(self, table, sid):
        return {"access_table": table, "source_id": sid, "lineage": [{"target_table": "harvest_event", "target_record_id": 5}],
                "rejects": [], "quality": [], "staging": [], "baseline": None, "errors": [], "status": {"status": "LOADED"}}

    def master_record(self, table, rid):
        return {"table": table, "key": "harvest_event_id", "id": rid, "record": {"harvest_event_id": rid}, "sources": []}


@pytest.fixture()
def B(monkeypatch, tmp_path):
    monkeypatch.setenv("IRBS_ADMIN_LOGINS", "Toby, chaitanya")
    monkeypatch.setenv("IRBS_IMPORT_TEST_DATABASE", "IRBS_ETL_Test")
    monkeypatch.setenv("IRBS_IMPORT_REPORTS", str(tmp_path / "reports"))
    monkeypatch.setitem(sys.modules, "IRBS_Import_Readable", FI)
    import import_service
    importlib.reload(import_service)
    monkeypatch.setattr(import_service, "access_driver", lambda: "Microsoft Access Driver (*.mdb, *.accdb)")
    import app as A
    importlib.reload(A)
    A.make_repo = GuideRepo
    A.importer_svc.db = FI.FakeQueries()
    A._sessions.clear(); A._failures.clear(); A.cache.clear()
    A.app.testing = True
    FI.reset()
    FI.DELAY = 0
    return A


def signed_in(A, user):
    c = A.app.test_client()
    assert c.post("/api/login", json={"user": user, "password": "pw"}, headers=HDR).status_code == 200
    return c


def wait(c, job, timeout=10):
    t0 = time.time()
    while True:
        j = c.get(f"/api/admin/job/{job['id']}").json
        if j["status"] != "running" or time.time() - t0 > timeout:
            return j
        time.sleep(0.02)


def upload(c, data=ACCESS_BYTES, name="AC Master.accdb"):
    import io
    return c.post("/api/admin/upload", data={"file": (io.BytesIO(data), name)}, headers=HDR,
                  content_type="multipart/form-data")


def run_phase(c, target, batch, phase, confirm_db=None):
    r = c.post("/api/admin/preview", json={"target": target, "batch": batch, "phase": phase}, headers=HDR)
    assert r.status_code == 200, r.json
    j = wait(c, r.json["job"])
    assert j["status"] == "done", j
    r = c.post("/api/admin/apply", json={"plan_id": j["result"]["plan_id"], "confirm": "APPLY", "confirm_database": confirm_db},
               headers=HDR)
    assert r.status_code == 200, r.json
    j2 = wait(c, r.json["job"])
    assert j2["status"] == "done", j2
    return j, j2


# ---------------- access control ----------------
def test_upload_tab_is_admin_only(B):
    c = signed_in(B, "reader")
    assert c.get("/api/me").json["can_admin"] is False
    for path in ("/api/admin/status", "/api/admin/overview"):
        assert c.get(path).status_code == 403
    assert upload(c).status_code == 403
    assert c.post("/api/admin/preview", json={"batch": "a" * 64, "phase": "raw"}, headers=HDR).status_code == 403
    admin = signed_in(B, "TOBY")  # case-insensitive
    assert admin.get("/api/me").json["can_admin"] is True
    st = admin.get("/api/admin/status").json
    assert st["importer_ok"] and st["access_driver"]
    assert [(t["id"], t["environment"]) for t in st["targets"]] == [("main", "production"), ("test", "test")]


def test_nobody_is_admin_by_default(B, monkeypatch):
    monkeypatch.delenv("IRBS_ADMIN_LOGINS")
    importlib.reload(B)
    B.make_repo = GuideRepo
    c = signed_in(B, "toby")
    assert c.get("/api/me").json["can_admin"] is False
    assert c.get("/api/admin/status").status_code == 403


def test_upload_requires_a_real_access_file(B):
    c = signed_in(B, "toby")
    assert "Access database file" in upload(c, name="data.xlsx").json["error"]
    assert "not an Access database" in upload(c, data=b"PK\x03\x04 not access", name="x.accdb").json["error"]


# ---------------- IMPORT, phase by phase ----------------
def test_full_import_on_test_database(B, tmp_path):
    c = signed_in(B, "toby")
    j = wait(c, upload(c).json["job"])
    assert j["status"] == "done" and "Reading Access tables" in "\n".join(j["log"])
    up = j["result"]["upload"]
    batch = up["batch_id"]
    status = {t["name"]: t["status"] for t in up["tables"]}
    assert status == {"Fish Count": "LOADED", "Net Data": "LOADED", "Site Data": "LOADED", "tblk_Species": "LOOKUP",
                      "VR100 Data": "ARCHIVE"}
    ph = c.get(f"/api/admin/phases?target=test&batch={batch}").json
    assert [p["phase"] for p in ph["phases"]] == ["install", "raw", "stage", "final:Site Data", "final:Net Data",
                                                    "final:Fish Count", "final:VR100 Data", "final:tblk_Species"]
    assert ph["next"] == "install" and not ph["in_database"] and ph["file_uploaded"]
    for _ in range(len(ph["phases"])):
        nxt = c.get(f"/api/admin/phases?target=test&batch={batch}").json["next"]
        if not nxt:
            break
        prev, done = run_phase(c, "test", batch, nxt)
        assert prev["result"]["approval_phrase"].startswith("APPROVE IRBS_ETL_Test " + nxt)
        assert done["result"]["approved_by"] == "toby"
    ph = c.get(f"/api/admin/phases?target=test&batch={batch}").json
    assert ph["next"] is None and all(p["status"] == "done" for p in ph["phases"]), ph["phases"]
    # stage preview showed the decisions, final result the loader numbers
    ov = c.get("/api/admin/overview?target=test").json
    assert ov["installed"] and ov["batches"][0]["batch_id"] == batch
    assert {(i["source_table"], i["reason"]) for i in ov["issues"]} >= {("Site Data", "HISTORICAL_PAYLOAD_CHANGED")}
    rows = c.get(f"/api/admin/issue_rows?target=test&source=Site Data&reason=HISTORICAL_PAYLOAD_CHANGED").json["rows"]
    assert rows and rows[0]["payload"]["ID"] == 2
    # the console's report files are written too
    files = list((tmp_path / "reports" / batch).glob("*.json"))
    assert any("plan" in f.name for f in files) and any("result" in f.name for f in files)
    assert (tmp_path / "reports" / batch / "report.json").exists()
    # a committed phase is never repeated
    r = c.post("/api/admin/preview", json={"target": "test", "batch": batch, "phase": "raw"}, headers=HDR)
    assert "already committed" in wait(c, r.json["job"])["error"]
    # credentials only during engine creation
    assert "IRBS_SQL_PASSWORD" not in os.environ
    assert ("IRBS_ETL_Test", "test", "toby") in FI.STATE["engines"]


def test_approval_needs_apply_and_production_needs_the_database_name(B):
    c = signed_in(B, "toby")
    batch = wait(c, upload(c).json["job"])["result"]["upload"]["batch_id"]
    FI.STATE["installed"] = True
    r = c.post("/api/admin/preview", json={"target": "main", "batch": batch, "phase": "raw"}, headers=HDR)
    plan = wait(c, r.json["job"])["result"]
    assert plan["target"]["environment"] == "production"
    bad = c.post("/api/admin/apply", json={"plan_id": plan["plan_id"], "confirm": "yes"}, headers=HDR)
    assert bad.status_code == 400 and "APPLY" in bad.json["error"]
    bad = c.post("/api/admin/apply", json={"plan_id": plan["plan_id"], "confirm": "APPLY"}, headers=HDR)
    assert bad.status_code == 400 and "PRODUCTION" in bad.json["error"]
    bad = c.post("/api/admin/apply", json={"plan_id": plan["plan_id"], "confirm": "APPLY", "confirm_database": "nope"}, headers=HDR)
    assert bad.status_code == 400
    ok = c.post("/api/admin/apply", json={"plan_id": plan["plan_id"], "confirm": "APPLY",
                                          "confirm_database": B.Config.DATABASE}, headers=HDR)
    assert wait(c, ok.json["job"])["status"] == "done"
    # the preview is used up
    again = c.post("/api/admin/apply", json={"plan_id": plan["plan_id"], "confirm": "APPLY",
                                             "confirm_database": B.Config.DATABASE}, headers=HDR)
    assert again.status_code == 404


def test_raw_phase_needs_the_file(B):
    c = signed_in(B, "toby")
    FI.STATE["installed"] = True
    r = c.post("/api/admin/preview", json={"target": "test", "batch": "a" * 64, "phase": "raw"}, headers=HDR)
    assert r.status_code == 400 and "Upload it again" in r.json["error"]
    assert c.post("/api/admin/preview", json={"target": "test", "batch": "xyz", "phase": "raw"}, headers=HDR).status_code == 400
    assert c.post("/api/admin/preview", json={"target": "test", "batch": "a" * 64, "phase": "drop"}, headers=HDR).status_code == 400


def test_one_job_at_a_time(B):
    c = signed_in(B, "toby")
    FI.DELAY = 0.4
    first = upload(c).json["job"]
    second = upload(c)
    assert second.status_code == 409 and "already running" in second.json["error"]
    assert wait(c, first)["status"] == "done"


# ---------------- REVIEW and RETRY ----------------
def _imported(B, c, target="test"):
    batch = wait(c, upload(c).json["job"])["result"]["upload"]["batch_id"]
    while True:
        nxt = c.get(f"/api/admin/phases?target={target}&batch={batch}").json["next"]
        if not nxt:
            return batch
        run_phase(c, target, batch, nxt)


def test_review_is_read_only_and_reports_checks(B):
    c = signed_in(B, "chaitanya")
    batch = _imported(B, c)
    before = dict(FI.STATE["phases"])
    j = wait(c, c.post("/api/admin/review", json={"target": "test", "batch": batch}, headers=HDR).json["job"])
    assert j["status"] == "done" and j["result"]["validation"]["passed"] is True
    assert FI.STATE["phases"] == before
    full = c.get(f"/api/admin/job/{j['id']}/full")
    assert full.status_code == 200 and "attachment" in full.headers["Content-Disposition"]


def test_retry_only_on_test_database(B):
    c = signed_in(B, "toby")
    batch = _imported(B, c)
    r = c.post("/api/admin/retry/preview", json={"target": "main", "batch": batch, "source": "Site Data"}, headers=HDR)
    assert r.status_code == 400 and "TEST" in r.json["error"]
    j = wait(c, c.post("/api/admin/retry/preview", json={"target": "test", "batch": batch, "source": "Site Data"},
                       headers=HDR).json["job"])
    assert j["status"] == "done" and j["result"]["candidates"] == 1
    k = wait(c, c.post("/api/admin/retry/apply", json={"plan_id": j["result"]["plan_id"], "confirm": "APPLY"},
                       headers=HDR).json["job"])
    assert k["status"] == "done" and k["result"]["committed"] == "retry:Site Data:1" and k["result"]["after_passed"]
    assert c.get(f"/api/admin/phases?target=test&batch={batch}").json["retries"][0]["phase"] == "retry:Site Data:1"


def test_committed_phase_clears_shared_caches(B):
    c = signed_in(B, "toby")
    B.cache.get_or_build("qa", lambda: {"stale": True})
    _imported(B, c)
    assert B.cache.get_or_build("qa", lambda: {"stale": False}) == {"stale": False}


# ---------------- Data quality: Access tables not in master ----------------
def test_source_tables_section(B):
    c = signed_in(B, "reader")
    r = c.get("/api/qa/source_tables").json
    assert r["available"] and r["batch"]["source_name"] == "AC Master.accdb"
    by = {t["access_table"]: t for t in r["tables"]}
    assert by["New Survey"]["status"] == "UNKNOWN" and r["tables"][0]["access_table"] == "New Survey"  # unknown first
    assert by["VR100 Data"]["status"] == "ARCHIVE" and by["VR100 Data"]["source_rows"] == 500
    assert by["tblk_Pool"]["status"] == "LOOKUP"
    assert by["Site Data"]["status"] == "LOADED" and by["Site Data"]["mapped_rows"] == 9


def test_source_tables_when_not_available(B):
    class NoAccess(GuideRepo):
        def source_coverage(self):
            return {"available": False, "reason": "no permission", "tables": []}
    B.make_repo = NoAccess
    r = signed_in(B, "reader").get("/api/qa/source_tables").json
    assert r["available"] is False and {t["access_table"] for t in r["tables"]} == set(B.ACCESS_ARCHIVE)


# ---------------- Database guide ----------------
def test_guide_endpoints(B):
    c = signed_in(B, "reader")
    g = c.get("/api/guide").json
    assert len(g["sources"]) == 12 and g["sources"][0]["fields"] and "CANDIDATE" in g["dispositions"]
    assert c.get("/api/guide/tables").json["tables"][0]["name"] == "irbs.harvest_event"
    assert c.get("/api/guide/trace?table=Site Data&id=12").json["lineage"][0]["target_record_id"] == 5
    assert c.get("/api/guide/trace?table=Site Data").status_code == 400
    assert c.get("/api/guide/record?table=harvest_event&id=5").json["record"] == {"harvest_event_id": 5}
    assert c.get("/api/guide/record?table=harvest_event];DROP&id=5").status_code == 400
    assert c.get("/api/guide/record?table=harvest_event&id=x").status_code == 400
    assert B.app.test_client().get("/api/guide").status_code == 401


def test_catalogue_matches_the_importer():
    """portal_core.ACCESS_SOURCES must describe the importer's own routing rules."""
    if "pyodbc" not in sys.modules:
        try:
            import pyodbc  # noqa: F401
        except ImportError:
            sys.modules["pyodbc"] = types.ModuleType("pyodbc")  # only needed for import; nothing connects
    pytest.importorskip("sqlalchemy")
    spec = importlib.util.spec_from_file_location("real_importer", ROOT / "IRBS_Import_Readable.py")
    real = importlib.util.module_from_spec(spec)
    sys.modules["real_importer"] = real
    try:
        spec.loader.exec_module(real)
    except ImportError as exc:
        pytest.skip(f"importer dependencies missing: {exc}")
    import portal_core as P
    assert {s["access"]: (s["logical"], s["baseline"], s["target"], s["adapter"]) for s in P.ACCESS_SOURCES} == \
        {k: (r.logical, r.baseline, r.target, r.adapter) for k, r in real.routing_RULES.items()}
    assert set(P.ACCESS_ARCHIVE) == set(real.routing_ARCHIVE)
    assert P.SOURCE_ORDER == real.routing_ORDER
    assert P.SOURCE_DATABASE == real.audit_SOURCE_DATABASE


def test_fake_importer_has_the_real_signatures():
    """The Data upload tab calls these importer functions; the fake used above must match the real ones."""
    import inspect as I
    real = sys.modules.get("real_importer")
    if real is None:
        pytest.skip("real importer not loaded")
    for name in ("importer_read_access", "importer_engine_from_config", "importer_build_plan", "importer_commit_phase",
                 "importer_report", "importer_approval_phrase", "importer_summarize", "importer_dumps",
                 "review_verify", "review_retry_plan", "review_apply_retry", "importer_pack", "importer_unpack"):
        assert list(I.signature(getattr(real, name)).parameters) == list(I.signature(getattr(FI, name)).parameters), name


def test_upload_may_be_larger_than_the_normal_request_cap(B):
    c = signed_in(B, "toby")
    big = ACCESS_BYTES + b"y" * (3 * 1024 * 1024)  # > the app's 2 MB request limit
    r = upload(c, data=big)
    assert r.status_code == 200, r.json
    assert wait(c, r.json["job"])["status"] == "done"
    # other routes keep the 2 MB cap
    assert c.post("/api/entry/check", data=b"x" * (3 * 1024 * 1024), headers={**HDR, "Content-Type": "application/json"}).status_code == 413
