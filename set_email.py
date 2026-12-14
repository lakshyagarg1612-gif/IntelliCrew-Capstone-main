"""Set the email (and optionally the designation) of a manager or HR account.

Usage:
    python set_email.py H001 yourname@gmail.com
    python set_email.py M001 yourname+m001@gmail.com "Senior Manager"

Seeded accounts have placeholder emails like h001@intelli.local, which cannot
receive mail. Emails must be unique per account; with Gmail you can use
"+" aliases (yourname+h001@gmail.com) that all arrive in the same inbox.
"""
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent / "data" / "employee_records.db"
TABLES = {"M": ("manager", "manager_id"), "H": ("hr", "hr_id")}

if len(sys.argv) not in (3, 4):
    sys.exit('Usage: python set_email.py <USER_ID> <email> ["Designation"]')

user_id = sys.argv[1].strip().upper()
email = sys.argv[2].strip().lower()
designation = sys.argv[3].strip() if len(sys.argv) == 4 else None

if user_id[:1] not in TABLES:
    sys.exit("User ID must start with M (manager) or H (HR).")

table, id_col = TABLES[user_id[:1]]

try:
    with sqlite3.connect(DB) as conn:
        cur = conn.execute(f"UPDATE {table} SET email=? WHERE {id_col}=?", (email, user_id))
        if designation and cur.rowcount:
            try:
                conn.execute(f"UPDATE {table} SET designation=? WHERE {id_col}=?", (designation, user_id))
            except sqlite3.OperationalError:
                print("Note: start the app once so the 'designation' column is created, then re-run.")
    print("Updated." if cur.rowcount else f"User {user_id} not found.")
except sqlite3.IntegrityError:
    sys.exit("That email is already used by another account. Use a different one.")