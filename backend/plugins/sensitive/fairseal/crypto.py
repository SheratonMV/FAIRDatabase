import base64
import binascii
import hashlib
import json

from nacl import bindings, exceptions, utils
from nacl.pwhash.argon2id import kdf
from nacl.public import PrivateKey, PublicKey, SealedBox
from nacl.signing import SigningKey, VerifyKey

from .errors import FairsealError


# One key pair per person does two jobs. Its signing half lets an uploader sign the
# encrypted file, so readers can tell a genuine file from one the server made up
# (Ed25519). The same pair, converted, receives locked dataset keys (X25519 sealed
# box). The public half registered on the server and the fingerprint are those of
# the signing key, so one fingerprint check covers both jobs.
ALGORITHM = "ed25519"
FINGERPRINT_PREFIX = "fairseal-v1:"
KEY_BYTES = 32
SALT_BYTES = bindings.crypto_pwhash_SALTBYTES
NONCE_BYTES = bindings.crypto_aead_xchacha20poly1305_ietf_NPUBBYTES
MAC_BYTES = bindings.crypto_aead_xchacha20poly1305_ietf_ABYTES
SIGNATURE_BYTES = 64
HASH_BYTES = 32
OLD_IDENTITY_MAGIC = b"FSKEY1"
IDENTITY_MAGIC = b"FSKEY2"
OLD_DATASET_MAGIC = b"FSDS1"
# FSDS2 files were signed without a "good until" date (see expiry.py).
UNDATED_DATASET_MAGIC = b"FSDS2"
DATASET_MAGIC = b"FSDS3"
IDENTITY_AAD = b"fairseal-private-key-v2"
DATASET_AAD = b"fairseal-dataset-v3"


class Identity:
    """My key pair: signs files I upload and opens dataset keys locked for me."""

    def __init__(self, signing_key):
        self.signing_key = signing_key

    @classmethod
    def generate(cls):
        return cls(SigningKey.generate())

    @property
    def public_key(self):
        return self.signing_key.verify_key

    @property
    def private_key(self):
        return self.signing_key.to_curve25519_private_key()

    def __bytes__(self):
        return bytes(self.signing_key)


def _private_key(value):
    if isinstance(value, Identity):
        return value.private_key
    if isinstance(value, PrivateKey):
        return value
    raise FairsealError("an identity is required to open a dataset key")


def _verify_key(value):
    if isinstance(value, VerifyKey):
        return value
    value = bytes(value)
    if len(value) != KEY_BYTES:
        raise FairsealError("public key must be 32 bytes")
    return VerifyKey(value)


def _sealing_key(value):
    """Turn a registered public half into the lock used to seal dataset keys."""
    if isinstance(value, PublicKey):
        return value
    try:
        return _verify_key(value).to_curve25519_public_key()
    except (exceptions.CryptoError, ValueError, TypeError) as exc:
        raise FairsealError("public key is not a valid fairseal key") from exc


def _password_bytes(password):
    if not isinstance(password, str) or not password:
        raise FairsealError("password must not be empty")
    return password.encode("utf-8")


def _derive_key(password, salt):
    return kdf(
        KEY_BYTES,
        _password_bytes(password),
        salt,
        opslimit=bindings.crypto_pwhash_argon2id_OPSLIMIT_INTERACTIVE,
        memlimit=bindings.crypto_pwhash_argon2id_MEMLIMIT_INTERACTIVE,
    )


def generate_identity():
    return Identity.generate()


def fingerprint(public_key):
    return FINGERPRINT_PREFIX + hashlib.sha256(bytes(_verify_key(public_key))).hexdigest()


def protect_private_key(identity, password, salt=None):
    if not isinstance(identity, Identity):
        raise FairsealError("an identity is required")
    salt = utils.random(SALT_BYTES) if salt is None else bytes(salt)
    if len(salt) != SALT_BYTES:
        raise FairsealError("invalid Argon2id salt length")
    key = _derive_key(password, salt)
    nonce = utils.random(NONCE_BYTES)
    encrypted = bindings.crypto_aead_xchacha20poly1305_ietf_encrypt(
        bytes(identity), IDENTITY_AAD, nonce, key
    )
    return IDENTITY_MAGIC + salt + nonce + encrypted


def unprotect_private_key(protected, password):
    protected = bytes(protected)
    if protected.startswith(OLD_IDENTITY_MAGIC):
        raise FairsealError(
            "this key file is from an older fairseal that could not sign uploads; "
            "run fairseal init --reset"
        )
    header_bytes = len(IDENTITY_MAGIC) + SALT_BYTES + NONCE_BYTES
    if len(protected) < header_bytes + MAC_BYTES + KEY_BYTES:
        raise FairsealError("invalid protected private key")
    if not protected.startswith(IDENTITY_MAGIC):
        raise FairsealError("unsupported private key format")
    salt_start = len(IDENTITY_MAGIC)
    nonce_start = salt_start + SALT_BYTES
    salt = protected[salt_start:nonce_start]
    nonce = protected[nonce_start:header_bytes]
    encrypted = protected[header_bytes:]
    try:
        key = _derive_key(password, salt)
        seed = bindings.crypto_aead_xchacha20poly1305_ietf_decrypt(
            encrypted, IDENTITY_AAD, nonce, key
        )
        if len(seed) != KEY_BYTES:
            raise FairsealError("invalid private key length")
        return Identity(SigningKey(seed))
    except (exceptions.CryptoError, ValueError) as exc:
        raise FairsealError("invalid key password or damaged key file") from exc


def generate_dataset_key():
    return utils.random(KEY_BYTES)


def seal_dataset_key(dataset_key, recipient_public_key):
    dataset_key = bytes(dataset_key)
    if len(dataset_key) != KEY_BYTES:
        raise FairsealError("dataset key must be 32 bytes")
    return SealedBox(_sealing_key(recipient_public_key)).encrypt(dataset_key)


def unwrap_dataset_key(wrapped_key, identity):
    try:
        dataset_key = SealedBox(_private_key(identity)).decrypt(bytes(wrapped_key))
    except exceptions.CryptoError as exc:
        raise FairsealError("wrapped dataset key could not be opened") from exc
    if len(dataset_key) != KEY_BYTES:
        raise FairsealError("wrapped dataset key has an invalid length")
    return dataset_key


def dataset_context(table, key_version, column_names, valid_until):
    """What the signature vouches for besides the bytes: which dataset, which
    version, which columns, and the last day it may be opened. Stops the server
    from passing off a genuine file under another dataset's name, version or
    column list, or from moving its expiry date."""
    if not isinstance(table, str) or not table:
        raise FairsealError("dataset table name is missing")
    if not isinstance(valid_until, str) or len(valid_until) != 10:
        raise FairsealError("the file's expiry date is missing")
    payload = {
        "table": table,
        "key_version": int(key_version),
        "column_names": [str(column) for column in column_names],
        "valid_until": valid_until,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).digest()


def encrypt_dataset(plaintext, dataset_key, identity, context):
    """Encrypt the sensitive part, then sign it as its uploader."""
    dataset_key = bytes(dataset_key)
    if len(dataset_key) != KEY_BYTES:
        raise FairsealError("dataset key must be 32 bytes")
    if not isinstance(identity, Identity):
        raise FairsealError("an identity is required to sign the dataset")
    context = bytes(context)
    if len(context) != HASH_BYTES:
        raise FairsealError("invalid dataset context")
    nonce = utils.random(NONCE_BYTES)
    encrypted = bindings.crypto_aead_xchacha20poly1305_ietf_encrypt(
        bytes(plaintext), DATASET_AAD + context, nonce, dataset_key
    )
    signature = identity.signing_key.sign(DATASET_MAGIC + context + nonce + encrypted).signature
    return DATASET_MAGIC + signature + nonce + encrypted


def decrypt_dataset(protected, dataset_key, owner_public_key, context):
    """Check the uploader's signature first; decrypt only a genuine file."""
    protected = bytes(protected)
    if protected.startswith(OLD_DATASET_MAGIC):
        raise FairsealError(
            "this encrypted file is unsigned (older fairseal); the owner must upload it again"
        )
    if protected.startswith(UNDATED_DATASET_MAGIC):
        raise FairsealError(
            "this encrypted file has no expiry date (older fairseal); "
            "the owner must upload it again"
        )
    header_bytes = len(DATASET_MAGIC) + SIGNATURE_BYTES + NONCE_BYTES
    if len(protected) < header_bytes + MAC_BYTES:
        raise FairsealError("invalid encrypted dataset")
    if not protected.startswith(DATASET_MAGIC):
        raise FairsealError("unsupported encrypted dataset format")
    context = bytes(context)
    signature = protected[len(DATASET_MAGIC):len(DATASET_MAGIC) + SIGNATURE_BYTES]
    nonce = protected[len(DATASET_MAGIC) + SIGNATURE_BYTES:header_bytes]
    encrypted = protected[header_bytes:]
    try:
        _verify_key(owner_public_key).verify(
            DATASET_MAGIC + context + nonce + encrypted, signature
        )
    except exceptions.BadSignatureError as exc:
        raise FairsealError(
            "the encrypted file is not signed by the dataset owner you confirmed, or it "
            "was changed; refusing to use it"
        ) from exc
    try:
        return bindings.crypto_aead_xchacha20poly1305_ietf_decrypt(
            encrypted, DATASET_AAD + context, nonce, bytes(dataset_key)
        )
    except exceptions.CryptoError as exc:
        raise FairsealError("encrypted dataset could not be decrypted") from exc


# --- the owner's signed version note ------------------------------------------
#
# A short text the owner sends to researchers outside FAIRDatabase (email, chat)
# saying "dataset X is now version N, good until D". The researcher's fairseal
# checks the owner's signature and then refuses any older version, even one it
# never saw. Signed, so it may travel over any channel: nobody, the server
# included, can make a note that passes.

NOTE_PREFIX = "fairseal-note-v1:"
_NOTE_DOMAIN = b"fairseal-version-note-v1\0"


def _b64url(value):
    return base64.urlsafe_b64encode(bytes(value)).decode("ascii").rstrip("=")


def _unb64url(value):
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise FairsealError("this is not a fairseal version note (damaged text)") from exc


def sign_version_note(identity, owner_id, table, key_version, valid_until):
    if not isinstance(identity, Identity):
        raise FairsealError("an identity is required to sign a version note")
    payload = {
        "owner_id": str(owner_id),
        "owner_public_key": _b64url(bytes(identity.public_key)),
        "table": str(table),
        "key_version": int(key_version),
        "valid_until": str(valid_until),
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = identity.signing_key.sign(_NOTE_DOMAIN + body).signature
    return NOTE_PREFIX + _b64url(body) + "." + _b64url(signature)


def open_version_note(text):
    """Check a note's signature against the public key inside it.

    Returns its fields plus the signer's public key. The caller must still check
    that key against the owner fingerprint confirmed on this computer: anyone can
    sign a note with their own key.
    """
    if not isinstance(text, str):
        raise FairsealError("this is not a fairseal version note")
    text = "".join(text.split())  # e-mail may wrap long lines
    if not text.startswith(NOTE_PREFIX) or text.count(".") != 1:
        raise FairsealError("this is not a fairseal version note")
    body_text, signature_text = text[len(NOTE_PREFIX):].split(".")
    body, signature = _unb64url(body_text), _unb64url(signature_text)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FairsealError("this is not a fairseal version note (damaged text)") from exc
    fields = {"owner_id": str, "owner_public_key": str, "table": str,
              "key_version": int, "valid_until": str}
    if not isinstance(payload, dict) or set(payload) != set(fields) or any(
        not isinstance(payload[k], t) or isinstance(payload[k], bool)
        for k, t in fields.items()
    ) or payload["key_version"] < 1:
        raise FairsealError("this is not a fairseal version note (unexpected fields)")
    public_key = _verify_key(_unb64url(payload["owner_public_key"]))
    try:
        public_key.verify(_NOTE_DOMAIN + body, signature)
    except (exceptions.BadSignatureError, ValueError) as exc:
        raise FairsealError("the version note's signature is wrong; it was changed") from exc
    payload["owner_public_key"] = public_key
    return payload


protect_key = protect_private_key
unprotect_key = unprotect_private_key
wrap_key = seal_dataset_key
unwrap_key = unwrap_dataset_key
encrypt_blob = encrypt_dataset
decrypt_blob = decrypt_dataset
