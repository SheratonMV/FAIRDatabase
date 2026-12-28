"""The step-by-step questions `fairseal` asks when the owner leaves options off."""
import argparse

import pandas as pd
import pytest

from plugins.sensitive.fairseal import cli, prompts
from plugins.sensitive.fairseal.errors import FairsealError


def _prompter(answers):
    said = []
    queue = iter(answers)
    return prompts.Prompter(input_fn=lambda q: next(queue), output_fn=said.append), said


def _csv(tmp_path):
    # Two crowds on (age_band, sex): six rows of 40-59/F, one row alone (60+/M).
    rows = ["patient_id,age_band,sex,otu_1,diagnosis"]
    rows += [f"P{i},40-59,F,0.{i},{'IBD' if i % 2 else 'none'}" for i in range(6)]
    rows += ["P9,60+,M,0.9,IBD"]
    path = tmp_path / "gut study.csv"
    path.write_text("\n".join(rows) + "\n")
    return str(path)


def _upload_args(path, **overrides):
    values = dict(
        data=path, dataset=None, sensitive=None, quasi=None, no_privacy=False,
        k_threshold=None, l_threshold=None, t_threshold=None, until=None,
    )
    values.update(overrides)
    return argparse.Namespace(**values)


def test_columns_are_picked_by_number_range_or_name():
    choices = ["age", "sex", "region", "dx"]
    assert prompts._pick_columns("1,3", choices) == ["age", "region"]
    assert prompts._pick_columns("2-3, dx", choices) == ["sex", "region", "dx"]
    with pytest.raises(FairsealError, match="not in the list"):
        prompts._pick_columns("7", choices)
    with pytest.raises(FairsealError, match="neither"):
        prompts._pick_columns("postcode", choices)


def test_until_takes_a_date_or_a_number_of_days(monkeypatch):
    import datetime

    monkeypatch.setattr(prompts, "_today", lambda: datetime.date(2027, 1, 1))
    monkeypatch.setattr("plugins.sensitive.fairseal.expiry._today",
                        lambda: datetime.date(2027, 1, 1))
    assert prompts.parse_until("90") == "2027-04-01"
    assert prompts.parse_until("2027-02-01") == "2027-02-01"
    with pytest.raises(FairsealError, match="in the past"):
        prompts.parse_until("2026-01-01")


def test_upload_walkthrough_fills_every_choice_and_shows_rows_removed(tmp_path):
    path = _csv(tmp_path)
    args = _upload_args(path)
    prompter, said = _prompter([
        "",        # dataset name: take the suggestion from the file name
        "4",       # lock: diagnosis
        "1-2",     # outsider-known: age_band, sex
        "1",       # K too small: re-asked
        "2", "0", "0.9",
        "y",       # keep settings
        "2099-01-01",
        "y",       # upload now
    ])
    prompts.ask_upload(prompter, args)
    assert (args.dataset, args.sensitive, args.quasi) == ("gut_study", "diagnosis",
                                                         "age_band,sex")
    assert (args.k_threshold, args.l_threshold, args.t_threshold) == (2, 0.0, 0.9)
    assert args.until == "2099-01-01"
    text = "\n".join(said)
    # The lone 60+/M row is the one K removes; the patient ID is never offered.
    assert "groups smaller than K=2: 1 of 7 rows" in text
    assert "  1  patient_id" not in text
    assert "--k 2 --l 0 --t 0.9 --until 2099-01-01" in text


def test_owner_can_change_settings_after_seeing_the_cost(tmp_path):
    args = _upload_args(_csv(tmp_path), dataset="d", sensitive="diagnosis",
                        quasi="age_band,sex", until="2099-01-01")
    prompter, said = _prompter(["7", "0", "0.9", "c", "2", "0", "0.9", "y", "y"])
    prompts.ask_upload(prompter, args)
    assert args.k_threshold == 2
    assert "rows left to upload: 0 of 7" in "\n".join(said)


def test_saying_no_at_the_summary_sends_nothing(tmp_path):
    args = _upload_args(_csv(tmp_path), dataset="d", sensitive="diagnosis",
                        quasi="age_band,sex", k_threshold=2, l_threshold=0.0,
                        t_threshold=0.9)
    prompter, _ = _prompter(["2099-01-01", "n"])
    with pytest.raises(FairsealError, match="nothing was sent"):
        prompts.ask_upload(prompter, args)


def test_grant_offers_only_people_who_are_ready():
    recipients = [
        {"kind": "owner", "email": "me@x.test", "fingerprint": "f0"},
        {"kind": "grantee", "email": "has@x.test", "fingerprint": "f1", "has_wrap": True},
        {"kind": "grantee", "email": "nokey@x.test", "fingerprint": None},
        {"kind": "grantee", "email": "ready@x.test", "fingerprint": "f3"},
    ]
    prompter, said = _prompter(["1"])
    assert prompts.pick_recipient(prompter, recipients, "grant") == "ready@x.test"
    assert any("fairseal init first" in line for line in said)
    prompter, _ = _prompter(["1"])
    assert prompts.pick_recipient(prompter, recipients, "revoke") == "has@x.test"
    with pytest.raises(FairsealError, match="nobody is waiting"):
        prompts.pick_recipient(_prompter([])[0], recipients[:3], "grant")


def test_scripts_still_get_errors_not_questions(monkeypatch, capsys):
    def no_prompt(*args, **kwargs):
        raise AssertionError("asked a question in a script")

    monkeypatch.setattr("builtins.input", no_prompt)
    monkeypatch.setattr(cli, "_password", no_prompt)
    monkeypatch.setattr(cli, "_interactive", lambda args: False)
    assert cli.main(["--email", "u@x.test", "upload", "d.csv"]) != 0
    assert "choose --dataset" in capsys.readouterr().err
    assert cli.main(["--email", "u@x.test", "grant", "demo"]) != 0
    assert "choose --to" in capsys.readouterr().err
    assert cli.main(["--email", "u@x.test", "renew"]) != 0
    assert "choose the dataset" in capsys.readouterr().err


def test_no_input_flag_turns_questions_off(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    args = cli.build_parser().parse_args(["--no-input", "renew", "demo"])
    assert cli._interactive(args) is False
