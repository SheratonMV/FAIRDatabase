import base64
import binascii
from pathlib import Path

from .crypto import (
    ALGORITHM,
    dataset_context,
    decrypt_dataset,
    encrypt_dataset,
    fingerprint,
    generate_dataset_key,
    generate_identity,
    open_version_note,
    protect_private_key,
    sign_version_note,
    seal_dataset_key,
    unwrap_dataset_key,
)
from .dataset import (
    CORE_ROW_ID,
    PLAIN_HASH,
    ROW_TAG,
    apply_privacy,
    check_plain_rows,
    seal_plain_rows,
    to_core_form,
    csv_bytes,
    join_dataset,
    normalize_columns,
    prune_dataset,
    read_csv,
    split_dataset,
)
from .errors import CoreIntegrationError, FairsealError
from .expiry import check_not_expired, check_until
from .privacy_settings import check_k, check_privacy_settings  # noqa: F401 (check_k used by cli)
from .storage import atomic_write, validate_dataset_name


def _decode(value, label):
    if not isinstance(value, str) or not value:
        raise FairsealError(f"{label} is missing")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FairsealError(f"{label} is not valid base64") from exc


def _recipient_public_key(recipient, require_fingerprint=False):
    algo = recipient.get("algo")
    if algo not in (None, ALGORITHM):
        who = recipient.get("email") or recipient.get("user_id") or "this person"
        raise FairsealError(
            f"{who} has an older fairseal key that cannot sign; ask them to run "
            "fairseal init --reset"
        )
    encoded = recipient.get("public_key_base64") or recipient.get("public_key")
    raw = _decode(encoded, "recipient public key")
    actual = fingerprint(raw)
    expected = recipient.get("fingerprint")
    if require_fingerprint and not expected:
        raise FairsealError("approved recipient fingerprint is missing")
    if expected and expected != actual:
        raise FairsealError("recipient fingerprint does not match the public key")
    return raw, actual


def _server_tables(metadata, table):
    """The server's list of tables one upload was stored in; must include `table`."""
    tables = metadata.get("tables")
    if tables is None:
        return [table]  # older server: single-table datasets still work
    if not isinstance(tables, list) or table not in tables:
        raise FairsealError("server returned an invalid list of dataset tables")
    for name in tables:
        validate_dataset_name(name)
    if len(set(tables)) != len(tables):
        raise FairsealError("server returned an invalid list of dataset tables")
    return tables


class FairsealOperations:
    def __init__(self, client, store, input_fn=input, output_fn=print):
        self.client = client
        self.store = store
        self.input_fn = input_fn
        self.output_fn = output_fn

    def init(self, key_password, login_password=None, reset=False, assume_yes=False):
        if login_password is not None and key_password == login_password:
            raise FairsealError("the key password must differ from the login password")
        if self.store.identity_exists() and not reset:
            raise FairsealError("an identity already exists; use init --reset")
        if reset and self.store.identity_exists() and not assume_yes:
            answer = self.input_fn("Replace the existing identity and revoke its old wraps? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                raise FairsealError("identity reset cancelled")
        identity = generate_identity()
        protected = protect_private_key(identity, key_password)
        key_fingerprint = fingerprint(identity.public_key)
        result = self.client.register_public_key(bytes(identity.public_key), key_fingerprint)
        returned_fingerprint = result.get("fingerprint")
        if returned_fingerprint and returned_fingerprint != key_fingerprint:
            raise FairsealError("server fingerprint does not match the new public key")
        self.store.save_identity(protected)
        self.output_fn(f"fingerprint: {key_fingerprint}")
        if result.get("removed_wraps"):
            self.output_fn(f"removed old wraps: {result['removed_wraps']}")
        return result

    def _identity(self, key_password):
        return self.store.load_identity(key_password)

    def _owner_dataset_key(self, table, identity, expected_version=None):
        wrap = self.client.get_my_wrap(table)
        wrapped_version = wrap.get("key_version")
        if (
            expected_version is not None
            and wrapped_version is not None
            and int(wrapped_version) != int(expected_version)
        ):
            raise FairsealError("owner wrap does not match the current dataset key version")
        wrapped = wrap.get("wrapped_key") or wrap.get("wrapped_key_base64")
        return unwrap_dataset_key(_decode(wrapped, "wrapped dataset key"), identity)

    def _plain_part(self, dataset, table=None, plain_path=None, core=False, core_tables=None):
        if plain_path is not None:
            return read_csv(Path(plain_path).read_bytes(), allow_row_tag=True)
        core_tables = list(core_tables or [table or dataset])
        core_error = None
        try:
            if len(core_tables) > 1:
                if not hasattr(self.client, "download_core_tables"):
                    raise CoreIntegrationError("chunked plain export is unavailable")
                return self.client.download_core_tables(core_tables)
            download = getattr(self.client, "download_core_csv", None)
            if download is None:
                raise CoreIntegrationError("core plain export is unavailable")
            return download(core_tables[0])
        except CoreIntegrationError as exc:
            core_error = exc
            if core:
                raise FairsealError(
                    "core plain export is unavailable; provide --plain with the exported CSV"
                ) from exc
        if not core:
            try:
                return self.store.load_plain(dataset)
            except ValueError:
                pass
        raise FairsealError(
            "plain part is unavailable; provide --plain with the core-exported CSV"
        ) from core_error

    def _signer_key(self, metadata, identity, must_be_me):
        """Whose signature the encrypted file must carry.

        The server says who owns the dataset, but its word is not proof: the owner's
        key must be my own (I uploaded it) or one I confirmed with the owner, by
        fingerprint, on this computer. `must_be_me` is for owner-only commands
        (prune, revoke --rotate), which re-encrypt and so must only ever start
        from a file I signed myself.
        """
        own_fingerprint = fingerprint(identity.public_key)
        if must_be_me:
            return identity.public_key
        owner_id = metadata.get("owner_id")
        if not owner_id:
            raise FairsealError("server did not say who owns this dataset")
        owner = self.client.get_public_key(owner_id)
        public_key, key_fingerprint = _recipient_public_key(owner)
        if key_fingerprint == own_fingerprint:
            return identity.public_key
        label = metadata.get("owner_email") or owner_id
        confirmed = self.store.trusted_keys().get(str(owner_id))
        if confirmed is None:
            self.output_fn(f"dataset owner: {label}")
            self.output_fn(f"fingerprint: {key_fingerprint}")
            answer = self.input_fn(
                "Confirm this fingerprint with the dataset owner (not through "
                "FAIRDatabase)? [y/N] "
            )
            if answer.strip().lower() not in ("y", "yes"):
                raise FairsealError("owner fingerprint not confirmed; nothing was decrypted")
            self.store.trust_key(str(owner_id), key_fingerprint)
        elif confirmed != key_fingerprint:
            raise FairsealError(
                f"the key for dataset owner {label} differs from the one you confirmed; "
                "refusing to trust this file"
            )
        return public_key

    def _current_plaintext(self, table, identity, must_be_me=False):
        protected, metadata = self.client.download_dataset(table)
        columns = metadata.get("column_names")
        if not columns:
            raise FairsealError("server metadata is missing sensitive column names")
        signer = self._signer_key(metadata, identity, must_be_me)
        dataset_key = self._owner_dataset_key(
            table, identity, expected_version=metadata.get("key_version")
        )
        valid_until = metadata.get("valid_until")
        if not valid_until:
            raise FairsealError(
                "the server gave no expiry date for this file (older fairseal); "
                "the owner must upload it again"
            )
        # The signature covers table, version, column list and expiry date, so
        # server metadata that lies about any of them makes the check fail.
        context = dataset_context(table, metadata.get("key_version"), columns, valid_until)
        plaintext = decrypt_dataset(protected, dataset_key, signer, context)
        # The version is genuine now (signature checked). Refuse one older than a
        # version this computer already saw, so the server cannot fall back to an
        # old copy; this also stops the owner re-signing old data by mistake.
        key_version = int(metadata.get("key_version"))
        newest = self.store.seen_versions().get(table, 0)
        if key_version < newest:
            raise FairsealError(
                f"the server sent version {key_version} of this file, but this "
                f"computer already saw version {newest}; it is an old copy. "
                "Nothing was written"
            )
        self.store.remember_version(table, key_version)
        if not must_be_me:
            # The date is genuine now (signature checked). Readers refuse a file
            # past its date, so an old copy kept by the server stops working.
            # The owner's own re-signing commands may still start from it.
            check_not_expired(valid_until)
        frame = read_csv(plaintext, allow_row_tag=True)
        if PLAIN_HASH not in frame.columns:
            raise FairsealError(
                "this encrypted file has no signed plain-row fingerprints (older "
                "fairseal); the owner must upload it again"
            )
        missing = [column for column in columns if column not in frame.columns]
        expected = set(columns) | {ROW_TAG, PLAIN_HASH}
        if missing or ROW_TAG not in frame.columns or (columns and set(frame.columns) != expected):
            raise FairsealError("decrypted dataset does not match its server metadata")
        return frame, metadata

    def _rotation_wraps(self, table, dataset_key, identity, recipients=None):
        """Lock the new dataset key once for each approved person.

        The server says who is approved, but its word is never taken for whose
        lock is whose: a server taken over could list its own lock under a real
        name and receive a copy of the key. So my own copy is locked with my own
        public half from this computer, and everyone else's lock must match the
        fingerprint I confirmed with them during `fairseal grant`.
        """
        if recipients is None:
            recipients = self.client.current_wrap_recipients(table)
        own_fingerprint = fingerprint(identity.public_key)
        trusted = self.store.trusted_keys()
        wraps = []
        has_own = False
        for recipient in recipients:
            user_id = recipient.get("user_id")
            if not user_id:
                raise FairsealError("approved recipient has no user id")
            if recipient.get("kind") == "owner" or recipient.get("fingerprint") == own_fingerprint:
                if recipient.get("fingerprint") != own_fingerprint:
                    raise FairsealError(
                        "the server lists a different key for you than the one on this "
                        "computer; refusing to re-lock the dataset key"
                    )
                if has_own:
                    raise FairsealError("the server lists your key more than once")
                has_own = True
                public_key, key_fingerprint = bytes(identity.public_key), own_fingerprint
            else:
                public_key, key_fingerprint = _recipient_public_key(
                    recipient, require_fingerprint=True
                )
                confirmed = trusted.get(str(user_id))
                if confirmed is None:
                    raise FairsealError(
                        f"{recipient.get('email') or user_id} was never confirmed on this "
                        "computer; revoke them and run fairseal grant again"
                    )
                if confirmed != key_fingerprint:
                    raise FairsealError(
                        f"the key for {recipient.get('email') or user_id} differs from the "
                        "one you confirmed; refusing to re-lock the dataset key"
                    )
            wraps.append({
                "recipient": {"recipient_id": user_id},
                "wrapped_key": seal_dataset_key(dataset_key, public_key),
                "fingerprint": key_fingerprint,
            })
        if not has_own:
            raise FairsealError("the server did not list your own key for this dataset")
        return wraps

    def _rotate(self, table, metadata, plaintext, identity, valid_until, dataset_key=None):
        dataset_key = dataset_key or generate_dataset_key()
        previous = int(metadata["key_version"])
        context = dataset_context(
            table, previous + 1, metadata["column_names"], valid_until
        )
        protected = encrypt_dataset(csv_bytes(plaintext), dataset_key, identity, context)
        wraps = self._rotation_wraps(table, dataset_key, identity)
        result = self.client.rotate_dataset(
            table,
            previous,
            previous + 1,
            protected,
            wraps,
            column_names=metadata.get("column_names"),
            valid_until=valid_until,
        )
        self.store.remember_version(table, previous + 1)
        self._print_note(table, metadata, identity, previous + 1, valid_until)
        return result

    def _print_note(self, table, metadata, identity, key_version, valid_until):
        """Show the owner the signed version note to send to their researchers."""
        note = sign_version_note(
            identity, metadata.get("owner_id"), table, key_version, valid_until
        )
        self.output_fn(
            "Send this note to the researchers who use this dataset, outside "
            "FAIRDatabase (e-mail, chat). Each runs: fairseal note '<note>'. Their "
            f"fairseal then refuses versions older than {key_version}, even an old "
            "copy the server hands out:"
        )
        self.output_fn(note)
        return note

    def accept_note(self, text):
        """Researcher side: record the version a note from the owner announces.

        Works offline. The note's key must be the owner fingerprint confirmed on
        this computer (asked for the first time, as in fetch).
        """
        note = open_version_note(text)
        owner_id = note["owner_id"]
        key_fingerprint = fingerprint(note["owner_public_key"])
        confirmed = self.store.trusted_keys().get(owner_id)
        if confirmed is None:
            self.output_fn(f"dataset owner (user id): {owner_id}")
            self.output_fn(f"fingerprint: {key_fingerprint}")
            answer = self.input_fn(
                "Confirm this fingerprint with the dataset owner (not through "
                "FAIRDatabase)? [y/N] "
            )
            if answer.strip().lower() not in ("y", "yes"):
                raise FairsealError("owner fingerprint not confirmed; note not recorded")
            self.store.trust_key(owner_id, key_fingerprint)
        elif confirmed != key_fingerprint:
            raise FairsealError(
                "this note is signed by a different key than the dataset owner's "
                "you confirmed; not recorded"
            )
        table, version = note["table"], note["key_version"]
        newest = self.store.seen_versions().get(table, 0)
        self.store.remember_version(table, version)
        if newest > version:
            self.output_fn(
                f"{table}: this computer already knows version {newest}, newer than "
                f"this note's {version}; nothing changed"
            )
        else:
            self.output_fn(
                f"{table}: from now on versions older than {version} are refused "
                f"(this version is good until {note['valid_until']})"
            )
        return note

    def upload(
        self,
        source,
        dataset,
        sensitive_columns,
        key_password,
        quasi_identifiers=None,
        privacy=True,
        k_threshold=None,
        l_threshold=None,
        t_threshold=None,
        plain_output=None,
        upload_plain=True,
        physical_table=None,
        valid_until=None,
    ):
        validate_dataset_name(dataset)
        valid_until = check_until(valid_until)
        identity = self._identity(key_password)
        frame = read_csv(source, infer_dtypes=True)
        sensitive_columns = normalize_columns(sensitive_columns)
        if privacy:
            k_threshold, l_threshold, t_threshold = check_privacy_settings(
                k_threshold, l_threshold, t_threshold
            )
            if quasi_identifiers is None:
                candidates = [c for c in frame.columns if c not in sensitive_columns]
                quasi_identifiers = candidates[1:]
            else:
                quasi_identifiers = normalize_columns(quasi_identifiers, "quasi_identifiers")
            if quasi_identifiers:
                frame = apply_privacy(
                    frame,
                    quasi_identifiers,
                    sensitive_columns,
                    t_threshold=t_threshold,
                    k_threshold=k_threshold,
                    l_threshold=l_threshold,
                )
                if frame.empty:
                    raise FairsealError("privacy filtering removed every dataset row")
            else:
                raise FairsealError(
                    "quasi-identifiers are required for privacy checks; "
                    "supply --quasi or explicitly use --no-privacy"
                )
        plain, sensitive = split_dataset(frame, sensitive_columns)
        table = physical_table or dataset
        core_tables = [table]
        if upload_plain:
            if physical_table is not None:
                raise FairsealError("--table requires --no-upload-plain")
            if len(plain.columns) < 2:
                raise FairsealError(
                    "core upload needs at least one non-sensitive patient/data column"
                )
            payload = self.client.upload_core_csv(dataset + ".csv", csv_bytes(plain))
            if not isinstance(payload, dict):
                raise CoreIntegrationError("core upload returned an invalid response")
            core_tables = payload.get("tables")
            if not isinstance(core_tables, list) or not core_tables:
                raise CoreIntegrationError("core upload did not return exact table names")
            if any(not isinstance(item, str) or not item for item in core_tables):
                raise CoreIntegrationError("core upload returned invalid table names")
            table = core_tables[0]
        # Sign how the two parts pair up: each sensitive row carries a fingerprint
        # of its plain row, in the exact form the server stores it.
        core_plain = to_core_form(plain)
        sealed = seal_plain_rows(sensitive, core_plain)
        if upload_plain:
            # Catch a server that stored something else before anything is signed.
            check_plain_rows(self.client.download_core_tables(core_tables), sealed)
        # Encrypt only now: the signature names the server table, known after upload.
        dataset_key = generate_dataset_key()
        context = dataset_context(table, 1, sensitive_columns, valid_until)
        protected = encrypt_dataset(csv_bytes(sealed), dataset_key, identity, context)
        wrapped = seal_dataset_key(dataset_key, identity.public_key)
        result = self.client.upload_dataset(
            table, sensitive_columns, protected, wrapped, key_version=1,
            valid_until=valid_until,
        )
        self.store.save_dataset_mapping(dataset, table, core_tables)
        self.store.remember_version(table, 1)
        plain_path = self.store.save_plain(dataset, core_plain)
        if plain_output is not None:
            atomic_write(plain_output, csv_bytes(plain), private=True)
        self.output_fn(
            f"uploaded {len(sensitive)} encrypted rows to {table}; plain part: {plain_path}"
        )
        return result

    def prune(
        self, dataset, key_password, plain_path=None, core=False, physical_table=None,
        valid_until=None,
    ):
        valid_until = check_until(valid_until)
        resolved_table, core_tables = self.store.resolve_dataset(dataset)
        table = physical_table or resolved_table
        if physical_table:
            core_tables = [table]
        identity = self._identity(key_password)
        sensitive, metadata = self._current_plaintext(table, identity, must_be_me=True)
        plain = self._plain_part(
            dataset, table=table, plain_path=plain_path, core=core, core_tables=core_tables
        )
        # Prune is the owner's sign-off: keep only rows still in the plain part and
        # re-sign each one's pairing with the plain row as it is now.
        filtered = seal_plain_rows(prune_dataset(plain, sensitive), plain)
        result = self._rotate(table, metadata, filtered, identity, valid_until)
        self.output_fn(
            f"pruned to {len(filtered)} rows; key version {result.get('key_version')}; "
            f"good until {valid_until}"
        )
        return result

    def renew(self, dataset, key_password, valid_until=None, physical_table=None):
        """Stamp the same data with a new "good until" date.

        Re-encrypts with a new dataset key and version for the same people (each
        lock checked against the fingerprint confirmed with them). The previous
        version stops working for readers once its own date passes.
        """
        valid_until = check_until(valid_until)
        resolved_table, _ = self.store.resolve_dataset(dataset)
        table = physical_table or resolved_table
        identity = self._identity(key_password)
        plaintext, metadata = self._current_plaintext(table, identity, must_be_me=True)
        result = self._rotate(table, metadata, plaintext, identity, valid_until)
        self.output_fn(
            f"renewed: key version {result.get('key_version')}, good until {valid_until}"
        )
        return result

    def grant(self, dataset, email, key_password, assume_yes=False, physical_table=None):
        resolved_table, _ = self.store.resolve_dataset(dataset)
        table = physical_table or resolved_table
        identity = self._identity(key_password)
        metadata = self.client.get_dataset(table)
        dataset_key = self._owner_dataset_key(
            table, identity, expected_version=metadata.get("key_version")
        )
        recipient = self.client.recipient_for_email(table, email)
        if not recipient.get("has_dataset_grant"):
            raise FairsealError("recipient needs normal dataset read access first")
        if recipient.get("has_wrap"):
            raise FairsealError("recipient already has a sensitive wrap")
        public_key, key_fingerprint = _recipient_public_key(recipient)
        if not recipient.get("user_id"):
            raise FairsealError("recipient has no user id")
        self.output_fn(f"recipient: {recipient.get('email', email)}")
        self.output_fn(f"fingerprint: {key_fingerprint}")
        previous = self.store.trusted_keys().get(str(recipient["user_id"]))
        if previous is not None and previous != key_fingerprint:
            self.output_fn(
                "warning: this key differs from the one you confirmed for this person "
                f"before ({previous})"
            )
        if not assume_yes:
            answer = self.input_fn("Confirm this fingerprint with the recipient? [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                raise FairsealError("grant cancelled")
        wrapped = seal_dataset_key(dataset_key, public_key)
        result = self.client.add_wrap(
            table,
            {"recipient_id": recipient["user_id"]},
            wrapped,
            int(metadata["key_version"]),
            fingerprint=key_fingerprint,
        )
        # Remember the confirmed lock, so later re-locking can refuse a swapped one.
        self.store.trust_key(str(recipient["user_id"]), key_fingerprint)
        return result

    def revoke(
        self, dataset, email, key_password=None, rotate=False, physical_table=None,
        valid_until=None,
    ):
        if rotate:
            valid_until = check_until(valid_until)
        elif valid_until is not None:
            raise FairsealError("--until is only used with --rotate")
        resolved_table, _ = self.store.resolve_dataset(dataset)
        table = physical_table or resolved_table
        recipient = self.client.recipient_for_email(table, email)
        user_id = recipient.get("user_id")
        if not user_id:
            raise FairsealError("recipient has no user id")
        if not rotate:
            if recipient.get("has_wrap") is False:
                self.output_fn("sensitive access was already revoked; normal grant unchanged")
                return {"deleted": False}
            result = self.client.revoke_wrap(table, user_id)
            self.output_fn("sensitive access revoked; normal dataset grant unchanged")
            return result
        identity = self._identity(key_password)
        plaintext, metadata = self._current_plaintext(table, identity, must_be_me=True)
        if recipient.get("has_wrap") is not False:
            self.client.revoke_wrap(table, user_id)
        remaining = self.client.current_wrap_recipients(table)
        if any(item.get("user_id") == user_id for item in remaining):
            raise FairsealError("revoked recipient is still approved for rotation")
        dataset_key = generate_dataset_key()
        context = dataset_context(
            table, int(metadata["key_version"]) + 1, metadata["column_names"], valid_until
        )
        protected = encrypt_dataset(csv_bytes(plaintext), dataset_key, identity, context)
        wraps = self._rotation_wraps(table, dataset_key, identity, recipients=remaining)
        rotated = self.client.rotate_dataset(
            table,
            int(metadata["key_version"]),
            int(metadata["key_version"]) + 1,
            protected,
            wraps,
            column_names=metadata.get("column_names"),
            valid_until=valid_until,
        )
        self.store.remember_version(table, int(metadata["key_version"]) + 1)
        self._print_note(
            table, metadata, identity, int(metadata["key_version"]) + 1, valid_until
        )
        self.output_fn(
            f"rotated to key version {rotated.get('key_version')}; good until {valid_until}"
        )
        return rotated

    def fetch(self, dataset, key_password, output, plain_path=None, core=False, overwrite=False, physical_table=None):
        resolved_table, core_tables = self.store.resolve_dataset(dataset)
        table = physical_table or resolved_table
        if physical_table:
            core_tables = [table]
        identity = self._identity(key_password)
        sensitive, metadata = self._current_plaintext(table, identity)
        if not physical_table and core_tables == [table]:
            # No local record of this upload (I am a reader, not the uploader):
            # take the names of the tables it was split into from the server. The
            # server cannot cheat with this list: the owner signed every plain
            # column, so a part left out or slipped in fails check_plain_rows.
            core_tables = _server_tables(metadata, table)
        plain = self._plain_part(
            dataset, table=table, plain_path=plain_path, core=core, core_tables=core_tables
        )
        if len(plain) != len(sensitive):
            raise FairsealError(
                "plain and sensitive row sets differ; run fairseal prune before fetch"
            )
        # Refuse plain rows the owner did not sign for that row tag, so a server
        # cannot pair real sensitive values with the wrong patient.
        check_plain_rows(plain, sensitive)
        joined = join_dataset(plain, sensitive)
        if len(joined) != len(plain) or len(joined) != len(sensitive):
            raise FairsealError(
                "plain and sensitive row sets differ; run fairseal prune before fetch"
            )
        # Remove the tool's row tag, the signed fingerprints and the server's own
        # row number (rowid), so the file has the owner's columns only. A --plain
        # file may have no rowid, hence errors="ignore".
        joined = joined.drop(columns=[ROW_TAG, PLAIN_HASH, CORE_ROW_ID], errors="ignore")
        path = self.store.write_output(output, joined, overwrite=overwrite)
        self.output_fn(f"wrote {len(joined)} rows to {path}")
        return path
