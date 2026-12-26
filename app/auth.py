"""Users, passwords and bearer tokens (requirement M1).

* Passwords: scrypt (memory-hard, stdlib) with a per-user random salt.
* Tokens: 256-bit random strings. Only their SHA-256 hash is stored, so a DB
  leak does not leak usable tokens. The SAME token authenticates REST and MCP.
* Isolation: every query in service.py filters on user["id"]; there is no
  endpoint or tool that accepts a user id from the caller.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time

from .config import settings
from .db import connect, transaction
from .guardrails import ProfileError, normalize_allergens, normalize_diet
from .service import TwiggyError

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CITY_ALIASES = {"bangalore": "Bengaluru", "bengaluru": "Bengaluru", "bombay": "Mumbai",
                 "mumbai": "Mumbai", "delhi": "Delhi", "new delhi": "Delhi",
                 "hyderabad": "Hyderabad", "chennai": "Chennai", "madras": "Chennai",
                 "pune": "Pune"}
_centroids: dict[str, tuple[float, float]] = {}


def canonical_city(city: str | None) -> str:
    key = (city or "").strip().lower()
    if key in _CITY_ALIASES:
        return _CITY_ALIASES[key]
    raise ProfileError("Unknown city '%s'. Supported: Bengaluru, Mumbai, Delhi, Hyderabad, "
                       "Chennai, Pune." % (city,))


def city_centroid(city: str) -> tuple[float, float]:
    if city not in _centroids:
        with connect() as conn:
            row = conn.execute("SELECT AVG(lat) a, AVG(lng) b FROM restaurants WHERE city=?",
                               (city,)).fetchone()
        _centroids[city] = (round(row["a"], 5), round(row["b"], 5))
    return _centroids[city]


# --- passwords ---------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8,
                            p=1, dklen=32)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


# --- tokens --------------------------------------------------------------------
def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token(user_id: int, kind: str = "session") -> str:
    token = "tw_" + secrets.token_urlsafe(32)
    ttl = (settings.eval_token_ttl_hours * 3600 if kind == "eval"
           else settings.session_ttl_days * 86400)
    now = time.time()
    with transaction() as conn:
        conn.execute("INSERT INTO tokens VALUES (?,?,?,?,?)",
                     (_hash_token(token), user_id, kind, now, now + ttl))
    return token


def _user_dict(row) -> dict:
    u = dict(row)
    u["allergens"] = json.loads(u["allergens"])
    u.pop("password_hash", None)
    return u


def resolve_token(token: str | None) -> dict | None:
    if not token:
        return None
    with connect() as conn:
        row = conn.execute(
            """SELECT u.* FROM tokens t JOIN users u ON u.id=t.user_id
               WHERE t.token_hash=? AND t.expires_at>?""",
            (_hash_token(token.strip()), time.time())).fetchone()
    return _user_dict(row) if row else None


def parse_bearer(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


# --- profile ---------------------------------------------------------------------
def _profile_fields(data: dict, *, existing: dict | None = None) -> dict:
    """Validate and normalise profile input. Only keys present are returned
    (so PUT /api/me can be a partial update)."""
    out: dict = {}
    if "diet" in data or existing is None:
        out["diet"] = normalize_diet(data.get("diet"))
    if "allergens" in data or existing is None:
        out["allergens"] = normalize_allergens(data.get("allergens"))
    if "city" in data or existing is None:
        out["city"] = canonical_city(data.get("city") or "Bengaluru")
    if "budget" in data or existing is None:
        b = data.get("budget")
        if b in (None, ""):
            out["budget"] = None
        else:
            try:
                b = int(b)
            except (TypeError, ValueError):
                raise ProfileError("budget must be a whole number of rupees.")
            if b <= 0 or b > 1_000_000:
                raise ProfileError("budget must be between 1 and 1000000.")
            out["budget"] = b
    if "name" in data:
        out["name"] = str(data["name"] or "")[:80]
    if "address" in data or "address_text" in data:
        out["address_text"] = str(data.get("address") or data.get("address_text") or "")[:200]
    for k in ("lat", "lng"):
        if data.get(k) is not None:
            try:
                out[k] = float(data[k])
            except (TypeError, ValueError):
                raise ProfileError(f"{k} must be a number.")
    return out


def create_user(data: dict, *, email: str | None = None, password: str | None = None,
                is_eval: bool = False) -> dict:
    f = _profile_fields(data)
    if ("lat" in f) != ("lng" in f):
        raise ProfileError("Provide both lat and lng, or neither.")
    if "lat" not in f:
        f["lat"], f["lng"] = city_centroid(f["city"])
    if not f.get("address_text"):
        f["address_text"] = f"Home, {f['city']}"
    with transaction() as conn:
        if email and conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise TwiggyError("EMAIL_TAKEN", "An account with this email already exists.", 409)
        cur = conn.execute(
            """INSERT INTO users(email,password_hash,name,address_text,lat,lng,city,diet,
               allergens,budget,is_eval,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (email, hash_password(password) if password else None, f.get("name", ""),
             f["address_text"], f["lat"], f["lng"], f["city"], f["diet"],
             json.dumps(f["allergens"]), f["budget"], int(is_eval), time.time()))
        uid = cur.lastrowid
    return get_user(uid)


def get_user(uid: int) -> dict:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return _user_dict(row)


def signup(email: str, password: str, profile: dict) -> tuple[dict, str]:
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise ProfileError("Enter a valid email address.")
    if len(password or "") < 8:
        raise ProfileError("Password must be at least 8 characters.")
    user = create_user(profile, email=email, password=password)
    return user, issue_token(user["id"], "session")


def login(email: str, password: str) -> tuple[dict, str]:
    email = (email or "").strip().lower()
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    # Same error for unknown email and wrong password: no account enumeration.
    if not row or not verify_password(password or "", row["password_hash"]):
        raise TwiggyError("INVALID_CREDENTIALS", "Incorrect email or password.", 401)
    return _user_dict(row), issue_token(row["id"], "session")


def update_profile(user: dict, data: dict) -> dict:
    f = _profile_fields(data, existing=user)
    if ("lat" in f) != ("lng" in f):
        raise ProfileError("Provide both lat and lng, or neither.")
    if "city" in f and f["city"] != user["city"] and "lat" not in f:
        f["lat"], f["lng"] = city_centroid(f["city"])  # moved city: re-centre the address
        f.setdefault("address_text", f"Home, {f['city']}")
    if not f:
        return user
    cols, vals = [], []
    for k, v in f.items():
        cols.append(f"{k}=?")
        vals.append(json.dumps(v) if k == "allergens" else v)
    with transaction() as conn:
        conn.execute(f"UPDATE users SET {', '.join(cols)} WHERE id=?", (*vals, user["id"]))
    return get_user(user["id"])


def public_user(u: dict) -> dict:
    return {k: u[k] for k in ("id", "email", "name", "address_text", "lat", "lng", "city",
                              "diet", "allergens", "budget")}
