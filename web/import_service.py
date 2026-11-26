"""
Data upload tab: runs the verified Access importer (IRBS_Import_Readable.py) from the web app.

The importer file is imported UNCHANGED. Everything that decides or writes data is the importer's own code:
    importer_read_access      read a hash-verified temporary copy of the Access file
    importer_build_plan       preview one phase (install, raw, stage, final:<table>)
    importer_commit_phase     commit one approved phase (re-checks the plan hash under sp_getapplock)
    review_verify             read-only database checks          (mode REVIEW)
    review_retry_plan / review_apply_retry   reviewed unmapped rows (mode RETRY, TEST database only)
    importer_report           the stored phase reports

This module only adds what a web app needs around it: the signed-in person's SQL login instead of console
prompts, one background job at a time (the importer can take minutes), the uploaded snapshot and previewed
plans kept in memory, and the same JSON report files the console writes (IRBS_reports/<batch>/...).
"""
from __future__ import annotations

import importlib
import io
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

from portal_core import source_status

log = logging.getLogger("irbs.import")
audit = logging.getLogger("irbs.audit")
IMPORTER_MODULE = "IRBS_Import_Readable"
MAX_LOG_LINES = 3000
MAX_UPLOADS_KEPT = 3
PLAN_TTL_SECONDS = 4 * 3600


class ServiceError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------------
# The importer module (loaded on first use, so the rest of the app runs without sqlalchemy)
# ---------------------------------------------------------------------
_imp = None
_imp_error = None


def importer():
    global _imp, _imp_error
    if _imp is None and _imp_error is None:
        try:
            _imp = importlib.import_module(IMPORTER_MODULE)
        except Exception as exc:  # missing sqlalchemy, Python < 3.11 features, file not deployed ...
            _imp_error = f"{type(exc).__name__}: {exc}"
            log.warning("importer unavailable: %s", _imp_error)
    if _imp is None:
        raise ServiceError(f"The importer could not be loaded ({_imp_error}). See DEPLOY.md, Data upload.", 503)
    return _imp


def access_driver() -> str | None:
    try:
        import pyodbc
        return next((d for d in pyodbc.drivers() if "Access Driver" in d and "accdb" in d.lower()), None)
    except Exception:
        return None


def sql_driver() -> str:
    try:
        import pyodbc
        drivers = pyodbc.drivers()
    except Exception:
        drivers = []
    wanted = os.environ.get("IRBS_SQL_DRIVER")
    for d in ([wanted] if wanted else []) + ["ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"]:
        if d in drivers:
            return d
    return "ODBC Driver 18 for SQL Server"


# ---------------------------------------------------------------------
# print() from a job thread goes into that job's log (and still to the server console)
# ---------------------------------------------------------------------
class _Router(io.TextIOBase):
    def __init__(self, base):
        self.base = base
        self.local = threading.local()

    def write(self, s):
        job = getattr(self.local, "job", None)
        if job is not None:
            job.add_log(s)
        try:
            return self.base.write(s)
        except Exception:
            return len(s)

    def flush(self):
        try:
            self.base.flush()
        except Exception:
            pass

    @property
    def encoding(self):
        return getattr(self.base, "encoding", "utf-8")


def _router() -> _Router:
    if not isinstance(sys.stdout, _Router):
        sys.stdout = _Router(sys.stdout)
    return sys.stdout


class Job:
    def __init__(self, kind: str, label: str, owner: str, target: str | None, batch: str | None):
        self.id = uuid.uuid4().hex[:12]
        self.kind, self.label, self.owner, self.target, self.batch = kind, label, owner, target, batch
        self.status, self.started, self.finished = "running", time.time(), None
        self.result, self.full, self.error = None, None, None
        self.log: list[str] = []
        self._partial = ""

    def add_log(self, s: str) -> None:
        self._partial += s
        *lines, self._partial = self._partial.split("\n")
        for line in lines:
            self.log.append(time.strftime("%H:%M:%S ") + line)
        if len(self.log) > MAX_LOG_LINES:
            del self.log[: len(self.log) - MAX_LOG_LINES]

    def note(self, s: str) -> None:
        self.add_log(s + "\n")

    def to_dict(self, since: int = 0) -> dict:
        return {"id": self.id, "kind": self.kind, "label": self.label, "owner": self.owner, "target": self.target,
                "batch": self.batch, "status": self.status, "started": self.started, "finished": self.finished,
                "seconds": round((self.finished or time.time()) - self.started, 1),
                "log": self.log[since:], "log_total": len(self.log), "result": self.result, "error": self.error,
                "has_full": self.full is not None}


def _tag() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s)[:80]


class ImportService:
    def __init__(self, prod_server: str, prod_database: str, production_database: str, prod_trust_cert: bool,
                 test_server: str | None, test_database: str | None, test_trusted: bool, reports_dir: Path):
        self.production_database = production_database
        env = "production" if prod_database.casefold() == production_database.casefold() else "test"
        self._targets = {"main": {"id": "main", "label": f"{prod_database} on {prod_server}", "server": prod_server,
                                  "database": prod_database, "environment": env, "trusted": False,
                                  "trust_cert": prod_trust_cert}}
        if test_database:
            self._targets["test"] = {"id": "test", "label": f"{test_database} on {test_server or 'localhost'} (test)",
                                     "server": test_server or "localhost", "database": test_database,
                                     "environment": "test", "trusted": test_trusted, "trust_cert": True}
        self.reports_dir = reports_dir
        self.jobs: dict[str, Job] = {}
        self.current: Job | None = None
        self.uploads: dict[str, dict] = {}
        self.plans: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._env_lock = threading.Lock()
        self.after_write = None  # called after a committed phase or retry (the app clears its caches)
        self.db = PlatformQueries()

    # ---------------- setup ----------------
    def status(self) -> dict:
        drv = access_driver()
        try:
            importer()
            imp_ok, imp_err = True, None
        except ServiceError as exc:
            imp_ok, imp_err = False, str(exc)
        return {"importer_ok": imp_ok, "importer_error": imp_err, "access_driver": drv,
                "python": sys.version.split()[0], "python_ok": sys.version_info >= (3, 11),
                "targets": [{k: t[k] for k in ("id", "label", "server", "database", "environment")}
                            for t in self._targets.values()],
                "running": self.current.to_dict(len(self.current.log)) if self.current and self.current.status == "running" else None,
                "uploads": [self._upload_info(b) for b in self.uploads],
                "reports_dir": str(self.reports_dir)}

    def target(self, tid: str) -> dict:
        t = self._targets.get(tid or "main")
        if not t:
            raise ServiceError("Unknown target database.")
        return t

    def config(self, t: dict, allow_production_writes: bool = False) -> dict:
        """The same configuration dictionary the console builds from its prompts."""
        return {"server": t["server"], "database": t["database"], "production_database": self.production_database,
                "environment": t["environment"], "trusted_connection": t["trusted"],
                "trust_server_certificate": t["trust_cert"], "driver": sql_driver(),
                "allow_production_writes": bool(allow_production_writes and t["environment"] == "production")}

    def engine(self, cfg: dict, user: str, password: str):
        imp = importer()
        if cfg["trusted_connection"]:
            return imp.importer_engine_from_config(cfg)
        # importer_engine_from_config reads the login from the environment; the URL is built immediately,
        # so the variables only exist for the duration of this call (under a lock, never logged).
        with self._env_lock:
            old = {k: os.environ.get(k) for k in ("IRBS_SQL_USERNAME", "IRBS_SQL_PASSWORD")}
            os.environ["IRBS_SQL_USERNAME"], os.environ["IRBS_SQL_PASSWORD"] = user, password
            try:
                return imp.importer_engine_from_config(cfg)
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    # ---------------- jobs ----------------
    def start(self, kind: str, label: str, owner: str, fn, target: str | None = None, batch: str | None = None) -> Job:
        router = _router()
        with self._lock:
            if self.current and self.current.status == "running":
                c = self.current
                raise ServiceError(f"{c.owner} is already running \"{c.label}\". Wait for it to finish.", 409)
            job = Job(kind, label, owner, target, batch)
            self.jobs[job.id] = job
            self.current = job
            for old in sorted(self.jobs.values(), key=lambda j: j.started)[:-30]:
                self.jobs.pop(old.id, None)

        def run():
            router.local.job = job
            try:
                job.result = fn(job)
                job.status = "done"
                if kind in ("apply", "retry_apply") and self.after_write:
                    self.after_write()
                audit.info("import %s OK user=%s batch=%s target=%s", kind, owner, (batch or "")[:16], target)
            except Exception as exc:
                job.status, job.error = "failed", str(exc) or type(exc).__name__
                job.note("STOPPED: " + job.error)
                if not isinstance(exc, (ServiceError, ValueError)):
                    job.note(traceback.format_exc())
                audit.warning("import %s FAILED user=%s batch=%s: %s", kind, owner, (batch or "")[:16], job.error[:300])
            finally:
                job.finished = time.time()
                router.local.job = None

        threading.Thread(target=run, name=f"import-{kind}", daemon=True).start()
        return job

    def job(self, jid: str) -> Job:
        j = self.jobs.get(jid)
        if not j:
            raise ServiceError("That job is no longer available.", 404)
        return j

    # ---------------- helpers ----------------
    def _upload_info(self, batch: str) -> dict:
        u = self.uploads[batch]
        return {"batch_id": batch, "source_name": u["source_name"], "size": u["size"], "uploaded_by": u["by"],
                "uploaded_at": u["at"], "rows": sum(len(t["rows"]) for t in u["snapshot"]["tables"].values()),
                "tables": [{"name": n, "rows": len(t["rows"]), "columns": len(t["columns"]), **source_status(n)}
                           for n, t in sorted(u["snapshot"]["tables"].items(), key=lambda x: x[0].casefold())]}

    def _snapshot(self, batch: str, need_rows: bool = False) -> dict:
        u = self.uploads.get(batch)
        if u:
            return u["snapshot"]
        if need_rows:
            raise ServiceError("This phase needs the Access file itself. Upload it again (the same file gives the same batch).")
        return {"batch_id": batch, "source_name": "", "tables": {}}

    def _write(self, batch: str, name: str, obj) -> str:
        imp = importer()
        folder = self.reports_dir / _slug(batch)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(imp.importer_dumps(obj), encoding="utf-8")
        return str(path)

    def _store_plan(self, plan: dict, kind: str, target: str, owner: str, extra: dict | None = None) -> str:
        now = time.time()
        for k in [k for k, p in self.plans.items() if now - p["created"] > PLAN_TTL_SECONDS]:
            self.plans.pop(k, None)
        pid = uuid.uuid4().hex[:16]
        self.plans[pid] = {"plan": plan, "kind": kind, "target": target, "owner": owner, "created": now, **(extra or {})}
        return pid

    def plan_entry(self, pid: str) -> dict:
        p = self.plans.get(pid)
        if not p:
            raise ServiceError("That preview has expired or was already applied. Preview again.", 404)
        return p

    @staticmethod
    def summarize_plan(imp, plan: dict) -> dict:
        out = {"phase": plan["phase"], "batch_id": plan["batch_id"], "target": plan["target"],
               "plan_hash": plan["plan_hash"], "approval_phrase": imp.importer_approval_phrase(plan),
               "code_hash": plan.get("code_hash")}
        detail = plan["detail"]
        if plan["phase"] == "install":
            out["install"] = {"migration_sha256": detail.get("migration_sha256"), "sql": imp.INSTALL_SQL}
        elif plan["phase"] == "raw":
            out["raw"] = detail
        else:
            out["summary"] = imp.importer_summarize(detail)
            reasons, rows = {}, []
            for source, items in detail.items():
                for r in items:
                    key = (source, r["disposition"], r["reason"])
                    reasons[key] = reasons.get(key, 0) + 1
                    if r["disposition"] != "SKIP" and len(rows) < 2000:
                        rows.append({"source": source, **{k: r.get(k) for k in ("row_number", "source_id", "disposition", "reason")}})
            out["reasons"] = [{"source": s, "disposition": d, "reason": r, "rows": n}
                              for (s, d, r), n in sorted(reasons.items(), key=lambda x: (-x[1], x[0]))]
            out["rows"] = rows
            out["candidates"] = sum(1 for items in detail.values() for r in items if r["disposition"] == "CANDIDATE")
        return out

    @staticmethod
    def summarize_result(result: dict) -> dict:
        keep = {k: result.get(k) for k in ("phase", "batch_id", "plan_hash", "approved_by", "target", "tables",
                                            "summary", "loader", "reconciliation", "attempted")}
        for k in ("rejects", "quality_issues", "etl_runs"):
            if k in result:
                keep[k + "_count"] = len(result[k] or [])
                keep[k] = (result[k] or [])[:200]
        return {k: v for k, v in keep.items() if v is not None}

    # ---------------- READ the Access file ----------------
    def read_upload(self, owner: str, filename: str, save_to) -> Job:
        if not access_driver():
            raise ServiceError("This server has no Microsoft Access ODBC driver, so it can't read .accdb/.mdb files. "
                               "Run the Data Hub on a Windows PC with the Access Database Engine (see DEPLOY.md).", 503)
        importer()
        name = Path(filename or "").name
        if not re.search(r"\.(accdb|mdb)$", name, re.I):
            raise ServiceError("Choose an Access database file (.accdb or .mdb).")
        work = Path(tempfile.mkdtemp(prefix="irbs-upload-"))
        path = work / (_slug(Path(name).stem) + Path(name).suffix.lower())
        try:
            save_to(path)
            with open(path, "rb") as f:
                head = f.read(32)
            if b"Standard ACE DB" not in head and b"Standard Jet DB" not in head:
                raise ServiceError("That file is not an Access database.")
        except Exception:
            shutil.rmtree(work, ignore_errors=True)
            raise
        size = path.stat().st_size

        def run(job: Job):
            imp = importer()
            try:
                job.note(f"Reading {name} ({size / 1e6:.1f} MB) from a hash-verified temporary copy...")
                snapshot = imp.importer_read_access(path)
            finally:
                shutil.rmtree(work, ignore_errors=True)
            snapshot["source_name"] = name
            batch = snapshot["batch_id"]
            job.batch = batch
            self.uploads[batch] = {"snapshot": snapshot, "source_name": name, "size": size, "by": owner,
                                   "at": time.time()}
            while len(self.uploads) > MAX_UPLOADS_KEPT:
                self.uploads.pop(min(self.uploads, key=lambda b: self.uploads[b]["at"]))
            total = sum(len(t["rows"]) for t in snapshot["tables"].values())
            job.note(f"Read {total:,} rows from {len(snapshot['tables'])} tables. Batch {batch[:16]}...")
            logical = {}
            for n in snapshot["tables"]:
                st = source_status(n)
                if st["status"] == "LOADED":
                    logical.setdefault(st["logical"], []).append(n)
            warnings = [f"Tables {', '.join(v)} map to the same source ({k}). The importer will stop; keep only one."
                        for k, v in logical.items() if len(v) > 1]
            return {"upload": self._upload_info(batch), "warnings": warnings}

        return self.start("read", f"Read {name}", owner, run)

    # ---------------- batches, phases, issues (quick, read-only) ----------------
    def _connect(self, tid: str, user: str, password: str):
        t = self.target(tid)
        cfg = self.config(t)
        return t, cfg, self.engine(cfg, user, password)

    def overview(self, tid: str, user: str, password: str) -> dict:
        t, cfg, eng = self._connect(tid, user, password)
        try:
            with eng.connect() as conn:
                installed = self.db.installed(conn)
                return {"target": {k: t[k] for k in ("id", "label", "database", "environment")}, "installed": installed,
                        "batches": self.db.batches(conn) if installed else [],
                        "issues": self.db.issues(conn) if installed else []}
        finally:
            eng.dispose()

    def issue_rows(self, tid: str, user: str, password: str, source: str, reason: str) -> list[dict]:
        _, _, eng = self._connect(tid, user, password)
        try:
            with eng.connect() as conn:
                return self.db.issue_rows(conn, source, reason, importer())
        finally:
            eng.dispose()

    def phases(self, tid: str, batch: str, user: str, password: str) -> dict:
        imp = importer()
        t, cfg, eng = self._connect(tid, user, password)
        try:
            with eng.connect() as conn:
                installed = self.db.installed(conn)
                m = self.db.manifest(conn, batch) if installed else None
                done = self.db.phases_done(conn, batch) if installed else {}
        finally:
            eng.dispose()
        in_db = m is not None
        if m:
            source_name, tables = m
        else:
            up = self.uploads.get(batch)
            if not up:
                raise ServiceError("Unknown batch. Upload the Access file first.", 404)
            tables, source_name = list(up["snapshot"]["tables"]), up["source_name"]
        # the same phase list the console builds
        names = ["raw", "stage"] + ["final:" + s for s in imp.routing_ORDER if s in tables]
        names += ["final:" + s for s in sorted(set(tables) - set(imp.routing_ORDER))]
        if not installed:
            names.insert(0, "install")
        phases, nxt = [], None
        for i, p in enumerate(names, 1):
            d = done.get(p)
            if not d and nxt is None:
                nxt = p
            phases.append({"index": i, "phase": p, "status": "done" if d else ("next" if nxt == p else "later"), **(d or {}),
                           **(self._final_info(p[6:]) if p.startswith("final:") else {})})
        retries = sorted(p for p in done if p.startswith("retry:"))
        return {"target": {k: t[k] for k in ("id", "label", "database", "environment")}, "batch_id": batch,
                "source_name": source_name, "in_database": in_db, "file_uploaded": batch in self.uploads,
                "installed": installed, "phases": phases, "next": nxt,
                "retries": [{"phase": p, **done[p]} for p in retries],
                "retry_sources": [s for s in imp.routing_RULES if s in tables]}

    @staticmethod
    def _final_info(table: str) -> dict:
        st = source_status(table)
        return {"table": table, "src_status": st["status"], "target": st.get("target"), "note": st["note"]}

    def report(self, tid: str, batch: str, user: str, password: str):
        _, _, eng = self._connect(tid, user, password)
        try:
            return importer().importer_report(eng, batch)
        finally:
            eng.dispose()

    # ---------------- IMPORT: preview + apply one phase ----------------
    def preview(self, tid: str, batch: str, phase: str, owner: str, password: str) -> Job:
        t = self.target(tid)
        snapshot = self._snapshot(batch, need_rows=(phase == "raw"))

        def run(job: Job):
            imp = importer()
            cfg = self.config(t)
            eng = self.engine(cfg, owner, password)
            try:
                job.note(f"Building the preview for phase {phase} on {t['database']} (reads the whole IRBS schema "
                         "to fingerprint it; this can take a few minutes)...")
                with eng.connect() as conn:
                    plan = imp.importer_build_plan(conn, cfg, phase, snapshot)
            finally:
                eng.dispose()
            pid = self._store_plan(plan, "phase", tid, owner)
            path = self._write(batch, f"{_tag()}_{_slug(phase)}_plan.json", plan)
            job.note("Full preview saved: " + path)
            job.full = plan
            return {"plan_id": pid, **self.summarize_plan(imp, plan), "file": path}

        return self.start("preview", f"Preview {phase}", owner, run, tid, batch)

    def _check_approval(self, t: dict, confirm: str, confirm_db: str | None) -> bool:
        if (confirm or "").strip().upper() != "APPLY":
            raise ServiceError("Type APPLY to approve.")
        if t["environment"] == "production":
            if (confirm_db or "").strip() != t["database"]:
                raise ServiceError(f"This is the PRODUCTION database. Type its name ({t['database']}) to confirm.")
            return True
        return False

    def apply(self, pid: str, owner: str, password: str, confirm: str, confirm_db: str | None) -> Job:
        entry = self.plan_entry(pid)
        if entry["kind"] != "phase":
            raise ServiceError("That preview is a retry; use Apply retry.")
        t = self.target(entry["target"])
        allow = self._check_approval(t, confirm, confirm_db)
        plan = entry["plan"]
        batch, phase = plan["batch_id"], plan["phase"]
        snapshot = self._snapshot(batch, need_rows=(phase == "raw"))

        def run(job: Job):
            imp = importer()
            cfg = self.config(t, allow_production_writes=allow)
            eng = self.engine(cfg, owner, password)
            try:
                job.note(f"Committing {phase} on {t['database']} as {owner}. The plan is rebuilt and must match exactly...")
                result = imp.importer_commit_phase(eng, cfg, plan, snapshot, imp.importer_approval_phrase(plan), owner)
                self.plans.pop(pid, None)
                path = self._write(batch, f"{_tag()}_{_slug(phase)}_result.json", result)
                self._write(batch, "report.json", imp.importer_report(eng, batch))
            finally:
                eng.dispose()
            job.note("Committed: " + phase)
            job.note("Result saved: " + path)
            job.full = result
            return {"committed": phase, **self.summarize_result(result), "file": path}

        return self.start("apply", f"Apply {phase}", owner, run, entry["target"], batch)

    # ---------------- REVIEW (read-only) ----------------
    def review(self, tid: str, batch: str, owner: str, password: str) -> Job:
        t = self.target(tid)

        def run(job: Job):
            imp = importer()
            cfg = self.config(t)
            eng = self.engine(cfg, owner, password)
            try:
                job.note("Running the read-only database checks (SELECT only)...")
                with eng.connect() as conn:
                    validation = imp.review_verify(conn, cfg, batch)
            finally:
                eng.dispose()
            path = self._write(batch, f"validation_{_tag()}.json", validation)
            job.note(f"Database checks passed: {validation['passed']}. Report: {path}")
            job.full = validation
            return {"validation": validation, "file": path}

        return self.start("review", "Review (read-only checks)", owner, run, tid, batch)

    # ---------------- RETRY (TEST database only, as in the console) ----------------
    def retry_preview(self, tid: str, batch: str, source: str, owner: str, password: str) -> Job:
        t = self.target(tid)
        if t["environment"] != "test":
            raise ServiceError("Retry is restricted to a TEST database (same rule as the console importer).")

        def run(job: Job):
            imp = importer()
            cfg = self.config(t)
            eng = self.engine(cfg, owner, password)
            try:
                job.note("Validating the database first (retry is blocked if any check fails)...")
                with eng.connect() as conn:
                    validation = imp.review_verify(conn, cfg, batch)
                self._write(batch, f"validation_{_tag()}.json", validation)
                if not validation["passed"]:
                    failed = [c["check"] for c in validation["checks"] if not c["passed"]]
                    raise ServiceError("Retry blocked by validation failures: " + ", ".join(failed[:8]))
                job.note(f"Building the retry preview for {source}...")
                with eng.connect() as conn:
                    plan = imp.review_retry_plan(conn, cfg, batch, source)
            finally:
                eng.dispose()
            pid = self._store_plan(plan, "retry", tid, owner)
            path = self._write(batch, f"retry_{_tag()}_plan.json", plan)
            job.full = plan
            summary = self.summarize_plan(imp, plan)
            note = None
            if imp.routing_RULES[source].adapter == "seacarp":
                note = "SeaCarp uses original Step 36 rules: optional measures, sex QA, separate age estimates; no tag invented."
            return {"plan_id": pid, **summary, "file": path, "note": note, "validation_passed": True}

        return self.start("retry_preview", f"Retry preview: {source}", owner, run, tid, batch)

    def retry_apply(self, pid: str, owner: str, password: str, confirm: str) -> Job:
        entry = self.plan_entry(pid)
        if entry["kind"] != "retry":
            raise ServiceError("That preview is not a retry.")
        t = self.target(entry["target"])
        if t["environment"] != "test":
            raise ServiceError("Retry is restricted to a TEST database.")
        self._check_approval(t, confirm, None)
        plan = entry["plan"]
        batch = plan["batch_id"]

        def run(job: Job):
            imp = importer()
            cfg = self.config(t)
            eng = self.engine(cfg, owner, password)
            try:
                job.note(f"Applying retry {plan['phase']}...")
                result = imp.review_apply_retry(eng, cfg, plan, imp.importer_approval_phrase(plan), owner)
                self.plans.pop(pid, None)
                path = self._write(batch, f"retry_{_tag()}_result.json", result)
                self._write(batch, "report.json", imp.importer_report(eng, batch))
                with eng.connect() as conn:
                    after = imp.review_verify(conn, cfg, batch)
                self._write(batch, f"validation_after_{_tag()}.json", after)
            finally:
                eng.dispose()
            job.note(f"Retry committed: {result['phase']}. Post-retry checks passed: {after['passed']}")
            job.full = result
            return {"committed": result["phase"], **self.summarize_result(result), "after_passed": after["passed"],
                    "after_checks": [c for c in after["checks"] if not c["passed"]], "file": path}

        return self.start("retry_apply", f"Apply retry {plan['phase']}", owner, run, entry["target"], batch)


class PlatformQueries:
    """Read-only queries on the import platform tables, for the tab's overview (not part of the importer)."""

    @staticmethod
    def installed(conn) -> bool:
        from sqlalchemy import inspect
        return inspect(conn).has_table("platform_batch", schema="raw_ac")

    @staticmethod
    def batches(conn) -> list[dict]:
        from sqlalchemy import inspect, text
        out = [dict(r) for r in conn.execute(text(
            "SELECT batch_id, source_name, created_at, created_by FROM raw_ac.platform_batch ORDER BY created_at DESC")).mappings()]
        counts = {r["batch_id"]: r["n"] for r in conn.execute(text(
            "SELECT batch_id, COUNT_BIG(*) AS n FROM raw_ac.platform_row GROUP BY batch_id")).mappings()}
        phases = {}
        if inspect(conn).has_table("platform_phase", schema="irbs"):
            for r in conn.execute(text("SELECT batch_id, phase, approved_by, completed_at FROM irbs.platform_phase "
                                       "ORDER BY completed_at")).mappings():
                phases.setdefault(r["batch_id"], []).append({"phase": r["phase"], "approved_by": r["approved_by"],
                                                             "completed_at": str(r["completed_at"])[:19]})
        for b in out:
            b["created_at"] = str(b["created_at"])[:19]
            b["rows"] = int(counts.get(b["batch_id"], 0))
            b["phases"] = phases.get(b["batch_id"], [])
        return out

    @staticmethod
    def issues(conn) -> list[dict]:
        from sqlalchemy import inspect, text
        if not inspect(conn).has_table("platform_row", schema="stg"):
            return []
        out = [dict(r) for r in conn.execute(text(
            "SELECT source_table, disposition, reason, COUNT_BIG(*) AS rows, COUNT(DISTINCT batch_id) AS batches "
            "FROM stg.platform_row WHERE disposition IN ('HOLD','REJECT') "
            "GROUP BY source_table, disposition, reason ORDER BY COUNT_BIG(*) DESC")).mappings()]
        for r in out:
            r["rows"] = int(r["rows"])
        return out

    @staticmethod
    def manifest(conn, batch: str):
        import json
        from sqlalchemy import text
        m = conn.execute(text("SELECT source_name, source_manifest FROM raw_ac.platform_batch WHERE batch_id=:b"),
                         {"b": batch}).mappings().first()
        return (m["source_name"], list(json.loads(m["source_manifest"]))) if m else None

    @staticmethod
    def phases_done(conn, batch: str) -> dict:
        from sqlalchemy import inspect, text
        if not inspect(conn).has_table("platform_phase", schema="irbs"):
            return {}
        return {r["phase"]: {"approved_by": r["approved_by"], "completed_at": str(r["completed_at"])[:19]}
                for r in conn.execute(text("SELECT phase, approved_by, completed_at FROM irbs.platform_phase WHERE batch_id=:b"),
                                      {"b": batch}).mappings()}

    @staticmethod
    def issue_rows(conn, source: str, reason: str, imp) -> list[dict]:
        import json
        from sqlalchemy import text
        rows = conn.execute(text(
            "SELECT TOP (300) s.batch_id, s.row_number, s.source_id, s.disposition, s.reason, r.payload "
            "FROM stg.platform_row s JOIN raw_ac.platform_row r ON r.batch_id = s.batch_id "
            "AND r.source_table = s.source_table AND r.row_number = s.row_number "
            "WHERE s.source_table = :s AND s.reason = :r ORDER BY s.batch_id, s.row_number"),
            {"s": source, "r": reason}).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            payload = imp.importer_pack(imp.importer_unpack(json.loads(d.pop("payload"))))
            d["payload"] = {k: (v["value"] if isinstance(v, dict) and "$type" in v else v) for k, v in payload.items()}
            out.append(d)
        return out
