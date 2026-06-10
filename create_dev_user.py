"""
create_dev_user.py


When the CMAP SQL Server container starts, `tblUsers` starts empty. 
Without a registered user record in the database, the backend Node API 
cannot authenticate logins, rendering the React web interface inaccessible.

This script connects to the local MSSQL database, generates a secure 
bcrypt hash of a default password ('devpass123'), clears any existing 
'devuser' records, and inserts a fresh 'devuser' developer account 
into `tblUsers` with standard developer details.
"""

import pyodbc
import bcrypt

password = b"devpass123"
hashed = bcrypt.hashpw(password, bcrypt.gensalt(rounds=10)).decode("utf-8")
print(f"Hash: {hashed}")

conn = pyodbc.connect(
    "DRIVER={ODBC Driver 18 for SQL Server};"
    "SERVER=localhost,1433;"
    "DATABASE=Opedia;"
    "UID=sa;"
    "PWD=StrongPassw0rd;"
    "TrustServerCertificate=yes;"
)
cursor = conn.cursor()

# Delete existing devuser if present
cursor.execute("DELETE FROM tblUsers WHERE Username = 'devuser'")
conn.commit()
print("Cleared old devuser record")

# Insert with correct hash
cursor.execute(
    """
    INSERT INTO tblUsers (UserID, FirstName, FamilyName, Username, Password, Email, Institute, Department, Date)
    VALUES (1, 'Dev', 'User', 'devuser', ?, 'dev@localhost', 'Local Dev', 'Engineering', GETDATE())
""",
    hashed,
)
conn.commit()
print("Inserted devuser with correct bcrypt hash")

# Verify
cursor.execute(
    "SELECT UserID, Username, LEN(Password) as PwdLen, LEFT(Password, 7) as PwdPrefix FROM tblUsers WHERE Username='devuser'"
)
row = cursor.fetchone()
print(
    f"Verified: UserID={row.UserID}, Username={row.Username}, PwdLen={row.PwdLen}, PwdPrefix={row.PwdPrefix}"
)
conn.close()
