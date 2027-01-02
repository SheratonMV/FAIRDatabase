"""Who checks passwords: Supabase (Docker installs) or Flask itself (portable mode).

Login and registration call ``get_auth_backend()`` and get one of two objects
with the same methods:

* ``SupabaseAuth`` - forwards to the Supabase login service (GoTrue), exactly as
  the code did before this file existed.
* ``LocalAuth`` - keeps accounts in the ``auth.users`` table of the portable
  Postgres (created by ``portable/sql/000_supabase_shim.sql``) and stores only a
  salted, deliberately slow hash of each password (scrypt, via werkzeug), so a
  copied database does not reveal the passwords.

Both raise the errors below, so callers never see Supabase's own exceptions.
"""
import logging
import time

from werkzeug.security import check_password_hash, generate_password_hash

from config import get_db, portable_mode
from src.auth import password_policy

_log = logging.getLogger(__name__)

# Portable mode has no e-mail confirmation and no outside password policy, so
# it enforces its own (password_policy.py).
MIN_PASSWORD_LENGTH = password_policy.MIN_PASSWORD_LENGTH
normalise_email = password_policy.normalise_email


class AuthError(Exception):
    """A login service error with a message that is safe to show the user."""


class InvalidCredentials(AuthError):
    pass


class UserExists(AuthError):
    pass


class WeakPassword(AuthError, password_policy.WeakPassword):
    pass


class AuthUnavailable(AuthError):
    """The login service could not be reached; trying again later may work."""


# ── Supabase ──────────────────────────────────────────────────────────────────

class SupabaseAuth:
    """Thin wrapper over the Supabase calls the app has always made."""

    def _client(self):
        from config import supabase_extension
        return supabase_extension.client

    def sign_in(self, email, password):
        from supabase import AuthApiError
        try:
            resp = self._client().auth.sign_in_with_password(
                {"email": email, "password": password}
            )
        except AuthApiError as exc:
            raise InvalidCredentials("Invalid email or password") from exc
        return str(resp.user.id)

    def sign_up(self, email, password, max_attempts=3, delay_seconds=2):
        from supabase import AuthApiError, AuthRetryableError, AuthWeakPasswordError
        for _ in range(max_attempts):
            try:
                resp = self._client().auth.sign_up({"email": email, "password": password})
            except AuthRetryableError:
                time.sleep(delay_seconds)
                continue
            except AuthWeakPasswordError as exc:
                raise WeakPassword(str(exc)) from exc
            except AuthApiError as exc:
                if exc.code == "user_already_exists":
                    raise UserExists("An account with this email already exists.") from exc
                raise AuthError(exc.message) from exc
            if resp is None:
                raise AuthUnavailable("Signup failed. Please try again later.")
            user = getattr(resp, "user", None)
            return str(user.id) if user is not None and getattr(user, "id", None) else None
        raise AuthUnavailable("Temporary issue with signup. Please try again shortly.")

    def list_users(self):
        from src.admin.form import list_supabase_users
        return list_supabase_users()

    def create_user(self, email, password):
        resp = self._client().auth.admin.create_user(
            {"email": email, "password": password, "email_confirm": True}
        )
        return str(resp.user.id)

    def delete_user(self, user_id):
        self._client().auth.admin.delete_user(user_id)


# ── Portable (Flask + Postgres) ───────────────────────────────────────────────

# Checked when the e-mail is unknown, so a wrong e-mail takes as long to reject
# as a wrong password and the response time does not reveal who has an account.
_DUMMY_HASH = generate_password_hash("not-a-real-password-" + "x" * 16)


def check_password_policy(email, password):
    try:
        password_policy.check_password_policy(email, password)
    except password_policy.WeakPassword as exc:
        raise WeakPassword(str(exc)) from exc


class LocalAuth:
    """Accounts in ``auth.users``. ``conn`` is optional: the request's
    connection (``config.get_db``) is used when it is not given, so the command
    line (``fairdb init``) can pass its own."""

    def __init__(self, conn=None):
        self._conn = conn

    def _db(self):
        conn = self._conn or get_db()
        if conn is None:
            raise AuthUnavailable("Login is unavailable: the database is not reachable.")
        return conn

    def sign_in(self, email, password):
        email = normalise_email(email)
        conn = self._db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, encrypted_password FROM auth.users WHERE email = %s",
                    (email,),
                )
                row = cur.fetchone()
            ok = check_password_hash(row[1] if row else _DUMMY_HASH, password or "")
            if not (row and ok):
                conn.rollback()
                raise InvalidCredentials("Invalid email or password")
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE auth.users SET last_sign_in_at = now() WHERE id = %s",
                    (row[0],),
                )
            conn.commit()
        except AuthError:
            raise
        except Exception as exc:
            conn.rollback()
            _log.exception("local sign-in failed")
            raise AuthUnavailable("Login is temporarily unavailable.") from exc
        return str(row[0])

    def sign_up(self, email, password):
        return self.create_user(email, password)

    def create_user(self, email, password):
        email = normalise_email(email)
        if "@" not in email or len(email) > 320:
            raise AuthError("Please enter a valid email address.")
        check_password_policy(email, password)
        conn = self._db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO auth.users (email, encrypted_password) "
                    "VALUES (%s, %s) ON CONFLICT (email) DO NOTHING RETURNING id",
                    (email, generate_password_hash(password)),
                )
                row = cur.fetchone()
            if row is None:
                conn.rollback()
                raise UserExists("An account with this email already exists.")
            conn.commit()
        except AuthError:
            raise
        except Exception as exc:
            conn.rollback()
            _log.exception("local sign-up failed")
            raise AuthUnavailable("Signup failed. Please try again later.") from exc
        return str(row[0])

    def list_users(self):
        conn = self._db()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id, email FROM auth.users ORDER BY created_at")
                rows = cur.fetchall()
            conn.commit()
        except Exception:
            conn.rollback()
            return []
        return [(str(uid), email) for uid, email in rows]

    def delete_user(self, user_id):
        conn = self._db()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM _fd.user_roles WHERE user_id = %s", (user_id,))
                cur.execute("DELETE FROM auth.users WHERE id = %s", (user_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def get_auth_backend(conn=None):
    return LocalAuth(conn) if portable_mode() else SupabaseAuth()
