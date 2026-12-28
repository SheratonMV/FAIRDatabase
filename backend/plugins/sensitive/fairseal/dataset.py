import hashlib
import io
import json
import secrets

import pandas as pd

from .errors import FairsealError


ROW_TAG = "_fairseal_row"
# Column inside the signed, encrypted file: for each row tag, a fingerprint of the
# plain row the owner signed off on. Lets readers detect a plain row that was
# edited or swapped onto another row tag after the owner's last upload or prune.
PLAIN_HASH = "_fairseal_plain_sha256"
# Server-internal row number in core tables; says nothing about the patient.
CORE_ROW_ID = "rowid"
_RESERVED = {ROW_TAG, PLAIN_HASH}


def normalize_columns(value, field="sensitive_columns"):
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)) or not value:
        raise FairsealError(f"{field} must be a non-empty list")
    result = []
    seen = set()
    for column in value:
        if not isinstance(column, str) or not column.strip():
            raise FairsealError(f"{field} contains an invalid column name")
        column = column.strip()
        if column in seen:
            raise FairsealError(f"{field} contains duplicate column names")
        if column in _RESERVED:
            raise FairsealError(f"{column} is reserved")
        seen.add(column)
        result.append(column)
    return result


def read_csv(source, allow_row_tag=False, infer_dtypes=False):
    if isinstance(source, bytes):
        source = io.BytesIO(source)
    options = {"keep_default_na": False}
    if not infer_dtypes:
        options["dtype"] = str
    frame = pd.read_csv(source, **options)
    if frame.columns.has_duplicates:
        raise FairsealError("CSV contains duplicate column names")
    if not allow_row_tag and ROW_TAG in frame.columns:
        raise FairsealError(f"{ROW_TAG} is reserved")
    return frame


def as_text(frame):
    """The frame exactly as the server will store and return it: every value as
    CSV text. Fingerprints must be computed on this form, not on parsed numbers."""
    return read_csv(csv_bytes(frame), allow_row_tag=True)


def csv_bytes(frame):
    return frame.to_csv(index=False).encode("utf-8")


def _validate_frame(frame, sensitive_columns):
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise FairsealError("dataset must contain at least one row")
    if frame.columns.has_duplicates:
        raise FairsealError("dataset contains duplicate column names")
    for reserved in _RESERVED:
        if reserved in frame.columns:
            raise FairsealError(f"{reserved} is reserved")
    missing = [column for column in sensitive_columns if column not in frame.columns]
    if missing:
        raise FairsealError("sensitive columns are not present in the dataset")


def _tags(count, row_tags=None):
    if row_tags is None:
        row_tags = [secrets.token_hex(16) for _ in range(count)]
    else:
        row_tags = list(row_tags)
        if len(row_tags) != count:
            raise FairsealError("row tag count does not match dataset rows")
    if any(not isinstance(tag, str) or not tag for tag in row_tags):
        raise FairsealError("row tags must be non-empty strings")
    if len(set(row_tags)) != len(row_tags):
        raise FairsealError("row tags must be unique")
    return row_tags


def split_dataset(frame, sensitive_columns, row_tags=None):
    sensitive_columns = normalize_columns(sensitive_columns)
    _validate_frame(frame, sensitive_columns)
    tags = _tags(len(frame), row_tags)
    plain = frame.drop(columns=sensitive_columns).copy()
    sensitive = frame[sensitive_columns].copy()
    plain.insert(0, ROW_TAG, tags)
    sensitive.insert(0, ROW_TAG, tags)
    return plain.reset_index(drop=True), sensitive.reset_index(drop=True)


def _tagged(frame, label):
    if not isinstance(frame, pd.DataFrame) or ROW_TAG not in frame.columns:
        raise FairsealError(f"{label} part must contain {ROW_TAG}")
    if frame[ROW_TAG].isna().any() or (frame[ROW_TAG].astype(str) == "").any():
        raise FairsealError(f"{label} part contains an empty row tag")
    result = frame.copy()
    result[ROW_TAG] = result[ROW_TAG].astype(str)
    if result[ROW_TAG].duplicated().any():
        raise FairsealError(f"{label} part contains duplicate row tags")
    return result


def join_dataset(plain, sensitive):
    plain = _tagged(plain, "plain")
    sensitive = _tagged(sensitive, "sensitive")
    overlap = (set(plain.columns) & set(sensitive.columns)) - {ROW_TAG}
    if overlap:
        raise FairsealError("plain and sensitive parts contain duplicate columns")
    joined = plain.merge(
        sensitive, on=ROW_TAG, how="inner", validate="one_to_one", sort=False
    )
    return joined


def prune_dataset(plain, sensitive):
    plain = _tagged(plain, "plain")
    sensitive = _tagged(sensitive, "sensitive")
    keep = set(plain[ROW_TAG])
    return sensitive[sensitive[ROW_TAG].isin(keep)].copy().reset_index(drop=True)


def apply_privacy(
    frame,
    quasi_identifiers,
    sensitive_columns,
    t_threshold,
    k_threshold,
    l_threshold,
):
    """Remove crowds that fail k, l or t (settings explained in privacy_settings)."""
    quasi_identifiers = normalize_columns(quasi_identifiers, "quasi_identifiers")
    sensitive_columns = normalize_columns(sensitive_columns)
    _validate_frame(frame, sensitive_columns)
    missing = [column for column in quasi_identifiers if column not in frame.columns]
    if missing:
        raise FairsealError("quasi-identifier columns are not present in the dataset")
    if set(quasi_identifiers) & set(sensitive_columns):
        raise FairsealError("a column cannot be both quasi-identifier and sensitive")
    from AnonyBiome.anonymization.enforce_privacy import enforce_privacy

    # AnonyBiome keeps a crowd only if its size is strictly above its k setting,
    # so pass K-1 to keep crowds of at least K rows, as --k promises the user.
    filtered = enforce_privacy(
        frame.copy(),
        quasi_identifiers,
        sensitive_columns,
        t_threshold,
        k_threshold - 1,
        l_threshold,
    )
    return filtered.copy().reset_index(drop=True)


def _row_fingerprints(plain):
    """sha256 of each plain row's column names and text values, keyed by row tag.

    Column names are included, so dropping or renaming a column also counts as a
    change. The server-internal row number is left out.
    """
    plain = _tagged(plain, "plain")
    columns = sorted(c for c in plain.columns if c not in (ROW_TAG, CORE_ROW_ID))
    fingerprints = {}
    for _, row in plain.iterrows():
        canonical = json.dumps(
            [[column, str(row[column])] for column in columns],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        fingerprints[row[ROW_TAG]] = hashlib.sha256(canonical).hexdigest()
    return fingerprints


def seal_plain_rows(sensitive, plain):
    """Add to the sensitive part a fingerprint of the plain row each tag belongs to.

    Every sensitive row must have a plain row; this is the owner's sign-off of how
    the two parts pair up.
    """
    sensitive = _tagged(sensitive, "sensitive").drop(columns=[PLAIN_HASH], errors="ignore")
    fingerprints = _row_fingerprints(plain)
    missing = [tag for tag in sensitive[ROW_TAG] if tag not in fingerprints]
    if missing:
        raise FairsealError(f"{len(missing)} sensitive rows have no plain row to pair with")
    sensitive[PLAIN_HASH] = [fingerprints[tag] for tag in sensitive[ROW_TAG]]
    return sensitive.reset_index(drop=True)


def check_plain_rows(plain, sensitive):
    """Refuse plain rows that differ from what the owner signed for that row tag.

    Catches a server that edits plain values or swaps row tags between patients,
    which would pair real sensitive values with the wrong patient.
    """
    sensitive = _tagged(sensitive, "sensitive")
    if PLAIN_HASH not in sensitive.columns:
        raise FairsealError(
            "this encrypted file has no signed plain-row fingerprints (older fairseal); "
            "the owner must run fairseal prune or upload again"
        )
    fingerprints = _row_fingerprints(plain)
    changed = sum(
        1 for tag, expected in zip(sensitive[ROW_TAG], sensitive[PLAIN_HASH])
        if fingerprints.get(tag) != expected
    )
    if changed:
        raise FairsealError(
            f"{changed} of {len(sensitive)} plain rows differ from what the dataset owner "
            "signed (edited, moved to another row, or missing). The owner must review the "
            "plain data and run fairseal prune; nothing was written"
        )


def _clean_name(name):
    """Same rule core uses for stored column names (src/dashboard/helpers.py
    `_clean_identifier`): keep letters, digits and underscores."""
    return "".join(c for c in name if c.isalnum() or c == "_")


def to_core_form(plain):
    """The plain part exactly as core stores and exports it, worked out locally.

    Core keeps every value as text, cleans column names, and stores the patient ID
    column (first column after the row tag) as a sha256 of the ID. Signing this
    form means readers can compare it directly with what the server returns.
    """
    plain = _tagged(as_text(plain), "plain")
    data_columns = [c for c in plain.columns if c != ROW_TAG]
    if not data_columns:
        raise FairsealError("plain part needs a patient ID column")
    cleaned = [_clean_name(c) for c in data_columns]
    if len(set(cleaned)) != len(cleaned) or not all(cleaned):
        raise FairsealError(
            "two plain column names become the same (or empty) once the server "
            "removes characters other than letters, digits and _"
        )
    result = plain[[ROW_TAG] + data_columns].copy()
    patient = data_columns[0]
    result[patient] = result[patient].map(lambda v: hashlib.sha256(v.encode()).hexdigest())
    return result.rename(columns=dict(zip(data_columns, cleaned)))


split_frame = split_dataset
join_frames = join_dataset
prune_sensitive = prune_dataset
