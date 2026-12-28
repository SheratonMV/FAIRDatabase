# fairseal: keep secret columns secret

`fairseal` is a small program you run **on your own computer**. It lets you share a
dataset through FAIRDatabase while keeping some columns (a diagnosis, an HIV status)
locked, so that only the researchers you choose can read them.

The secret columns are locked on your computer **before** anything is sent. The
FAIRDatabase server only ever stores locked bytes. Nobody without your approval can
read them: not the server's admin, not someone who steals a backup, not someone who
takes over the server.

The other columns (the "plain part") go into FAIRDatabase as a normal dataset, so
the usual search, wizard and visualisations keep working on them.

> **Lost password = lost access.** Your key password never leaves your computer and
> there is no backup copy. If you forget it, nobody can recover it. You can make a
> new key (`fairseal init --reset`), but owners must then give you access again.
> If you are the owner, you can upload again from your original file.

---

## The idea in one picture

| What | Where it is kept | Who can open it |
|---|---|---|
| Plain columns | the normal FAIRDatabase dataset | as for any dataset (owner, people granted access, admin) |
| Secret columns | one locked file on the server | only people holding the dataset key |
| The dataset key | locked separately for each approved person | only that person, with their own password |
| Your key pair | your computer, in `~/.fairseal/` | only you, with your key password |

A random "row tag" in both parts lets `fairseal` put the right secret values back
on the right patients when someone with access downloads the data.

---

## Install and start

You need Python 3.10 or newer and the packages in `requirements.txt`
(PyNaCl, requests, pandas). From the `backend/` folder:

```bash
pip install -r plugins/sensitive/fairseal/requirements.txt
export PYTHONPATH=$(pwd):$(pwd)/..      # finds fairseal and the AnonyBiome privacy library
python -m plugins.sensitive.fairseal --help
```

In the examples below, `fairseal` stands for `python -m plugins.sensitive.fairseal`.

Useful settings (or pass them as `--server`, `--email`, `--home`):

| Setting | Meaning | Default |
|---|---|---|
| `FAIRSEAL_SERVER` | address of FAIRDatabase | `http://127.0.0.1:5000` |
| `FAIRSEAL_EMAIL` | your FAIRDatabase login e-mail | asked each time |
| `FAIRSEAL_HOME` | where your keys and notes are kept | `~/.fairseal` |

## Two passwords

Every command asks for your **FAIRDatabase login password**, and most also ask for
your **fairseal key password**. They must be different. The server sees your login
password every time you log in, so it must never be able to open your key.

---

## For everyone: make your key (once)

```bash
fairseal init
```

This makes your key pair, protects it with your key password, sends the public half
(the "lock" others use to give you access) to FAIRDatabase, and prints your
**fingerprint**: a long code like `fairseal-v1:3f9a…`.

Tell your fingerprint to the people you work with **in person or by a channel you
trust** (not through FAIRDatabase). It is how they know a lock really is yours.

---

## For dataset owners

### 1. Upload

Easiest: give only the file and let `fairseal` ask.

```bash
fairseal upload patients.csv
```

It lists the file's columns by number, asks which to lock and which an outsider
could know, then asks K, L and T one at a time (type `?` for a longer
explanation). Before anything is sent it shows how many rows each setting would
remove, and you can change the settings. The good-until date can be a date or a
number of days (`90`). At the end it prints the same choices as one command, for
next time. `grant`, `revoke`, `renew` and `prune` also ask for anything left off;
`grant` without `--to` lists the researchers waiting for access.

Questions are only asked in a terminal. Scripts, or `--no-input`, get an error
for a missing option instead. The options, for scripts:

```bash
fairseal upload patients.csv --dataset gut_study \
    --sensitive diagnosis,hiv_status \
    --quasi age_band,sex,region \
    --k 5 --l 0 --t 0.9 \
    --until 2027-03-31
```

| Option | What you are choosing |
|---|---|
| `--sensitive` | the columns to lock |
| `--quasi` | the columns an outsider might know about someone (age, sex, postcode) |
| `--k` | smallest group size: every row must share its `--quasi` values with at least K-1 others; rarer rows are removed before anything is sent |
| `--l` | how mixed the secret values must be inside each group (0 to just under 1) |
| `--t` | how far a group's secret values may differ from the whole dataset (0 to just under 1) |
| `--until` | the last day (UTC) researchers may open this file; see "Keeping copies fresh" |

None of these has a default. A default that looks safe can quietly protect nobody,
so you choose each one. `fairseal upload --help` explains each in more detail.

The privacy check runs on your computer, on the **whole** file (secret columns
included), so it also covers combinations the server could never check.

### 2. Give a researcher access

The researcher first needs:

- the **accessor** role in FAIRDatabase (an admin sets it),
- normal access to the dataset, which you give on the dataset's grants page
  (`/admin/datasets/<id>/grants`). A very wide file (over 1,199 columns) is stored
  as several tables (`…_p1`, `…_p2`); give access to every one of them,
- and their own key (`fairseal init`).

Then:

```bash
fairseal grant gut_study --to researcher@example.org
```

`fairseal` shows the researcher's fingerprint. **Check it with them** (phone, in
person) before you answer yes. Your computer remembers it, and later refuses a
different lock for that person.

### 3. Take access away

```bash
fairseal revoke gut_study --from researcher@example.org --rotate --until 2027-03-31
```

`--rotate` locks the data again with a brand-new dataset key, so the old key
(which the person may have kept) stops working. Without `--rotate` only their
locked copy of the key is deleted.

Removing someone's normal access on the website also removes their locked key
automatically. Then run `revoke --rotate` as above, since they may have kept the
old key.

### 4. After the plain part changes

If the plain part is edited on the website (for example by the generalization
wizard), researchers' `fairseal` refuses it until you have looked at the change and
signed it off:

```bash
fairseal prune gut_study --until 2027-03-31
```

This also drops secret rows whose plain row is gone.

### 5. Keeping copies fresh: `--until`, `renew` and the version note

The server keeps every locked file it was ever given. A server that is not honest
could keep handing out an **old** copy, for example one from before you removed some
rows. The data would be genuine but out of date, and researchers could not tell.
Two things stop that:

- **The "good until" date.** Every file carries the last day it may be opened,
  signed by you, so the server cannot change it. After that day researchers'
  `fairseal` refuses the file. To keep a dataset readable, renew it before the date:

  ```bash
  fairseal renew gut_study --until 2027-06-30
  ```

  Shorter dates mean an outdated copy circulates for less time, but you have to
  renew more often. If you forget, researchers are locked out until you renew.

- **The version note.** After every `renew`, `prune` or `revoke --rotate`,
  `fairseal` prints a short signed note, like `fairseal-note-v1:eyJr…`.
  **Send it to your researchers** by e-mail or chat. Once they record it, their
  `fairseal` refuses any older version straight away, even before its date.
  The note is signed by you, so it may travel over any channel: nobody can make a
  fake one that passes.

---

## For researchers

### Download a dataset

```bash
fairseal fetch gut_study_p1 -o gut_study.csv
```

Use the dataset's table name as shown in FAIRDatabase. The first time, `fairseal`
shows the owner's fingerprint. **Check it with the owner** (not through
FAIRDatabase) before you answer yes. Your computer remembers it.

`fairseal` then downloads both parts, checks the owner's signature, unlocks the
secret columns with your key, checks that every plain row is exactly what the owner
signed off, and writes one file with all columns. Patient IDs come back as a
scrambled code (a sha256 hash), as FAIRDatabase stores them.

It refuses, and writes nothing, if:

| Message starts with | What happened | What to do |
|---|---|---|
| `... not signed by the dataset owner you confirmed` | the file was made by someone else, or changed | tell the owner |
| `... plain rows differ from what the dataset owner signed` | the plain part was edited since the owner last signed it | ask the owner to run `fairseal prune` |
| `... expired on <date>` | the file is past its "good until" date | ask the owner to run `fairseal renew` |
| `... already saw version N` | the server sent an older copy than one you already had | tell the owner; the server may be misbehaving |
| `... differs from the one you confirmed` | the owner's key changed | check with the owner in person |

**Once decrypted, the file is plain text on your computer.** Keep it as carefully as
any patient data: if it leaks, the secret values can be matched to outside data.

### Record a version note from the owner

```bash
fairseal note 'fairseal-note-v1:eyJr…'
```

No login is needed; it works offline. Paste the whole note, even if your e-mail
broke it over several lines. From then on, versions older than the one in the note
are refused.

---

## What `fairseal` keeps on your computer (`~/.fairseal/`)

| File | What it holds |
|---|---|
| `identity.fsk` | your key pair, locked with your key password |
| `trusted_keys.json` | fingerprints you confirmed with other people |
| `seen_versions.json` | the newest version you have seen of each dataset |
| `datasets.json` | (owners) which FAIRDatabase tables your uploads went into |
| `plain/` | (owners) a copy of the plain part you uploaded |

All are readable only by you. None of them is ever sent to the server.

## Limits worth knowing

- A researcher who never receives your version note can still be handed an old
  copy until that copy's date passes.
- Admins can remove access and delete the locked data (they run the server), but
  they cannot give anyone access: only your `fairseal` holds the dataset key.
- Get `fairseal` from the project's signed release, not from a FAIRDatabase server,
  so a hostile admin cannot hand you a modified copy. *(Release signing is not set
  up yet.)*

## Tests

The tool's tests are in `fairseal/tests/` and run with the main suite. An
end-to-end run on synthetic patients against a throwaway database:

```bash
backend/tests/realdb/run_tempdb_tests.sh plugins/sensitive/tests/realdb/test_e2e.py
```
