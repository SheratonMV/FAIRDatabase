"""The three privacy settings `fairseal upload` asks for, explained and checked.

Kept free of crypto and network imports so `--help` works anywhere. The uploader
must choose every setting knowingly: there are no defaults, because a default that
looks safe can silently protect nobody.

How AnonyBiome applies them (AnonyBiome/anonymization/enforce_privacy.py): rows are
grouped into "crowds" that share the same --quasi values; a whole crowd is removed
if it is too small (k), too uniform in a secret column (l), or too different from
the whole dataset in a secret column (t).
"""

from .errors import FairsealError


K_HELP = (
    "Required. The smallest crowd each person must hide in. Look only at the "
    "columns an outsider could know about someone (the --quasi columns, e.g. age, "
    "sex, postcode). Every row must share those exact values with at least K-1 other "
    "rows; rows that stand out are removed before anything is uploaded. Example: "
    "with --k 5, anyone who knows a person's age, sex and postcode still finds at "
    "least 5 matching rows and cannot tell which one is that person. Higher K = "
    "safer but fewer rows kept. Many health-data guidelines use 5 or more. "
    "Whole number, at least 2 (K=1 removes nothing)."
)

L_HELP = (
    "Required. How mixed the secret values must be inside each crowd, from 0 to 1. "
    "A big crowd still leaks if everyone in it has the same diagnosis: knowing "
    "which crowd a person is in then reveals their diagnosis. The score is 0 when "
    "everyone in a crowd has the same value and 1 when the crowd holds every value "
    "seen in the whole column, in equal shares. Example: a column with 4 possible "
    "diagnoses; a crowd split evenly between 2 of them scores 0.5. Each crowd must "
    "score above L. --l 0 removes only crowds where everyone shares one value; "
    "higher L = safer but fewer rows kept. Number from 0 up to (not including) 1."
)

T_HELP = (
    "Required. How far a crowd's secret values may drift from the whole dataset, "
    "from 0 to 1. A mixed crowd still leaks if, say, 90%% of it has a disease while "
    "only 10%% of everyone does: being in that crowd makes it likely you have it. "
    "For that yes/no example the distance is 0.8 (90%% - 10%%). For numbers (e.g. "
    "a lab value) it measures how far the crowd's values are shifted along the "
    "range, 0 = same spread as everyone, 1 = as far apart as possible. Each crowd "
    "must be at most T away. Lower T = safer but fewer rows kept; --t 0 demands "
    "every crowd look exactly like the whole dataset. Number from 0 up to (not including) 1 "
    "(T=1 removes nothing)."
)


def _plain(text):
    """argparse needs %% for a literal %; error messages do not."""
    return text.replace("%%", "%")


def _missing(flag, text):
    return FairsealError(
        f"choose {flag}: " + _plain(text).removeprefix("Required. ")
        + " Use --no-privacy only if the data was already checked elsewhere."
    )


def check_k(value):
    if value is None:
        raise _missing("--k", K_HELP)
    if isinstance(value, bool) or not isinstance(value, int):
        raise FairsealError("--k must be a whole number")
    if value < 2:
        raise FairsealError(
            "--k must be at least 2: with K=1 every row passes, so no row is protected"
        )
    return value


def _number(value, flag):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FairsealError(f"{flag} must be a number")
    if value != value:  # NaN
        raise FairsealError(f"{flag} must be a number")
    return float(value)


def check_l(value):
    if value is None:
        raise _missing("--l", L_HELP)
    value = _number(value, "--l")
    if not 0 <= value < 1:
        raise FairsealError(
            "--l must be from 0 up to (not including) 1: a crowd must score above L, "
            "and no crowd can score above 1"
        )
    return value


def check_t(value):
    if value is None:
        raise _missing("--t", T_HELP)
    value = _number(value, "--t")
    if not 0 <= value < 1:
        raise FairsealError(
            "--t must be from 0 up to (not including) 1: with T=1 every crowd passes, "
            "so nothing is protected"
        )
    return value


def check_privacy_settings(k, l, t):
    """Check all three before any password prompt, upload or file split."""
    return check_k(k), check_l(l), check_t(t)
