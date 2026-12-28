import pandas as pd
import pytest

from plugins.sensitive.fairseal.dataset import (
    ROW_TAG,
    csv_bytes,
    join_dataset,
    prune_dataset,
    read_csv,
    split_dataset,
)


def _frame():
    return pd.DataFrame({
        "patient": ["p1", "p2", "p3"],
        "age": ["20", "30", "40"],
        "diagnosis": ["a", "b", "c"],
    })


def test_split_keeps_sensitive_values_out_of_plain_part():
    plain, sensitive = split_dataset(_frame(), ["diagnosis"], ["t1", "t2", "t3"])
    assert plain.columns.tolist() == [ROW_TAG, "patient", "age"]
    assert sensitive.columns.tolist() == [ROW_TAG, "diagnosis"]
    assert plain[ROW_TAG].tolist() == sensitive[ROW_TAG].tolist()
    assert "diagnosis" not in plain.columns
    assert plain[ROW_TAG].is_unique


def test_join_uses_tags_not_row_order():
    plain, sensitive = split_dataset(_frame(), ["diagnosis"], ["t1", "t2", "t3"])
    reordered = sensitive.iloc[::-1].reset_index(drop=True)
    reordered = reordered[[c for c in reordered.columns if c != ROW_TAG] + [ROW_TAG]]
    joined = join_dataset(plain, reordered)
    assert joined["patient"].tolist() == ["p1", "p2", "p3"]
    assert joined["diagnosis"].tolist() == ["a", "b", "c"]
    assert ROW_TAG in joined.columns


def test_prune_keeps_only_sensitive_rows_surviving_plain_part():
    plain, sensitive = split_dataset(_frame(), ["diagnosis"], ["t1", "t2", "t3"])
    surviving = plain.iloc[[0, 2]].copy()
    pruned = prune_dataset(surviving, sensitive)
    assert pruned[ROW_TAG].tolist() == ["t1", "t3"]
    assert pruned["diagnosis"].tolist() == ["a", "c"]
    assert join_dataset(surviving, pruned)["diagnosis"].tolist() == ["a", "c"]


def test_join_rejects_duplicate_tags_and_overlapping_columns():
    plain, sensitive = split_dataset(_frame(), ["diagnosis"], ["t1", "t2", "t3"])
    duplicate = sensitive.copy()
    duplicate.loc[1, ROW_TAG] = duplicate.loc[0, ROW_TAG]
    with pytest.raises(ValueError):
        join_dataset(plain, duplicate)
    overlapping = sensitive.drop(columns=["diagnosis"]).assign(age="99")
    with pytest.raises(ValueError):
        join_dataset(plain, overlapping)


def test_csv_round_trip_preserves_sensitive_values_and_allows_plain_tags():
    plain, sensitive = split_dataset(_frame(), ["diagnosis"], ["t1", "t2", "t3"])
    restored = read_csv(csv_bytes(sensitive), allow_row_tag=True)
    pd.testing.assert_frame_equal(restored, sensitive)
    with pytest.raises(ValueError):
        read_csv(csv_bytes(sensitive))


def test_optional_dtype_inference_for_privacy_checks():
    frame = read_csv(b"value\n1\n2\n", infer_dtypes=True)
    assert pd.api.types.is_numeric_dtype(frame["value"])
