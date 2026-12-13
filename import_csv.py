"""Import a CSV with an "email" column into the database from the command line.

Usage:  python import_csv.py path\\to\\leads.csv
(The same thing is available on the Contacts page: "Import CSV".)
"""
import sys
from pathlib import Path

from core import config  # noqa: F401  (loads .env)
from contacts.service import parse_csv, save_contacts  # noqa: E402
from core.db import Session, init_db  # noqa: E402

if len(sys.argv) != 2:
    sys.exit("Usage: python import_csv.py path\\to\\leads.csv")
init_db()
rows = parse_csv(Path(sys.argv[1]).read_bytes())
r = save_contacts(Session(), rows, "csv-import")
print(f"Imported {r['added']} new contacts ({r['skipped_existing']} already saved, "
      f"{r['skipped_suppressed']} opted out).")
