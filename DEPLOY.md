# IRBS Data Hub: production deployment

Version 1.5.0 (adds *Changes and corrections* to the Data upload tab; 1.4.0 added the Data upload and Database guide tabs). This guide covers taking the app live and keeping it running.

## 1. Database (one time, in SSMS on `Illinois_River_Biological_Station`)

Run the scripts in this order:

| # | Script | What it does |
|---|---|---|
| 1 | `qa_review/sql/40_create_qa_review_layer.sql` | Creates the data-quality views, review tables and procedure (already done) |
| 2 | `qa_review/sql/42_add_review_helpers.sql` | Adds review history and bulk decisions (already done) |
| 3 | `sql/45_create_harvest_analysis_views.sql` | Creates the Explore datasets (already done) |
| 4 | `sql/47_create_data_entry.sql` | Creates the data-entry holding area and the approve/reject procedure |
| 5 | `sql/48_speed_up_data_quality.sql` | Adds indexes (makes the Data quality tab fast) |
| 6 | `sql/50_source_coverage_views.sql` | Two summary views for the Data quality section *Access tables not in the master database*. Run it after the importer's **install** phase. Grant them to readers (bottom of the script). |
| 7 | `sql/51_source_corrections.sql` | The corrections log (`irbs.source_correction`, append-only) for the Data upload section *Changes and corrections*. Run it in every database the administrators import into (production and the test database). |
| 8 | `sql/49_roles_and_permissions.sql` | **Optional, for later.** Separates who can read, enter and approve using database roles. Until it is run, each login works with the permissions it already has. |

**Accounts (when you adopt script 49):** give each person their own login. Their name then appears in the audit trail and in the decision history. For security, `irbs-posit-write` (the ETL login) should **not** be used in the app.

## 2. Hosting: Posit Connect (recommended)

### Prerequisites (ask the Posit admin)
- [ ] Connect can run **Python APIs (Flask)**. This needs the Enhanced or Advanced edition.
- [ ] **ODBC Driver 18 for SQL Server** (or 17) is installed on the Connect server.
- [ ] Connect can reach `pri-peanuts.prairie.illinois.edu` on port 1433.
- [ ] Connect is served over **HTTPS**.
- [ ] People's browsers can reach the map basemap, `https://basemap.nationalmap.gov` (or the server set in `IRBS_MAP_TILES`). Without it the map still shows the points, on a blank background.

### Publish
1. Open a terminal in `web/` and run `python make_posit_bundle.py`. This copies `portal_core.py`, `hub.html`, `xlsx.mini.min.js`, `leaflet.min.js`, `leaflet.css` and the `brand/` folder into `web/`.
2. In Positron (Posit Publisher): **Add Deployment**.
   - Entrypoint: `app.py` (`app:app`).
   - Files to include: `app.py`, `chat.py`, `portal_core.py`, `hub.html`, `xlsx.mini.min.js`, `leaflet.min.js`, `leaflet.css`, `requirements.txt` and the **`brand/` folder** (IRBS/Illinois logos and fonts).

   Or from the command line:
   `rsconnect deploy api --entrypoint app:app --title "IRBS Data Hub" .`
3. **Deploy Your Project.**

### Content settings in Connect (required)

| Setting | Value | Why |
|---|---|---|
| Runtime › **Max processes** | **1** | Sign-ins are held in memory. With more than one process, users get signed out at random. One process serves many users at once using threads. |
| Runtime › Min processes | 1 | Keeps the app warm, so there's no slow first load. |
| Runtime › Idle timeout | 3600 s or more | Keeps sessions from being dropped while people work. |
| Access | "Specific users or groups" or "All users – login required" | A first gate before the database sign-in. |
| Vars | See section 4 | Only if the defaults don't fit. |

After the first deploy, open `<app URL>/healthz`. It should show `"status": "ok"`.

## 3. Hosting: a Windows server or station PC (alternative)

1. Install Python 3.10+ and ODBC Driver 18 for SQL Server.
2. Copy the Data Hub folder, then run `pip install -r web\requirements.txt`.
3. In `web\start_portal.bat`, set `HOST=0.0.0.0`. Optionally run it as a Windows service, e.g. with NSSM: `nssm install IRBSDataHub python app.py`, with the working directory set to `web\`.
4. **Put it behind HTTPS** (IIS reverse proxy with a campus certificate). If that isn't possible, only allow access from the campus network or VPN.
5. When it's served over HTTPS through a proxy, set `IRBS_SECURE_COOKIES=1`.

## 4. Settings (environment variables)

All are optional. On Connect, set them under **Vars**.

| Variable | Default | Meaning |
|---|---|---|
| `IRBS_SQL_SERVER` | `pri-peanuts.prairie.illinois.edu` | Database server |
| `IRBS_SQL_DATABASE` | `Illinois_River_Biological_Station` | Database |
| `IRBS_SQL_DRIVER` | auto (18 › 17 › …) | Force a specific ODBC driver |
| `IRBS_SQL_TRUST_SERVER_CERTIFICATE` | `yes` | Set to `no` once the SQL Server has a trusted certificate |
| `IRBS_IDLE_MINUTES` | 30 | Signs people out after this much inactivity |
| `IRBS_MAX_SESSION_HOURS` | 12 | Forces a fresh sign-in after this long, even if active |
| `IRBS_MAX_SESSIONS` | 300 | Cap on sessions held in memory |
| `IRBS_QUERY_TIMEOUT` | 300 | Seconds before a database query is cancelled |
| `IRBS_LOGIN_TIMEOUT` | 20 | Seconds to wait when connecting |
| `IRBS_CACHE_MINUTES` | 10 | How long datasets and the issue list are reused (0 = never cache) |
| `IRBS_LOGIN_MAX_FAILURES` | 5 | Failed sign-ins before a lock-out (per user + computer) |
| `IRBS_LOGIN_LOCK_MINUTES` | 15 | Length of the lock-out |
| `IRBS_TRUST_PROXY` | `1` | Trust Connect's or the reverse proxy's forwarded headers |
| `IRBS_SECURE_COOKIES` | `0` | Always mark the cookie Secure (use behind HTTPS) |
| `IRBS_LOG_LEVEL` | `INFO` | `DEBUG` for troubleshooting |
| `IRBS_THREADS` | 8 | Worker threads (Windows/waitress only) |
| `IRBS_OLLAMA_URL` | `http://localhost:11434` | Where Ollama is running (Ask IRBS) |
| `IRBS_CHAT_MODEL` | `qwen2.5-coder:7b` | Ollama model used to write SQL |
| `IRBS_CHAT_TIMEOUT` | 120 | Seconds to wait for the model |
| `IRBS_CHAT_MAX_ROWS` | 500 | Most rows an Ask IRBS answer returns |
| `IRBS_CHAT_QUERY_TIMEOUT` | 60 | Seconds before an Ask IRBS query is cancelled |
| `IRBS_ADMIN_LOGINS` | *(empty)* | SQL logins that see the Data upload tab, comma-separated. Empty = nobody |
| `IRBS_IMPORT_TEST_DATABASE` | *(empty)* | Optional test database for the Data upload tab (needed for RETRY) |
| `IRBS_IMPORT_TEST_SERVER` | `localhost` | Server of that test database |
| `IRBS_IMPORT_TEST_TRUSTED` | `0` | `1` = Windows sign-in to the test database |
| `IRBS_IMPORT_REPORTS` | `IRBS_reports/` next to the app | Where plan, result and validation JSON files are written |
| `IRBS_IMPORT_MAX_MB` | 1024 | Largest Access file accepted |
| `IRBS_MAP_TILES` | `usgs` | Explore map background: `usgs` (USGS National Map topo + imagery, public domain), `osm` (OpenStreetMap, light use only), `none`, or your own `https://…/{z}/{x}/{y}.png` tile URL. Its host is the only outside address the page may load from (images only). |

## 5. Data upload tab (Access importer, administrators only)

The tab runs the verified importer, `IRBS_Import_Readable.py`, **unchanged**: same phases (install → raw → stage → final:<table>), same previews, same approval phrase bound to the plan hash, same `sp_getapplock`, same rule that RETRY only runs on a TEST database. The web app only replaces the console prompts and writes the same report files (`IRBS_reports/<batch>/`).

### Who sees it
Set `IRBS_ADMIN_LOGINS` to the SQL logins of the administrators, comma-separated (e.g. `cn32_sql,mike_sql,toby_sql`). Nobody else sees the tab or can call its API. The importer connects with **the signed-in person's own SQL login**, so SQL Server permissions still decide what it can write, and their name is recorded as the approver.

### Where it can run
Reading `.accdb` needs the **Microsoft Access Database Engine** (Access ODBC driver), which exists only on Windows.

| Running on | Data upload |
|---|---|
| **A Windows PC or server** (e.g. `start_portal.bat`) | Works. Install the [Access Database Engine](https://www.microsoft.com/en-us/download/details.aspx?id=54920) with the same bitness (64-bit) as Python. |
| **Posit Connect** (Linux) | The tab opens and shows **Access driver: Missing**. Review, batches and holds/rejects still work; uploading a file doesn't. Run imports from a Windows PC. |

Also needs Python **3.11 or newer** and `sqlalchemy` (in `requirements.txt`). The tab's status cards say if anything is missing.

### Databases it can write to
- **The app's own database** (`IRBS_SQL_SERVER` / `IRBS_SQL_DATABASE`). If that is `Illinois_River_Biological_Station` it is treated as **PRODUCTION**: approving a phase needs `APPLY` **and** the database name typed.
- **Optional test database**: set `IRBS_IMPORT_TEST_DATABASE` (and `IRBS_IMPORT_TEST_SERVER`, default `localhost`). Set `IRBS_IMPORT_TEST_TRUSTED=1` to use Windows sign-in for it. Use this for trial runs and for RETRY.

### Changes and corrections
Every upload re-sends all past seasons. The importer never overwrites a row it already loaded: an unchanged row is skipped and a changed one is **held** (`HISTORICAL_PAYLOAD_CHANGED`). This section (after *Holds and rejects*) handles those rows and fixes made in the master database:

- **Check changed rows** compares each held row, column by column, with the last loaded Access version and with any correction already made, then lets an administrator **accept the Access values** or **keep the master values**. The decision is logged, so the same values in a later upload show as already settled.
- **Fix a value in the master database** corrects an imported Access row (table + ID + column). Because the fix is recorded in Access terms, a later upload that still has the old value shows *Old value, fix kept* and nothing is undone.
- **Site Data** and **Net Data** fixes update the master record in the same transaction by re-running the importer's own row loader on the corrected row (a Site Data fix also re-runs the loader for that event's nets, so set/pull times follow the site date). **Other tables** use insert-only loaders: the fix is logged as *MANUAL* and the master row is updated by hand.
- `ID` and `Site_Code` are locked (changing them re-links records).
- Each write needs your name, a reason and `APPLY` (plus the database name on PRODUCTION), takes the importer's `sp_getapplock`, and waits if an import is running.
- Needs `sql/51_source_corrections.sql` in that database; until then the section says so. The administrator's login needs INSERT on `irbs.source_correction` (an importer login already has the UPDATE rights on the Harvest tables).

### Good to know
- One import job runs at a time (for everyone). Previews fingerprint the whole IRBS schema, so a preview can take minutes on production. The log shows progress.
- Previews are kept in memory for 4 hours. Restarting the app drops them (and the uploaded file): upload again; the same file is the same batch, and completed phases are skipped.
- Uploads are capped by `IRBS_IMPORT_MAX_MB` (default 1024).

## 6. Ask IRBS chatbot (local Ollama)

The **Ask IRBS** tab needs Ollama running somewhere the app can reach. Everything stays on
your network. If Ollama isn't available, the tab says so and the rest of the app works as usual.

### Set up Ollama
1. Install Ollama from <https://ollama.com/download> on the computer that runs the app
   (or on another station machine).
2. In a terminal, run: `ollama pull qwen2.5-coder:7b`. It's a one-time download of about 4.7 GB.
3. Ollama starts automatically (it runs in the system tray on Windows). To check, open
   <http://localhost:11434> in a browser. It should say "Ollama is running".
4. Open the app's **Ask IRBS** tab. The banner should say the model is ready.

### Hardware and model choice
- `qwen2.5-coder:7b` needs about **8 GB of free RAM**. With a recent NVIDIA GPU, answers take
  a few seconds; on CPU only, 20–60 seconds.
- On a lighter machine, use `ollama pull qwen2.5-coder:3b` and set `IRBS_CHAT_MODEL=qwen2.5-coder:3b`.
  It's faster but makes more SQL mistakes.
- A bigger model (e.g. `qwen2.5-coder:14b`) writes better SQL if the hardware allows.

### Where it can run
| App running on | Ollama |
|---|---|
| Your PC / PyCharm | Install Ollama on the same PC. No settings needed. |
| Station Windows server | Install Ollama on that server. No settings needed. |
| **Posit Connect** | Connect usually can't run Ollama. Run Ollama on a station machine, allow its port (11434) from the Connect server, start it with `OLLAMA_HOST=0.0.0.0` and set `IRBS_OLLAMA_URL=http://<that-machine>:11434` in Connect's Vars. Ollama has no password, so only allow the Connect server through the firewall. If that's not possible, Ask IRBS is unavailable on Connect, and the other tabs work as usual. |

### Safety
- **Read-only.** The model can only produce one `SELECT` on the Harvest views the user can read. Writes,
  `EXEC`, system tables and other schemas are refused before anything runs. The query also runs
  inside a transaction that is always rolled back.
- **The user's own login.** The chatbot can never see more than that person already can.
- **Limits.** 60 s query timeout, 500 rows and 15 questions a minute per person.
- **Audited.** `chat ok` / `chat REFUSED` / `chat FAILED` lines in the log record the user, the question and the SQL.
- **Language models make mistakes.** The SQL is always shown. Check it before using a number in a report.

## 7. What's built in

**Security**
- Database passwords are held only in memory for the session. They're never written to disk, logs or cookies.
- The session cookie is HttpOnly and SameSite=Strict, and marked Secure over HTTPS.
- Sign-ins lock out after repeated failures.
- Every change request must come from the app's own page, which blocks cross-site requests.
- Strict browser security headers (Content-Security-Policy, frame and referrer policies, HSTS over HTTPS). All scripts and styles are served by the app itself; the only outside address allowed is the map tile server, for images.
- Request size and input lengths are capped.
- Usernames are quoted in the connection string, so they can't change connection settings.
- CSV downloads are protected against spreadsheet formula injection.
- **Permissions are enforced by SQL Server roles.** The app also checks each login's access before serving cached data.

**Reliability**
- Query timeouts, so a stuck query can't hold a session.
- Expired sessions are cleaned up automatically, and the number held in memory is capped.
- Friendly error messages with a reference code. The full detail goes to the log under that code.

**Performance**
- One shared copy of each dataset and of the issue list, refreshed every 10 minutes and after approvals or decisions.
- Responses are compressed.

**Operations**
- `/healthz` endpoint for monitoring (no sign-in needed, no database touched).
- Audit log lines for sign-ins (OK, failed, locked), decisions, submissions, approvals and rejections.
- Slow-query warnings (over 2 s).
- Version number shown in the footer and on `/healthz`.

## 8. Logs and troubleshooting

On Connect: open the app › **Logs**. On Windows: the console window, or the service log.

| You see | Meaning / fix |
|---|---|
| `login FAILED user=…` | Wrong password. Repeated failures cause a lock-out (`login LOCKED`). |
| `slow query 12.3s … vw_etl_issue_queue` | Run `48_speed_up_data_quality.sql`, or send the line to the developer. |
| A user reports "reference ab12cd34" | Search the log for `ref=ab12cd34` to get the full error. |
| "Could not reach the database" | Network/VPN, server down, or a firewall between Connect and pri-peanuts. |
| "No SQL Server ODBC driver found" | Install ODBC Driver 18 on the host. |
| Users signed out at random | More than one process is running. Set Max processes = 1. |
| Ask IRBS: "Can't reach Ollama" | Ollama isn't running, or `IRBS_OLLAMA_URL` is wrong. Open that URL in a browser. |
| Ask IRBS: "model isn't installed" | Run `ollama pull qwen2.5-coder:7b` (or the model in `IRBS_CHAT_MODEL`). |
| Ask IRBS answers are slow | The model is running on CPU. Use a smaller model or a machine with a GPU. |
| Ask IRBS gives a wrong number | Open **SQL used** and see what it counted. Rephrase more precisely (species code, year, reach). |
| Tab shows "Your login does not have access…" | Add the login to the right role (`49_roles_and_permissions.sql`). |
| Data upload: "Access driver: Missing" | The server has no Access ODBC driver (always the case on Linux / Posit Connect). Run the import from a Windows PC with the Access Database Engine. |
| Data upload: "Importer: Not available" | `IRBS_Import_Readable.py` isn't deployed next to the app, `sqlalchemy` isn't installed, or Python is older than 3.11. The card shows the exact error. |
| Data upload: "Source, code, schema or target changed. Preview and approve again." | Someone or something changed the database (or the app was updated) between preview and approval. That's the importer protecting you; preview again. |
| Data upload tab not visible | Your SQL login isn't in `IRBS_ADMIN_LOGINS`. |
| Data quality: "Row counts aren't available" | Run `sql/50_source_coverage_views.sql` and grant the views to that login. |
| Map shows points on a grey background | The browser can't reach the tile server. Check the network/firewall, or set `IRBS_MAP_TILES`. |
| "The map library didn't load" | `leaflet.min.js` / `leaflet.css` weren't deployed. Run `make_posit_bundle.py` again and include them. |
| "N rows not shown" above the map | Those rows have blank coordinates or coordinates outside Illinois (e.g. 0,0 or a missing minus sign). Fix them in the source. |

## 9. Updating the app

1. Replace the changed files. If `hub.html`, `portal_core.py` or the Leaflet files changed, run `make_posit_bundle.py` again.
2. Run the tests (no database needed): `pip install pytest` then `python -m pytest tests -q`.
3. Redeploy: **Deploy Your Project**, or restart the Windows service.

Connect keeps previous versions, so you can roll back under **Source Versions**.

**Before going live:** test the data-entry approval with one dummy entry. Approve it, check the rows in the Harvest tables, then delete them.
