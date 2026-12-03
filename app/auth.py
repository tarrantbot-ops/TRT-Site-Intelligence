"""Independent Site Intelligence accounts and opaque, hashed sessions."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

SESSION_COOKIE = "si_portal_8890"
SESSION_TTL = 12 * 3600
ADMIN_ROLES = frozenset({"admin", "super_admin"})


def normalize_user(value: str) -> str:
    return " ".join(str(value or "").split()).lower()


class Store:
    def __init__(self, data_root: Path):
        self.root = Path(data_root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.path = self.root / "portal.sqlite3"
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                  username_key TEXT PRIMARY KEY, username TEXT NOT NULL,
                  salt TEXT NOT NULL, password_hash TEXT NOT NULL,
                  iterations INTEGER NOT NULL, role TEXT NOT NULL,
                  functions_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                  token_hash TEXT PRIMARY KEY, username_key TEXT NOT NULL,
                  expires_at REAL NOT NULL, created_at REAL NOT NULL,
                  FOREIGN KEY(username_key) REFERENCES users(username_key) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS login_attempts (
                  attempt_key TEXT PRIMARY KEY, count INTEGER NOT NULL,
                  expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
        os.chmod(self.path, 0o600)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def import_users(self, copied_path: Path) -> int:
        """Import password hashes once; this never imports TRT sessions."""
        path = Path(copied_path).expanduser().resolve(strict=True)
        if path.stat().st_mode & 0o077:
            raise ValueError("The copied account file must have private permissions (0600).")
        with self.connection() as db:
            if db.execute("SELECT 1 FROM settings WHERE key='users_imported'").fetchone():
                return 0
        payload = json.loads(path.read_text())
        if not isinstance(payload, dict):
            raise ValueError("Account import must be a username-keyed object.")
        prepared = []
        for item in payload.values():
            if not isinstance(item, dict):
                raise ValueError("Invalid account record.")
            name = " ".join(str(item.get("username") or "").split())
            salt, digest = str(item.get("salt") or ""), str(item.get("hash") or "")
            iterations = int(item.get("iterations", 200000))
            if not name or len(bytes.fromhex(salt)) < 16 or len(bytes.fromhex(digest)) != 32 or not 100000 <= iterations <= 2000000:
                raise ValueError("Invalid password hash record.")
            prepared.append((normalize_user(name), name, salt, digest, iterations,
                             str(item.get("role") or "commercial"),
                             json.dumps(item.get("functions") or []), time.time()))
        with self.connection() as db:
            db.executemany("INSERT OR IGNORE INTO users VALUES (?,?,?,?,?,?,?,?)", prepared)
            db.execute("INSERT OR REPLACE INTO settings VALUES ('users_imported',?)", (str(time.time()),))
        return len(prepared)

    def create_user(self, username: str, password: str, role: str = "commercial", functions=()):
        name = " ".join(str(username or "").split())
        if not name or len(password) < 12:
            raise ValueError("A username and a password of at least 12 characters are required.")
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200000).hex()
        with self.connection() as db:
            db.execute("INSERT INTO users VALUES (?,?,?,?,?,?,?,?)",
                       (normalize_user(name), name, salt.hex(), digest, 200000, role, json.dumps(list(functions)), time.time()))

    def user(self, username: str):
        with self.connection() as db:
            row = db.execute("SELECT * FROM users WHERE username_key=?", (normalize_user(username),)).fetchone()
        if not row:
            return None
        return {"user": row["username"], "role": row["role"], "functions": json.loads(row["functions_json"])}

    def has_users(self) -> bool:
        with self.connection() as db:
            return bool(db.execute("SELECT EXISTS(SELECT 1 FROM users)").fetchone()[0])

    def login(self, username: str, password: str, client: str = ""):
        key = normalize_user(username)
        attempt = hashlib.sha256((key + "\0" + client).encode()).hexdigest()
        now = time.time()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM login_attempts WHERE expires_at<=?", (now,))
            row = db.execute("SELECT count FROM login_attempts WHERE attempt_key=?", (attempt,)).fetchone()
            if row and row["count"] >= 10:
                raise PermissionError("Too many sign-in attempts. Please try again in 15 minutes.")
            db.execute("INSERT INTO login_attempts VALUES (?,1,?) ON CONFLICT(attempt_key) DO UPDATE SET count=count+1",
                       (attempt, now + 900))
            user = db.execute("SELECT * FROM users WHERE username_key=?", (key,)).fetchone()
        salt = bytes.fromhex(user["salt"]) if user else b"\0" * 16
        iterations = int(user["iterations"]) if user else 200000
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations).hex()
        if not user or not hmac.compare_digest(user["password_hash"], digest):
            return None
        token = secrets.token_urlsafe(32)
        with self.connection() as db:
            db.execute("DELETE FROM login_attempts WHERE attempt_key=?", (attempt,))
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
            db.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                       (hashlib.sha256(token.encode()).hexdigest(), key, now + SESSION_TTL, now))
        return token, self.user(user["username"])

    def session(self, token: str):
        if not token or len(token) > 512:
            return None
        with self.connection() as db:
            row = db.execute("SELECT username_key FROM sessions WHERE token_hash=? AND expires_at>?",
                             (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
        return self.user(row["username_key"]) if row else None

    def logout(self, token: str):
        with self.connection() as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
