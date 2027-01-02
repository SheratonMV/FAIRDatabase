"""The Python plot maths must give the same numbers as the TypeScript edge function.

``ts_reference.json`` holds the edge function's output (its maths plus the
ml-matrix eigen-solver it uses) for one fixed 6-sample table. Map axes may come
out mirrored (eigenvectors have no fixed sign), so coordinates are compared up
to sign per axis.
"""
import json
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from src.visualization.compute import _numeric, bray_curtis, distance_matrix, pcoa

REF = json.loads((Path(__file__).parent / "ts_reference.json").read_text())


@pytest.mark.parametrize("key,metric,pseudo", [
    ("bray_curtis1", "bray_curtis", 1.0),
    ("aitchison1", "aitchison", 1.0),
    ("aitchison0.5", "aitchison", 0.5),
])
def test_matches_typescript(key, metric, pseudo):
    samples = np.array(REF["samples"])
    ref = REF["results"][key]
    dist = distance_matrix(samples, metric, pseudo)
    coords, explained = pcoa(dist)
    np.testing.assert_allclose(dist, ref["D"], atol=1e-12)
    np.testing.assert_allclose(explained, ref["explainedVariance"], atol=1e-9)
    c, r = np.array(coords), np.array(ref["coordinates"])
    for axis in range(2):
        err = min(np.abs(c[:, axis] - r[:, axis]).max(), np.abs(c[:, axis] + r[:, axis]).max())
        assert err < 1e-9


def test_bray_curtis_by_hand():
    # shared = min(1,0)+min(2,2)+min(3,1) = 3; totals 6 and 3 -> 1 - 6/9
    assert bray_curtis(np.array([1., 2, 3]), np.array([0., 2, 1])) == pytest.approx(1 / 3)
    assert bray_curtis(np.zeros(3), np.zeros(3)) == 0.0


@pytest.mark.parametrize("value,expected", [
    (3, 3.0), (Decimal("2.5"), 2.5), ("4.5", 4.5), ("12abc", 12.0), ("  7", 7.0),
    ("abc", 0.0), (None, 0.0), ("", 0.0), (float("nan"), 0.0), ("1e3", 1000.0), (".5", 0.5),
])
def test_cell_values_read_like_parsefloat(value, expected):
    assert _numeric(value) == expected
