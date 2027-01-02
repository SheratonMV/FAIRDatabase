"""Authentication form handlers for login and registration."""

from flask import (
    session,
    request,
    render_template,
    redirect,
    request,
    flash,
    url_for,
)
from config import get_db
from src.auth.backends import (
    AuthError,
    AuthUnavailable,
    InvalidCredentials,
    UserExists,
    WeakPassword,
    get_auth_backend,
)

import logging
_log = logging.getLogger(__name__)


def _ensure_default_role(user_id: str) -> None:
    """Idempotent fallback for the auth.users → user_roles trigger.

    The Postgres trigger installed by rbac_schema.sql is the authoritative path,
    but on environments where the trigger is missing (e.g. fresh self-hosted
    Supabase volumes that initialised before the auth schema existed) we still
    want every new account to land with the default 'visualizer' role.
    """
    if not user_id:
        return
    db = get_db()
    if db is None:
        return
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO _fd.user_roles (user_id, role) "
                "VALUES (%s, 'visualizer') ON CONFLICT (user_id) DO NOTHING",
                (user_id,),
            )
        db.commit()
    except Exception:
        db.rollback()


class LoginHandler:
    """
    Handle user login using Supabase authentication.

    ---
    tags:
    - auth
    summary: Handle login with provided credentials and set user session.
    """

    def __init__(self):
        try:
            self.email = request.form.get("email", "")
            self.password = request.form.get("password", "")
        except (AttributeError, KeyError):
            self.email = self.password = None

    def handle_auth(self):
        """
        Authenticate user using Supabase with provided email and password.

        ---
        tags:
        - auth
        summary: Verify login credentials and redirect to dashboard on success.
        responses:
            200:
                description: Successful login
            400:
                description: Invalid login credentials or missing fields
        """
        if not self.email or not self.password:
            flash("Email and password are required", "danger")
            return render_template("auth/login.html"), 400
        try:
            user_id = get_auth_backend().sign_in(self.email, self.password)
        except InvalidCredentials:
            flash("Invalid email or password", "danger")
            return render_template("auth/login.html"), 400
        except AuthUnavailable:
            flash("Login is temporarily unavailable. Please try again shortly.", "danger")
            return render_template("auth/login.html"), 503

        session["email"] = self.email
        session["user"] = user_id

        return redirect(url_for("dashboard_routes.dashboard"))


class RegisterHandler:
    """
    Handle user registration using Supabase with retry mechanism.

    ---
    tags:
    - auth
    summary: Register new user account and handle possible Supabase errors.
    """

    def __init__(self):
        """
        Extract email and password from the registration form request.
        """
        self.email = request.form.get("email")
        self.password = request.form.get("password")

    def handle_auth(self):
        """
        Handle the full registration flow including error management.

        ---
        tags:
        - auth
        summary: Register user, handle errors, and redirect to login on success.
        responses:
            200:
                description: Registration successful
            400:
                description: Validation or API error
            409:
                description: User already exists
            503:
                description: Retryable error - service unavailable
            500:
                description: Unexpected error
        """
        if not self.email or not self.password:
            flash("Email and password are required", "error")
            return render_template("auth/register.html", email=self.email), 400

        try:
            user_id = get_auth_backend().sign_up(self.email, self.password)
        except WeakPassword as e:
            flash(f"Registration failed. {str(e)}", "error")
            return render_template("auth/register.html", email=self.email), 400
        except UserExists:
            flash("An account with this email already exists.", "error")
            return render_template("auth/register.html", email=self.email), 409
        except AuthUnavailable as e:
            flash(str(e), "error")
            return render_template("auth/register.html", email=self.email), 503
        except AuthError as e:
            flash(f"Registration failed: {e}", "error")
            return render_template("auth/register.html", email=self.email), 400
        except Exception:
            _log.exception("registration failed")
            flash("An unexpected error occurred during registration.", "error")
            return render_template("auth/register.html", email=self.email), 500

        if user_id:
            _ensure_default_role(user_id)

        return redirect(url_for("auth_routes.login"))
