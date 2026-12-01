"""Pure helpers for the VTK pressure viewer (``_vtk_viewer.py``).

numpy + stdlib only: no Qt, no pyvista, so everything here is unit-testable
without a display.

Why the colour scale is relative by default: the Mesh2HRTF source level rises
about 6 dB per octave, so a fixed dB scale makes low frequencies look
"concentrated at the ear" and high frequencies "spread out / saturated". The
relative mode anchors the top of the scale on the data being shown, which makes
different frequencies comparable.
"""
import collections
import os
import re

import numpy as np

# At or below this a value means "no data" (export_vtk's eps floor is about -313 dB).
FLOOR_DB = -250.0

# Colour-scale defaults and slider limits (the viewer reads these).
DEFAULT_MODE = "relative"
DEFAULT_RANGE_DB = 60
RANGE_SLIDER = (20, 100, 5)            # min, max, step
DEFAULT_ABS_MIN_DB = -60
DEFAULT_ABS_MAX_DB = 20
ABS_MAX_SLIDER = (-40, 30)
ABS_MIN_SLIDER = (-120, 0)
ABS_MIN_GAP_DB = 5
MIN_SPAN_DB = 1.0                      # guaranteed hi - lo

_EN = "–"
_FREQ_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*hz\.vtk$", re.IGNORECASE)
_NUM_RE = re.compile(r"([0-9]+)")


def parse_freq_hz(name):
    """Frequency in Hz from a file name like ``03000Hz.vtk``, else None."""
    m = _FREQ_RE.match(os.path.basename(str(name)))
    return float(m.group(1)) if m else None


def _natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in _NUM_RE.split(s)]


Entry = collections.namedtuple("Entry", "path freq_hz label")


def _fmt_hz(f):
    return f"{f:.0f}" if float(f).is_integer() else f"{f:g}"


def build_entries(paths):
    """Entries sorted: Hz-named files ascending by Hz first, then the others
    in natural order. Labels come from the file name only."""
    hz, other = [], []
    for p in paths:
        f = parse_freq_hz(p)
        if f is None:
            stem = os.path.splitext(os.path.basename(p))[0]
            other.append(Entry(p, None, stem))
        else:
            hz.append(Entry(p, f, f"{_fmt_hz(f)} Hz"))
    hz.sort(key=lambda e: (e.freq_hz, e.path))
    other.sort(key=lambda e: _natural_key(os.path.basename(e.path)))
    return hz + other


def freq_label(entry):
    return entry.label


def window_indices(entries, index, width):
    """``index +/- width``, clipped to the list and never crossing the
    Hz-named / other-name boundary. Always contains ``index``."""
    n = len(entries)
    if n == 0:
        return []
    index = max(0, min(int(index), n - 1))
    width = max(0, int(width))
    n_hz = sum(1 for e in entries if e.freq_hz is not None)
    lo_lim, hi_lim = (0, n_hz - 1) if index < n_hz else (n_hz, n - 1)
    return list(range(max(lo_lim, index - width), min(hi_lim, index + width) + 1))


def nearest_index(entries, freq_hz):
    """Index of the Hz-named entry closest to ``freq_hz`` (0 if none are Hz-named)."""
    best, best_d = 0, None
    for i, e in enumerate(entries):
        if e.freq_hz is None:
            continue
        d = abs(e.freq_hz - freq_hz)
        if best_d is None or d < best_d:
            best, best_d = i, d
    return best


def band_label(entries, idxs):
    """'2700-3300 Hz' for Hz-named files, 'files 3-7' otherwise, '' for one file."""
    if len(idxs) < 2:
        return ""
    sel = [entries[i] for i in idxs]
    if all(e.freq_hz is not None for e in sel):
        lo = min(e.freq_hz for e in sel)
        hi = max(e.freq_hz for e in sel)
        return f"{_fmt_hz(lo)}{_EN}{_fmt_hz(hi)} Hz"
    return f"files {min(idxs) + 1}{_EN}{max(idxs) + 1}"


def power_average_db(arrays):
    """Average dB arrays as POWER: 10*log10(mean(10**(dB/10))) per element.

    NaN and +inf are ignored per element; -inf and floor values contribute
    zero power. No valid sample -> NaN. Zero mean power -> -inf. Returns float64;
    inputs are not modified."""
    stack = np.stack([np.asarray(a, dtype=np.float64) for a in arrays])
    bad = np.isnan(stack) | (stack == np.inf)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        power = np.where(bad, np.nan, np.power(10.0, stack / 10.0))
        power = np.where(stack <= FLOOR_DB, 0.0, power)
        power = np.where(bad, np.nan, power)
        n_valid = (~bad).sum(axis=0)
        total = np.nansum(power, axis=0)
        out = 10.0 * np.log10(total / np.maximum(n_valid, 1))
    return np.where(n_valid == 0, np.nan, out)


LevelStats = collections.namedtuple("LevelStats", "peak median n_valid anchor")


def level_stats(db):
    """(peak, median, n_valid, anchor) over valid values (finite and > FLOOR_DB).

    ``anchor`` is the second-highest valid element (the max if fewer than 2
    values): the single vibrating source element sits 7-10 dB above everything
    else and would otherwise eat the colour range. Median is per element, not
    area-weighted. Nothing valid -> (None, None, 0, None)."""
    a = np.asarray(db, dtype=np.float64).ravel()
    v = a[np.isfinite(a) & (a > FLOOR_DB)]
    if v.size == 0:
        return LevelStats(None, None, 0, None)
    peak = float(v.max())
    anchor = float(np.partition(v, -2)[-2]) if v.size >= 2 else peak
    return LevelStats(peak, float(np.median(v)), int(v.size), anchor)


def colour_limits(mode, db, range_db, abs_min, abs_max):
    """(lo, hi) colour limits. 'relative' -> (anchor - range_db, anchor), falling
    back to the absolute pair when nothing is valid. Always hi - lo >= 1."""
    lo, hi = float(abs_min), float(abs_max)
    if mode == "relative":
        anchor = level_stats(db).anchor
        if anchor is not None:
            hi = anchor
            lo = anchor - float(range_db)
    if hi - lo < MIN_SPAN_DB:
        hi = lo + MIN_SPAN_DB
    return lo, hi


# ---------------------------------------------------------------- camera views
# Mesh2HRTF convention: x forward (nose), y left, z up. The vector points from
# the focal point to the camera (what ``Plotter.view_vector`` takes).
VIEW_PRESETS = ("Ear", "Front", "Back", "Top")
_Z_UP = (0.0, 0.0, 1.0)


def view_vector(preset, ear):
    """``(vector, viewup)`` for a named camera preset. ``preset`` is
    case-insensitive; ``ear`` ("Left"/"Right") only matters for ``Ear``.
    Unknown preset (or unknown ear for ``Ear``) -> ValueError."""
    key = str(preset).strip().lower()
    if key == "ear":
        side = str(ear).strip().lower()
        if side == "left":
            return (0.0, 1.0, 0.0), _Z_UP
        if side == "right":
            return (0.0, -1.0, 0.0), _Z_UP
        raise ValueError(f"unknown ear: {ear!r}")
    if key == "front":
        return (1.0, 0.0, 0.0), _Z_UP
    if key == "back":
        return (-1.0, 0.0, 0.0), _Z_UP
    if key == "top":
        return (0.0, 0.0, 1.0), (1.0, 0.0, 0.0)  # nose up on screen
    raise ValueError(f"unknown view preset: {preset!r}")


def mirror_camera(position, focal, viewup):
    """Reflect a camera across the y = 0 (sagittal) plane: negate y of all
    three. Inputs are not modified; returns three tuples."""
    def flip(v):
        x, y, z = (float(c) for c in v)
        return (x, -y, z)
    return flip(position), flip(focal), flip(viewup)


class ArrayCache:
    """LRU cache of per-file scalar arrays, keyed (path, mtime_ns, size) so a
    re-exported file is picked up. Byte-capped. Stores ``(meta, array)``."""

    def __init__(self, max_bytes=256 * 1024 * 1024):
        self.max_bytes = int(max_bytes)
        self._d = collections.OrderedDict()
        self._bytes = 0

    @staticmethod
    def _key(path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (os.path.abspath(path), st.st_mtime_ns, st.st_size)

    def get(self, path):
        k = self._key(path)
        if k is None or k not in self._d:
            return None
        self._d.move_to_end(k)
        return self._d[k][0]

    def put(self, path, meta, array):
        k = self._key(path)
        if k is None:
            return
        # drop stale versions of the same path
        for old in [o for o in self._d if o[0] == k[0] and o != k]:
            self._bytes -= self._d.pop(old)[1]
        if k in self._d:
            self._bytes -= self._d.pop(k)[1]
        size = int(array.nbytes)
        self._d[k] = ((meta, array), size)
        self._bytes += size
        while self._bytes > self.max_bytes and len(self._d) > 1:
            _, (_, s) = self._d.popitem(last=False)
            self._bytes -= s

    def clear(self):
        self._d.clear()
        self._bytes = 0

    def __len__(self):
        return len(self._d)

    @property
    def nbytes(self):
        return self._bytes


# ---------------------------------------------------------------- persisted settings
VIEWER_DEFAULTS = {
    "color_mode": DEFAULT_MODE,
    "range_db": DEFAULT_RANGE_DB,
    "abs_min_db": DEFAULT_ABS_MIN_DB,
    "abs_max_db": DEFAULT_ABS_MAX_DB,
    "ear": "Left",
    "width": 0,
    "mirror_on_ear_switch": True,
    "last_folder": "",
}
WIDTH_SLIDER = (0, 10)


def _int_in(raw, lo, hi, default):
    """int(raw) clamped to [lo, hi]; default for bools / non-finite / non-numbers."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default
    if raw != raw or raw in (float("inf"), float("-inf")):
        return default
    return int(max(lo, min(hi, round(raw))))


def sanitize_viewer_settings(raw):
    """Validated copy of the persisted ``vtk_viewer`` settings: defaults for
    missing/garbage values, numbers clamped to the slider ranges, unknown keys
    dropped, and ``abs_max_db >= abs_min_db + ABS_MIN_GAP_DB``."""
    d = dict(VIEWER_DEFAULTS)
    if not isinstance(raw, dict):
        return d
    if raw.get("color_mode") in ("relative", "absolute"):
        d["color_mode"] = raw["color_mode"]
    rmin, rmax, rstep = RANGE_SLIDER
    d["range_db"] = _int_in(raw.get("range_db"), rmin, rmax, d["range_db"])
    d["abs_min_db"] = _int_in(raw.get("abs_min_db"), *ABS_MIN_SLIDER, d["abs_min_db"])
    d["abs_max_db"] = _int_in(raw.get("abs_max_db"), *ABS_MAX_SLIDER, d["abs_max_db"])
    if d["abs_max_db"] < d["abs_min_db"] + ABS_MIN_GAP_DB:
        # Prefer moving max up; if the slider ceiling stops that, pull min down.
        d["abs_max_db"] = min(ABS_MAX_SLIDER[1], d["abs_min_db"] + ABS_MIN_GAP_DB)
        d["abs_min_db"] = min(d["abs_min_db"], d["abs_max_db"] - ABS_MIN_GAP_DB)
    if raw.get("ear") in ("Left", "Right"):
        d["ear"] = raw["ear"]
    d["width"] = _int_in(raw.get("width"), *WIDTH_SLIDER, d["width"])
    if isinstance(raw.get("mirror_on_ear_switch"), bool):
        d["mirror_on_ear_switch"] = raw["mirror_on_ear_switch"]
    if isinstance(raw.get("last_folder"), str):
        d["last_folder"] = raw["last_folder"]
    return d
