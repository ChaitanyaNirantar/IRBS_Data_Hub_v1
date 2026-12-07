"""
Tests for v1.5.0: Data upload tab, "Changes and corrections" (web/corrections.py, sql/51_source_corrections.sql).
The importer is tests/fake_importer.py and the database is an in-memory store; the SQL itself (SqlStore) and the
real loaders are only exercised against a real database.
"""
from __future__ import annotations

import pytest

from test_upload_and_guide import B, signed_in  # noqa: F401  (B is a fixture)
from test_upload_and_guide import test_catalogue_matches_the_importer as _load_real_importer
import fake_importer as FI  # noqa: E402
from test_app import HDR  # noqa: E402

import corrections as C  # noqa: E402

BATCH_OLD, BATCH_NEW = "a" * 64, "b" * 64


class Store:
    """In-memory stand-in for corrections.SqlStore."""

    def __init__(self):
        self.conn = object()
        self.is_installed = True
        self.locked = False
        self.loaded = {
            "Site Data": {"7": {"ID": 7, "Site_Code": "S7", "Date": "2024-05-08", "Water_Temp": 18.5, "Comments": None}},
            "Net Data": {"21": {"ID": 21, "Site_Code": "S7", "Net_Number_Code": "N1", "Mesh_Size": 2.5, "Set_Time": "09:00:00"},
                         "22": {"ID": 22, "Site_Code": "S7", "Net_Number_Code": "N2", "Mesh_Size": 3.0, "Set_Time": "09:30:00"}},
            "Fish Count": {"90": {"ID": 90, "Site_Code": "S7", "Species": "SVCP", "Count": 4}},
        }
        self.held = []
        self.log = []
        self.site_events = {"7": 500}
        self.net_links = {"21": (900, 500), "22": (901, 500)}

    # --- SqlStore interface ---
    def installed(self):
        return self.is_installed

    def platform_installed(self):
        return True

    def lock(self):
        if self.locked:
            raise C.CorrectionError("An import is running on this database.", 409)

    def corrections(self, source, sid=None):
        return [dict(r) for r in self.log if r["source_table"] == source and (sid is None or r["source_record_id"] == sid)]

    def loaded_rows(self, source):
        return {k: dict(v) for k, v in self.loaded.get(source, {}).items()}

    def held_rows(self):
        return [dict(h) for h in self.held]

    def site_event(self, sid):
        return self.site_events.get(sid)

    def net_link(self, sid):
        return self.net_links.get(sid)

    def event_site_id(self, event_id):
        return next((s for s, e in self.site_events.items() if e == event_id), None)

    def event_net_ids(self, event_id):
        return [n for n, (_, e) in self.net_links.items() if e == event_id]

    def insert(self, rows):
        for r in rows:
            self.log.append({**r, "source_correction_id": len(self.log) + 1, "decided_login": "toby",
                             "decided_at": "2026-12-07 10:00:00"})

    # --- helpers for the tests ---
    def hold(self, source, sid, payload, batch=BATCH_NEW):
        self.held.append({"batch_id": batch, "source_table": source, "row_number": 1, "source_id": sid,
                          "reason": "HISTORICAL_PAYLOAD_CHANGED", "created_at": "2026-12-01 09:00:00",
                          "source_name": "AC Master 2026.accdb", "payload": payload})


@pytest.fixture()
def S(B):  # noqa: F811
    store = Store()
    B.correction_svc.store_factory = lambda conn, imp: store
    FI.SITE_EVENTS.update({"7": 500})
    FI.NET_SETS.update({"21": 900, "22": 901})
    return store


def approval(**extra):
    return {"target": "test", "by": "Toby", "reason": "Datasheet says 2.0", "confirm": "APPLY", **extra}


# ---------------- pure logic ----------------
def test_classify_fields_covers_every_case():
    prev = {"A": "1", "B": "2", "C": "3", "D": "4", "E": "5", "F": "6"}
    inc = {"A": "1", "B": "20", "C": "30", "D": "4", "E": "50", "F": "60"}
    fixes = {"C": "30", "D": "40", "F": "61"}
    rejected = {"E": {"50"}}
    got = {f["column"]: f["status"] for f in C.classify_fields(prev, inc, fixes, rejected)}
    assert got == {"B": "ACCESS_CHANGE",          # changed in Access, master untouched
                   "C": "MATCHES_MASTER",         # Access caught up with the master fix
                   "D": "OLD_VALUE_FIX_KEPT",     # stale Access copy: the fix wins, no decision
                   "E": "ALREADY_REJECTED",       # same value was rejected before
                   "F": "CONFLICT"}               # both changed, differently
    assert "A" not in got
    needs = [f["column"] for f in C.classify_fields(prev, inc, fixes, rejected) if f["needs_decision"]]
    assert needs == ["B", "F"]


def test_fold_corrections_keeps_latest_fix_and_rejected_values():
    log = [{"source_correction_id": 1, "source_record_id": "7", "column_name": "X", "origin": "MASTER_FIX", "master_value": "a", "incoming_value": None},
           {"source_correction_id": 3, "source_record_id": "7", "column_name": "X", "origin": "ACCESS_ACCEPTED", "master_value": "c", "incoming_value": "c"},
           {"source_correction_id": 2, "source_record_id": "7", "column_name": "Y", "origin": "ACCESS_REJECTED", "master_value": "y", "incoming_value": "z"}]
    fixes, rejected = C.fold_corrections(log)
    assert fixes == {"7": {"X": "c"}} and rejected["7"]["Y"] == {"z"}


def test_clean_value():
    assert C.clean_value("") == C.NULL and C.clean_value(None) == C.NULL and C.clean_value(" 2.0 ") == "2.0"


# ---------------- held rows ----------------
def test_held_is_admin_only_and_needs_the_log(B, S):  # noqa: F811
    assert signed_in(B, "reader").get("/api/admin/corrections/held?target=test").status_code == 403
    S.is_installed = False
    r = signed_in(B, "toby").get("/api/admin/corrections/held?target=test").json
    assert r["installed"] is False


def test_held_row_shows_what_changed(B, S):  # noqa: F811
    S.hold("Net Data", "21", {**S.loaded["Net Data"]["21"], "Mesh_Size": 2.0})
    r = signed_in(B, "toby").get("/api/admin/corrections/held?target=test").json
    assert r["installed"] and r["needing_decision"] == 1
    row = r["rows"][0]
    assert (row["source_table"], row["source_id"], row["needs_decision"], row["master"]["auto"]) == ("Net Data", "21", 1, True)
    assert row["fields"] == [{"column": "Mesh_Size", "loaded": "2.5", "master": "2.5", "incoming": "2", "status": "ACCESS_CHANGE",
                              "needs_decision": True, "locked": False, "explain": C.STATUS_TEXT["ACCESS_CHANGE"]}]


def test_a_stale_access_copy_never_undoes_a_master_fix(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    assert c.post("/api/admin/corrections/fix", json=approval(source="Net Data", id="21", changes={"Mesh_Size": "2.0"}),
                  headers=HDR).status_code == 200
    # next season's file still has the old mesh size, and a new comment
    S.hold("Net Data", "21", {**S.loaded["Net Data"]["21"], "Comments": "torn"})
    row = c.get("/api/admin/corrections/held?target=test").json["rows"][0]
    by = {f["column"]: f for f in row["fields"]}
    assert by["Mesh_Size"]["status"] == "OLD_VALUE_FIX_KEPT" and by["Mesh_Size"]["master"] == "2.0"
    assert by["Comments"]["status"] == "ACCESS_CHANGE" and row["needs_decision"] == 1


# ---------------- fix a value ----------------
def test_fix_net_value_updates_master_with_the_loader(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    row = c.get("/api/admin/corrections/row?target=test&source=Net Data&id=21").json
    assert {x["column"]: x["locked"] is not None for x in row["columns"]}["Site_Code"] is True
    r = c.post("/api/admin/corrections/fix", json=approval(source="Net Data", id="21", changes={"Mesh_Size": "2.0"}), headers=HDR)
    assert r.status_code == 200, r.json
    assert r.json["master_status"] == "APPLIED" and "harvest_net_set 900" in r.json["master_note"]
    kind, loaded_row, event, site_date = FI.LOADER_CALLS[-1]
    assert (kind, loaded_row["Mesh_Size"], loaded_row["Set_Time"], event, site_date) == ("net", "2.0", "09:00:00", 500, "2024-05-08")
    entry = S.log[-1]
    assert (entry["origin"], entry["column_name"], entry["access_value"], entry["master_value"], entry["decided_by"]) == \
        ("MASTER_FIX", "Mesh_Size", "2.5", "2.0", "Toby")
    again = c.get("/api/admin/corrections/row?target=test&source=Net Data&id=21").json
    assert {x["column"]: (x["current"], x["corrected"]) for x in again["columns"]}["Mesh_Size"] == ("2.0", True)
    assert again["history"][0]["origin"] == "MASTER_FIX"


def test_fix_rules(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    post = lambda **kw: c.post("/api/admin/corrections/fix", json=approval(source="Net Data", id="21", **kw), headers=HDR)  # noqa: E731
    assert "Site_Code" in post(changes={"Site_Code": "S8"}).json["error"]
    assert "already the current" in post(changes={"Mesh_Size": "2.50"}).json["error"]
    assert "no column" in post(changes={"Nope": "1"}).json["error"]
    assert "APPLY" in post(changes={"Mesh_Size": "2"}, confirm="yes").json["error"]
    assert "name" in c.post("/api/admin/corrections/fix", json={**approval(source="Net Data", id="21", changes={"Mesh_Size": "2"}), "by": ""},
                            headers=HDR).json["error"]
    assert "why" in c.post("/api/admin/corrections/fix", json={**approval(source="Net Data", id="21", changes={"Mesh_Size": "2"}), "reason": ""},
                           headers=HDR).json["error"].lower()
    r = c.post("/api/admin/corrections/fix", json=approval(source="Net Data", id="999", changes={"Mesh_Size": "2"}), headers=HDR)
    assert r.status_code == 404
    assert S.log == [] and FI.LOADER_CALLS == []


def test_production_fix_needs_the_database_name(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    body = approval(source="Net Data", id="21", changes={"Mesh_Size": "2"}, target="main")
    assert "PRODUCTION" in c.post("/api/admin/corrections/fix", json=body, headers=HDR).json["error"]
    ok = c.post("/api/admin/corrections/fix", json={**body, "confirm_database": B.Config.DATABASE}, headers=HDR)
    assert ok.status_code == 200


def test_insert_only_tables_are_logged_as_manual(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    r = c.post("/api/admin/corrections/fix", json=approval(source="Fish Count", id="90", changes={"Count": "5"}), headers=HDR).json
    assert r["master_status"] == "MANUAL" and "by hand" in r["master_note"]
    assert FI.LOADER_CALLS == [] and S.log[-1]["master_status"] == "MANUAL"


def test_site_fix_also_reruns_its_nets(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    r = c.post("/api/admin/corrections/fix", json=approval(source="Site Data", id="7", changes={"Date": "2024-05-09"}), headers=HDR).json
    assert r["master_status"] == "APPLIED" and "2 net(s)" in r["master_note"]
    assert FI.LOADER_CALLS[0][0] == "site" and FI.LOADER_CALLS[0][1]["Date"] == "2024-05-09"
    assert sorted((k, row["ID"], d) for k, row, _, d in FI.LOADER_CALLS[1:]) == [("net", 21, "2024-05-09"), ("net", 22, "2024-05-09")]


def test_writes_wait_for_a_running_import(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    S.locked = True
    r = c.post("/api/admin/corrections/fix", json=approval(source="Net Data", id="21", changes={"Mesh_Size": "2"}), headers=HDR)
    assert r.status_code == 409 and S.log == []


# ---------------- decide a held row ----------------
def test_keep_master_values_is_remembered(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    S.hold("Net Data", "21", {**S.loaded["Net Data"]["21"], "Mesh_Size": 2.0})
    r = c.post("/api/admin/corrections/decide", json=approval(source="Net Data", id="21", batch=BATCH_NEW, decision="KEEP"), headers=HDR)
    assert r.status_code == 200, r.json
    assert r.json["master_status"] == "UNCHANGED" and FI.LOADER_CALLS == []
    assert (S.log[-1]["origin"], S.log[-1]["incoming_value"], S.log[-1]["batch_id"]) == ("ACCESS_REJECTED", "2", BATCH_NEW)
    row = c.get("/api/admin/corrections/held?target=test").json["rows"][0]
    assert row["needs_decision"] == 0 and row["fields"][0]["status"] == "ALREADY_REJECTED"
    again = c.post("/api/admin/corrections/decide", json=approval(source="Net Data", id="21", batch=BATCH_NEW, decision="KEEP"), headers=HDR)
    assert again.status_code == 409


def test_accept_access_values_updates_master(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    S.hold("Site Data", "7", {**S.loaded["Site Data"]["7"], "Water_Temp": 19.0, "Comments": "windy"})
    r = c.post("/api/admin/corrections/decide", json=approval(source="Site Data", id="7", batch=BATCH_NEW, decision="ACCEPT"), headers=HDR)
    assert r.status_code == 200, r.json
    assert r.json["master_status"] == "APPLIED" and sorted(r.json["columns"]) == ["Comments", "Water_Temp"]
    site = FI.LOADER_CALLS[0][1]
    assert (site["Water_Temp"], site["Comments"]) == ("19", "windy")
    assert {e["origin"] for e in S.log} == {"ACCESS_ACCEPTED"}
    row = c.get("/api/admin/corrections/held?target=test").json["rows"][0]
    assert row["needs_decision"] == 0 and {f["status"] for f in row["fields"]} == {"MATCHES_MASTER"}


def test_decide_checks_the_batch_and_locked_columns(B, S):  # noqa: F811
    c = signed_in(B, "toby")
    S.hold("Net Data", "21", {**S.loaded["Net Data"]["21"], "Site_Code": "S9"})
    stale = c.post("/api/admin/corrections/decide", json=approval(source="Net Data", id="21", batch=BATCH_OLD, decision="ACCEPT"), headers=HDR)
    assert stale.status_code == 409
    locked = c.post("/api/admin/corrections/decide", json=approval(source="Net Data", id="21", batch=BATCH_NEW, decision="ACCEPT"), headers=HDR)
    assert locked.status_code == 400 and "Site_Code" in locked.json["error"]
    keep = c.post("/api/admin/corrections/decide", json=approval(source="Net Data", id="21", batch=BATCH_NEW, decision="KEEP"), headers=HDR)
    assert keep.status_code == 200
    bad = c.post("/api/admin/corrections/decide", json=approval(source="Net Data", id="21", batch=BATCH_NEW, decision="MAYBE"), headers=HDR)
    assert bad.status_code == 400


def test_fake_loaders_match_the_real_signatures():
    import inspect as I
    import sys
    if "real_importer" not in sys.modules:
        _load_real_importer()  # loads the real IRBS_Import_Readable.py (skips if its dependencies are missing)
    real = sys.modules["real_importer"]
    for name in ("site_net_normalize_scalar", "clean_source_id_str", "importer_read_baseline",
                 "audit_load_one_site_event", "audit_load_one_net"):
        assert list(I.signature(getattr(real, name)).parameters) == list(I.signature(getattr(FI, name)).parameters), name
    assert real.audit_SOURCE_DATABASE == FI.audit_SOURCE_DATABASE
