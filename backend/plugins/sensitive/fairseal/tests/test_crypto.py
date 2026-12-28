import pytest

from plugins.sensitive.fairseal.crypto import (
    OLD_IDENTITY_MAGIC,
    dataset_context,
    decrypt_dataset,
    encrypt_dataset,
    fingerprint,
    generate_dataset_key,
    generate_identity,
    protect_private_key,
    seal_dataset_key,
    unprotect_private_key,
    unwrap_dataset_key,
)


def test_private_key_password_round_trip_and_wrong_password():
    identity = generate_identity()
    protected = protect_private_key(identity, "correct horse")
    opened = unprotect_private_key(protected, "correct horse")
    assert bytes(opened) == bytes(identity)
    assert fingerprint(opened.public_key) == fingerprint(identity.public_key)
    with pytest.raises(ValueError):
        unprotect_private_key(protected, "wrong password")


def test_sealed_dataset_key_is_only_openable_by_recipient():
    recipient = generate_identity()
    other = generate_identity()
    dataset_key = generate_dataset_key()
    wrapped = seal_dataset_key(dataset_key, recipient.public_key)
    assert unwrap_dataset_key(wrapped, recipient) == dataset_key
    with pytest.raises(ValueError):
        unwrap_dataset_key(wrapped, other)


def test_dataset_encryption_authenticates_ciphertext_and_key():
    owner = generate_identity()
    key = generate_dataset_key()
    context = dataset_context("example_p1", 1, ["diagnosis"], "2027-01-31")
    protected = encrypt_dataset(b"sensitive csv\n", key, owner, context)
    assert decrypt_dataset(protected, key, owner.public_key, context) == b"sensitive csv\n"
    tampered = bytearray(protected)
    tampered[-1] ^= 1
    with pytest.raises(ValueError):
        decrypt_dataset(bytes(tampered), key, owner.public_key, context)
    with pytest.raises(ValueError):
        decrypt_dataset(protected, generate_dataset_key(), owner.public_key, context)


def test_file_made_by_someone_else_is_refused():
    """The server can make a valid encrypted file, but cannot sign as the owner."""
    owner = generate_identity()
    server = generate_identity()
    key = generate_dataset_key()
    context = dataset_context("example_p1", 1, ["diagnosis"], "2027-01-31")
    forged = encrypt_dataset(b"FAKE\n", key, server, context)
    with pytest.raises(ValueError, match="not signed by the dataset owner"):
        decrypt_dataset(forged, key, owner.public_key, context)


@pytest.mark.parametrize("other_context", [
    ("other_table", 1, ["diagnosis"], "2027-01-31"),
    ("example_p1", 2, ["diagnosis"], "2027-01-31"),
    ("example_p1", 1, ["age"], "2027-01-31"),
    ("example_p1", 1, ["diagnosis"], "2099-12-31"),
])
def test_genuine_file_under_wrong_name_version_columns_or_date_is_refused(other_context):
    owner = generate_identity()
    key = generate_dataset_key()
    protected = encrypt_dataset(
        b"x\n", key, owner, dataset_context("example_p1", 1, ["diagnosis"], "2027-01-31")
    )
    with pytest.raises(ValueError, match="not signed by the dataset owner"):
        decrypt_dataset(protected, key, owner.public_key, dataset_context(*other_context))


def test_old_unsigning_key_file_asks_for_reset():
    with pytest.raises(ValueError, match="init --reset"):
        unprotect_private_key(OLD_IDENTITY_MAGIC + b"\0" * 100, "password")


def test_password_protection_uses_fresh_salt_and_validates_format():
    identity = generate_identity()
    first = protect_private_key(identity, "password")
    second = protect_private_key(identity, "password")
    assert first != second
    with pytest.raises(ValueError):
        unprotect_private_key(b"not a key", "password")
