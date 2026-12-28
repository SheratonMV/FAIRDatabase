"""The "good until" date the owner stamps on every encrypted file, explained and checked.

Why it exists: the server stores every version of the encrypted file it has ever
been given. Without a date, it could keep handing readers an old, genuine copy
(say, from before the owner removed rows with `prune`) and nobody would notice.
With the date inside the owner's signature, an old copy stops working on its own
once its date passes, and the server cannot change the date without breaking the
signature.

Like --k, --l and --t, there is no default: the owner picks the date each time,
weighing how often they can renew against how long an outdated copy may circulate.

Kept free of crypto and network imports so `--help` works anywhere.
"""
import datetime

from .errors import FairsealError


UNTIL_HELP = (
    "Required. The last day (YYYY-MM-DD, UTC) researchers may open this file. "
    "After that day their fairseal refuses it until you run fairseal renew. "
    "This stops the server from quietly serving an old copy: an old copy stops "
    "working on its own once its date passes. Shorter = an outdated copy circulates "
    "for less time, but you must renew more often; if you do not renew in time, "
    "researchers are locked out until you do. Example: --until 2027-03-31."
)


def _today():
    """Today's date in UTC (one function, so tests can move the clock)."""
    return datetime.datetime.now(datetime.timezone.utc).date()


def _parse(value):
    if isinstance(value, datetime.date):
        return value
    if not isinstance(value, str):
        raise FairsealError("--until must be a date written as YYYY-MM-DD")
    try:
        parsed = datetime.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise FairsealError("--until must be a date written as YYYY-MM-DD") from exc
    if len(value.strip()) != 10:
        raise FairsealError("--until must be a date written as YYYY-MM-DD")
    return parsed


def check_until(value):
    """Check the owner's chosen date before any password prompt or upload.

    Returns it as YYYY-MM-DD text, the exact form that goes into the signature.
    """
    if value is None:
        raise FairsealError("choose --until: " + UNTIL_HELP.removeprefix("Required. "))
    parsed = _parse(value)
    if parsed < _today():
        raise FairsealError(
            f"--until {parsed.isoformat()} is already in the past (today is "
            f"{_today().isoformat()} UTC); researchers could not open the file at all"
        )
    return parsed.isoformat()


def check_not_expired(valid_until):
    """Refuse a file whose owner-signed date has passed (reader side)."""
    if not valid_until:
        raise FairsealError(
            "this encrypted file has no expiry date (older fairseal); "
            "the owner must upload it again"
        )
    parsed = _parse(valid_until)
    if _today() > parsed:
        raise FairsealError(
            f"this encrypted file expired on {parsed.isoformat()}; it may be an old "
            "copy. Ask the dataset owner to run fairseal renew. Nothing was written"
        )
    return parsed.isoformat()

