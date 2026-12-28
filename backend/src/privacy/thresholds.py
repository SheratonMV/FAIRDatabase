"""The wizard's three group-privacy settings (k, l, t): checked, previewed, applied.

Rows are grouped by their quasi-identifier values (the columns an outsider could
know, such as age or sex). A whole group is removed if it is too small (k), too
uniform in a sensitive column (l), or too different from the whole dataset in a
sensitive column (t). The meaning matches the fairseal tool, so the same numbers
protect the same way in both places:

- k: every kept row shares its quasi-identifier values with at least k-1 other
  rows, so a group of exactly k rows is kept. Whole number, at least 2.
- l: each group's mixing score in every sensitive column must be above l
  (0 = everyone in the group has the same value). From 0 up to, not including, 1.
- t: each group's distance from the whole dataset must be at most t.
  From 0 up to, not including, 1.

There are no defaults: a default that looks safe can quietly protect nobody.
"""

from AnonyBiome.anonymization.enforce_privacy import enforce_privacy


def _number(raw, name):
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number.")
    if value != value:  # NaN
        raise ValueError(f"{name} must be a number.")
    return value


def parse_thresholds(form):
    """Read k, l, t from a submitted form; raise ValueError with a readable reason."""
    raw_k, raw_l, raw_t = (form.get(name, "").strip() for name in ("k", "l", "t"))
    if not raw_k or not raw_l or not raw_t:
        raise ValueError("Fill in all three settings: k, l and t.")
    try:
        k = int(raw_k)
    except ValueError:
        raise ValueError("k must be a whole number.")
    if k < 2:
        raise ValueError("k must be at least 2: with k = 1 every row passes, so no one is protected.")
    l = _number(raw_l, "l")
    if not 0 <= l < 1:
        raise ValueError("l must be from 0 up to (not including) 1: no group can score above 1.")
    t = _number(raw_t, "t")
    if not 0 <= t < 1:
        raise ValueError("t must be from 0 up to (not including) 1: with t = 1 every group passes.")
    return k, l, t


def apply_thresholds(df, quasi_idents, sens_attr, k, l, t):
    """Remove every group that fails k, l or t; return the rows that are kept."""
    # AnonyBiome keeps a group only if its size is strictly above its k setting,
    # so pass k-1 to keep groups of at least k rows (same as fairseal).
    return enforce_privacy(df, quasi_idents, sens_attr, t, k - 1, l)


def preview_counts(df, quasi_idents, sens_attr, k, l, t):
    """How many rows each rule would remove, without changing anything.

    Returns total rows, rows kept by k alone, and rows kept by all three rules.
    """
    sizes = df.groupby(quasi_idents, dropna=False)[quasi_idents[0]].transform("size")
    kept_by_k = int((sizes >= k).sum())
    kept_all = len(apply_thresholds(df, quasi_idents, sens_attr, k, l, t))
    return {"total": len(df), "kept_by_k": kept_by_k, "kept_all": kept_all}
