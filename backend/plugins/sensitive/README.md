# Sensitive data plugin (`sensitive`)

Stores secret columns of a dataset (a diagnosis, an HIV status) **locked**, so that
only researchers the dataset's owner approves can read them, each on their own
computer. Mounted at `/sensitive`; sidebar entry **Sensitive data**.

Locking and unlocking happen in the researchers' own program, `fairseal`
(`fairseal/`, see [fairseal/README.md](fairseal/README.md)). **This server plugin
contains no cryptography.** It only stores and hands out bytes it cannot read:

| The server stores | The server never sees |
|---|---|
| the locked file with the secret columns | any secret value in plain text |
| one locked copy of the dataset key per approved person | the dataset key itself |
| each person's public key and fingerprint | anyone's private key or key password |

So an admin, someone with a stolen backup, or someone who takes over the server
cannot read the secret columns. They can delete them, or stop serving them.

> **Lost password = lost access.** There is no recovery and no backup key, on
> purpose: a backup would be one more way in. A user who forgets their key password
> makes a new key (`fairseal init --reset`); every dataset owner must then give them
> access again.

---

## What it does

1. An owner runs `fairseal upload` on their computer. `fairseal` removes rows that
   are too unique, splits the file, uploads the **plain part** through core's normal
   upload (`/dashboard/upload`), then sends this plugin the **locked secret part**
   and the owner's own locked copy of the key.
2. The owner runs `fairseal grant` for a researcher who already has normal access
   to the dataset (`_fd.dataset_grants`). This plugin stores a copy of the key
   locked for that researcher.
3. The researcher runs `fairseal fetch`. This plugin hands their tool the locked
   file (passed through Flask, since the storage link is not reachable from outside
   Docker) and their locked key; core's CSV export hands
   it the plain part. `fairseal` checks the owner's signature and puts the two parts
   back together on the researcher's computer.

Each locked file is signed by its owner, covering the table name, version, column
list and a **"good until" date** the owner chooses. The server cannot make up
secret values, pass one dataset's file off as another's, or move the date. Readers'
`fairseal` also refuses an older version than one it has already seen, or one the
owner's signed version note announced.

## Who may do what

| Action | admin | owner (curator) | researcher with access (accessor) | others |
|---|---|---|---|---|
| Register own public key | yes | yes | yes | yes |
| Upload locked file for a dataset | own datasets only | own datasets | no | no |
| Give someone access (`grant`) | own datasets only, **never others'** | yes | no | no |
| Download locked file + own locked key | if granted | yes | if granted | no |
| Remove someone's access | yes | yes | no | no |
| Lock again with a new key (`rotate`) | own datasets only | yes | no | no |
| Erase the locked data | yes | yes | no | no |
| See `/sensitive/ui` | all datasets | own datasets | datasets shared with them | empty page |

Admins can take access away and erase data (they run the server, so they could
anyway), but **cannot give access**: only the owner's `fairseal` holds the dataset
key to lock for someone.

Sensitive access sits **on top of** normal access: a researcher needs the
`accessor` (or `admin`) role and a `_fd.dataset_grants` row first. Removing that row
removes their locked key automatically (foreign key, `ON DELETE CASCADE`).

## Endpoints

All take and return JSON, so `fairseal` can call them with its login session.

| Endpoint | Who | Does |
|---|---|---|
| `PUT /sensitive/keys/me` | any logged-in user | register or replace my public key; a replacement deletes my old locked keys and is audited |
| `GET /sensitive/keys/<user_id>` | any logged-in user | someone's public key and fingerprint |
| `POST /sensitive/datasets/<table>` | owner | upload the locked file, owner's locked key, column names, `valid_until` |
| `GET /sensitive/datasets/<table>` | key holders | version, `valid_until`, owner, and the names of all tables the upload was split into (no download link: the file comes from `/file` below) |
| `GET /sensitive/datasets/<table>/file` | key holders | the locked file itself, served by Flask; `X-Key-Version` header carries its version |
| `GET /sensitive/datasets/<table>/wraps/me` | key holders | my locked copy of the dataset key |
| `GET /sensitive/datasets/<table>/recipients` | owner, admin | who has normal access, their fingerprints, who holds a key |
| `POST /sensitive/datasets/<table>/wraps` | owner only | add a locked key for a researcher |
| `DELETE /sensitive/datasets/<table>/wraps/<user_id>` | owner, admin | remove someone's locked key |
| `POST /sensitive/datasets/<table>/rotate` | owner | replace the file and every locked key (new version, new `valid_until`) |
| `DELETE /sensitive/datasets/<table>` | owner, admin | erase the locked file and all locked keys |
| `POST /sensitive/blobs/cleanup` | owner, admin | retry deleting old files that storage failed to delete |
| `GET /sensitive/ui` | any logged-in user | overview page |

## Schema and storage

Tables (created by `sql/001_schema.sql`, applied by the plugin loader at boot; safe
to run again):

| Table | Holds |
|---|---|
| `_fd.sensitive_user_keys` | one public key + fingerprint per user |
| `_fd.sensitive_datasets` | per dataset: secret column names, where the locked file is, version, `valid_until` |
| `_fd.sensitive_key_wraps` | one locked dataset key per approved person and version |
| `_fd.sensitive_blob_removals` | old files still waiting to be deleted from storage |

Locked files live in the private Supabase Storage bucket **`sensitive-blobs`**
(`application/octet-stream`, 50 MB per file), created by the loader. Only the Flask
backend's service key reads or writes it; `fairseal` gets the locked file through
Flask (`GET /sensitive/datasets/<table>/file`), never a storage link.

## What it needs from core

| Core piece | Why |
|---|---|
| `/dashboard/upload` keeps a `_fairseal_row` column in every table it creates, and returns the table names | links each plain row to its secret row |
| `/dashboard/datasets/<table>/raw` (CSV export, read-access checked) | `fairseal` reads back the plain part exactly as stored |
| the generalization wizard leaves `_fairseal_row` alone | the link survives anonymization |

## Dependencies

None on the server. `PyNaCl`, `requests` and `pandas` in `requirements.txt` are
for the `fairseal` tool and its tests; the server routes never import them.

## Tests

```bash
pytest plugins/sensitive                                    # routes, rules, tool
backend/tests/realdb/run_tempdb_tests.sh plugins/sensitive/tests/realdb  # real Postgres, throwaway
```

`tests/test_lifecycle.py` needs the full dev stack (Supabase auth and storage) and is
skipped without it. `plugins/sensitive/tests/realdb/test_e2e.py` runs the whole journey
(upload, grant, fetch, revoke, renew, old-copy replay, admin database dump) on
synthetic patients against a throwaway Postgres, with storage kept in memory.

## FAIR / GDPR notes

- **Right to erasure:** `DELETE /sensitive/datasets/<table>` removes the locked file
  and every locked key. If storage fails to delete the file, the path is queued in
  `_fd.sensitive_blob_removals` and retried by `POST /sensitive/blobs/cleanup`.
- **Audit:** every key registration or change, upload, grant, revoke, rotate and
  erase writes a row to `_fd.plugin_audit` in the same transaction. No secret value
  is ever logged (the server never has one).
- **Once a researcher decrypts**, the file is plain text on their computer and
  outside this system's control. `fairseal upload` removes too-unique rows on the
  owner's computer, on the whole file, to limit what a leaked copy reveals.

## Not done yet

- Never run against the real dev stack (real logins, real Supabase Storage, the
  `/sensitive/ui` page in a browser).
- Release signing for `fairseal` (a GitHub Actions job on `fairseal-v*` tags).
- A researcher who never receives the owner's version note can still be served an
  old copy until that copy's "good until" date.
