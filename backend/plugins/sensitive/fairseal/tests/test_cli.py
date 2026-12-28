from plugins.sensitive.fairseal.cli import build_parser


def test_upload_plain_is_default_and_can_be_disabled():
    parser = build_parser()
    args = parser.parse_args(["upload", "data.csv", "--dataset", "demo", "--sensitive", "secret"])
    assert args.upload_plain is True
    args = parser.parse_args([
        "upload", "data.csv", "--dataset", "demo", "--sensitive", "secret",
        "--no-upload-plain", "--table", "physical_p1",
    ])
    assert args.upload_plain is False
    assert args.table == "physical_p1"


def test_dataset_commands_accept_physical_table_override():
    parser = build_parser()
    for argv in (
        ["fetch", "demo", "-o", "out.csv", "--table", "physical_p1"],
        ["prune", "demo", "--table", "physical_p1"],
        ["grant", "demo", "--to", "user@example.test", "--table", "physical_p1"],
        ["revoke", "demo", "--from", "user@example.test", "--table", "physical_p1"],
    ):
        assert parser.parse_args(argv).table == "physical_p1"


def test_upload_without_k_stops_before_asking_for_passwords(monkeypatch, capsys):
    from plugins.sensitive.fairseal import cli

    def no_prompt(*args, **kwargs):
        raise AssertionError("asked for input before checking --k")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(cli, "_password", no_prompt)
    argv = ["--email", "u@example.test", "upload", "d.csv", "--dataset", "demo",
            "--sensitive", "secret", "--quasi", "age", "--until", "2099-01-01"]
    assert cli.main(argv) != 0
    assert "choose --k" in capsys.readouterr().err
    assert cli.main(argv + ["--k", "1"]) != 0
    assert "at least 2" in capsys.readouterr().err


def test_k_accepts_short_and_old_flag_names():
    parser = build_parser()
    base = ["upload", "d.csv", "--dataset", "demo", "--sensitive", "secret"]
    assert parser.parse_args(base + ["--k", "5"]).k_threshold == 5
    assert parser.parse_args(base + ["--k-threshold", "5"]).k_threshold == 5
    assert parser.parse_args(base).k_threshold is None


def test_upload_without_l_or_t_stops_before_asking_for_passwords(monkeypatch, capsys):
    from plugins.sensitive.fairseal import cli

    def no_prompt(*args, **kwargs):
        raise AssertionError("asked for input before checking privacy settings")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(cli, "_password", no_prompt)
    argv = ["--email", "u@example.test", "upload", "d.csv", "--dataset", "demo",
            "--sensitive", "secret", "--quasi", "age", "--k", "5", "--until", "2099-01-01"]
    assert cli.main(argv) != 0
    assert "choose --l" in capsys.readouterr().err
    assert cli.main(argv + ["--l", "0.3"]) != 0
    assert "choose --t" in capsys.readouterr().err


def test_l_and_t_accept_short_and_old_flag_names():
    parser = build_parser()
    base = ["upload", "d.csv", "--dataset", "demo", "--sensitive", "secret"]
    args = parser.parse_args(base + ["--l", "0.3", "--t-threshold", "0.4"])
    assert (args.l_threshold, args.t_threshold) == (0.3, 0.4)
    args = parser.parse_args(base)
    assert (args.l_threshold, args.t_threshold) == (None, None)


def test_commands_that_sign_stop_without_a_date_before_asking_for_passwords(
    monkeypatch, capsys
):
    from plugins.sensitive.fairseal import cli

    def no_prompt(*args, **kwargs):
        raise AssertionError("asked for input before checking --until")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(cli, "_password", no_prompt)
    base = ["--email", "u@example.test"]
    for argv in (
        ["upload", "d.csv", "--dataset", "demo", "--sensitive", "secret", "--no-privacy"],
        ["prune", "demo"],
        ["renew", "demo"],
        ["revoke", "demo", "--from", "x@example.test", "--rotate"],
    ):
        assert cli.main(base + argv) != 0
        assert "choose --until" in capsys.readouterr().err
    assert cli.main(base + ["renew", "demo", "--until", "2020-01-01"]) != 0
    assert "already in the past" in capsys.readouterr().err
    assert cli.main(base + ["revoke", "demo", "--from", "x@example.test",
                            "--until", "2099-01-01"]) != 0
    assert "only used with --rotate" in capsys.readouterr().err


def test_note_command_works_offline_without_any_prompt(monkeypatch, tmp_path, capsys):
    from plugins.sensitive.fairseal import cli
    from plugins.sensitive.fairseal.crypto import fingerprint, generate_identity, sign_version_note
    from plugins.sensitive.fairseal.storage import FairsealStore

    def no_prompt(*args, **kwargs):
        raise AssertionError("note asked for a login or password")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(cli, "_password", no_prompt)
    owner = generate_identity()
    FairsealStore(tmp_path).trust_key("owner-id", fingerprint(owner.public_key))
    note = sign_version_note(owner, "owner-id", "demo_p1", 3, "2099-01-01")
    assert cli.main(["--home", str(tmp_path), "note", note]) == 0
    assert FairsealStore(tmp_path).seen_versions() == {"demo_p1": 3}
    assert "older than 3 are refused" in capsys.readouterr().out
