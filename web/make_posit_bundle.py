"""Copies the shared files into web/ so the folder can be deployed on its own:
    python make_posit_bundle.py
    rsconnect deploy api --entrypoint app:app --title "IRBS Data Hub" .
(In Posit Publisher, include: app.py, chat.py, portal_core.py, hub.html, xlsx.mini.min.js,
 leaflet.min.js, leaflet.css, IRBS_Import_Readable.py, import_service.py, corrections.py, requirements.txt and brand/.)
"""
import shutil
from pathlib import Path

here = Path(__file__).resolve().parent
for name in ("portal_core.py", "hub.html", "xlsx.mini.min.js", "leaflet.min.js", "leaflet.css", "IRBS_Import_Readable.py"):
    shutil.copy2(here.parent / name, here / name)
    print("copied", name)
shutil.copytree(here.parent / "brand", here / "brand", dirs_exist_ok=True)
print("copied brand/ (IRBS and Illinois logos)")
