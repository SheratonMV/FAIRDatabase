import base64
import binascii
import datetime
import hashlib
import re
import uuid


_ALGO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_+.-]{0,63}$")


def decode_bytes(value, field, max_bytes):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty base64 string")
    if len(value) > 4 * ((max_bytes + 2) // 3):
        raise ValueError(f"{field} is too large")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{field} is not valid base64") from exc
    if not decoded:
        raise ValueError(f"{field} must not be empty")
    if len(decoded) > max_bytes:
        raise ValueError(f"{field} is too large")
    return decoded


def encode_bytes(value):
    return base64.b64encode(bytes(value)).decode("ascii")


def text_list(value, field="column_names"):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must be a non-empty list")
    if len(value) > 1000:
        raise ValueError(f"{field} has too many entries")
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 255 or "\x00" in item:
            raise ValueError(f"{field} contains an invalid name")
        if item in seen:
            raise ValueError(f"{field} contains duplicate names")
        seen.add(item)
        result.append(item)
    return result


def positive_int(value, field="key_version", default=1):
    if value is None:
        return default
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(f"{field} must be a positive integer")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive integer") from exc
    if result < 1 or result > 2147483647:
        raise ValueError(f"{field} must be a positive integer")
    return result


def algorithm(value):
    value = value or "x25519"
    if not isinstance(value, str) or not _ALGO_RE.fullmatch(value):
        raise ValueError("algo is invalid")
    return value


def fingerprint(value, public_key):
    if value is None or value == "":
        return "fairseal-v1:" + hashlib.sha256(public_key).hexdigest()
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\x00" in value:
        raise ValueError("fingerprint is invalid")
    return value.strip()


def storage_key(dataset_id, key_version):
    return f"{int(dataset_id)}/{int(key_version)}/{uuid.uuid4().hex}.bin"


def iso_date(value, field="valid_until"):
    """A required YYYY-MM-DD date (the owner's signed "good until" day)."""
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f"{field} must be a date written as YYYY-MM-DD")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a date written as YYYY-MM-DD") from exc
