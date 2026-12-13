"""Set a real email address for a manager or HR account.

Usage:
    python set_email.py H001 yourname@gmail.com
    python set_email.py M001 yourname+m001@gmail.com

Seeded accounts have placeholder emails like h001@intelli.local, which cannot
receive mail. Emails must be unique per account; with Gmail you can use
"+" aliases (yourname+h001@gmail.com) that all arrive in the same inbox.
"""
import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent / "data" / "employee_records.db"
TABLES = {"M": ("manager", "manager_id"), "H": ("hr", "hr_id")}

if len(sys.argv) != 3:
    sys.exit("Usage: python set_email.py <USER_ID> <email>")

user_id = sys.argv[1].strip().upper()
email = sys.argv[2].strip().lower()

if user_id[:1] not in TABLES:
    sys.exit("User ID must start with M (manager) or H (HR).")

table, id_col = TABLES[user_id[:1]]

try:
    with sqlite3.connect(DB) as conn:
        cur = conn.execute(f"UPDATE {table} SET email=? WHERE {id_col}=?", (email, user_id))
    print("Email updated." if cur.rowcount else f"User {user_id} not found.")
except sqlite3.IntegrityError:
    sys.exit("That email is already used by another account. Use a different one.")