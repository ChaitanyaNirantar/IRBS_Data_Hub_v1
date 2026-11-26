@echo off
REM Starts the IRBS Data Hub on this computer.
REM Open http://localhost:8050 in a browser. To let colleagues on the campus
REM network use it, change HOST to 0.0.0.0 and share http://<this-computer-name>:8050
cd /d "%~dp0"
set HOST=127.0.0.1
set PORT=8050
REM Ask IRBS chatbot: needs Ollama (ollama.com) and "ollama pull qwen2.5-coder:7b"
REM set IRBS_OLLAMA_URL=http://localhost:11434
REM set IRBS_CHAT_MODEL=qwen2.5-coder:7b
REM Data upload tab: SQL logins that may use it, and an optional local test database
set IRBS_ADMIN_LOGINS= irbs-posit-write
set IRBS_IMPORT_TEST_DATABASE=IRBS_ETL_Test
python -c "import flask, waitress, pyodbc, pandas, sqlalchemy" 2>nul || pip install -r requirements.txt
start "" http://localhost:%PORT%
python app.py
pause
