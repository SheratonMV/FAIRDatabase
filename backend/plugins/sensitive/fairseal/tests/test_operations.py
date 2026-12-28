import base64
import datetime

import pandas as pd
import pytest

from plugins.sensitive.fairseal.crypto import (
    dataset_context,
    decrypt_dataset,
    encrypt_dataset,
    generate_dataset_key,
    seal_dataset_key,
    fingerprint,
    generate_identity,
    unwrap_dataset_key,
)
from plugins.sensitive.fairseal.dataset import read_csv, to_core_form
from plugins.sensitive.fairseal.errors import FairsealError
from plugins.sensitive.fairseal.operations import FairsealOperations
from plugins.sensitive.fairseal.storage import FairsealStore


# The owner's "good until" date for files made in these tests.
UNTIL = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()


class FakeClient:
    def __init__(self):
        self.owner = generate_identity()
        self.recipient = generate_identity()
        self.other = generate_identity()
        self.records = [
            self.record(self.owner, "owner@example.test", True, kind="owner"),
            self.record(self.recipient, "recipient@example.test", True),
            self.record(self.other, "other@example.test", True),
        ]
        self.core_plain = None

    def record(self, identity, email, has_wrap, kind="grantee"):
        return {
            "user_id": email,
            "kind": kind,
            "email": email,
            "public_key_base64": base64.b64encode(bytes(identity.public_key)).decode("ascii"),
            "fingerprint": fingerprint(identity.public_key),
            "algo": "ed25519",
            "has_dataset_grant": True,
            "has_wrap": has_wrap,
        }

    def register_public_key(self, public_key, key_fingerprint):
        return {"fingerprint": key_fingerprint}

    def upload_core_csv(self, filename, content):
        self.core_upload = content
        # Store it the way core does: text values, cleaned names, hashed patient
        # ID, plus core's own row number.
        stored = to_core_form(read_csv(content, allow_row_tag=True))
        stored.insert(0, "rowid", [str(i + 1) for i in range(len(stored))])
        self.core_plain = stored
        return {"status": "success", "tables": ["generated_p1", "generated_p2"]}

    def upload_dataset(
        self, table, columns, ciphertext, wrapped_key, key_version=1, valid_until=None,
    ):
        self.table = table
        self.blob = ciphertext
        self.wrap = wrapped_key
        self.metadata = {
            "owner_id": "owner@example.test",
            "owner_email": "owner@example.test",
            "table": table,
            "column_names": columns,
            "key_version": key_version,
            "valid_until": valid_until,
            "signed_url": "https://example.test/blob",
        }
        return self.metadata

    def get_my_wrap(self, table):
        return {
            "wrapped_key": base64.b64encode(self.wrap).decode("ascii"),
            "key_version": self.metadata["key_version"],
        }

    def get_public_key(self, user_id):
        return next(item for item in self.records if item["user_id"] == user_id)

    def download_dataset(self, table):
        return self.blob, self.metadata

    def current_wrap_recipients(self, table):
        return [item for item in self.records if item["has_wrap"]]

    def recipient_for_email(self, table, email):
        return next(item for item in self.records if item["email"] == email)

    def revoke_wrap(self, table, user_id):
        for item in self.records:
            if item["user_id"] == user_id:
                item["has_wrap"] = False
        return {"deleted": True}

    def rotate_dataset(
        self, table, previous, version, ciphertext, wraps, column_names=None, valid_until=None,
    ):
        self.blob = ciphertext
        self.rotated_wraps = wraps
        # Like the server: the owner's locked key is replaced by the new one.
        self.wrap = next(
            item["wrapped_key"] for item in wraps
            if item["recipient"]["recipient_id"] == "owner@example.test"
        )
        self.metadata = dict(self.metadata, key_version=version, valid_until=valid_until)
        return {"key_version": version}

    def download_core_tables(self, tables):
        self.requested_core_tables = tables
        return self.core_plain


def _setup(tmp_path):
    store = FairsealStore(tmp_path)
    client = FakeClient()
    operations = FairsealOperations(client, store, output_fn=lambda message: None)
    operations.init("key-password", login_password="login-password")
    # The server's owner entry is the key made by init on this computer.
    client.owner = store.load_identity("key-password")
    client.records[0] = client.record(client.owner, "owner@example.test", True, kind="owner")
    source = tmp_path / "input.csv"
    pd.DataFrame({
        "patient": ["p1", "p2"],
        "age": ["20", "30"],
        "diagnosis": ["a", "b"],
    }).to_csv(source, index=False)
    return store, client, operations, source


def test_revoke_rotate_excludes_revoked_recipient(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    operations.revoke(
        "demo", "recipient@example.test", key_password="key-password", rotate=True, valid_until=UNTIL
    )
    recipients = {
        item["recipient"]["recipient_id"] for item in client.rotated_wraps
    }
    assert recipients == {"owner@example.test", "other@example.test"}
    owner_wrap = next(
        item for item in client.rotated_wraps
        if item["recipient"]["recipient_id"] == "owner@example.test"
    )
    key = unwrap_dataset_key(owner_wrap["wrapped_key"], client.owner)
    context = dataset_context(client.table, 2, ["diagnosis"], UNTIL)
    plaintext = decrypt_dataset(client.blob, key, client.owner.public_key, context).decode("utf-8")
    assert "a" in plaintext and "b" in plaintext


def test_old_dataset_key_cannot_open_the_rotated_file(tmp_path):
    """A removed researcher may have kept the dataset key from before. After
    `revoke --rotate` the file is locked with a new random key, so the kept one
    must not open it, even if the researcher gets the new file some other way."""
    store, client, operations, source = _setup(tmp_path)
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    # Everyone with access holds the same dataset key; the owner's copy stands in
    # for the one the researcher kept.
    kept_key = unwrap_dataset_key(client.wrap, client.owner)
    operations.revoke(
        "demo", "recipient@example.test", key_password="key-password", rotate=True, valid_until=UNTIL
    )
    new_key = unwrap_dataset_key(client.wrap, client.owner)
    assert bytes(new_key) != bytes(kept_key)
    context = dataset_context(client.table, 2, ["diagnosis"], UNTIL)
    with pytest.raises(FairsealError, match="could not be decrypted"):
        decrypt_dataset(client.blob, kept_key, client.owner.public_key, context)
    # The new key does open it, so the refusal above is about the key alone.
    assert b"diagnosis" in decrypt_dataset(client.blob, new_key, client.owner.public_key, context)


def _swap_key(client, email, kind="grantee"):
    """Make the fake server list a lock it controls under a real person's name."""
    attacker = generate_identity()
    index = next(i for i, item in enumerate(client.records) if item["email"] == email)
    client.records[index] = client.record(attacker, email, True, kind=kind)
    return attacker


def test_revoke_rotate_refuses_swapped_recipient_key(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    _swap_key(client, "other@example.test")
    with pytest.raises(FairsealError, match="differs from the one you confirmed"):
        operations.revoke(
            "demo", "recipient@example.test", key_password="key-password", rotate=True, valid_until=UNTIL
        )
    assert not hasattr(client, "rotated_wraps")


def test_revoke_rotate_refuses_unconfirmed_recipient(tmp_path):
    _, client, operations, source = _setup(tmp_path)
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    with pytest.raises(FairsealError, match="never confirmed"):
        operations.revoke(
            "demo", "recipient@example.test", key_password="key-password", rotate=True, valid_until=UNTIL
        )
    assert not hasattr(client, "rotated_wraps")


def test_rotate_refuses_swapped_owner_key(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    _swap_key(client, "owner@example.test", kind="owner")
    with pytest.raises(FairsealError, match="different key for you"):
        operations.revoke(
            "demo", "recipient@example.test", key_password="key-password", rotate=True, valid_until=UNTIL
        )
    assert not hasattr(client, "rotated_wraps")


def test_grant_remembers_confirmed_fingerprint(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    client.records[1]["has_wrap"] = False
    client.get_dataset = lambda table: client.metadata
    client.add_wrap = lambda *args, **kwargs: {"ok": True}
    operations.grant(
        "demo", "recipient@example.test", "key-password", assume_yes=True
    )
    assert store.trusted_keys() == {
        "recipient@example.test": fingerprint(client.recipient.public_key)
    }


def test_core_upload_mapping_and_raw_fetch(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    operations.upload(
        source,
        "logical",
        ["diagnosis"],
        "key-password",
        privacy=False,
        upload_plain=True,
        valid_until=UNTIL,
    )
    assert client.table == "generated_p1"
    assert b"diagnosis" not in client.core_upload
    assert store.resolve_dataset("logical") == (
        "generated_p1", ["generated_p1", "generated_p2"]
    )
    client.core_plain = store.load_plain("logical")
    output = tmp_path / "fetched.csv"
    operations.fetch("logical", "key-password", output, core=True)
    assert client.requested_core_tables == ["generated_p1", "generated_p2"]
    assert pd.read_csv(output)["diagnosis"].tolist() == ["a", "b"]


def test_upload_defaults_to_core_plain_upload(tmp_path):
    _, client, operations, source = _setup(tmp_path)
    operations.upload(source, "logical", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    assert client.table == "generated_p1"
    assert client.core_upload


def test_upload_can_use_existing_physical_table(tmp_path):
    _, client, operations, source = _setup(tmp_path)
    operations.upload(
        source, "logical", ["diagnosis"], "key-password",
        privacy=False, upload_plain=False, physical_table="physical_p1",
        valid_until=UNTIL,
    )
    assert client.table == "physical_p1"
    assert not hasattr(client, "core_upload")


def test_fetch_rejects_mismatched_plain_and_sensitive_rows(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    operations.upload(source, "logical", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    client.core_plain = store.load_plain("logical").iloc[[0]]
    with pytest.raises(FairsealError, match="row sets differ"):
        operations.fetch("logical", "key-password", tmp_path / "out.csv", core=True)


def test_upload_privacy_fails_closed_without_quasi_identifiers(tmp_path):
    _, client, operations, _ = _setup(tmp_path)
    source = tmp_path / "limited.csv"
    pd.DataFrame({"patient": ["p1"], "diagnosis": ["a"]}).to_csv(source, index=False)
    with pytest.raises(FairsealError, match="quasi-identifiers are required"):
        operations.upload(source, "logical", ["diagnosis"], "key-password", k_threshold=5, l_threshold=0.0, t_threshold=0.5, valid_until=UNTIL)
    assert not hasattr(client, "core_upload")


def test_upload_refuses_without_k(tmp_path):
    _, client, operations, source = _setup(tmp_path)
    with pytest.raises(FairsealError, match="choose --k"):
        operations.upload(
            source, "demo", ["diagnosis"], "key-password", quasi_identifiers=["age"],
            valid_until=UNTIL,
        )
    with pytest.raises(FairsealError, match="at least 2"):
        operations.upload(
            source, "demo", ["diagnosis"], "key-password",
            quasi_identifiers=["age"], k_threshold=1, valid_until=UNTIL,
        )
    assert not hasattr(client, "blob")


@pytest.mark.parametrize("settings, message", [
    ({"k_threshold": 5, "t_threshold": 0.5}, "choose --l"),
    ({"k_threshold": 5, "l_threshold": 0.2}, "choose --t"),
    ({"k_threshold": 5, "l_threshold": 1.0, "t_threshold": 0.5}, "--l must be"),
    ({"k_threshold": 5, "l_threshold": -0.1, "t_threshold": 0.5}, "--l must be"),
    ({"k_threshold": 5, "l_threshold": 0.2, "t_threshold": 1.0}, "--t must be"),
    ({"k_threshold": 5, "l_threshold": 0.2, "t_threshold": float("nan")}, "--t must be"),
])
def test_upload_refuses_missing_or_meaningless_l_and_t(tmp_path, settings, message):
    _, client, operations, source = _setup(tmp_path)
    with pytest.raises(FairsealError, match=message):
        operations.upload(
            source, "demo", ["diagnosis"], "key-password",
            quasi_identifiers=["age"], valid_until=UNTIL, **settings,
        )
    assert not hasattr(client, "blob")


def test_k_keeps_crowds_of_exactly_k_rows():
    from plugins.sensitive.fairseal.dataset import apply_privacy

    # Two people aged 20 (a crowd of 2), one aged 30 (a crowd of 1).
    frame = pd.DataFrame({
        "age": [20, 20, 30],
        "diagnosis": ["a", "b", "a"],
    })
    kept = apply_privacy(frame, ["age"], ["diagnosis"], 1.0, 2, 0.0)
    assert list(kept["age"]) == [20, 20]


def _forge(client, plain, signer):
    """What a server operator can build: row tags come from the plain table, and
    the reader's public half is public."""
    fake = pd.DataFrame({"_fairseal_row": plain["_fairseal_row"], "diagnosis": ["FAKE"] * len(plain)})
    key = generate_dataset_key()
    context = dataset_context(
        client.table, client.metadata["key_version"], ["diagnosis"], UNTIL
    )
    client.blob = encrypt_dataset(fake.to_csv(index=False).encode(), key, signer, context)
    return key


def test_owner_fetch_refuses_file_forged_by_server(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    plain = store.load_plain("demo")
    client.core_plain = plain
    key = _forge(client, plain, generate_identity())
    client.wrap = seal_dataset_key(key, client.owner.public_key)
    with pytest.raises(FairsealError, match="not signed by the dataset owner"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv")
    assert not (tmp_path / "out.csv").exists()


def _recipient_ops(tmp_path, client, answers):
    store = FairsealStore(tmp_path / "recipient")
    operations = FairsealOperations(
        client, store, input_fn=lambda prompt: answers.pop(0), output_fn=lambda m: None
    )
    protected = __import__(
        "plugins.sensitive.fairseal.crypto", fromlist=["protect_private_key"]
    ).protect_private_key(client.recipient, "recipient-password")
    store.save_identity(protected)
    store.save_dataset_mapping("demo", "generated_p1", ["generated_p1", "generated_p2"])
    return store, operations


def test_recipient_confirms_owner_once_then_refuses_forgery(tmp_path):
    owner_store, client, owner_ops, source = _setup(tmp_path)
    owner_ops.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    plain = owner_store.load_plain("demo")
    client.core_plain = plain
    # The genuine dataset key, locked for the recipient (as fairseal grant does).
    owner_key = unwrap_dataset_key(client.wrap, client.owner)
    client.wrap = seal_dataset_key(owner_key, client.recipient.public_key)

    store, operations = _recipient_ops(tmp_path, client, ["y"])
    operations.fetch("demo", "recipient-password", tmp_path / "out.csv")
    assert "FAKE" not in (tmp_path / "out.csv").read_text()
    assert store.trusted_keys()["owner@example.test"] == fingerprint(client.owner.public_key)

    # The server now hands out a made-up file, signed by a key it controls and
    # listed as the owner's: the confirmed fingerprint no longer matches.
    attacker = _swap_key(client, "owner@example.test", kind="owner")
    key = _forge(client, plain, attacker)
    client.wrap = seal_dataset_key(key, client.recipient.public_key)
    with pytest.raises(FairsealError, match="differs from the one you confirmed"):
        operations.fetch("demo", "recipient-password", tmp_path / "out2.csv")
    assert not (tmp_path / "out2.csv").exists()


def test_recipient_who_does_not_confirm_owner_gets_nothing(tmp_path):
    owner_store, client, owner_ops, source = _setup(tmp_path)
    owner_ops.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    client.core_plain = owner_store.load_plain("demo")
    owner_key = unwrap_dataset_key(client.wrap, client.owner)
    client.wrap = seal_dataset_key(owner_key, client.recipient.public_key)
    store, operations = _recipient_ops(tmp_path, client, ["n"])
    with pytest.raises(FairsealError, match="not confirmed"):
        operations.fetch("demo", "recipient-password", tmp_path / "out.csv")
    assert store.trusted_keys() == {}


def _owner_with_upload(tmp_path):
    store, client, operations, source = _setup(tmp_path)
    operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    return store, client, operations


def test_fetch_works_on_untouched_server_copy(tmp_path):
    _, client, operations = _owner_with_upload(tmp_path)
    out = tmp_path / "out.csv"
    operations.fetch("demo", "key-password", out, core=True)
    fetched = pd.read_csv(out, dtype=str)
    assert sorted(fetched["diagnosis"]) == ["a", "b"]
    assert "_fairseal_plain_sha256" not in fetched.columns


def test_fetch_refuses_row_tags_swapped_between_patients(tmp_path):
    _, client, operations = _owner_with_upload(tmp_path)
    tags = list(client.core_plain["_fairseal_row"])
    client.core_plain["_fairseal_row"] = tags[::-1]
    with pytest.raises(FairsealError, match="2 of 2 plain rows differ"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)
    assert not (tmp_path / "out.csv").exists()


def test_fetch_refuses_edited_plain_value(tmp_path):
    _, client, operations = _owner_with_upload(tmp_path)
    client.core_plain.loc[0, "age"] = "99"
    with pytest.raises(FairsealError, match="1 of 2 plain rows differ"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)


def test_fetch_refuses_dropped_plain_column(tmp_path):
    _, client, operations = _owner_with_upload(tmp_path)
    client.core_plain = client.core_plain.drop(columns=["age"])
    with pytest.raises(FairsealError, match="plain rows differ"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)


def test_upload_refuses_when_server_stores_something_else(tmp_path):
    _, client, operations, source = _setup(tmp_path)
    original = client.upload_core_csv

    def tampering_upload(filename, content):
        payload = original(filename, content)
        client.core_plain.loc[0, "age"] = "99"
        return payload

    client.upload_core_csv = tampering_upload
    with pytest.raises(FairsealError, match="plain rows differ"):
        operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False, valid_until=UNTIL)
    assert not hasattr(client, "blob")


def test_prune_re_signs_owner_reviewed_plain_part(tmp_path):
    store, client, operations = _owner_with_upload(tmp_path)
    # The owner reviews a new plain part: one row removed, one value generalized.
    reviewed = client.core_plain.iloc[[0]].copy()
    reviewed.loc[reviewed.index[0], "age"] = "20-29"
    client.core_plain = reviewed
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    store.trust_key("recipient@example.test", fingerprint(client.recipient.public_key))
    with pytest.raises(FairsealError, match="plain rows differ|row sets differ"):
        operations.fetch("demo", "key-password", tmp_path / "before.csv", core=True)
    operations.prune("demo", "key-password", core=True, valid_until=UNTIL)
    operations.fetch("demo", "key-password", tmp_path / "after.csv", core=True)
    fetched = pd.read_csv(tmp_path / "after.csv", dtype=str)
    assert list(fetched["age"]) == ["20-29"]


# --- the owner's "good until" date (fairseal/expiry.py) ----------------------

def _move_clock(monkeypatch, days):
    """Pretend today is `days` from now (UTC), as the tool sees it."""
    later = datetime.datetime.now(datetime.timezone.utc).date() + datetime.timedelta(days=days)
    monkeypatch.setattr("plugins.sensitive.fairseal.expiry._today", lambda: later)


def test_upload_refuses_without_a_date_or_with_a_past_date(tmp_path):
    _, client, operations, source = _setup(tmp_path)
    with pytest.raises(FairsealError, match="choose --until"):
        operations.upload(source, "demo", ["diagnosis"], "key-password", privacy=False)
    with pytest.raises(FairsealError, match="already in the past"):
        operations.upload(
            source, "demo", ["diagnosis"], "key-password", privacy=False,
            valid_until="2020-01-01",
        )
    with pytest.raises(FairsealError, match="YYYY-MM-DD"):
        operations.upload(
            source, "demo", ["diagnosis"], "key-password", privacy=False,
            valid_until="31/01/2027",
        )
    assert not hasattr(client, "blob")


def test_prune_renew_and_rotate_each_need_their_own_date(tmp_path):
    _, _, operations = _owner_with_upload(tmp_path)
    with pytest.raises(FairsealError, match="choose --until"):
        operations.prune("demo", "key-password", core=True)
    with pytest.raises(FairsealError, match="choose --until"):
        operations.renew("demo", "key-password")
    with pytest.raises(FairsealError, match="choose --until"):
        operations.revoke("demo", "recipient@example.test", key_password="key-password",
                          rotate=True)
    with pytest.raises(FairsealError, match="only used with --rotate"):
        operations.revoke("demo", "recipient@example.test", valid_until=UNTIL)


def test_fetch_works_on_the_last_day_and_refuses_the_day_after(tmp_path, monkeypatch):
    _, client, operations = _owner_with_upload(tmp_path)
    _move_clock(monkeypatch, 30)  # UNTIL is 30 days from now: last valid day
    operations.fetch("demo", "key-password", tmp_path / "last-day.csv", core=True)
    _move_clock(monkeypatch, 31)
    with pytest.raises(FairsealError, match=f"expired on {UNTIL}"):
        operations.fetch("demo", "key-password", tmp_path / "late.csv", core=True)
    assert not (tmp_path / "late.csv").exists()


def test_renew_makes_an_expired_file_readable_again(tmp_path, monkeypatch):
    store, client, operations = _owner_with_upload(tmp_path)
    store.trust_key("recipient@example.test", fingerprint(client.recipient.public_key))
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    _move_clock(monkeypatch, 31)
    with pytest.raises(FairsealError, match="expired"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)
    later = (datetime.date.today() + datetime.timedelta(days=90)).isoformat()
    operations.renew("demo", "key-password", valid_until=later)
    assert client.metadata["valid_until"] == later
    assert client.metadata["key_version"] == 2
    # Same people, each lock matching the fingerprint confirmed earlier.
    assert {w["recipient"]["recipient_id"] for w in client.rotated_wraps} == {
        "owner@example.test", "recipient@example.test", "other@example.test"
    }
    operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)
    assert sorted(pd.read_csv(tmp_path / "out.csv")["diagnosis"]) == ["a", "b"]


def test_server_cannot_move_the_date(tmp_path, monkeypatch):
    """The server serves an expired file but claims a later date: the date is part
    of what the owner signed, so the signature check fails."""
    _, client, operations = _owner_with_upload(tmp_path)
    _move_clock(monkeypatch, 31)
    client.metadata["valid_until"] = "2099-12-31"
    with pytest.raises(FairsealError, match="not signed by the dataset owner"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)


def _renew_then_replay_v1(tmp_path, client, operations, store):
    """Owner renews to version 2; returns a function that makes the hostile
    server serve version 1 (file, locked key, date) again."""
    store.trust_key("recipient@example.test", fingerprint(client.recipient.public_key))
    store.trust_key("other@example.test", fingerprint(client.other.public_key))
    old = (client.blob, client.wrap, dict(client.metadata))
    operations.renew(
        "demo", "key-password",
        valid_until=(datetime.date.today() + datetime.timedelta(days=90)).isoformat(),
    )

    def replay():
        client.blob, client.wrap, client.metadata = old[0], old[1], dict(old[2])
    return replay


def test_computer_that_saw_a_newer_version_refuses_the_old_one_at_once(tmp_path):
    """Before the old copy's date: refused anyway, because this computer already
    saw version 2 (here the owner's own, which made it)."""
    store, client, operations = _owner_with_upload(tmp_path)
    replay = _renew_then_replay_v1(tmp_path, client, operations, store)
    assert store.seen_versions() == {"generated_p1": 2}
    replay()
    with pytest.raises(FairsealError, match="already saw version 2"):
        operations.fetch("demo", "key-password", tmp_path / "out.csv", core=True)
    # The owner cannot be tricked into re-signing the old data either.
    with pytest.raises(FairsealError, match="already saw version 2"):
        operations.renew("demo", "key-password", valid_until=UNTIL)


def test_reader_who_never_saw_the_new_version_is_protected_by_the_date(
    tmp_path, monkeypatch
):
    """A reader whose computer only ever saw version 1: the old copy still opens
    until version 1's own date, then is refused."""
    owner_store, client, owner_ops = _owner_with_upload(tmp_path)
    client.core_plain = owner_store.load_plain("demo")
    replay = _renew_then_replay_v1(tmp_path, client, owner_ops, owner_store)
    replay()
    owner_key = unwrap_dataset_key(client.wrap, client.owner)
    client.wrap = seal_dataset_key(owner_key, client.recipient.public_key)
    store, operations = _recipient_ops(tmp_path, client, ["y"])
    operations.fetch("demo", "recipient-password", tmp_path / "early.csv")
    assert store.seen_versions() == {"generated_p1": 1}
    _move_clock(monkeypatch, 31)
    with pytest.raises(FairsealError, match="expired"):
        operations.fetch("demo", "recipient-password", tmp_path / "late.csv")
    assert not (tmp_path / "late.csv").exists()


# --- the owner's signed version note ---------------------------------------------

def _renew_and_get_note(tmp_path):
    owner_store, client, owner_ops = _owner_with_upload(tmp_path)
    client.core_plain = owner_store.load_plain("demo")
    old_wrap = unwrap_dataset_key(client.wrap, client.owner)
    v1 = (client.blob, seal_dataset_key(old_wrap, client.recipient.public_key),
          dict(client.metadata))
    printed = []
    owner_ops.output_fn = printed.append
    _renew_then_replay_v1(tmp_path, client, owner_ops, owner_store)
    note = next(line for line in printed if line.startswith("fairseal-note-v1:"))
    return client, note, v1


def test_reader_with_the_note_refuses_the_old_copy_before_its_date(tmp_path):
    client, note, v1 = _renew_and_get_note(tmp_path)
    store, operations = _recipient_ops(tmp_path, client, ["y"])
    operations.accept_note(note)  # first time: confirms the owner's fingerprint
    assert store.seen_versions() == {"generated_p1": 2}
    assert store.trusted_keys()["owner@example.test"] == fingerprint(client.owner.public_key)
    client.blob, client.wrap, client.metadata = v1  # hostile server: version 1
    with pytest.raises(FairsealError, match="already saw version 2"):
        operations.fetch("demo", "recipient-password", tmp_path / "out.csv")
    assert not (tmp_path / "out.csv").exists()


def test_note_survives_line_wrapping(tmp_path):
    client, note, _ = _renew_and_get_note(tmp_path)
    store, operations = _recipient_ops(tmp_path, client, ["y"])
    wrapped = "\n".join(note[i:i + 40] for i in range(0, len(note), 40))
    operations.accept_note("  " + wrapped + "\n")
    assert store.seen_versions() == {"generated_p1": 2}


def test_changed_note_is_refused(tmp_path):
    import base64 as b64
    import json as js
    client, note, _ = _renew_and_get_note(tmp_path)
    _, operations = _recipient_ops(tmp_path, client, ["y"])
    body, signature = note[len("fairseal-note-v1:"):].split(".")
    fields = js.loads(b64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    fields["key_version"] = 99
    forged_body = b64.urlsafe_b64encode(
        js.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    with pytest.raises(FairsealError, match="signature is wrong"):
        operations.accept_note("fairseal-note-v1:" + forged_body + "." + signature)


def test_note_signed_by_someone_else_is_refused(tmp_path):
    """The server (or anyone) signs a note with its own key under the owner's id."""
    from plugins.sensitive.fairseal.crypto import sign_version_note
    client, note, _ = _renew_and_get_note(tmp_path)
    store, operations = _recipient_ops(tmp_path, client, ["y"])
    operations.accept_note(note)
    fake = sign_version_note(generate_identity(), "owner@example.test", "generated_p1", 9, UNTIL)
    with pytest.raises(FairsealError, match="different key"):
        operations.accept_note(fake)
    assert store.seen_versions() == {"generated_p1": 2}


def test_note_from_an_unconfirmed_owner_is_not_recorded(tmp_path):
    client, note, _ = _renew_and_get_note(tmp_path)
    store, operations = _recipient_ops(tmp_path, client, ["n"])
    with pytest.raises(FairsealError, match="not confirmed"):
        operations.accept_note(note)
    assert store.seen_versions() == {} and store.trusted_keys() == {}


def test_older_note_does_not_lower_the_recorded_version(tmp_path):
    client, note, _ = _renew_and_get_note(tmp_path)
    store, operations = _recipient_ops(tmp_path, client, ["y"])
    store.remember_version("generated_p1", 5)
    operations.accept_note(note)
    assert store.seen_versions() == {"generated_p1": 5}
