"""Staff accounts and sessions (N12 interim sign-in until the hotel's SSO is chosen).

Security design:
- Passwords: scrypt (N=2^15, r=8, p=1) with a 16-byte random salt per password; min 12 chars.
- Sessions: 32-byte random token; only its SHA-256 is stored. 8-hour absolute and 60-minute idle limit.
- Brute force: 5 failed logins lock the account for 15 minutes. Unknown emails cost the same
  hash work as known ones, and every failure returns the same message.
- Roles: "admin" (manages staff and every staff route) and "staff" (operational routes only).
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from pymongo import ASCENDING
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 2**15, 8, 1, 32
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256
MAX_FAILED_LOGINS = 5
LOCKOUT = dt.timedelta(minutes=15)
SESSION_ABSOLUTE = dt.timedelta(hours=8)
SESSION_IDLE = dt.timedelta(minutes=60)
ROLES = ("admin", "staff")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")

# Route roles each account role may use. "developer"/"staff_operator" are test-only routes.
ROLE_GRANTS = {
    "admin": frozenset({
        "admin", "site_admin", "reservations_manager", "reservations_agent", "reservations",
        "finance", "manager", "golf_operations",
    }),
    "staff": frozenset({
        "reservations_agent", "reservations", "finance", "golf_operations",
    }),
}


class StaffAuthError(Exception):
    """Sign-in failed. The message is safe to show and never says which part was wrong."""


class StaffAccountError(ValueError):
    """Invalid account management request."""


@dataclass(frozen=True)
class StaffSession:
    email: str
    role: str
    expires_at: dt.datetime


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
        dklen=SCRYPT_DKLEN, maxmem=128 * 1024 * 1024,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=base64.b64decode(salt_b64), n=int(n), r=int(r), p=int(p),
            dklen=len(expected), maxmem=128 * 1024 * 1024,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


# Hash used for unknown emails so a failed lookup takes the same time as a real check.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    clean = (email or "").strip().lower()
    if not EMAIL_RE.fullmatch(clean):
        raise StaffAccountError("Enter a valid email address.")
    return clean


def validate_password(password: str) -> None:
    if not isinstance(password, str) or not (MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH):
        raise StaffAccountError(f"Password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters.")
    if password.strip() != password or len(set(password)) < 6:
        raise StaffAccountError("Password is too simple.")


class StaffAccountService:
    def __init__(self, database: Database):
        self.users: Collection = database["staff_users"]
        self.sessions: Collection = database["staff_sessions"]
        self.users.create_index([("email", ASCENDING)], unique=True, name="uniq_staff_email")
        self.sessions.create_index([("token_hash", ASCENDING)], unique=True, name="uniq_staff_token")
        self.sessions.create_index("expires_at", expireAfterSeconds=0, name="ttl_staff_session")

    # ---- accounts -------------------------------------------------------
    def create_user(self, email: str, password: str, role: str, created_by: str) -> Dict[str, Any]:
        clean = normalize_email(email)
        if role not in ROLES:
            raise StaffAccountError("Role must be admin or staff.")
        validate_password(password)
        doc = {
            "email": clean, "role": role, "password_hash": hash_password(password), "active": True,
            "failed_logins": 0, "locked_until": None, "created_at": _now(), "created_by": created_by,
            "password_changed_at": _now(),
        }
        try:
            self.users.insert_one(doc)
        except DuplicateKeyError as exc:
            raise StaffAccountError("A staff account with this email already exists.") from exc
        return self._public(doc)

    def list_users(self) -> List[Dict[str, Any]]:
        return [self._public(d) for d in self.users.find({}).sort("email", ASCENDING).limit(500)]

    def set_active(self, email: str, active: bool, actor: str) -> Dict[str, Any]:
        clean = normalize_email(email)
        if clean == actor and not active:
            raise StaffAccountError("You cannot disable your own account.")
        target = self.users.find_one({"email": clean})
        if not target:
            raise StaffAccountError("Staff account not found.")
        if not active and target["role"] == "admin" and self.users.count_documents({"role": "admin", "active": True}) <= 1:
            raise StaffAccountError("At least one active admin is required.")
        self.users.update_one({"email": clean}, {"$set": {"active": active, "failed_logins": 0, "locked_until": None}})
        if not active:
            self.sessions.delete_many({"email": clean})
        return self._public(self.users.find_one({"email": clean}))

    def change_password(self, email: str, current: str, new: str) -> None:
        user = self.users.find_one({"email": email, "active": True})
        if not user or not verify_password(current or "", user["password_hash"]):
            raise StaffAuthError("Current password is not correct.")
        validate_password(new)
        self.users.update_one({"email": email}, {"$set": {"password_hash": hash_password(new), "password_changed_at": _now()}})
        self.sessions.delete_many({"email": email})

    def reset_password(self, email: str, new: str) -> None:
        clean = normalize_email(email)
        validate_password(new)
        result = self.users.update_one(
            {"email": clean},
            {"$set": {"password_hash": hash_password(new), "password_changed_at": _now(), "failed_logins": 0, "locked_until": None}},
        )
        if not result.matched_count:
            raise StaffAccountError("Staff account not found.")
        self.sessions.delete_many({"email": clean})

    # ---- sessions -------------------------------------------------------
    def login(self, email: str, password: str) -> tuple[str, StaffSession]:
        fail = StaffAuthError("Email or password is not correct, or the account is locked.")
        try:
            clean = normalize_email(email)
        except StaffAccountError:
            verify_password(password or "", _DUMMY_HASH)
            raise fail
        now = _now()
        user = self.users.find_one({"email": clean})
        if not user:
            verify_password(password or "", _DUMMY_HASH)
            raise fail
        locked = user.get("locked_until")
        if not user.get("active") or (locked and _aware(locked) > now):
            verify_password(password or "", _DUMMY_HASH)
            raise fail
        if not verify_password(password or "", user["password_hash"]):
            failed = int(user.get("failed_logins", 0)) + 1
            update: Dict[str, Any] = {"failed_logins": failed}
            if failed >= MAX_FAILED_LOGINS:
                update = {"failed_logins": 0, "locked_until": now + LOCKOUT}
            self.users.update_one({"_id": user["_id"]}, {"$set": update})
            raise fail
        self.users.update_one({"_id": user["_id"]}, {"$set": {"failed_logins": 0, "locked_until": None, "last_login_at": now}})
        token = secrets.token_urlsafe(32)
        expires = now + SESSION_ABSOLUTE
        self.sessions.insert_one({
            "token_hash": _token_hash(token), "email": clean, "role": user["role"],
            "created_at": now, "last_seen_at": now, "expires_at": expires,
        })
        return token, StaffSession(clean, user["role"], expires)

    def validate(self, token: Optional[str]) -> Optional[StaffSession]:
        if not token or len(token) > 100:
            return None
        now = _now()
        doc = self.sessions.find_one({"token_hash": _token_hash(token)})
        if not doc:
            return None
        if _aware(doc["expires_at"]) <= now or _aware(doc["last_seen_at"]) + SESSION_IDLE <= now:
            self.sessions.delete_one({"_id": doc["_id"]})
            return None
        user = self.users.find_one({"email": doc["email"], "active": True})
        if not user or user["role"] != doc["role"]:
            self.sessions.delete_one({"_id": doc["_id"]})
            return None
        self.sessions.update_one({"_id": doc["_id"]}, {"$set": {"last_seen_at": now}})
        return StaffSession(doc["email"], doc["role"], _aware(doc["expires_at"]))

    def logout(self, token: Optional[str]) -> None:
        if token:
            self.sessions.delete_one({"token_hash": _token_hash(token)})

    @staticmethod
    def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "email": doc["email"], "role": doc["role"], "active": bool(doc.get("active")),
            "created_at": doc.get("created_at"), "last_login_at": doc.get("last_login_at"),
        }
