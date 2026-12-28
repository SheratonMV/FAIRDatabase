import base64
import binascii
from html.parser import HTMLParser
import json
from urllib.parse import quote

import pandas as pd
import requests

from .crypto import ALGORITHM
from .dataset import ROW_TAG, read_csv
from .errors import CoreIntegrationError, FairsealError, ServerError



# FAIRDatabase turns away more than a few logins a minute (HTTP 429). Every
# fairseal command logs in, so running several in a row can hit that limit; say
# so plainly rather than "login failed", which reads like a wrong password.
TOO_MANY_REQUESTS = (
    "FAIRDatabase is refusing for now: too many logins in the last minute; "
    "wait a minute and try again"
)

class _CSRFParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.token = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and values.get("name") == "csrf_token":
            self.token = values.get("value")
        if tag == "meta" and values.get("name") == "csrf-token":
            self.token = values.get("content")


def extract_csrf(html):
    parser = _CSRFParser()
    parser.feed(html or "")
    return parser.token


def _b64(value):
    return base64.b64encode(bytes(value)).decode("ascii")


def _wrapped_b64(value):
    if isinstance(value, str):
        try:
            base64.b64decode(value, validate=True)
            return value
        except (binascii.Error, ValueError):
            pass
    return _b64(value)


def _path(value):
    return quote(str(value), safe="")


class FairsealClient:
    def __init__(self, base_url, email, password, timeout=30, session=None):
        self.base_url = base_url.rstrip("/")
        self.email = email
        self.password = password
        self.timeout = timeout
        self.session = session or requests.Session()
        self.csrf_token = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.session.close()

    def _url(self, path):
        return self.base_url + path

    def _request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        try:
            response = self.session.request(method, self._url(path), **kwargs)
        except requests.RequestException as exc:
            raise ServerError(f"could not reach the FAIRDatabase server") from exc
        if response.status_code == 429:
            raise ServerError(TOO_MANY_REQUESTS)
        if response.status_code >= 400:
            raise ServerError(f"{method} {path} returned HTTP {response.status_code}")
        return response

    @staticmethod
    def _json(response):
        try:
            value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ServerError("server returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise ServerError("server returned an unexpected JSON response")
        return value

    def login(self):
        response = self._request("GET", "/auth/login")
        token = extract_csrf(response.text)
        if not token:
            raise ServerError("login form did not contain a CSRF token")
        try:
            response = self.session.post(
                self._url("/auth/login"),
                data={"email": self.email, "password": self.password, "csrf_token": token},
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise ServerError("could not reach the FAIRDatabase login endpoint") from exc
        if response.status_code == 429:
            raise ServerError(TOO_MANY_REQUESTS)
        if response.status_code >= 400:
            raise ServerError("FAIRDatabase login failed")
        location = getattr(response, "headers", {}).get("Location", "")
        if response.status_code in (301, 302, 303, 307, 308) and "/auth/login" in location:
            raise ServerError("FAIRDatabase login failed")
        final_url = getattr(response, "url", "") or ""
        if response.status_code == 200 and final_url.endswith("/auth/login"):
            raise ServerError("FAIRDatabase login failed")
        self.csrf_token = token
        return response

    def register_public_key(self, public_key, key_fingerprint, algo=ALGORITHM):
        return self._json(self._request(
            "PUT",
            "/sensitive/keys/me",
            json={
                "public_key_base64": _b64(public_key),
                "fingerprint": key_fingerprint,
                "algo": algo,
            },
        ))

    def get_public_key(self, user_id):
        return self._json(self._request("GET", f"/sensitive/keys/{_path(user_id)}"))

    def upload_dataset(
        self, table, column_names, ciphertext, wrapped_key, key_version=1, valid_until=None,
    ):
        return self._json(self._request(
            "POST",
            f"/sensitive/datasets/{_path(table)}",
            json={
                "column_names": list(column_names),
                "ciphertext": _b64(ciphertext),
                "wrapped_key": _b64(wrapped_key),
                "key_version": key_version,
                "valid_until": valid_until,
            },
        ))

    def get_dataset(self, table):
        return self._json(self._request("GET", f"/sensitive/datasets/{_path(table)}"))

    def get_my_wrap(self, table):
        return self._json(self._request(
            "GET", f"/sensitive/datasets/{_path(table)}/wraps/me"
        ))

    @staticmethod
    def _recipient_fields(recipient):
        if isinstance(recipient, dict):
            fields = {}
            for key in ("recipient_id", "user_id", "email"):
                if recipient.get(key):
                    fields["recipient_id" if key == "user_id" else key] = recipient[key]
                    if key != "email":
                        break
            if not fields:
                raise FairsealError("recipient_id or email is required")
            return fields
        if not isinstance(recipient, str) or not recipient:
            raise FairsealError("recipient_id or email is required")
        if "@" in recipient:
            return {"email": recipient}
        return {"recipient_id": recipient}

    def _wrap_json(self, recipient, wrapped_key, fingerprint=None):
        value = self._recipient_fields(recipient)
        value["wrapped_key"] = _wrapped_b64(wrapped_key)
        if fingerprint:
            value["recipient_fingerprint"] = fingerprint
        return value

    def add_wrap(self, table, recipient, wrapped_key, key_version, fingerprint=None):
        body = self._wrap_json(recipient, wrapped_key, fingerprint)
        body["key_version"] = key_version
        return self._json(self._request(
            "POST", f"/sensitive/datasets/{_path(table)}/wraps", json=body
        ))

    def list_recipients(self, table):
        return self._json(self._request(
            "GET", f"/sensitive/datasets/{_path(table)}/recipients"
        ))

    get_recipients = list_recipients

    def recipient_for_email(self, table, email):
        recipients = self.list_recipients(table).get("recipients", [])
        matches = [
            item for item in recipients
            if str(item.get("email", "")).lower() == email.strip().lower()
        ]
        if len(matches) != 1:
            raise FairsealError("recipient does not have normal dataset read access")
        return matches[0]

    def recipient_for_id(self, table, user_id):
        recipients = self.list_recipients(table).get("recipients", [])
        matches = [item for item in recipients if str(item.get("user_id")) == str(user_id)]
        if len(matches) != 1:
            raise FairsealError("recipient does not have normal dataset read access")
        return matches[0]

    def current_wrap_recipients(self, table):
        recipients = self.list_recipients(table).get("recipients", [])
        current = [item for item in recipients if item.get("has_wrap")]
        if not current:
            raise FairsealError("no approved dataset key recipients")
        for item in current:
            if not item.get("public_key_base64") and not item.get("public_key"):
                raise FairsealError("an approved recipient has no registered public key")
        return current

    def revoke_wrap(self, table, user_id):
        return self._json(self._request(
            "DELETE",
            f"/sensitive/datasets/{_path(table)}/wraps/{_path(user_id)}",
            json={},
        ))

    def rotate_dataset(
        self,
        table,
        previous_key_version,
        key_version,
        ciphertext,
        wraps,
        column_names=None,
        valid_until=None,
    ):
        wrap_values = []
        for item in wraps:
            if isinstance(item, dict) and "recipient" in item:
                recipient = item["recipient"]
                wrapped_key = item["wrapped_key"]
                fingerprint = item.get("fingerprint")
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                recipient, wrapped_key = item
                fingerprint = None
            else:
                recipient = item
                wrapped_key = item["wrapped_key"]
                fingerprint = item.get("recipient_fingerprint") or item.get("fingerprint")
            wrap_values.append(self._wrap_json(recipient, wrapped_key, fingerprint))
        body = {
            "previous_key_version": previous_key_version,
            "key_version": key_version,
            "ciphertext": _b64(ciphertext),
            "wraps": wrap_values,
            "valid_until": valid_until,
        }
        if column_names is not None:
            body["column_names"] = list(column_names)
        return self._json(self._request(
            "POST", f"/sensitive/datasets/{_path(table)}/rotate", json=body
        ))

    def delete_dataset(self, table):
        return self._json(self._request(
            "DELETE", f"/sensitive/datasets/{_path(table)}", json={}
        ))

    def download_dataset(self, table):
        metadata = self.get_dataset(table)
        # The file comes through the FAIRDatabase server itself, not the signed
        # storage link: in Docker that link names an internal host (kong:8000)
        # that this computer cannot reach.
        try:
            response = self._request(
                "GET", f"/sensitive/datasets/{_path(table)}/file"
            )
        except ServerError as exc:
            raise ServerError("could not download the encrypted dataset") from exc
        served = (getattr(response, "headers", None) or {}).get("X-Key-Version")
        if served is not None and str(served) != str(metadata.get("key_version")):
            raise ServerError(
                "the dataset changed version during download; run the command again"
            )
        return response.content, metadata

    def _fresh_core_token(self, path):
        response = self._request("GET", path)
        token = extract_csrf(response.text)
        if not token:
            raise CoreIntegrationError("core form did not contain a CSRF token")
        self.csrf_token = token
        return token

    def upload_core_csv(self, filename, content):
        token = self._fresh_core_token("/dashboard/upload")
        try:
            response = self.session.post(
                self._url("/dashboard/upload"),
                data={
                    "csrf_token": token,
                    "origin": "fairseal",
                    "description": "fairseal plain part",
                    "relational": ROW_TAG,
                },
                files={"file": (filename, bytes(content), "text/csv")},
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise CoreIntegrationError("could not upload the plain CSV part") from exc
        if response.status_code >= 400:
            raise CoreIntegrationError(
                f"core plain CSV upload returned HTTP {response.status_code}"
            )
        payload = self._json(response)
        if payload.get("status") == "error":
            raise CoreIntegrationError("core plain CSV upload failed")
        return payload

    def _download_core_raw(self, table):
        path = f"/dashboard/datasets/{_path(table)}/raw"
        try:
            response = self.session.get(self._url(path), timeout=self.timeout)
        except requests.RequestException as exc:
            raise CoreIntegrationError("could not download the core plain dataset") from exc
        if response.status_code >= 400:
            raise CoreIntegrationError(
                f"core raw dataset download returned HTTP {response.status_code}"
            )
        try:
            frame = read_csv(response.content, allow_row_tag=True)
        except (ValueError, pd.errors.ParserError) as exc:
            raise CoreIntegrationError("core raw dataset contains an invalid CSV") from exc
        if ROW_TAG not in frame.columns:
            raise CoreIntegrationError("core raw dataset did not contain the row tag")
        if (
            frame[ROW_TAG].isna().any()
            or (frame[ROW_TAG].astype(str) == "").any()
            or frame[ROW_TAG].duplicated().any()
        ):
            raise CoreIntegrationError("core raw dataset contains invalid row tags")
        return frame

    def download_core_csv(self, table):
        return self._download_core_raw(table)

    def download_core_tables(self, tables):
        tables = list(tables)
        if not tables:
            raise CoreIntegrationError("no core table names were provided")
        frames = [self._download_core_raw(table) for table in tables]
        expected_tags = set(frames[0][ROW_TAG].astype(str))
        if any(set(frame[ROW_TAG].astype(str)) != expected_tags for frame in frames[1:]):
            raise CoreIntegrationError("core chunks contain different row sets")
        result = frames[0]
        for frame in frames[1:]:
            overlap = (set(result.columns) & set(frame.columns)) - {ROW_TAG}
            left_index = result.set_index(ROW_TAG)
            right_index = frame.set_index(ROW_TAG)
            for column in overlap:
                left = left_index[column].sort_index()
                right = right_index[column].sort_index()
                common = left.index.intersection(right.index)
                if not left.loc[common].equals(right.loc[common]):
                    raise CoreIntegrationError("core chunks disagree on a plain column")
            frame = frame.drop(columns=list(overlap))
            result = result.merge(
                frame, on=ROW_TAG, how="outer", validate="one_to_one", sort=False
            )
        return result


ServerClient = FairsealClient
