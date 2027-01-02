"""Beta-diversity plot data computed in Flask (portable mode; no edge functions).

Python copy of the Supabase edge function
``supabase/functions/get-dataset-visualization/index.ts`` and the PCoA module
it imports (github.com/romanvaneldijk/pcoa-module, ``mod.ts``). It returns the
same JSON shape, so ``src/visualization/routes.py`` and the template need no
change.

What it computes, per dataset:

1. Each *column* after the sample-ID column is one sample; each row is one
   taxon (OTU). The first ``row_limit`` rows and ``column_limit`` columns are used.
2. How different every pair of samples is:
   * Bray-Curtis: 1 - 2 * (shared abundance) / (total of both samples); 0 means
     identical make-up, 1 means nothing in common.
   * Aitchison: add a pseudocount, take logs, centre each sample on its own mean
     log (centred log-ratio, CLR), then the straight-line distance between the
     two samples. Suited to relative (compositional) data.
3. A 2-D map of those distances (principal coordinates analysis, PCoA):
   squared distances are double-centred into a similarity matrix whose top two
   eigenvectors give each sample's x/y position; "explained variance" is each
   axis's share of the sum of positive eigenvalues, in percent.

Eigenvectors have no fixed sign, so an axis may come out mirrored compared with
the TypeScript version; distances between points and the percentages are the same.
"""
import math
import re
import time
from decimal import Decimal

import numpy as np
from psycopg2 import sql

MAX_ROW_LIMIT = 10000
MAX_COL_LIMIT = 200


class VisualizationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# The leading number JavaScript's parseFloat would read ("12.5abc" -> 12.5).
_LEADING_NUMBER = re.compile(r"[+-]?(Infinity|(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?)")


def _numeric(value):
    """Cell value as a number, 0 when it is not one (as the edge function did)."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float, Decimal)):
        out = float(value)
        return 0.0 if math.isnan(out) else out
    if value is None:
        return 0.0
    match = _LEADING_NUMBER.match(str(value).lstrip())
    if not match:
        return 0.0
    text = match.group(0)
    return float(text.replace("Infinity", "inf"))


def bray_curtis(a, b):
    total = a.sum() + b.sum()
    if a.sum() == 0 and b.sum() == 0:
        return 0.0
    return float(1 - 2 * np.minimum(a, b).sum() / total)


def clr(x, pseudocount=1.0):
    logs = np.log(x + pseudocount)
    return logs - logs.mean()


def aitchison(a, b, pseudocount=1.0):
    return float(np.sqrt(((clr(a, pseudocount) - clr(b, pseudocount)) ** 2).sum()))


def distance_matrix(samples, metric="bray_curtis", pseudocount=1.0):
    n = len(samples)
    out = np.zeros((n, n))
    for i in range(n):
        for j in range(i + 1, n):
            d = (aitchison(samples[i], samples[j], pseudocount) if metric == "aitchison"
                 else bray_curtis(samples[i], samples[j]))
            out[i, j] = out[j, i] = d
    return out


def pcoa(dist):
    """Classical multidimensional scaling; first two axes."""
    d2 = dist ** 2
    row_means = d2.mean(axis=1)
    total_mean = row_means.mean()
    b = -0.5 * (d2 - row_means[:, None] - row_means[None, :] + total_mean)
    values, vectors = np.linalg.eigh(b)          # b is symmetric
    order = np.argsort(values)[::-1]
    values, vectors = values[order], vectors[:, order]
    top = values[:2]
    coords = vectors[:, :2] * np.sqrt(np.abs(top))
    positive = values[values > 1e-10].sum()
    if not positive:
        # The edge function divides by zero here and JSON turns that into null.
        return coords.tolist(), [None, None]
    return coords.tolist(), [float(v / positive * 100) for v in top]


def dataset_visualization(conn, table_name, row_limit=50, column_limit=10,
                          metric="bray_curtis", pseudocount=1.0):
    """Same result as the edge function; raises ``VisualizationError``."""
    started = time.time()
    if not table_name:
        raise VisualizationError("please select a table")
    row_limit = min(max(1, int(row_limit)), MAX_ROW_LIMIT)
    column_limit = min(max(2, int(column_limit)), MAX_COL_LIMIT)
    pseudocount = float(pseudocount)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = '_fd' AND table_name = %s "
            "AND column_name NOT IN ('rowid') ORDER BY ordinal_position",
            (table_name,),
        )
        all_columns = [r[0] for r in cur.fetchall()]
        if not all_columns:
            raise VisualizationError(f"Table '{table_name}' not found in _fd schema", 404)
        data_columns = all_columns[1:column_limit + 1]
        if len(data_columns) < 2:
            raise VisualizationError("Cannot apply beta diversity with less than 2 columns")

        cur.execute(
            sql.SQL("SELECT {} FROM _fd.{} LIMIT %s").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in data_columns),
                sql.Identifier(table_name),
            ),
            (row_limit,),
        )
        rows = cur.fetchall()
    conn.commit()
    if not rows:
        raise VisualizationError("No data found in table", 404)

    # Rows are taxa, columns are samples: one vector per sample.
    samples = np.array([[_numeric(v) for v in row] for row in rows], dtype=float).T
    dist = distance_matrix(samples, metric, pseudocount)
    coords, explained = pcoa(dist)

    return {
        "success": True,
        "data": {
            "distance_matrix": dist.tolist(),
            "sample_names": data_columns,
            "row_count": len(rows),
            "column_count": len(data_columns),
            "total_columns_available": len(all_columns) - 1,
            "metric": metric,
            "pcoa_coordinates": coords,
            "explained_variance": explained,
        },
        "metadata": {
            "table_name": table_name,
            "processing_time_ms": int((time.time() - started) * 1000),
            "row_limit": row_limit,
            "column_limit": column_limit,
        },
    }
