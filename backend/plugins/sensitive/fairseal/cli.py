import argparse
import getpass
import math
import os
import sys

from .errors import CoreIntegrationError, FairsealError, ServerError
from .expiry import UNTIL_HELP, check_until
from .privacy_settings import K_HELP, L_HELP, T_HELP, check_privacy_settings


def build_parser():
    parser = argparse.ArgumentParser(prog="fairseal")
    parser.add_argument(
        "--server",
        default=os.environ.get("FAIRSEAL_SERVER", "http://127.0.0.1:5000"),
        help="FAIRDatabase base URL",
    )
    parser.add_argument("--email", default=os.environ.get("FAIRSEAL_EMAIL"))
    parser.add_argument("--home", help="local fairseal state directory")
    parser.add_argument("--timeout", type=float, default=30.0, help="request timeout in seconds")
    parser.add_argument(
        "--no-input", action="store_true",
        help="never ask questions; fail on a missing option (for scripts)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create and register a local identity")
    init.add_argument("--reset", action="store_true", help="replace an existing identity")
    init.add_argument("--yes", action="store_true", help="skip reset confirmation")

    upload = commands.add_parser("upload", help="split, privacy-check, encrypt, and upload CSV")
    upload.add_argument("data", nargs="?", help="CSV file; asked for if left off")
    upload.epilog = (
        "Privacy settings, all required unless --no-privacy. Rows are grouped into "
        "crowds that share the same --quasi values; a crowd is removed if it is too "
        "small (K), too uniform (L) or too unusual (T)."
    )
    upload.add_argument("--dataset")
    upload.add_argument("--sensitive", help="comma-separated sensitive columns")
    upload.add_argument("--quasi", help="comma-separated quasi-identifier columns")
    upload.add_argument("--no-privacy", action="store_true")
    upload.add_argument(
        "--k", "--k-threshold", dest="k_threshold", type=int, default=None,
        metavar="K",
        help=K_HELP,
    )
    upload.add_argument(
        "--l", "--l-threshold", dest="l_threshold", type=float, default=None,
        metavar="L", help=L_HELP,
    )
    upload.add_argument(
        "--t", "--t-threshold", dest="t_threshold", type=float, default=None,
        metavar="T", help=T_HELP,
    )
    upload.add_argument("--until", metavar="YYYY-MM-DD", help=UNTIL_HELP)
    upload.add_argument("--plain-output", help="also write the non-sensitive CSV part")
    plain_group = upload.add_mutually_exclusive_group()
    plain_group.add_argument(
        "--upload-plain", dest="upload_plain", action="store_true",
        help="upload the plain part through the core uploader (default)",
    )
    plain_group.add_argument(
        "--no-upload-plain", dest="upload_plain", action="store_false",
        help="use an existing physical dataset table",
    )
    upload.set_defaults(upload_plain=True)
    upload.add_argument("--table", help="existing physical table; requires --no-upload-plain")

    prune = commands.add_parser("prune", help="remove sensitive rows absent from the plain part")
    prune.add_argument("dataset", nargs="?")
    prune.add_argument("--plain", help="plain CSV exported after web anonymization")
    prune.add_argument("--core-plain", action="store_true", help="force the core plain export")
    prune.add_argument("--table", help="physical dataset table name")
    prune.add_argument("--until", metavar="YYYY-MM-DD", help=UNTIL_HELP)

    renew = commands.add_parser(
        "renew", help="stamp the same data with a new 'good until' date"
    )
    renew.add_argument("dataset", nargs="?")
    renew.add_argument("--until", metavar="YYYY-MM-DD", help=UNTIL_HELP)
    renew.add_argument("--table", help="physical dataset table name")

    grant = commands.add_parser("grant", help="wrap the current dataset key for a researcher")
    grant.add_argument("dataset", nargs="?")
    grant.add_argument("--to", dest="recipient")
    grant.add_argument("--yes", action="store_true", help="skip fingerprint confirmation")
    grant.add_argument("--table", help="physical dataset table name")

    revoke = commands.add_parser("revoke", help="revoke a researcher's sensitive wrap")
    revoke.add_argument("dataset", nargs="?")
    revoke.add_argument("--from", dest="recipient")
    revoke.add_argument("--rotate", action="store_true")
    revoke.add_argument("--table", help="physical dataset table name")
    revoke.add_argument(
        "--until", metavar="YYYY-MM-DD",
        help="with --rotate: " + UNTIL_HELP,
    )

    note = commands.add_parser(
        "note",
        help="record a signed version note from a dataset owner (no login needed)",
    )
    note.add_argument("text", help="the note, as the owner sent it (quote it)")

    fetch = commands.add_parser("fetch", help="download, decrypt, and join a dataset")
    fetch.add_argument("dataset")
    fetch.add_argument("-o", "--output", required=True)
    fetch.add_argument("--plain", help="plain CSV to join instead of the cached/core part")
    fetch.add_argument("--core-plain", action="store_true", help="force the core plain export")
    fetch.add_argument("--force", action="store_true")
    fetch.add_argument("--table", help="physical dataset table name")
    return parser


def _password(prompt):
    return getpass.getpass(prompt)


def _interactive(args):
    """Ask questions only when a person is at the keyboard (one function, for tests)."""
    return not args.no_input and sys.stdin.isatty()


def _missing(flag):
    return FairsealError(f"choose {flag} (or run in a terminal to be asked)")


def _ask_missing(args):
    """Before any password: fill what the owner left off, or fail as before."""
    from .prompts import Prompter, ask_dataset, ask_rotate, ask_until, ask_upload
    from .storage import FairsealStore

    prompter = Prompter()
    if args.command == "upload":
        missing = [args.data, args.dataset, args.sensitive, args.until]
        if not args.no_privacy:
            missing += [args.quasi, args.k_threshold, args.l_threshold, args.t_threshold]
        if any(value is None for value in missing):
            ask_upload(prompter, args)
        return
    if args.command in {"prune", "renew", "grant", "revoke"}:
        ask_dataset(prompter, args, FairsealStore(args.home))
    if args.command == "revoke":
        if args.until is None:
            ask_rotate(prompter, args)
        if args.rotate:
            ask_until(prompter, args, "the re-locked file")
    if args.command in {"prune", "renew"}:
        ask_until(prompter, args, "the new version")


def _pick_recipient(args, client):
    """After login: list the researchers the server knows for this dataset."""
    from .prompts import Prompter, pick_recipient
    from .storage import FairsealStore

    table = args.table or FairsealStore(args.home).resolve_dataset(args.dataset)[0]
    recipients = client.list_recipients(table).get("recipients", [])
    args.recipient = pick_recipient(Prompter(), recipients, args.command)


def _run(args):
    from .client import FairsealClient
    from .operations import FairsealOperations
    from .storage import FairsealStore

    if args.command != "note" and _interactive(args):
        _ask_missing(args)
    if args.command == "upload":
        for value, flag in ((args.data, "the CSV file"), (args.dataset, "--dataset"),
                            (args.sensitive, "--sensitive")):
            if value is None:
                raise _missing(flag)
    if args.command in {"prune", "renew", "grant", "revoke"} and args.dataset is None:
        raise _missing("the dataset")
    if (args.command in {"grant", "revoke"} and args.recipient is None
            and not _interactive(args)):
        raise _missing("--to" if args.command == "grant" else "--from")

    if args.command == "note":
        # Offline: checks the owner's signature locally; no server, no password.
        from .operations import FairsealOperations
        from .storage import FairsealStore

        return FairsealOperations(None, FairsealStore(args.home)).accept_note(args.text)
    # Check the owner's choices before asking for any password.
    if args.command == "upload" and not args.no_privacy:
        check_privacy_settings(args.k_threshold, args.l_threshold, args.t_threshold)
    if args.command in {"upload", "prune", "renew"} or (
        args.command == "revoke" and args.rotate
    ):
        check_until(args.until)
    elif args.command == "revoke" and args.until is not None:
        raise FairsealError("--until is only used with --rotate")
    email = args.email or input("FAIRDatabase email: ").strip()
    if not email:
        raise FairsealError("email is required")
    login_password = _password("FAIRDatabase login password: ")
    needs_key = args.command in {"init", "upload", "prune", "renew", "grant", "fetch"} or (
        args.command == "revoke" and args.rotate
    )
    key_password = None
    if needs_key:
        key_password = _password("Fairseal key password: ")
        if args.command == "init":
            confirmation = _password("Confirm Fairseal key password: ")
            if key_password != confirmation:
                raise FairsealError("key passwords do not match")
        if key_password == login_password:
            raise FairsealError("the key password must differ from the login password")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        raise FairsealError("timeout must be a positive finite number")
    client = FairsealClient(args.server, email, login_password, timeout=args.timeout)
    try:
        client.login()
        if args.command in {"grant", "revoke"} and args.recipient is None:
            _pick_recipient(args, client)
        operations = FairsealOperations(client, FairsealStore(args.home))
        if args.command == "init":
            return operations.init(
                key_password,
                login_password=login_password,
                reset=args.reset,
                assume_yes=args.yes,
            )
        if args.command == "upload":
            return operations.upload(
                args.data,
                args.dataset,
                args.sensitive,
                key_password,
                quasi_identifiers=args.quasi,
                privacy=not args.no_privacy,
                k_threshold=args.k_threshold,
                l_threshold=args.l_threshold,
                t_threshold=args.t_threshold,
                plain_output=args.plain_output,
                upload_plain=args.upload_plain,
                physical_table=args.table,
                valid_until=args.until,
            )
        if args.command == "prune":
            return operations.prune(
                args.dataset, key_password, plain_path=args.plain, core=args.core_plain,
                physical_table=args.table, valid_until=args.until,
            )
        if args.command == "renew":
            return operations.renew(
                args.dataset, key_password, valid_until=args.until,
                physical_table=args.table,
            )
        if args.command == "grant":
            return operations.grant(
                args.dataset, args.recipient, key_password, assume_yes=args.yes,
                physical_table=args.table,
            )
        if args.command == "revoke":
            return operations.revoke(
                args.dataset, args.recipient, key_password=key_password, rotate=args.rotate,
                physical_table=args.table, valid_until=args.until,
            )
        if args.command == "fetch":
            return operations.fetch(
                args.dataset,
                key_password,
                args.output,
                plain_path=args.plain,
                core=args.core_plain,
                overwrite=args.force,
                physical_table=args.table,
            )
    finally:
        client.session.close()
    return None


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        _run(args)
    except (ServerError, CoreIntegrationError) as exc:
        print(f"fairseal: {exc}", file=sys.stderr)
        return 1
    except FairsealError as exc:
        print(f"fairseal: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print("fairseal: local file operation failed", file=sys.stderr)
        return 1
    except ValueError:
        print("fairseal: invalid input or data", file=sys.stderr)
        return 1
    except Exception:
        print("fairseal: operation failed", file=sys.stderr)
        return 1
    return 0
