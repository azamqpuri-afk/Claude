"""
Per-login credentials for the owner dashboard (0.25.4).

Before this, the dashboard had ONE shared [serve] password and the role came only from the basic-auth user name, so
any name not in a known list became the full (owner) login - the accountant could type another name with the same
password and reach the owner's approve / withdraw actions. Now each login is its own entry under [logins] with a
salted password hash and an explicit role, resolved here. The shared [serve] password keeps working ONLY while
[logins] is empty (so an update never locks a mill out); once any login exists it is disabled and every request must
match a [logins] entry.

Stdlib only (hashlib.pbkdf2_hmac) - no new dependencies, and a password is never stored or logged in plain text.
"""

import hashlib
import hmac
import os
import re
import tomllib

ROLES = ("full", "accountant", "reports", "production", "floor", "loading")   # full = the owner (approve / withdraw / everything)
# 'loading' = a gate/loading login that reaches ONLY the loading-voucher screen (0.25.6 item 14).
# 'reports' = a sender login for the production/shrinkage reports (sends via the approvals portal). 'production' is the
# folding KIOSK device role (view-only roll differences) and must NOT reach approvals - the two are kept separate.
_ALGO = "pbkdf2_sha256"
_ITERATIONS = 210_000
_USER_RE = re.compile(r"^[A-Za-z0-9_.@ -]{1,64}$")          # a sane login name; also safe to quote as a TOML key


def valid_username(user):
    return bool(_USER_RE.fullmatch(str(user or "")))


def hash_password(password, *, iterations=_ITERATIONS, salt=None):
    """A self-describing salted hash string: 'pbkdf2_sha256$<iters>$<salt_hex>$<hash_hex>'. Never the plain password."""
    salt = salt if salt is not None else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, int(iterations))
    return f"{_ALGO}${int(iterations)}${salt.hex()}${dk.hex()}"


def verify_password(password, stored):
    """True when `password` matches the stored hash string. Constant-time compare; False on any malformed stored value."""
    try:
        algo, iters, salt_hex, hash_hex = str(stored).split("$")
        if algo != _ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", str(password or "").encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


# a real-cost hash for an unknown user, so a bad user name costs the same time as a bad password (no user enumeration)
_DUMMY = hash_password(os.urandom(12).hex())


def load_logins(cfg):
    """{username_lower: {"user": original, "role": role, "hash": stored}} from [logins]. Case-insensitive; entries
    with an unknown role or no password are ignored. Returns {} when [logins] is absent or empty."""
    try:
        raw = cfg["logins"] or {}
    except Exception:
        raw = {}
    out = {}
    if isinstance(raw, dict):
        for user, v in raw.items():
            if not isinstance(v, dict):
                continue
            role = str(v.get("role") or "").strip().lower()
            stored = str(v.get("password") or "")
            if role in ROLES and stored:
                out[str(user).lower()] = {"user": str(user), "role": role, "hash": stored}
    return out


def resolve(logins, user, password):
    """The role for (user, password) against loaded logins, or None. Always runs one hash (even for an unknown user)
    so timing does not reveal whether the name exists."""
    entry = logins.get(str(user or "").lower())
    ok = verify_password(password, entry["hash"] if entry else _DUMMY)
    return entry["role"] if (entry and ok) else None


def list_logins(cfg):
    """[(username, role), ...] sorted by name - for `list-logins`. Never returns the hash."""
    return sorted((e["user"], e["role"]) for e in load_logins(cfg).values())


def _key(user):
    """Quote a username as a TOML key, escaping backslashes and quotes."""
    return '"' + str(user).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _strip_logins(text):
    """Return `text` with every [logins] / [logins.*] section removed (the rest, comments included, is untouched)."""
    out, skip = [], False
    for ln in text.splitlines():
        st = ln.lstrip()
        if st.startswith("["):
            skip = bool(re.match(r"\[\s*logins\s*(\]|\.)", st))
        if not skip:
            out.append(ln)
    return "\n".join(out).rstrip()


def _emit_logins(logins):
    if not logins:
        return ""
    lines = ["", "# Dashboard logins - managed by `set-login` / `remove-login`. Do not edit the hashes by hand."]
    for user, v in logins.items():
        lines += [f"[logins.{_key(user)}]", f'role = "{v["role"]}"', f'password = "{v["password"]}"', ""]
    return "\n".join(lines)


def _current_logins(config_text):
    data = tomllib.loads(config_text)                      # also validates the existing file
    return {str(k): {"role": str(x.get("role", "")), "password": str(x.get("password", ""))}
            for k, x in (data.get("logins") or {}).items() if isinstance(x, dict)}


def set_login_text(config_text, user, role, stored_hash):
    """Return a new config.toml text with [logins.<user>] set to (role, stored_hash). Replaces an existing login of
    the same name (case-insensitive). Raises ValueError on a bad role/username; tomllib validates before and after."""
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    if not valid_username(user):
        raise ValueError("username may use letters, digits, space and _.@- (max 64)")
    logins = {k: v for k, v in _current_logins(config_text).items() if k.lower() != str(user).lower()}
    logins[str(user)] = {"role": role, "password": stored_hash}
    new_text = _strip_logins(config_text) + "\n" + _emit_logins(logins) + "\n"
    tomllib.loads(new_text)                                # the result must parse
    return new_text


def remove_login_text(config_text, user):
    """Return (new_text, removed_bool) with [logins.<user>] gone (case-insensitive)."""
    logins = _current_logins(config_text)
    kept = {k: v for k, v in logins.items() if k.lower() != str(user).lower()}
    removed = len(kept) != len(logins)
    new_text = _strip_logins(config_text) + "\n" + _emit_logins(kept) + "\n"
    tomllib.loads(new_text)
    return new_text, removed
