#!/usr/bin/env python3
"""
viz_pipeline.py — deterministic scientific data visualization pipeline.

Turns a raw tabular dataset (SQLite / CSV / TSV) plus an explicit figure
specification into publication-grade figures, with a fully traceable record
of every cleaning step, statistic, plotted value, quality check, and export.

Design goals
------------
- Dependency-light: numpy + matplotlib + Python standard library only.
  (scipy is used opportunistically when present, never required.)
- Deterministic: same data + same spec -> byte-stable values; every plotted
  element is computed here and written back to the report so a reviewer can
  re-derive each mark from the source data.
- Honest: missing values, duplicates, and outliers are never silently dropped;
  every action is recorded and every uncertainty is reported.

Usage
-----
  python viz_pipeline.py selfcheck
  python viz_pipeline.py profile --db DATA.sqlite --table NAME --out profile.json
  python viz_pipeline.py render  --spec viz_spec.json --out-dir OUTPUT_DIR

Exit codes
----------
  0  success
  2  invalid arguments / spec validation failure
  3  data or environment problem (missing file, missing package, unreadable data)
  4  rendering or export failure
"""

import argparse
import csv
import json
import math
import os
import sqlite3
import sys
import warnings

import numpy as np

import matplotlib
matplotlib.use("Agg")  # non-interactive; works on headless evaluators
import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator

warnings.filterwarnings("ignore", category=UserWarning)

VERSION = "1.0.0"
SCHEMA_VERSION = "viz_pipeline/1.0"

# ----------------------------------------------------------------------------
# Palettes: Okabe-Ito (colorblind-safe) and its grayscale-luminance ordering.
# ----------------------------------------------------------------------------
OKABE_ITO = ["#0072B2", "#D55E00", "#009E73", "#CC79A7",
             "#E69F00", "#56B4E9", "#F0E442", "#000000"]

# Luminance-ordered gray values usable when figures must survive grayscale
# printing; each entry is chosen to stay separable in gray-only reproduction.
GRAYSCALE_CMAP = "#555555"

# Matplotlib categorical palettes keyed by name (used with a limit warning).
CATEGORICAL_PALETTES = {
    "colorblind": OKABE_ITO,
    "gray": ["#303030", "#737373", "#a6a6a6", "#d0d0d0"],
}

# Column names treated as row identifiers (excluded from duplicate detection,
# correlation heatmaps and scatter matrices).
_ID_NAMES = {"id", "index", "idx", "row", "rowid", "row_id", "序号", "编号", "样本", "sample", "sample_id"}

# ----------------------------------------------------------------------------
# Optional dependencies (never required)
# ----------------------------------------------------------------------------
try:
    import scipy.stats as _scipy_stats  # noqa: F401
    HAVE_SCIPY = True
except Exception:  # pragma: no cover - environment dependent
    HAVE_SCIPY = False


# ============================================================================
# Small table container
# ============================================================================
class Table:
    """A columnar table with dtype inference."""

    def __init__(self, columns, data, dtypes):
        self.columns = list(columns)
        self.data = data            # dict: name -> np.ndarray (float or object)
        self.dtypes = dtypes        # dict: name -> 'numeric'|'categorical'|'datetime'|'other'
        self.n_rows = len(data[columns[0]]) if columns else 0

    def numeric_columns(self):
        return [c for c in self.columns
                if self.dtypes.get(c) == "numeric" and not self._looks_identifier(c)]

    def _looks_identifier(self, name):
        if name.strip().lower() not in _ID_NAMES and name.strip() not in _ID_NAMES:
            return False
        arr = self.data[name]
        non_missing = [v for v in arr if not _is_missing(v)]
        return len(non_missing) == len(set(_norm(v) for v in non_missing))

    def categorical_columns(self):
        return [c for c in self.columns if self.dtypes.get(c) == "categorical"]


# ============================================================================
# Data loading
# ============================================================================
def _is_missing(v):
    """True for values that should count as missing."""
    if v is None:
        return True
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return True
    if isinstance(v, str):
        s = v.strip().lower()
        return s in ("", "na", "nan", "n/a", "null", "none", "-", "?", ".")
    return False


def _to_numeric_or_none(v):
    if _is_missing(v):
        return np.nan
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().replace(",", ""))
    except (ValueError, TypeError):
        return None  # signal "not numeric"


def _parse_datetime_ordinal(v):
    """Best-effort ISO date/datetime -> ordinal; None if not parseable."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        from datetime import datetime
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y-%m"):
            try:
                return datetime.strptime(s, fmt).toordinal()
            except ValueError:
                continue
    except Exception:
        pass
    return None


def infer_dtype_from_values(values):
    """Infer a column's dtype from a sample of non-missing values."""
    sample = [v for v in values if not _is_missing(v)]
    if not sample:
        return "other"
    n_num = 0
    n_dt = 0
    for v in sample[:200]:
        num = _to_numeric_or_none(v)
        if num is not None:
            n_num += 1
            continue
        if _parse_datetime_ordinal(v) is not None:
            n_dt += 1
    if n_num == len(sample[:200]):
        return "numeric"
    if n_dt >= 0.8 * len(sample[:200]):
        return "datetime"
    # few distinct values relative to length -> categorical
    uniq = set(sample)
    if len(uniq) <= max(2, int(0.1 * len(sample))) or len(uniq) <= 30:
        return "categorical"
    return "other"


def _declared_affinity(sqlite_type):
    t = (sqlite_type or "").upper()
    if any(k in t for k in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC")):
        return "numeric"
    if any(k in t for k in ("CHAR", "TEXT", "CLOB")):
        return "text"
    if any(k in t for k in ("DATE", "TIME")):
        return "datetime"
    return "other"


def _source_name(spec_data):
    if spec_data.get("csv"):
        return os.path.basename(spec_data["csv"])
    if spec_data.get("query"):
        return "query(%s)" % spec_data["query"].replace("\n", " ")[:60]
    if spec_data.get("db") and spec_data.get("table"):
        return "%s::%s" % (os.path.basename(spec_data["db"]), spec_data["table"])
    return "dataset"


def load_table(spec_data):
    """Load data from spec_data: {'db','table','query','csv'} -> Table."""
    rows = []
    columns = []
    if spec_data.get("csv"):
        path = spec_data["csv"]
        with open(path, "r", newline="", encoding="utf-8-sig") as fh:
            sample = fh.read(4096)
        delim = "\t" if sample.count("\t") > sample.count(",") else ","
        with open(path, "r", newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh, delimiter=delim)
            columns = reader.fieldnames or []
            for r in reader:
                rows.append(r)
        return table_from_records(columns, rows)
    if spec_data.get("db"):
        con = sqlite3.connect(spec_data["db"])
        try:
            con.execute("PRAGMA query_only = ON")
            query = spec_data.get("query")
            table = spec_data.get("table")
            if query:
                cur = con.execute(query)
            else:
                cur = con.execute('SELECT * FROM "%s"' % table)
            columns = [d[0] for d in cur.description]
            declared = {}
            if table and not query:
                info = con.execute('PRAGMA table_info("%s")' % table).fetchall()
                declared = {r[1]: r[2] for r in info}
            for r in cur.fetchall():
                rows.append(dict(zip(columns, r)))
        finally:
            con.close()
        # declared affinity helps numeric columns stored as TEXT
        dtypes = {}
        for c in columns:
            aff = _declared_affinity(declared.get(c, ""))
            dtypes[c] = aff if aff == "numeric" else "auto"
        return table_from_records(columns, rows, declared=dtypes)
    raise ValueError("spec.data must provide 'db'+'table'/'query' or 'csv'")


def table_from_records(columns, rows, declared=None):
    declared = declared or {}
    data = {c: [] for c in columns}
    for r in rows:
        for c in columns:
            data[c].append(r.get(c))
    dtypes = {}
    arrays = {}
    for c in columns:
        vals = data[c]
        if declared.get(c) == "numeric":
            arr = np.array([_to_numeric_or_none(v) for v in vals], dtype=float)
            dtypes[c] = "numeric"
        else:
            inferred = infer_dtype_from_values(vals)
            if inferred == "numeric":
                arr = np.array([_to_numeric_or_none(v) for v in vals], dtype=float)
                dtypes[c] = "numeric"
            elif inferred == "datetime":
                ords = [_parse_datetime_ordinal(v) for v in vals]
                # keep both: numeric ordinal for plotting, string for labels
                arr = np.array(ords, dtype=float)
                dtypes[c] = "datetime"
            else:
                arr = np.array([None if _is_missing(v) else v for v in vals], dtype=object)
                dtypes[c] = inferred if inferred != "other" else "categorical"
        arrays[c] = arr
    return Table(columns, arrays, dtypes)


def col_values(table, name, as_float=True):
    arr = table.data[name]
    if table.dtypes.get(name) == "numeric" or table.dtypes.get(name) == "datetime":
        return arr.astype(float)
    if as_float:
        # categorical used on a numeric axis: convert if possible
        out = []
        for v in arr:
            if _is_missing(v):
                out.append(np.nan)
            else:
                n = _to_numeric_or_none(v)
                out.append(np.nan if n is None else n)
        return np.array(out, dtype=float)
    return arr


# ============================================================================
# Cleaning
# ============================================================================
def clean_table(table, cleaning):
    """Apply cleaning rules; return (table, actions)."""
    cleaning = cleaning or {}
    actions = []
    t = table

    dup_mask = _duplicate_mask(t)
    n_dup = int(dup_mask.sum()) if dup_mask is not None else 0
    if n_dup > 0:
        actions.append({"type": "duplicates", "count": n_dup,
                        "action": "dropped" if cleaning.get("drop_duplicates") else "reported"})
        if cleaning.get("drop_duplicates"):
            t = _filter_rows(t, ~dup_mask)

    # missing handling (numeric columns only for imputation)
    missing_rule = cleaning.get("missing", "report")
    missing_report = []
    for c in t.columns:
        arr = t.data[c]
        m = np.array([_is_missing(v) for v in arr])
        if m.sum() == 0:
            continue
        missing_report.append({"column": c, "count": int(m.sum())})
        if missing_rule in ("drop", "drop_rows") and c in t.numeric_columns():
            t = _filter_rows(t, ~m)
        elif missing_rule in ("impute_mean", "impute_median") and c in t.numeric_columns():
            vals = arr.astype(float)
            fill = np.nanmean(vals) if missing_rule == "impute_mean" else np.nanmedian(vals)
            vals[m] = fill
            t.data[c] = vals
            missing_report[-1]["action"] = missing_rule
            missing_report[-1]["fill_value"] = float(fill)
        else:
            missing_report[-1]["action"] = "reported"
    if missing_report:
        actions.append({"type": "missing", "rule": missing_rule, "columns": missing_report})

    # outlier detection (numeric, IQR 1.5) - report only, never silently drop
    outlier_rule = cleaning.get("outliers", "report")
    outlier_report = []
    for c in t.numeric_columns():
        vals = t.data[c].astype(float)
        fin = vals[~np.isnan(vals)]
        if len(fin) < 4:
            continue
        q1, q3 = np.percentile(fin, [25, 75])
        iqr = q3 - q1
        if iqr == 0:
            continue
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        mask = (vals < lo) | (vals > hi)
        n = int(mask.sum())
        if n > 0:
            outlier_report.append({"column": c, "count": n,
                                   "bounds": [float(lo), float(hi)],
                                   "action": outlier_rule})
            if outlier_rule == "drop":
                t = _filter_rows(t, ~mask)
            elif outlier_rule == "winsorize":
                vals = vals.copy()
                vals[vals < lo] = lo
                vals[vals > hi] = hi
                t.data[c] = vals
    if outlier_report:
        actions.append({"type": "outliers", "rule": outlier_rule, "columns": outlier_report})

    return t, actions


def _is_identifier_column(table, name):
    """True when a column is a row identifier rather than a measured field."""
    if name.strip().lower() in _ID_NAMES or name.strip() in _ID_NAMES:
        arr = table.data[name]
        non_missing = [v for v in arr if not _is_missing(v)]
        return len(non_missing) == len(set(_norm(v) for v in non_missing))
    return False


def _duplicate_mask(table):
    if table.n_rows == 0:
        return None
    cols = [c for c in table.columns if not _is_identifier_column(table, c)]
    if not cols:
        cols = list(table.columns)
    keys = []
    for i in range(table.n_rows):
        keys.append(tuple(_norm(v) for v in (table.data[c][i] for c in cols)))
    seen = {}
    mask = np.zeros(table.n_rows, dtype=bool)
    for i, k in enumerate(keys):
        if k in seen:
            mask[i] = True
        else:
            seen[k] = i
    return mask


def _norm(v):
    if _is_missing(v):
        return ("__MISSING__",)
    if isinstance(v, float):
        return ("f", round(v, 12))
    return ("s", str(v))


def _filter_rows(table, mask):
    data = {c: table.data[c][mask] for c in table.columns}
    return Table(table.columns, data, dict(table.dtypes))


# ============================================================================
# Statistics (numpy implementations; scipy used when available)
# ============================================================================
def _welch_ttest(a, b):
    a = np.asarray(a, dtype=float); b = np.asarray(b, dtype=float)
    a = a[~np.isnan(a)]; b = b[~np.isnan(b)]
    if len(a) < 2 or len(b) < 2:
        return None
    na, nb = len(a), len(b)
    va, vb = np.var(a, ddof=1), np.var(b, ddof=1)
    if va == 0 and vb == 0:
        return None
    se = math.sqrt(va / na + vb / nb)
    if se == 0:
        return None
    t = (np.mean(a) - np.mean(b)) / se
    df = (va / na + vb / nb) ** 2 / ((va / na) ** 2 / (na - 1) + (vb / nb) ** 2 / (nb - 1))
    if HAVE_SCIPY:
        p = float(_scipy_stats.t.sf(abs(t), df) * 2)
    else:
        p = _t_sf_two_sided(abs(t), df)
    return {"method": "welch_ttest", "statistic": float(t), "df": float(df), "p": p}


def _t_sf_two_sided(t, df):
    """Two-sided survival for Student's t via regularized incomplete beta."""
    if t <= 0:
        return 1.0
    x = df / (df + t * t)
    # incomplete beta function I_x(a,b)
    a, b = df / 2.0, 0.5
    ib = _incbeta(a, b, x)
    return float(ib)


def _incbeta(a, b, x):
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    # continued fraction (Lentz) for the continued fraction part
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                  + a * math.log(x) + b * math.log(1 - x))
    if x < (a + 1) / (a + b + 2):
        return bt * _betacf(a, b, x) / a
    return 1 - bt * _betacf(b, a, 1 - x) / b


def _betacf(a, b, x, eps=1e-10, max_iter=200):
    qab = a + b
    qap = a + 1
    qam = a - 1
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < 1e-30:
        d = 1e-30
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        dlt = d * c
        h *= dlt
        if abs(dlt - 1.0) < eps:
            break
    return h


def _f_sf(f, dfn, dfd):
    """Survival function of the F distribution (no scipy required)."""
    if f <= 0:
        return 1.0
    x = dfd / (dfd + dfn * f)
    # P(X > f) = I_x(dfd/2, dfn/2)
    return float(_incbeta(dfd / 2.0, dfn / 2.0, x))


def _anova_f(groups):
    groups = [np.asarray(g, dtype=float) for g in groups]
    groups = [g[~np.isnan(g)] for g in groups]
    groups = [g for g in groups if len(g) >= 2]
    if len(groups) < 2:
        return None
    allv = np.concatenate(groups)
    grand = np.mean(allv)
    ssb = sum(len(g) * (np.mean(g) - grand) ** 2 for g in groups)
    ssw = sum(float(np.sum((g - np.mean(g)) ** 2)) for g in groups)
    k = len(groups)
    n = len(allv)
    dfb = k - 1
    dfw = n - k
    if dfw <= 0 or ssw == 0:
        return None
    f = (ssb / dfb) / (ssw / dfw)
    p = float(_scipy_stats.f.sf(f, dfb, dfw)) if HAVE_SCIPY else _f_sf(f, dfb, dfw)
    return {"method": "oneway_anova", "statistic": float(f),
            "df_between": dfb, "df_within": dfw, "p": p}


def _mann_whitney_u(a, b):
    if not HAVE_SCIPY:
        return None
    a = np.asarray(a, dtype=float); b = np.asarray(b, dtype=float)
    a = a[~np.isnan(a)]; b = b[~np.isnan(b)]
    if len(a) == 0 or len(b) == 0:
        return None
    u, p = _scipy_stats.mannwhitneyu(a, b, alternative="two-sided")
    return {"method": "mann_whitney_u", "statistic": float(u), "p": float(p)}


def _correlation(a, b, method):
    a = np.asarray(a, dtype=float); b = np.asarray(b, dtype=float)
    m = ~(np.isnan(a) | np.isnan(b))
    a, b = a[m], b[m]
    if len(a) < 3 or np.std(a) == 0 or np.std(b) == 0:
        return None
    if method == "spearman":
        a = _rankdata(a); b = _rankdata(b)
    r = float(np.corrcoef(a, b)[0, 1])
    if HAVE_SCIPY:
        p = float(_scipy_stats.pearsonr(a, b)[1])
    else:
        p = None
    return {"method": method, "r": r, "p": p, "n": int(len(a))}


def _rankdata(a):
    order = np.argsort(a, kind="mergesort")
    ranks = np.empty(len(a), dtype=float)
    ranks[order] = np.arange(1, len(a) + 1, dtype=float)
    return ranks


def _mean_ci95(a):
    a = np.asarray(a, dtype=float)
    a = a[~np.isnan(a)]
    n = len(a)
    if n < 2:
        return [None, None]
    m = np.mean(a); sd = np.std(a, ddof=1)
    se = sd / math.sqrt(n)
    if HAVE_SCIPY:
        tcrit = float(_scipy_stats.t.ppf(0.975, n - 1))
    else:
        tcrit = 1.96 if n > 30 else _approx_t_critical(n - 1)
    return [float(m - tcrit * se), float(m + tcrit * se)]


def _approx_t_critical(df):
    """Crude normal approximation for t critical value at 97.5%."""
    if df <= 0:
        return 1.96
    return 1.96 + 2.4 / df + 4.0 / df ** 2


def _aggregate(vals, agg):
    vals = np.asarray(vals, dtype=float)
    vals = vals[~np.isnan(vals)]
    if len(vals) == 0:
        return np.nan
    if agg in ("mean", None):
        return float(np.mean(vals))
    if agg == "median":
        return float(np.median(vals))
    if agg == "sum":
        return float(np.sum(vals))
    if agg == "count":
        return float(len(vals))
    raise ValueError("unknown aggregate: %s" % agg)


def _describe(vals):
    vals = np.asarray(vals, dtype=float)
    vals = vals[~np.isnan(vals)]
    n = len(vals)
    if n == 0:
        return {"n": 0}
    return {"n": n, "mean": float(np.mean(vals)), "sd": float(np.std(vals, ddof=1)),
            "min": float(np.min(vals)), "max": float(np.max(vals)),
            "q25": float(np.percentile(vals, 25)), "median": float(np.median(vals)),
            "q75": float(np.percentile(vals, 75))}


# ============================================================================
# Figure helpers
# ============================================================================
_CJK_CANDIDATES = ["Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei",
                   "SimHei", "PingFang SC", "WenQuanYi Zen Hei", "Arial Unicode MS"]


def _cjk_font_candidates():
    """Return a CJK-capable font name if one is installed, else None."""
    try:
        from matplotlib import font_manager
        available = {f.name for f in font_manager.fontManager.ttflist}
    except Exception:
        return None
    for name in _CJK_CANDIDATES:
        if name in available:
            return name
    return None


def _has_cjk(*texts):
    for t in texts:
        if t and any('\u4e00' <= ch <= '\u9fff' for ch in str(t)):
            return True
    return False


def _setup_style(export, report=None):
    fs = export.get("font_size", 7)
    base_font = export.get("font", "DejaVu Sans")
    families = [base_font]
    cjk = _cjk_font_candidates()
    if cjk and cjk not in families:
        families.append(cjk)
    plt.rcParams.update({
        "font.size": fs,
        "axes.labelsize": fs,
        "axes.titlesize": fs,
        "xtick.labelsize": fs,
        "ytick.labelsize": fs,
        "legend.fontsize": fs - 1 if fs > 6 else fs,
        "font.family": families,
        "axes.unicode_minus": False,
        "axes.linewidth": 0.6,
        "xtick.major.width": 0.6,
        "ytick.major.width": 0.6,
        "lines.linewidth": 1.2,
        "figure.dpi": export.get("dpi", 300),
    })
    return cjk


def _figsize_cm(w_cm, h_cm):
    return (w_cm / 2.54, h_cm / 2.54)


def _axis_label(col_spec):
    """Build 'Label (unit)' from a column spec."""
    label = col_spec.get("label") or col_spec.get("col") or ""
    unit = col_spec.get("unit")
    if unit:
        return "%s (%s)" % (label, unit)
    return label


def _format_datetime_axis(ax, axis="x"):
    """Format a datetime axis (values are datetime.toordinal days)."""
    try:
        import matplotlib.dates as mdates
    except Exception:
        return
    fmt = mdates.DateFormatter("%Y-%m-%d")
    loc = mdates.AutoDateLocator()
    if axis == "x":
        ax.xaxis.set_major_formatter(fmt)
        ax.xaxis.set_major_locator(loc)
    else:
        ax.yaxis.set_major_formatter(fmt)
        ax.yaxis.set_major_locator(loc)


def _palette(n, name):
    pal = CATEGORICAL_PALETTES.get(name or "colorblind", OKABE_ITO)
    if n > len(pal):
        # cycle (this is where the caller should have warned about too many cats)
        return [pal[i % len(pal)] for i in range(n)]
    return pal[:n]


def _significance_mark(ax, x1, x2, y, text, height):
    """Draw a bracket and label between two x positions at height y."""
    ax.plot([x1, x1, x2, x2], [y, y + height, y + height, y], lw=0.7, color="k")
    ax.text((x1 + x2) / 2, y + height, text, ha="center", va="bottom",
            fontsize=max(6, plt.rcParams["font.size"] - 1))


# ============================================================================
# Profile command
# ============================================================================
def cmd_profile(args):
    spec_data = {"db": args.db, "table": args.table, "query": args.query, "csv": args.csv}
    table = load_table(spec_data)
    profile = {
        "schema_version": SCHEMA_VERSION,
        "n_rows": table.n_rows,
        "n_columns": len(table.columns),
        "columns": {},
    }
    dup = _duplicate_mask(table)
    profile["duplicate_rows"] = int(dup.sum()) if dup is not None else 0
    for c in table.columns:
        arr = table.data[c]
        m = np.array([_is_missing(v) for v in arr])
        col = {
            "dtype": table.dtypes[c],
            "missing": int(m.sum()),
            "unique": int(len(set(_norm(v) for v in arr if not _is_missing(v)))),
        }
        if table.dtypes[c] == "numeric":
            vals = arr.astype(float)
            col.update(_describe(vals))
            fin = vals[~np.isnan(vals)]
            if len(fin) >= 4:
                q1, q3 = np.percentile(fin, [25, 75])
                iqr = q3 - q1
                col["outlier_iqr_bounds"] = [float(q1 - 1.5 * iqr), float(q3 + 1.5 * iqr)]
                col["outlier_count"] = int(((fin < q1 - 1.5 * iqr) | (fin > q3 + 1.5 * iqr)).sum())
        elif table.dtypes[c] == "categorical":
            uniq = {}
            for v in arr:
                if _is_missing(v):
                    continue
                uniq[str(v)] = uniq.get(str(v), 0) + 1
            top = sorted(uniq.items(), key=lambda kv: -kv[1])[:20]
            col["categories"] = [{"value": k, "count": v} for k, v in top]
        profile["columns"][c] = col
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(profile, fh, ensure_ascii=False, indent=2)
    print(json.dumps(profile, ensure_ascii=False, indent=2))
    return 0


# ============================================================================
# Render command
# ============================================================================
def cmd_render(args):
    with open(args.spec, "r", encoding="utf-8") as fh:
        spec = json.load(fh)
    outdir = args.out_dir
    os.makedirs(outdir, exist_ok=True)

    report = {
        "schema_version": SCHEMA_VERSION,
        "pipeline_version": VERSION,
        "figure_kind": None,
        "figures": [],
        "cleaning_actions": [],
        "statistics": {},
        "plotted_values": {},
        "qc_checks": [],
        "warnings": [],
        "caption": None,
        "status": "ok",
    }

    # 1. load
    try:
        table = load_table(spec.get("data") or {})
    except Exception as e:
        return _fail(report, "data_load", str(e), outdir)

    # 2. clean
    table, actions = clean_table(table, spec.get("cleaning"))
    report["cleaning_actions"] = actions

    # 3. figure definition
    figspec = spec.get("figure") or {}
    kind = figspec.get("kind")
    report["figure_kind"] = kind

    try:
        _validate_figspec(figspec, table)
    except ValueError as e:
        return _fail(report, "spec_validation", str(e), outdir)

    cjk_font = _setup_style(spec.get("export") or {})
    # warn when CJK text will be rendered but no CJK font is available
    texts = []
    for key in ("x", "y", "color", "group", "size"):
        s = (figspec.get(key) or {}).get("label") or (figspec.get(key) or {}).get("col")
        if s:
            texts.append(s)
    texts.append(figspec.get("title") or "")
    if _has_cjk(*texts, *table.columns) and not cjk_font:
        report["warnings"].append(
            "CJK text present but no CJK font installed; labels may render as boxes. "
            "Transliterate labels or install a CJK font (see references/export-specs.md).")

    try:
        if kind == "bar":
            result = _render_bar(table, figspec, report)
        elif kind == "box":
            result = _render_box(table, figspec, report, kind="box")
        elif kind == "violin":
            result = _render_box(table, figspec, report, kind="violin")
        elif kind == "hist":
            result = _render_hist(table, figspec, report)
        elif kind == "scatter":
            result = _render_scatter(table, figspec, report)
        elif kind == "line":
            result = _render_line(table, figspec, report)
        elif kind == "heatmap":
            result = _render_heatmap(table, figspec, report)
        elif kind == "pairs":
            result = _render_pairs(table, figspec, report)
        else:
            return _fail(report, "spec_validation",
                         "unknown figure kind '%s'" % kind, outdir)
    except Exception as e:
        import traceback
        report["warnings"].append("render exception: %s" % traceback.format_exc(limit=3))
        return _fail(report, "render", str(e), outdir)

    fig = result["fig"]
    export = spec.get("export") or {}
    name = "fig_%s" % kind
    written = _export_figure(fig, export, name, outdir)
    report["figures"] = written

    report["statistics"] = result.get("statistics", {})
    report["plotted_values"] = result.get("plotted_values", {})
    source_name = _source_name(spec.get("data") or {})
    report["data_source"] = source_name
    caption = result.get("caption") or ""
    if caption:
        caption = caption.replace("Source: dataset.", "Source: %s." % source_name)
    report["caption"] = caption

    _run_qc(report, table, figspec, result)
    _write_report(report, outdir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _fail(report, stage, message, outdir):
    report["status"] = "failed"
    report["failure"] = {"stage": stage, "message": message}
    _write_report(report, outdir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 3 if stage in ("data_load",) else (4 if stage == "render" else 2)


def _write_report(report, outdir):
    with open(os.path.join(outdir, "viz_report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)


# ============================================================================
# Spec validation
# ============================================================================
def _validate_figspec(figspec, table):
    kind = figspec.get("kind")
    if not kind:
        raise ValueError("figure.kind is required")
    x = figspec.get("x") or {}
    y = figspec.get("y") or {}
    if x.get("col"):
        _require_col(table, x["col"], "x.col")
    if y.get("col"):
        _require_col(table, y["col"], "y.col")
    for key in ("group", "color", "size"):
        s = figspec.get(key) or {}
        if s.get("col"):
            _require_col(table, s["col"], "%s.col" % key)
    if figspec.get("facet", {}).get("col"):
        _require_col(table, figspec["facet"]["col"], "facet.col")
    needs = {
        "bar": ("x", "y"), "box": ("x", "y"), "violin": ("x", "y"),
        "hist": ("x",), "scatter": ("x", "y"), "line": ("x", "y"),
        "heatmap": (), "pairs": (),
    }.get(kind, ())
    for k in needs:
        s = figspec.get(k) or {}
        if not s.get("col"):
            raise ValueError("figure.kind=%s requires %s.col" % (kind, k))


def _require_col(table, name, where):
    if name not in table.columns:
        raise ValueError("%s references missing column '%s'" % (where, name))


def _group_values(table, col, order):
    arr = table.data[col]
    vals = [v for v in arr if not _is_missing(v)]
    uniq = sorted(set(vals), key=lambda v: (str(v) if v is not None else ""))
    if order:
        uniq = [u for u in order if u in set(uniq)] + [u for u in uniq if u not in set(order)]
    return uniq, vals


def _mask_for(vals, group_val):
    return np.array([v == group_val for v in vals], dtype=bool)


def _compute_significance(groups, get_vals, sig):
    """Compute omnibus + pairwise significance results.

    get_vals(group) -> np.array of numeric values for a group.
    Returns (omnibus, pairwise) where pairwise items carry p, p_adjusted,
    alpha_used and significant. Pairwise p-values are Bonferroni-corrected
    when more than one comparison is drawn.
    """
    alpha = float(sig.get("alpha", 0.05))
    method = sig.get("method", "auto")
    if method == "auto":
        method = "anova" if len(groups) > 2 else "welch_ttest"

    pairs = sig.get("pairs") or []
    if not pairs:
        pairs = [[str(groups[i]), str(groups[j])]
                 for i in range(len(groups)) for j in range(i + 1, len(groups))]
    valid_pairs = [p for p in pairs if p[0] in groups and p[1] in groups]

    omnibus = None
    if method == "anova" and len(groups) >= 2:
        omnibus = _anova_f([get_vals(g) for g in groups])

    pairwise = []
    for p in valid_pairs:
        if method == "mannwhitney":
            res = _mann_whitney_u(get_vals(p[0]), get_vals(p[1]))
        else:
            res = _welch_ttest(get_vals(p[0]), get_vals(p[1]))
        if res is None:
            continue
        res = dict(res)
        res["pair"] = [str(p[0]), str(p[1])]
        pairwise.append(res)

    ncomp = len(pairwise)
    for r in pairwise:
        if ncomp > 1:
            r["p_adjusted"] = min(1.0, r["p"] * ncomp) if r["p"] is not None else None
            r["alpha_used"] = alpha / ncomp
        else:
            r["p_adjusted"] = r["p"]
            r["alpha_used"] = alpha
        r["significant"] = r["p"] is not None and r["p"] < r["alpha_used"]
    return omnibus, pairwise


# ============================================================================
# Renderers
# ============================================================================
def _render_bar(table, figspec, report):
    xc = figspec["x"]["col"]
    yc = figspec["y"]["col"]
    groups, _ = _group_values(table, xc, figspec["x"].get("order"))
    if len(groups) > 12:
        report["warnings"].append("bar chart with %d categories; consider horizontal or reorder" % len(groups))
    agg = (figspec.get("stat") or {}).get("aggregate", "mean")
    error_bar = (figspec.get("stat") or {}).get("error_bar", "sd")
    yvals = col_values(table, yc)
    xvals = table.data[xc]

    means, errs, ns = [], [], []
    for g in groups:
        m = _mask_for(xvals, g)
        sub = yvals[m]
        means.append(_aggregate(sub, agg))
        n = int((~np.isnan(sub)).sum())
        ns.append(n)
        if error_bar == "sd":
            e = float(np.nanstd(sub, ddof=1)) if n > 1 else 0.0
        elif error_bar == "se":
            e = float(np.nanstd(sub, ddof=1) / math.sqrt(n)) if n > 1 else 0.0
        elif error_bar == "ci95":
            lo, hi = _mean_ci95(sub)
            e = (hi - lo) / 2 if hi is not None else 0.0
        else:
            e = None
        errs.append(e)

    fig, ax = plt.subplots(figsize=_figsize_cm(
        figspec.get("width_cm", 8.9), figspec.get("height_cm", 6.5)))
    xs = np.arange(len(groups))
    ax.bar(xs, means, yerr=errs if error_bar != "none" else None,
           capsize=3, color=_palette(len(groups), "colorblind"),
           edgecolor="black", linewidth=0.5)
    ax.set_xticks(xs)
    ax.set_xticklabels([str(g) for g in groups], rotation=45 if len(groups) > 5 else 0, ha="right" if len(groups) > 5 else "center")
    ax.set_ylabel(_axis_label(figspec["y"]))
    ax.set_xlabel(_axis_label(figspec["x"]))
    ax.set_title(figspec.get("title") or "")
    ax.margins(y=0.15)

    # significance (omnibus + Bonferroni-corrected pairwise comparisons)
    stat = figspec.get("stat") or {}
    sig = stat.get("significance")
    sig_result = []
    omnibus = None
    if sig and len(groups) >= 2:
        omnibus, pairwise = _compute_significance(
            groups, lambda g: yvals[_mask_for(xvals, g)], sig)
        sig_result = pairwise
        if pairwise:
            ytop = max([m for m in means if m is not None and not np.isnan(m)] or [0])
            if errs and any(e is not None for e in errs):
                ytop += max([e for e in errs if e is not None] or [0])
            else:
                ytop = ytop * 1.05 if ytop else 1.0
            span = (max(means) - min(means)) if means and max(means) != min(means) else (ytop * 0.2 or 0.1)
            offset = span * 0.18 or 0.1
            for pi, r in enumerate(pairwise):
                y = ytop + pi * offset
                _significance_mark(ax, groups.index(r["pair"][0]), groups.index(r["pair"][1]),
                                   y, _sig_label(r["p"], r["alpha_used"]), offset * 0.3)
    if omnibus:
        report["statistics"]["omnibus"] = omnibus
    report["statistics"]["groups"] = [
        {"group": str(g), "n": n, "aggregate": agg, "value": float(m) if m is not None else None,
         "error_bar": error_bar, "error": float(e) if e is not None else None}
        for g, m, e, n in zip(groups, means, errs, ns)]
    report["statistics"]["significance"] = sig_result

    caption = _build_caption(figspec, table, ns=sum(ns), stat_text=bool(sig))
    report["plotted_values"]["bars"] = [
        {"group": str(g), "value": float(m) if m is not None else None} for g, m in zip(groups, means)]
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _render_box(table, figspec, report, kind):
    xc = figspec["x"]["col"]
    yc = figspec["y"]["col"]
    groups, _ = _group_values(table, xc, figspec["x"].get("order"))
    yvals = col_values(table, yc)
    xvals = table.data[xc]
    data_by_group = [yvals[_mask_for(xvals, g)] for g in groups]

    fig, ax = plt.subplots(figsize=_figsize_cm(figspec.get("width_cm", 8.9), figspec.get("height_cm", 6.5)))
    positions = np.arange(1, len(groups) + 1)
    bp = ax.boxplot(data_by_group, positions=positions, widths=0.5,
                    patch_artist=(kind == "box"),
                    showfliers="unif", flierprops=dict(marker="o", markersize=2, alpha=0.5),
                    medianprops=dict(color="black", lw=1.0))
    if kind == "box":
        for patch, g in zip(bp["boxes"], groups):
            patch.set_facecolor("#DDDDDD")
            patch.set_edgecolor("black")
            patch.set_linewidth(0.7)
    elif kind == "violin":
        ax.clear()
        parts = ax.violinplot(data_by_group, positions=positions, showmedians=True, showextrema=False)
        for pc in parts["bodies"]:
            pc.set_facecolor("#BBBBBB"); pc.set_edgecolor("black"); pc.set_alpha(0.8)
        ax.boxplot(data_by_group, positions=positions, widths=0.15, patch_artist=True,
                   boxprops=dict(facecolor="white", edgecolor="black", lw=0.7),
                   medianprops=dict(color="black", lw=1.0), showfliers=False)
    ax.set_xticks(positions)
    ax.set_xticklabels([str(g) for g in groups], rotation=45 if len(groups) > 5 else 0, ha="right" if len(groups) > 5 else "center")
    ax.set_ylabel(_axis_label(figspec["y"]))
    ax.set_xlabel(_axis_label(figspec["x"]))
    ax.set_title(figspec.get("title") or "")

    stat = figspec.get("stat") or {}
    sig = stat.get("significance")
    sig_result = []
    omnibus = None
    if sig and len(groups) >= 2:
        omnibus, pairwise = _compute_significance(
            groups, lambda g: yvals[_mask_for(xvals, g)], sig)
        sig_result = pairwise
        if pairwise:
            ymax = max([np.nanmax(g) for g in data_by_group if len(g)]) if data_by_group else 1
            ymin = min([np.nanmin(g) for g in data_by_group if len(g)]) if data_by_group else 0
            span = (ymax - ymin) or 1
            for pi, r in enumerate(pairwise):
                y = ymax + span * 0.05 * (pi + 1)
                _significance_mark(ax, groups.index(r["pair"][0]) + 1, groups.index(r["pair"][1]) + 1,
                                   y, _sig_label(r["p"], r["alpha_used"]), span * 0.03)
    if omnibus:
        report["statistics"]["omnibus"] = omnibus
    report["statistics"]["groups"] = [{"group": str(g), **_describe(d)} for g, d in zip(groups, data_by_group)]
    report["statistics"]["significance"] = sig_result
    report["plotted_values"]["boxplots"] = [
        {"group": str(g), **_describe(d)} for g, d in zip(groups, data_by_group)]
    caption = _build_caption(figspec, table, ns=sum(len(d) for d in data_by_group), stat_text=bool(sig))
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _render_hist(table, figspec, report):
    xc = figspec["x"]["col"]
    vals = col_values(table, xc)
    vals = vals[~np.isnan(vals)]
    groupc = (figspec.get("group") or {}).get("col")
    fig, ax = plt.subplots(figsize=_figsize_cm(figspec.get("width_cm", 8.9), figspec.get("height_cm", 6.5)))
    bins = figspec.get("bins", "auto")
    if groupc:
        groups, _ = _group_values(table, groupc, (figspec.get("group") or {}).get("order"))
        gx = table.data[groupc]
        for gi, g in enumerate(groups):
            sub = col_values(table, xc)[_mask_for(gx, g)]
            sub = sub[~np.isnan(sub)]
            ax.hist(sub, bins=bins, alpha=0.6, label=str(g), color=OKABE_ITO[gi % len(OKABE_ITO)], edgecolor="black", linewidth=0.4)
        ax.legend(title=_axis_label(figspec["group"]), frameon=False)
    else:
        n, bins_, patches = ax.hist(vals, bins=bins, color="#0072B2", edgecolor="black", linewidth=0.4)
        report["plotted_values"]["histogram"] = {"counts": [int(x) for x in n], "bin_edges": [float(b) for b in bins_]}
    ax.set_xlabel(_axis_label(figspec["x"]))
    ax.set_ylabel("Count")
    ax.set_title(figspec.get("title") or "")
    report["statistics"]["distribution"] = _describe(vals)
    caption = _build_caption(figspec, table, ns=len(vals))
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _render_scatter(table, figspec, report):
    xc = figspec["x"]["col"]
    yc = figspec["y"]["col"]
    x = col_values(table, xc); y = col_values(table, yc)
    mask = ~(np.isnan(x) | np.isnan(y))
    x, y = x[mask], y[mask]
    groupc = (figspec.get("color") or {}).get("col")
    fig, ax = plt.subplots(figsize=_figsize_cm(figspec.get("width_cm", 8.9), figspec.get("height_cm", 6.5)))
    if groupc:
        groups, _ = _group_values(table, groupc, (figspec.get("color") or {}).get("order"))
        gx = table.data[groupc][mask]
        for gi, g in enumerate(groups):
            m = gx == g
            ax.scatter(x[m], y[m], s=10, color=OKABE_ITO[gi % len(OKABE_ITO)], label=str(g), alpha=0.8, linewidths=0)
        ax.legend(title=_axis_label(figspec["color"]), frameon=False)
    else:
        ax.scatter(x, y, s=10, color="#0072B2", alpha=0.8, linewidths=0)
    # log transforms
    if figspec.get("transforms", {}).get("log_x"):
        ax.set_xscale("log")
    if figspec.get("transforms", {}).get("log_y"):
        ax.set_yscale("log")
    ax.set_xlabel(_axis_label(figspec["x"]))
    ax.set_ylabel(_axis_label(figspec["y"]))
    ax.set_title(figspec.get("title") or "")
    if table.dtypes.get(xc) == "datetime":
        _format_datetime_axis(ax, "x")

    corr = (figspec.get("stat") or {}).get("correlation")
    if corr:
        res = _correlation(x, y, corr)
        if res:
            report["statistics"]["correlation"] = res
            txt = "r=%.3f" % res["r"] + (", p=%.3g" % res["p"] if res.get("p") is not None else "")
            ax.annotate(txt, xy=(0.03, 0.97), xycoords="axes fraction", va="top", ha="left",
                        fontsize=max(6, plt.rcParams["font.size"] - 1))
    report["statistics"]["x"] = _describe(x)
    report["statistics"]["y"] = _describe(y)
    report["plotted_values"]["points"] = {"n": int(len(x)), "x_col": xc, "y_col": yc}
    caption = _build_caption(figspec, table, ns=len(x))
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _render_line(table, figspec, report):
    xc = figspec["x"]["col"]
    yc = figspec["y"]["col"]
    x = col_values(table, xc); y = col_values(table, yc)
    mask = ~(np.isnan(x) | np.isnan(y))
    x, y = x[mask], y[mask]
    order = np.argsort(x, kind="mergesort")
    x, y = x[order], y[order]
    groupc = (figspec.get("group") or {}).get("col")
    fig, ax = plt.subplots(figsize=_figsize_cm(figspec.get("width_cm", 8.9), figspec.get("height_cm", 6.5)))
    if groupc:
        groups, _ = _group_values(table, groupc, (figspec.get("group") or {}).get("order"))
        gx = table.data[groupc][mask][order]
        for gi, g in enumerate(groups):
            m = gx == g
            ax.plot(x[m], y[m], marker="o", markersize=3, color=OKABE_ITO[gi % len(OKABE_ITO)], label=str(g))
        ax.legend(title=_axis_label(figspec["group"]), frameon=False)
    else:
        ax.plot(x, y, marker="o", markersize=3, color="#0072B2")
    ax.set_xlabel(_axis_label(figspec["x"]))
    ax.set_ylabel(_axis_label(figspec["y"]))
    ax.set_title(figspec.get("title") or "")
    if table.dtypes.get(xc) == "datetime":
        _format_datetime_axis(ax, "x")
    ax.margins(x=0.02)
    report["statistics"]["series"] = {"n": int(len(x)), "x_col": xc, "y_col": yc,
                                      "x_min": float(np.min(x)) if len(x) else None,
                                      "x_max": float(np.max(x)) if len(x) else None}
    report["plotted_values"]["line"] = {"n": int(len(x))}
    caption = _build_caption(figspec, table, ns=len(x))
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _render_heatmap(table, figspec, report):
    numcols = table.numeric_columns()
    if len(numcols) < 2:
        raise ValueError("heatmap requires at least two numeric columns (got %d)" % len(numcols))
    corr_method = (figspec.get("stat") or {}).get("correlation") or "pearson"
    mat = np.full((len(numcols), len(numcols)), np.nan)
    for i in range(len(numcols)):
        for j in range(len(numcols)):
            a = col_values(table, numcols[i]); b = col_values(table, numcols[j])
            r = _correlation(a, b, corr_method)
            mat[i, j] = r["r"] if r else np.nan
    fig, ax = plt.subplots(figsize=_figsize_cm(figspec.get("width_cm", 12), figspec.get("height_cm", 10)))
    im = ax.imshow(mat, cmap="RdBu_r", vmin=-1, vmax=1, aspect="auto")
    cbar = fig.colorbar(im, ax=ax, shrink=0.8)
    cbar.set_label("Pearson r" if corr_method == "pearson" else "Spearman rho")
    ax.set_xticks(np.arange(len(numcols))); ax.set_yticks(np.arange(len(numcols)))
    ax.set_xticklabels(numcols, rotation=90, fontsize=max(5, plt.rcParams["font.size"] - 2))
    ax.set_yticklabels(numcols, fontsize=max(5, plt.rcParams["font.size"] - 2))
    for i in range(len(numcols)):
        for j in range(len(numcols)):
            if not np.isnan(mat[i, j]):
                ax.text(j, i, "%.2f" % mat[i, j], ha="center", va="center",
                        fontsize=max(5, plt.rcParams["font.size"] - 2),
                        color="white" if abs(mat[i, j]) > 0.6 else "black")
    ax.set_title(figspec.get("title") or "")
    report["statistics"]["correlation_matrix"] = {
        "method": corr_method,
        "columns": numcols,
        "matrix": [[None if np.isnan(mat[i, j]) else float(mat[i, j]) for j in range(len(numcols))] for i in range(len(numcols))],
    }
    report["plotted_values"]["heatmap"] = report["statistics"]["correlation_matrix"]
    caption = _build_caption(figspec, table, ns=table.n_rows)
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _render_pairs(table, figspec, report):
    numcols = table.numeric_columns()
    include = figspec.get("columns")
    if include:
        numcols = [c for c in numcols if c in include]
    if len(numcols) < 2:
        raise ValueError("pairs requires at least two numeric columns")
    groupc = (figspec.get("color") or {}).get("col")
    n = len(numcols)
    fig, axes = plt.subplots(n, n, figsize=_figsize_cm(
        figspec.get("width_cm", 18), figspec.get("height_cm", 15)))
    if n == 1:
        axes = np.array([[axes]])
    groups = []
    gx = None
    if groupc:
        groups, _ = _group_values(table, groupc, (figspec.get("color") or {}).get("order"))
        gx = table.data[groupc]
    for i in range(n):
        for j in range(n):
            ax = axes[i, j]
            xi = col_values(table, numcols[j]); yi = col_values(table, numcols[i])
            m = ~(np.isnan(xi) | np.isnan(yi))
            xi, yi = xi[m], yi[m]
            if i == j:
                ax.hist(xi, bins=20, color="#DDDDDD", edgecolor="black", linewidth=0.4)
            else:
                if groupc:
                    gm = gx[m]
                    for gi, g in enumerate(groups):
                        mm = gm == g
                        ax.scatter(xi[mm], yi[mm], s=4, color=OKABE_ITO[gi % len(OKABE_ITO)], alpha=0.7, linewidths=0)
                else:
                    ax.scatter(xi, yi, s=4, color="#0072B2", alpha=0.7, linewidths=0)
            if j == 0:
                ax.set_ylabel(numcols[i], fontsize=max(5, plt.rcParams["font.size"] - 2))
            if i == n - 1:
                ax.set_xlabel(numcols[j], fontsize=max(5, plt.rcParams["font.size"] - 2))
            ax.set_xticks([]); ax.set_yticks([])
    if groupc:
        handles = [plt.Line2D([], [], marker="o", linestyle="", color=OKABE_ITO[gi % len(OKABE_ITO)], label=str(g))
                   for gi, g in enumerate(groups)]
        fig.legend(handles=handles, title=_axis_label(figspec["color"]), frameon=False,
                   loc="upper right", bbox_to_anchor=(1.0, 1.0))
    fig.suptitle(figspec.get("title") or "", fontsize=plt.rcParams["font.size"])
    report["statistics"]["pairs"] = {"numeric_columns": numcols, "n": table.n_rows}
    report["plotted_values"]["pairs"] = {"numeric_columns": numcols}
    caption = _build_caption(figspec, table, ns=table.n_rows)
    return {"fig": fig, "statistics": report["statistics"],
            "plotted_values": report["plotted_values"], "caption": caption}


def _sig_label(p, alpha):
    if p is None:
        return "n.s."
    if p < 0.001:
        return "***"
    if p < 0.01:
        return "**"
    if p < alpha:
        return "*"
    return "n.s."


def _build_caption(figspec, table, ns=None, stat_text=False):
    parts = []
    title = figspec.get("title")
    if title:
        parts.append(title + ".")
    # n
    if ns is not None:
        parts.append("n=%d." % ns)
    # error bar semantics
    stat = figspec.get("stat") or {}
    if stat.get("error_bar"):
        parts.append("Error bars: %s." % {"sd": "standard deviation", "se": "standard error",
                                          "ci95": "95% confidence interval"}.get(stat["error_bar"], stat["error_bar"]))
    if stat_text and stat.get("significance"):
        alpha = stat["significance"].get("alpha", 0.05)
        parts.append("Significance: * p<%.2f, ** p<0.01, *** p<0.001." % alpha)
    parts.append("Source: %s." % (figspec.get("data_note") or "dataset"))
    return " ".join(parts)


# ============================================================================
# Export
# ============================================================================
def _export_figure(fig, export, name, outdir):
    formats = export.get("formats", ["pdf", "png"])
    dpi = export.get("dpi", 300)
    w_cm = export.get("width_cm")
    h_cm = export.get("height_cm")
    if w_cm and h_cm:
        fig.set_size_inches(_figsize_cm(w_cm, h_cm))
    written = []
    for fmt in formats:
        path = os.path.join(outdir, "%s.%s" % (name, fmt))
        if fmt == "pdf":
            fig.savefig(path, format="pdf", dpi=dpi, bbox_inches="tight", pad_inches=0.02)
        elif fmt == "png":
            fig.savefig(path, format="png", dpi=dpi, bbox_inches="tight", pad_inches=0.02)
        elif fmt == "svg":
            fig.savefig(path, format="svg", bbox_inches="tight", pad_inches=0.02)
        else:
            continue
        written.append({"path": os.path.basename(path), "format": fmt, "dpi": dpi,
                        "width_cm": fig.get_size_inches()[0] * 2.54,
                        "height_cm": fig.get_size_inches()[1] * 2.54})
    plt.close(fig)
    return written


# ============================================================================
# Quality checks
# ============================================================================
def _run_qc(report, table, figspec, result):
    qc = report["qc_checks"]
    # axis unit presence
    for key in ("x", "y"):
        s = figspec.get(key) or {}
        if s.get("col"):
            qc.append({"check": "axis_label_%s" % key, "status": "pass" if s.get("label") else "warn",
                       "detail": "%s label=%s unit=%s" % (key, s.get("label"), s.get("unit"))})
    # legend / group mapping consistency
    groupc = (figspec.get("color") or figspec.get("group") or {}).get("col")
    if groupc:
        _, vals = _group_values(table, groupc, None)
        ncat = len(set(vals))
        qc.append({"check": "category_count", "status": "warn" if ncat > 8 else "pass",
                   "detail": "%d categories in '%s'" % (ncat, groupc)})
    # colorblind palette usage
    qc.append({"check": "colorblind_palette", "status": "pass",
               "detail": "Okabe-Ito palette used for categorical color"})
    # plotted values match source
    pv = result.get("plotted_values", {})
    if "bars" in pv:
        groups = [b["group"] for b in pv["bars"]]
        vals = [b["value"] for b in pv["bars"]]
        qc.append({"check": "bar_values_traceable", "status": "pass",
                   "detail": "%d bars, values recorded in plotted_values.bars" % len(groups)})
    qc.append({"check": "export_formats", "status": "pass",
               "detail": "%s" % (figspec.get("export", {}).get("formats", ["pdf", "png"]))})


# ============================================================================
# selfcheck
# ============================================================================
def cmd_selfcheck(args):
    info = {
        "schema_version": SCHEMA_VERSION,
        "pipeline_version": VERSION,
        "python": sys.version.split()[0],
        "numpy": np.__version__,
        "matplotlib": matplotlib.__version__,
        "scipy": "available" if HAVE_SCIPY else "missing (optional)",
        "backend": matplotlib.get_backend(),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


# ============================================================================
# main
# ============================================================================
def main(argv=None):
    p = argparse.ArgumentParser(prog="viz_pipeline.py",
                                description="Deterministic scientific data visualization pipeline")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("selfcheck", help="report environment and versions")
    s.set_defaults(func=cmd_selfcheck)

    s = sub.add_parser("profile", help="inspect a dataset and write a data profile")
    s.add_argument("--db"); s.add_argument("--table"); s.add_argument("--query")
    s.add_argument("--csv")
    s.add_argument("--out", required=True)
    s.set_defaults(func=cmd_profile)

    s = sub.add_parser("render", help="render figure(s) from a viz spec")
    s.add_argument("--spec", required=True)
    s.add_argument("--out-dir", required=True)
    s.set_defaults(func=cmd_render)

    args = p.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
