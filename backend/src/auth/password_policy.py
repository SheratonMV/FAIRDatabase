"""Password rules for portable-mode accounts (Supabase applies its own).

Kept free of Flask/config imports so the ``fairdb init`` command can check a
password before any settings exist.
"""

MIN_PASSWORD_LENGTH = 12


class WeakPassword(Exception):
    pass


def normalise_email(email):
    return (email or "").strip().lower()


def check_password_policy(email, password):
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise WeakPassword(
            f"Password should be at least {MIN_PASSWORD_LENGTH} characters."
        )
    if normalise_email(password) == normalise_email(email):
        raise WeakPassword("Password must not be the same as the email address.")
