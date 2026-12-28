"""Ask the owner, step by step, for whatever they left off the command line.

`fairseal upload patients.csv` with no other options walks through the choices one
question at a time: which columns to lock, which columns an outsider could know,
the three privacy settings, and the "good until" date. Before anything is sent it
shows how many rows each choice would remove, so the owner sees the cost of a
setting instead of guessing.

Nothing here has a default for a privacy choice: the owner still types every
value, as with the flags (see privacy_settings.py for why). Prompts only appear
when a person is at the keyboard; scripts and `--no-input` get the old errors.

Kept free of crypto and network imports, like privacy_settings and expiry.
"""
import datetime
from pathlib import Path

from .errors import FairsealError
from .expiry import _today, check_until
from .privacy_settings import (
    K_HELP,
    L_HELP,
    T_HELP,
    _plain,
    check_k,
    check_l,
    check_t,
)


class Prompter:
    """One question at a time; re-asks until the answer is valid."""

    def __init__(self, input_fn=input, output_fn=print):
        self.input_fn = input_fn
        self.output_fn = output_fn

    def say(self, text=""):
        self.output_fn(text)

    def ask(self, question, check, help_text=None):
        """Ask until `check(answer)` returns without error; '?' prints help."""
        hint = "  (? for help)" if help_text else ""
        while True:
            answer = self.input_fn(f"{question}{hint}: ").strip()
            if answer == "?" and help_text:
                self.say(_plain(help_text).removeprefix("Required. "))
                continue
            if answer.lower() in ("q", "quit"):
                raise FairsealError("cancelled; nothing was sent")
            try:
                return check(answer)
            except FairsealError as exc:
                self.say(f"  {exc}")

    def yes_no(self, question):
        answer = self.input_fn(f"{question} [y/N] ").strip().lower()
        return answer in ("y", "yes")


# --- small parsers -----------------------------------------------------------


def _pick_columns(answer, choices, allow_empty=False):
    """Turn '2,4-5' or 'age,sex' into column names from the numbered `choices`."""
    if not answer:
        if allow_empty:
            return []
        raise FairsealError("pick at least one column")
    picked = []
    for part in (piece.strip() for piece in answer.split(",")):
        if not part:
            continue
        if part in choices:
            names = [part]
        elif "-" in part and all(side.strip().isdigit() for side in part.split("-", 1)):
            low, high = (int(side) for side in part.split("-", 1))
            names = [_by_number(n, choices) for n in range(low, high + 1)]
        elif part.isdigit():
            names = [_by_number(int(part), choices)]
        else:
            raise FairsealError(f"'{part}' is neither a listed number nor a column name")
        for name in names:
            if name not in picked:
                picked.append(name)
    if not picked and not allow_empty:
        raise FairsealError("pick at least one column")
    return picked


def _by_number(number, choices):
    if not 1 <= number <= len(choices):
        raise FairsealError(f"{number} is not in the list (1 to {len(choices)})")
    return choices[number - 1]


def _parse_k(answer):
    if not answer.isdigit():
        raise FairsealError("type a whole number, e.g. 5")
    return check_k(int(answer))


def _parse_fraction(check):
    def parse(answer):
        try:
            value = float(answer)
        except ValueError as exc:
            raise FairsealError("type a number, e.g. 0.3") from exc
        return check(value)

    return parse


def parse_until(answer):
    """A date (YYYY-MM-DD) or a number of days from today, e.g. '90'."""
    if answer.isdigit():
        answer = (_today() + datetime.timedelta(days=int(answer))).isoformat()
    return check_until(answer)


# --- what each crowd setting would remove -----------------------------------


def _rows_kept_by_k(frame, quasi, k):
    """Rows whose quasi values are shared by at least K rows (K alone, no L or T)."""
    sizes = frame.groupby(quasi, dropna=False)[quasi[0]].transform("size")
    return int((sizes >= k).sum())


def preview_privacy(frame, quasi, sensitive, k, l, t):
    """Run the real privacy filter locally and return (kept by K alone, kept by all)."""
    from .dataset import apply_privacy

    kept_all = len(apply_privacy(
        frame, quasi, sensitive, t_threshold=t, k_threshold=k, l_threshold=l
    ))
    return _rows_kept_by_k(frame, quasi, k), kept_all


# --- per-command question sets ----------------------------------------------


def ask_until(prompter, args, purpose):
    if args.until is not None:
        return
    prompter.say()
    prompter.say(
        f"Good-until date ({purpose}): researchers cannot open the file after this "
        f"day until you run fairseal renew. Today is {_today().isoformat()} (UTC)."
    )
    args.until = prompter.ask(
        "Last day, as YYYY-MM-DD or a number of days from today",
        parse_until,
        help_text=_until_help(),
    )


def _until_help():
    from .expiry import UNTIL_HELP

    return UNTIL_HELP


def ask_upload(prompter, args):
    """Fill every upload choice the owner left off, then show a summary to approve."""
    from .dataset import read_csv
    from .storage import validate_dataset_name

    if args.data is None:
        args.data = prompter.ask(
            "CSV file to upload", _existing_file
        )
    frame = read_csv(args.data, infer_dtypes=True)
    columns = [str(c) for c in frame.columns]
    if len(columns) < 3:
        raise FairsealError(
            "the file needs a patient ID column, at least one plain column and one "
            "column to lock"
        )
    patient_id, choices = columns[0], columns[1:]

    if args.dataset is None:
        suggestion = _dataset_suggestion(args.data)

        def check_name(answer):
            return validate_dataset_name(answer or suggestion)

        args.dataset = prompter.ask(
            f"Dataset name in FAIRDatabase [{suggestion}]", check_name
        )

    prompter.say()
    prompter.say(f"{args.data}: {len(frame)} rows, {len(columns)} columns.")
    prompter.say(
        f"Column 1, '{patient_id}', is taken as the patient ID: FAIRDatabase stores "
        "it scrambled (hashed), so it is not offered below."
    )
    for number, name in enumerate(choices, start=1):
        prompter.say(f"  {number:>3}  {name}")

    if args.sensitive is None:
        prompter.say()
        prompter.say(
            "Which columns are secret? These are locked on this computer; the server "
            "only ever stores them locked (e.g. diagnosis, HIV status)."
        )
        args.sensitive = ",".join(prompter.ask(
            "Columns to lock (numbers or names, e.g. 3,5 or 2-4)",
            lambda answer: _pick_columns(answer, choices),
        ))
    sensitive = [c.strip() for c in args.sensitive.split(",")]

    if args.no_privacy:
        ask_until(prompter, args, "upload")
        _confirm_upload(prompter, args, frame, None)
        return

    if args.quasi is None:
        rest = [c for c in choices if c not in sensitive]
        prompter.say()
        prompter.say(
            "Which columns could an outsider already know about a person "
            "(age, sex, postcode, hospital)? Rows that are rare on these columns "
            "are removed before upload, so nobody can be picked out by them."
        )
        for number, name in enumerate(rest, start=1):
            prompter.say(f"  {number:>3}  {name}")
        args.quasi = ",".join(prompter.ask(
            "Columns an outsider could know (numbers or names)",
            lambda answer: _pick_columns(answer, rest),
        ))
    quasi = [c.strip() for c in args.quasi.split(",")]

    _ask_privacy_settings(prompter, args, frame, quasi, sensitive)
    ask_until(prompter, args, "upload")
    _confirm_upload(prompter, args, frame, quasi)


def _ask_privacy_settings(prompter, args, frame, quasi, sensitive):
    """Ask K, L, T, show how many rows survive, let the owner change them."""
    asked_any = False
    explained = False
    while True:
        say = (lambda text: None) if explained else prompter.say
        if args.k_threshold is None:
            asked_any = True
            say("")
            say(
                "Smallest group (K): every row must share its outsider-known values "
                "with at least K-1 other rows, so a person hides among at least K. "
                "Many health-data guidelines use 5 or more."
            )
            args.k_threshold = prompter.ask("K, a whole number of 2 or more", _parse_k, K_HELP)
        if args.l_threshold is None:
            asked_any = True
            say("")
            say(
                "Mixing (L), 0 to under 1: a group whose members all share one secret "
                "value gives that value away. 0 removes only such all-alike groups; "
                "higher demands more mixing."
            )
            args.l_threshold = prompter.ask(
                "L, from 0 to under 1", _parse_fraction(check_l), L_HELP
            )
        if args.t_threshold is None:
            asked_any = True
            say("")
            say(
                "Closeness to everyone (T), 0 to under 1: a group where 90% have a "
                "disease, against 10% overall, makes membership revealing (that gap is "
                "0.8). Groups further than T from the whole file are removed; lower is "
                "stricter."
            )
            args.t_threshold = prompter.ask(
                "T, from 0 to under 1", _parse_fraction(check_t), T_HELP
            )

        total = len(frame)
        kept_k, kept_all = preview_privacy(
            frame, quasi, sensitive, args.k_threshold, args.l_threshold, args.t_threshold
        )
        prompter.say()
        prompter.say("What these settings remove (checked here, nothing sent yet):")
        prompter.say(f"  groups smaller than K={args.k_threshold}: "
                     f"{total - kept_k} of {total} rows")
        prompter.say(f"  then too alike (L) or too unusual (T): {kept_k - kept_all} more")
        prompter.say(f"  rows left to upload: {kept_all} of {total}")
        if kept_all == 0:
            prompter.say("  Every row would be removed; choose looser settings.")
        elif not asked_any:
            return
        else:
            answer = prompter.input_fn("Keep these settings? [y]es / [c]hange / [q]uit: ")
            answer = answer.strip().lower()
            if answer in ("y", "yes"):
                return
            if answer in ("q", "quit"):
                raise FairsealError("cancelled; nothing was sent")
        args.k_threshold = args.l_threshold = args.t_threshold = None
        asked_any = explained = True


def _confirm_upload(prompter, args, frame, quasi):
    prompter.say()
    prompter.say("About to upload:")
    rows = [
        ("file", args.data),
        ("dataset name", args.dataset),
        ("columns locked", args.sensitive),
    ]
    if quasi is None:
        rows.append(("privacy check", "skipped (--no-privacy)"))
    else:
        rows += [
            ("outsider-known columns", args.quasi),
            ("K / L / T", f"{args.k_threshold} / {args.l_threshold} / {args.t_threshold}"),
        ]
    rows.append(("good until", args.until))
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        prompter.say(f"  {label:<{width}}  {value}")
    prompter.say()
    prompter.say(
        "Same command without questions next time:\n  " + upload_command(args, quasi)
    )
    if not prompter.yes_no("Upload now?"):
        raise FairsealError("cancelled; nothing was sent")


def upload_command(args, quasi):
    parts = ["fairseal upload", _quote(args.data), "--dataset", args.dataset,
             "--sensitive", _quote(args.sensitive)]
    if quasi is None:
        parts.append("--no-privacy")
    else:
        parts += ["--quasi", _quote(args.quasi), "--k", str(args.k_threshold),
                  "--l", f"{args.l_threshold:g}", "--t", f"{args.t_threshold:g}"]
    parts += ["--until", args.until]
    return " ".join(parts)


def _quote(value):
    import shlex

    return shlex.quote(str(value))


def _existing_file(answer):
    if not answer or not Path(answer).expanduser().is_file():
        raise FairsealError("no such file")
    return str(Path(answer).expanduser())


def _dataset_suggestion(path):
    import re

    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(path).stem).strip("_.-")
    return stem or "dataset"


def ask_dataset(prompter, args, store):
    """Offer the datasets this computer uploaded when the name was left off."""
    if args.dataset is not None:
        return
    known = sorted(store._mappings())
    if known:
        prompter.say("Datasets you uploaded from this computer:")
        for number, name in enumerate(known, start=1):
            prompter.say(f"  {number:>3}  {name}")

    def check(answer):
        from .storage import validate_dataset_name

        if answer.isdigit() and known:
            return _by_number(int(answer), known)
        return validate_dataset_name(answer)

    args.dataset = prompter.ask("Dataset (number or name)", check)


def pick_recipient(prompter, recipients, purpose):
    """Pick a researcher from the server's list for `grant` or `revoke`.

    purpose 'grant': people with normal access and their own key, but no copy of
    this dataset's key yet. purpose 'revoke': people who hold a copy now.
    """
    people = [r for r in recipients if r.get("kind") != "owner"]
    if purpose == "grant":
        ready = [r for r in people if not r.get("has_wrap") and r.get("fingerprint")]
        no_key = [r for r in people if not r.get("has_wrap") and not r.get("fingerprint")]
        if no_key:
            prompter.say("Have normal access but no fairseal key yet (they must run "
                         "fairseal init first):")
            for person in no_key:
                prompter.say(f"        {person.get('email')}")
        if not ready:
            raise FairsealError(
                "nobody is waiting for access. A researcher needs the accessor role, "
                "normal access to this dataset (its grants page) and their own key "
                "(fairseal init)"
            )
        prompter.say("Waiting for access to the locked columns:")
        choices = ready
    else:
        choices = [r for r in people if r.get("has_wrap")]
        if not choices:
            raise FairsealError("nobody holds access to the locked columns")
        prompter.say("Can currently open the locked columns:")
    for number, person in enumerate(choices, start=1):
        prompter.say(f"  {number:>3}  {person.get('email')}")
    def check(answer):
        if not answer.isdigit():
            raise FairsealError(f"type a number from 1 to {len(choices)}")
        return _by_number(int(answer), choices)

    return prompter.ask("Who (number)", check).get("email")


def ask_rotate(prompter, args):
    """For revoke: explain the choice between quick removal and re-locking."""
    if args.rotate:
        return
    prompter.say(
        "Removing access stops the server handing this person the dataset key from "
        "now on. Whatever they already downloaded stays with them; nothing can take "
        "that back. Re-locking (rotate) also replaces the locked file with one under "
        "a new key, so a key they may have kept no longer opens what the server "
        "holds. Re-locking needs your key password and a new good-until date."
    )
    args.rotate = prompter.yes_no("Also re-lock with a new key?")
