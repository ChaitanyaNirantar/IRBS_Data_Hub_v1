"""
Data upload tab, "Changes and corrections": the corrections log (sql/51_source_corrections.sql).

Why: every upload re-sends all past seasons. The importer never overwrites a row it already loaded: an unchanged row
is SKIPped and a changed one is HELD (HISTORICAL_PAYLOAD_CHANGED). Two things were missing, and this module adds them:

  1. Held changes had nowhere to go. Here each held row is compared, column by column, with
       - the last Access version that was loaded (the importer's own baseline, importer_read_baseline), and
       - any correction already made to the master database,
     and an administrator ACCEPTS the new Access values or KEEPS the master values. The decision is logged, so the
     same values arriving in a later upload are recognised as already decided.
  2. A value could not be fixed in the master database without editing SQL by hand. Here a fix is recorded in
     Access terms (table + ID + column) and, for Site Data and Net Data, applied to the master record by re-running
     the importer's own row loader (audit_load_one_site_event / audit_load_one_net) on the corrected row, in the
     same transaction. Other tables are loaded by insert-only loaders, so their fixes are logged as MANUAL: the log
     keeps the value, and the master row is updated by hand.

Like import_service, the importer file is used unchanged. Values are compared as the importer compares them
(site_net_normalize_scalar), so "2.50" and 2.5 are the same value and an empty cell is "<NULL>".
"""
from __future__ import annotations

import json
from collections import defaultdict

from portal_core import SOURCE_DATABASE

NULL = "<NULL>"
CHANGED_REASONS = ("HISTORICAL_PAYLOAD_CHANGED", "HISTORICAL_PAYLOAD_CHANGED_OR_BASELINE_UNAVAILABLE")
AUTO_APPLY = {"site": "Site Data", "net": "Net Data"}   # adapters whose loader can update an existing master row
LOCKED = {"ID": "The Access ID is the row's identity; it can't be corrected.",
          "Site_Code": "Changing a Site_Code moves records to another sampling event. Do it by hand in both "
                       "Access and the master database."}
NEEDS_DECISION = ("ACCESS_CHANGE", "CONFLICT")
STATUS_TEXT = {
    "ACCESS_CHANGE": "Changed in Access. The master still has the value that was loaded.",
    "CONFLICT": "Changed in Access, and the master was corrected to a different value.",
    "MATCHES_MASTER": "Access now has the same value as the master. Nothing to do.",
    "OLD_VALUE_FIX_KEPT": "Access still has the old value; the master correction is kept.",
    "ALREADY_REJECTED": "This Access value was rejected before; the master value is kept.",
}
MAX_HELD_ROWS = 500


class CorrectionError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------------
# Pure logic (no database)
# ---------------------------------------------------------------------
def payload_columns(*rows: dict) -> list[str]:
    cols = []
    for r in rows:
        for c in r or {}:
            if c != "ID" and not str(c).startswith("_") and c not in cols:
                cols.append(c)
    return cols


def normalized(imp, row: dict) -> dict[str, str]:
    return {c: imp.site_net_normalize_scalar(row.get(c)) for c in payload_columns(row)}


def classify_fields(previous: dict[str, str], incoming: dict[str, str], fixes: dict[str, str],
                    rejected: dict[str, set]) -> list[dict]:
    """Compare one held row column by column.

    previous  the last Access version that was loaded (normalised)
    incoming  the newer Access version the importer held (normalised)
    fixes     column -> value the master holds now, for corrected columns only
    rejected  column -> Access values rejected before
    Columns that are the same everywhere are left out.
    """
    out = []
    for c in payload_columns(previous, incoming):
        p, i = previous.get(c, NULL), incoming.get(c, NULL)
        m = fixes.get(c, p)
        if i == p and m == p:
            continue
        if i == m:
            status = "MATCHES_MASTER"
        elif i == p:
            status = "OLD_VALUE_FIX_KEPT"
        elif i in rejected.get(c, ()):
            status = "ALREADY_REJECTED"
        elif m != p:
            status = "CONFLICT"
        else:
            status = "ACCESS_CHANGE"
        out.append({"column": c, "loaded": p, "master": m, "incoming": i, "status": status,
                    "needs_decision": status in NEEDS_DECISION, "locked": c in LOCKED, "explain": STATUS_TEXT[status]})
    return out


def fold_corrections(rows: list[dict]) -> tuple[dict, dict]:
    """Log rows (oldest first) -> (fixes[sid][col] = current master value, rejected[sid][col] = {values})."""
    fixes: dict = defaultdict(dict)
    rejected: dict = defaultdict(lambda: defaultdict(set))
    for r in sorted(rows, key=lambda x: x["source_correction_id"]):
        sid, col = r["source_record_id"], r["column_name"]
        if r["origin"] == "ACCESS_REJECTED":
            rejected[sid][col].add(r["incoming_value"])
        else:
            fixes[sid][col] = r["master_value"]
    return fixes, rejected


def master_mode(adapter: str | None, source: str) -> dict:
    if adapter in AUTO_APPLY:
        return {"auto": True, "text": f"Updates the master record directly with the importer's own {source} loader."}
    return {"auto": False, "text": f"{source} is loaded by an insert-only loader, so the master row isn't changed "
                                   "automatically. The fix is logged (it will be in the rebuilt Access copy); "
                                   "update the master row by hand (use the Database guide trace to find it)."}


def clean_value(v) -> str:
    """A value typed in the app -> the importer's normalised text. Empty or None = empty Access cell."""
    if v is None:
        return NULL
    s = str(v).strip()
    return NULL if s == "" or s.upper() == NULL else s


def same_value(a: str, b: str) -> bool:
    """Typed "2.50" and stored "2.5" are the same number; text is compared exactly."""
    if a == b:
        return True
    from decimal import Decimal, InvalidOperation
    try:
        return Decimal(a) == Decimal(b)
    except (InvalidOperation, TypeError, ValueError):
        return False


# ---------------------------------------------------------------------
# Database access (SQL Server). Tests replace this class with an in-memory one.
# ---------------------------------------------------------------------
class SqlStore:
    def __init__(self, conn, imp):
        self.conn, self.imp = conn, imp

    def _q(self, sql: str, **p):
        from sqlalchemy import text
        return self.conn.execute(text(sql), p)

    def installed(self) -> bool:
        from sqlalchemy import inspect
        return inspect(self.conn).has_table("source_correction", schema="irbs")

    def platform_installed(self) -> bool:
        from sqlalchemy import inspect
        return inspect(self.conn).has_table("platform_row", schema="stg")

    def lock(self) -> None:
        n = self._q("DECLARE @r int; EXEC @r=sys.sp_getapplock @Resource='IRBS_PLATFORM_IMPORT',@LockMode='Exclusive',"
                    "@LockOwner='Transaction',@LockTimeout=0; SELECT @r;").scalar_one()
        if n < 0:
            raise CorrectionError("An import is running on this database. Try again when it has finished.", 409)

    def corrections(self, source: str, sid: str | None = None) -> list[dict]:
        sql = ("SELECT source_correction_id, source_record_id, column_name, access_value, incoming_value, master_value, "
               "origin, batch_id, master_status, master_note, reason, decided_by, decided_login, decided_at "
               "FROM irbs.source_correction WHERE source_database=:db AND source_table=:s")
        p = {"db": SOURCE_DATABASE, "s": source}
        if sid is not None:
            sql += " AND source_record_id=:sid"
            p["sid"] = sid
        rows = [dict(r) for r in self._q(sql + " ORDER BY source_correction_id", **p).mappings()]
        for r in rows:
            r["decided_at"] = str(r["decided_at"])[:19]
        return rows

    def loaded_rows(self, source: str) -> dict[str, dict]:
        """The last Access version the importer loaded for each ID (its reviewed baseline + later loads)."""
        rule = self.imp.routing_RULES[source]
        frame = self.imp.importer_read_baseline(self.conn, rule, source)
        out = {}
        for rec in frame.to_dict("records"):
            sid = self.imp.clean_source_id_str(rec.get("ID"))
            if sid is not None:
                out[sid] = rec
        return out

    def held_rows(self) -> list[dict]:
        """The newest staging decision for each Access row, where that decision is a HOLD for a changed row."""
        reasons = ", ".join(f"'{r}'" for r in CHANGED_REASONS)  # module constants, not user input
        rows = self._q(
            "WITH ranked AS ("
            " SELECT s.batch_id, s.source_table, s.row_number, s.source_id, s.disposition, s.reason, b.created_at,"
            "  ROW_NUMBER() OVER (PARTITION BY s.source_table, s.source_id ORDER BY b.created_at DESC, s.batch_id DESC) AS rn"
            " FROM stg.platform_row s JOIN raw_ac.platform_batch b ON b.batch_id = s.batch_id"
            " WHERE s.source_id IS NOT NULL)"
            f" SELECT TOP ({MAX_HELD_ROWS}) h.batch_id, h.source_table, h.row_number, h.source_id, h.reason, h.created_at,"
            "  b.source_name, r.payload"
            " FROM ranked h JOIN raw_ac.platform_row r ON r.batch_id = h.batch_id AND r.source_table = h.source_table"
            "  AND r.row_number = h.row_number JOIN raw_ac.platform_batch b ON b.batch_id = h.batch_id"
            f" WHERE h.rn = 1 AND h.disposition = 'HOLD' AND h.reason IN ({reasons})"
            " ORDER BY h.source_table, h.created_at DESC, h.row_number").mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = self.imp.importer_unpack(json.loads(d["payload"]))
            d["created_at"] = str(d["created_at"])[:19]
            out.append(d)
        return out

    def site_event(self, sid: str) -> int | None:
        return self._q("SELECT harvest_event_id FROM irbs.harvest_event WHERE source_database=:db "
                       "AND source_table=N'Site Data' AND source_record_id=:sid", db=SOURCE_DATABASE, sid=sid).scalar_one_or_none()

    def net_link(self, sid: str) -> tuple[int, int] | None:
        r = self._q("SELECT harvest_net_set_id, harvest_event_id FROM irbs.harvest_net_set WHERE source_database=:db "
                    "AND source_table=N'Net Data' AND source_record_id=:sid", db=SOURCE_DATABASE, sid=sid).first()
        return (int(r[0]), int(r[1])) if r else None

    def event_site_id(self, event_id: int) -> str | None:
        return self._q("SELECT source_record_id FROM irbs.harvest_event WHERE harvest_event_id=:e AND source_database=:db "
                       "AND source_table=N'Site Data'", e=event_id, db=SOURCE_DATABASE).scalar_one_or_none()

    def event_net_ids(self, event_id: int) -> list[str]:
        return [str(x) for x in self._q("SELECT source_record_id FROM irbs.harvest_net_set WHERE harvest_event_id=:e "
                                        "AND source_database=:db AND source_table=N'Net Data'",
                                        e=event_id, db=SOURCE_DATABASE).scalars()]

    def insert(self, rows: list[dict]) -> None:
        for r in rows:
            self._q("INSERT INTO irbs.source_correction (source_database, source_table, source_record_id, column_name, "
                    "access_value, incoming_value, master_value, origin, batch_id, master_status, master_note, reason, decided_by) "
                    "VALUES (:db, :source_table, :source_record_id, :column_name, :access_value, :incoming_value, :master_value, "
                    ":origin, :batch_id, :master_status, :master_note, :reason, :decided_by)", db=SOURCE_DATABASE, **r)


# ---------------------------------------------------------------------
# The service the app calls
# ---------------------------------------------------------------------
class CorrectionService:
    def __init__(self, imports, store_factory=SqlStore):
        self.imports = imports          # import_service.ImportService: targets, engines, the one-job-at-a-time rule
        self.store_factory = store_factory

    def _imp(self):
        from import_service import importer
        return importer()

    def _rule(self, imp, source: str):
        rule = imp.routing_RULES.get(source)
        if not rule:
            raise CorrectionError("Choose one of the Access tables the importer loads.")
        return rule

    def _read(self, tid: str, user: str, password: str, fn):
        imp = self._imp()
        t = self.imports.target(tid)
        eng = self.imports.engine(self.imports.config(t), user, password)
        try:
            with eng.connect() as conn:
                store = self.store_factory(conn, imp)
                if not store.installed():
                    return {"installed": False, "target": {k: t[k] for k in ("id", "label", "database", "environment")}}
                return {"installed": True, "target": {k: t[k] for k in ("id", "label", "database", "environment")},
                        **fn(imp, store)}
        finally:
            eng.dispose()

    # ---------------- read ----------------
    def held(self, tid: str, user: str, password: str) -> dict:
        def run(imp, store):
            if not store.platform_installed():
                return {"rows": [], "truncated": False}
            held = store.held_rows()
            out = []
            for source in sorted({h["source_table"] for h in held}):
                rule = imp.routing_RULES.get(source)
                if not rule:
                    continue
                loaded = store.loaded_rows(source)
                fixes, rejected = fold_corrections(store.corrections(source))
                for h in (x for x in held if x["source_table"] == source):
                    sid = h["source_id"]
                    base = loaded.get(sid)
                    fields = classify_fields(normalized(imp, base), normalized(imp, h["payload"]), fixes.get(sid, {}),
                                             rejected.get(sid, {})) if base is not None else []
                    need = [f for f in fields if f["needs_decision"]]
                    out.append({"source_table": source, "source_id": sid, "batch_id": h["batch_id"],
                                "source_name": h["source_name"], "uploaded_at": h["created_at"], "reason": h["reason"],
                                "fields": fields, "needs_decision": len(need), "resolved": len(fields) - len(need),
                                "locked": [f["column"] for f in need if f["locked"]], "no_baseline": base is None,
                                "master": master_mode(rule.adapter, source)})
            out.sort(key=lambda r: (r["needs_decision"] == 0, r["source_table"], r["source_id"]))
            return {"rows": out, "truncated": len(held) >= MAX_HELD_ROWS,
                    "needing_decision": sum(1 for r in out if r["needs_decision"])}
        return self._read(tid, user, password, run)

    def row(self, tid: str, user: str, password: str, source: str, sid: str) -> dict:
        def run(imp, store):
            rule = self._rule(imp, source)
            base = store.loaded_rows(source).get(sid)
            if base is None:
                raise CorrectionError(f"{source} ID {sid} hasn't been loaded by the importer, so there is nothing to correct.", 404)
            log = store.corrections(source, sid)
            fixes, rejected = fold_corrections(log)
            loaded = normalized(imp, base)
            current = {**loaded, **fixes.get(sid, {})}
            return {"source_table": source, "source_id": sid, "master": master_mode(rule.adapter, source),
                    "columns": [{"column": c, "loaded": loaded.get(c, NULL), "current": current.get(c, NULL),
                                 "corrected": c in fixes.get(sid, {}), "locked": LOCKED.get(c)} for c in payload_columns(loaded)],
                    "history": list(reversed(log))[:200]}
        return self._read(tid, user, password, run)

    # ---------------- write ----------------
    def _write(self, tid: str, user: str, password: str, confirm: str, confirm_db: str | None, fn) -> dict:
        t = self.imports.target(tid)
        self.imports._check_approval(t, confirm, confirm_db)
        cur = self.imports.current
        if cur and cur.status == "running":
            raise CorrectionError(f"{cur.owner} is running \"{cur.label}\". Wait for it to finish.", 409)
        imp = self._imp()
        eng = self.imports.engine(self.imports.config(t), user, password)
        try:
            with eng.connect() as conn:
                with conn.begin():
                    store = self.store_factory(conn, imp)
                    if not store.installed():
                        raise CorrectionError("The corrections log isn't installed in this database. Run "
                                              "sql/51_source_corrections.sql first (see DEPLOY.md).", 503)
                    store.lock()
                    result = fn(imp, store)
        finally:
            eng.dispose()
        if self.imports.after_write:
            self.imports.after_write()
        return {"target": {k: t[k] for k in ("id", "database", "environment")}, **result}

    def fix(self, tid: str, user: str, password: str, source: str, sid: str, changes: dict, reason: str, by: str,
            confirm: str, confirm_db: str | None) -> dict:
        """MASTER_FIX: correct one or more columns of an imported Access row."""
        if not changes:
            raise CorrectionError("Change at least one value.")

        def run(imp, store):
            rule = self._rule(imp, source)
            base, current, fixes = self._current(imp, store, source, sid)
            wanted = {c: clean_value(v) for c, v in changes.items()}
            for c in wanted:
                if c not in current:
                    raise CorrectionError(f"{source} has no column {c!r}.")
                if c in LOCKED:
                    raise CorrectionError(f"{c}: {LOCKED[c]}")
            changed = {c: v for c, v in wanted.items() if not same_value(v, current[c])}
            if not changed:
                raise CorrectionError("Those are already the current values. Nothing to change.")
            status, note = self._apply_master(imp, store, rule, source, sid, base, {**fixes, **changed})
            store.insert([{"source_table": source, "source_record_id": sid, "column_name": c,
                           "access_value": normalized(imp, base).get(c, NULL), "incoming_value": None,
                           "master_value": v, "origin": "MASTER_FIX", "batch_id": None, "master_status": status,
                           "master_note": note, "reason": reason, "decided_by": by} for c, v in changed.items()])
            return {"recorded": len(changed), "master_status": status, "master_note": note,
                    "columns": sorted(changed)}
        return self._write(tid, user, password, confirm, confirm_db, run)

    def decide(self, tid: str, user: str, password: str, source: str, sid: str, batch: str, decision: str,
               reason: str, by: str, confirm: str, confirm_db: str | None) -> dict:
        """ACCEPT the held Access values (ACCESS_ACCEPTED) or KEEP the master values (ACCESS_REJECTED)."""
        if decision not in ("ACCEPT", "KEEP"):
            raise CorrectionError("Choose Accept Access values or Keep master values.")

        def run(imp, store):
            rule = self._rule(imp, source)
            held = next((h for h in store.held_rows() if h["source_table"] == source and h["source_id"] == sid), None)
            if held is None or held["batch_id"] != batch:
                raise CorrectionError("That held row has changed or is no longer held. Reload the list.", 409)
            base, current, fixes = self._current(imp, store, source, sid)
            _, rejected = fold_corrections(store.corrections(source, sid))
            fields = [f for f in classify_fields(normalized(imp, base), normalized(imp, held["payload"]), fixes,
                                                 rejected.get(sid, {})) if f["needs_decision"]]
            if not fields:
                raise CorrectionError("Nothing in this row needs a decision any more. Reload the list.", 409)
            loaded = normalized(imp, base)
            if decision == "KEEP":
                rows = [{"source_table": source, "source_record_id": sid, "column_name": f["column"],
                         "access_value": loaded.get(f["column"], NULL), "incoming_value": f["incoming"],
                         "master_value": f["master"], "origin": "ACCESS_REJECTED", "batch_id": batch,
                         "master_status": "UNCHANGED", "master_note": None, "reason": reason, "decided_by": by} for f in fields]
                store.insert(rows)
                return {"recorded": len(rows), "decision": "KEEP", "master_status": "UNCHANGED",
                        "master_note": "The master values were kept.", "columns": [f["column"] for f in fields]}
            locked = [f["column"] for f in fields if f["locked"]]
            if locked:
                raise CorrectionError(f"{', '.join(locked)} changed in Access. {LOCKED.get(locked[0], '')} "
                                      "You can still keep the master values.")
            accepted = {f["column"]: f["incoming"] for f in fields}
            status, note = self._apply_master(imp, store, rule, source, sid, base, {**fixes, **accepted})
            store.insert([{"source_table": source, "source_record_id": sid, "column_name": c,
                           "access_value": loaded.get(c, NULL), "incoming_value": v, "master_value": v,
                           "origin": "ACCESS_ACCEPTED", "batch_id": batch, "master_status": status,
                           "master_note": note, "reason": reason, "decided_by": by} for c, v in accepted.items()])
            return {"recorded": len(accepted), "decision": "ACCEPT", "master_status": status, "master_note": note,
                    "columns": sorted(accepted)}
        return self._write(tid, user, password, confirm, confirm_db, run)

    # ---------------- helpers ----------------
    @staticmethod
    def _current(imp, store, source: str, sid: str):
        base = store.loaded_rows(source).get(sid)
        if base is None:
            raise CorrectionError(f"{source} ID {sid} hasn't been loaded by the importer, so there is nothing to correct.", 404)
        fixes, _ = fold_corrections(store.corrections(source, sid))
        fixes = fixes.get(sid, {})
        return base, {**normalized(imp, base), **fixes}, fixes

    @staticmethod
    def _row_with(base: dict, values: dict[str, str]) -> dict:
        """The loaded Access row with corrected values put in (as the loaders read them: text, None for empty)."""
        row = dict(base)
        for c, v in values.items():
            row[c] = None if v == NULL else v
        return row

    def _apply_master(self, imp, store, rule, source: str, sid: str, base: dict, values: dict[str, str]):
        """Update the master record from the corrected Access row. Returns (master_status, master_note)."""
        if rule.adapter not in AUTO_APPLY:
            return "MANUAL", master_mode(rule.adapter, source)["text"]
        import pandas as pd
        row = self._row_with(base, values)
        if rule.adapter == "site":
            event = store.site_event(sid)
            if event is None:
                return "MANUAL", ("This Site Data row has no master event of its own (it was merged into another "
                                  "row with the same Site_Code). Update the event by hand.")
            got = imp.audit_load_one_site_event(store.conn, pd.Series(row))
            if int(got) != int(event):
                raise CorrectionError("The Site Data loader returned a different event. Nothing was written.", 500)
            note = f"Updated irbs.harvest_event {event} (and its sampling occurrence and environment)."
            # net set/pull datetimes are built from the site's Date; re-run the net loader so they follow it
            nets = self._reload_nets(imp, store, event, row.get("Date"))
            if nets:
                note += f" Re-ran the Net Data loader for its {nets} net(s) so set/pull times follow the site date."
            return "APPLIED", note
        link = store.net_link(sid)
        if link is None:
            return "MANUAL", "This Net Data row has no master net set of its own. Update it by hand."
        net_id, event = link
        site_date = self._site_date(imp, store, event)
        got, _, _ = imp.audit_load_one_net(store.conn, pd.Series(row), int(event), site_date)
        if int(got) != int(net_id):
            raise CorrectionError("The Net Data loader returned a different net. Nothing was written.", 500)
        return "APPLIED", f"Updated irbs.harvest_net_set {net_id}."

    def _site_date(self, imp, store, event: int):
        site_sid = store.event_site_id(event)
        if site_sid is None:
            return None
        base = store.loaded_rows("Site Data").get(site_sid)
        if base is None:
            return None
        fixes, _ = fold_corrections(store.corrections("Site Data", site_sid))
        return self._row_with(base, fixes.get(site_sid, {})).get("Date")

    def _reload_nets(self, imp, store, event: int, site_date) -> int:
        import pandas as pd
        ids = store.event_net_ids(event)
        if not ids:
            return 0
        loaded = store.loaded_rows("Net Data")
        n = 0
        for nid in ids:
            base = loaded.get(nid)
            if base is None:
                continue
            fixes, _ = fold_corrections(store.corrections("Net Data", nid))
            imp.audit_load_one_net(store.conn, pd.Series(self._row_with(base, fixes.get(nid, {}))), int(event), site_date)
            n += 1
        return n
