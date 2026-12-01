"""Pure-numpy tests for core/vtk_view_helpers.py plus one off-screen smoke test of
`_vtk_viewer.py --test-mode` (regression for the test-mode hang). The viewer module
itself is never imported by the fast tests."""
import os
import subprocess
import sys

import numpy as np
import pytest

import vtk_view_helpers as vh

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _entries(names):
    return vh.build_entries([os.path.join("Left", n) for n in names])


# ---------------------------------------------------------------- parsing
def test_parse_freq_hz():
    assert vh.parse_freq_hz("00600Hz.vtk") == 600.0
    assert vh.parse_freq_hz("16050hz.VTK") == 16050.0
    assert vh.parse_freq_hz(os.path.join("a", "b", "03000Hz.vtk")) == 3000.0
    for bad in ("frequency_step_12.vtk", "mesh.vtk", "Hz.vtk", "600Hz.txt"):
        assert vh.parse_freq_hz(bad) is None


def test_build_entries_sorted_by_hz_not_name():
    ents = _entries(["01050Hz.vtk", "900Hz.vtk", "00600Hz.vtk"])
    assert [e.freq_hz for e in ents] == [600.0, 900.0, 1050.0]
    assert [e.label for e in ents] == ["600 Hz", "900 Hz", "1050 Hz"]


def test_build_entries_mixed_and_empty():
    ents = _entries(["frequency_step_10.vtk", "00600Hz.vtk", "frequency_step_2.vtk"])
    assert [e.label for e in ents] == ["600 Hz", "frequency_step_2", "frequency_step_10"]
    assert vh.build_entries([]) == []


# ---------------------------------------------------------------- windows
def test_window_indices():
    ents = _entries([f"{f:05d}Hz.vtk" for f in range(100, 1100, 100)])  # 10 files
    assert vh.window_indices(ents, 5, 2) == [3, 4, 5, 6, 7]
    assert vh.window_indices(ents, 0, 2) == [0, 1, 2]
    assert vh.window_indices(ents, 9, 2) == [7, 8, 9]
    assert vh.window_indices(ents, 4, 0) == [4]
    assert vh.window_indices(ents, 4, 50) == list(range(10))
    assert vh.window_indices([], 0, 3) == []


def test_window_never_crosses_hz_boundary():
    ents = _entries(["00100Hz.vtk", "00200Hz.vtk", "frequency_step_1.vtk", "frequency_step_2.vtk"])
    assert vh.window_indices(ents, 1, 3) == [0, 1]
    assert vh.window_indices(ents, 2, 3) == [2, 3]
    for i in range(4):
        assert i in vh.window_indices(ents, i, 1)


def test_nearest_index():
    ents = _entries(["00600Hz.vtk", "00750Hz.vtk", "00900Hz.vtk"])
    assert vh.nearest_index(ents, 750) == 1
    assert vh.nearest_index(ents, 800) == 1
    assert vh.nearest_index(ents, 860) == 2
    assert vh.nearest_index(ents, 10) == 0
    assert vh.nearest_index(ents, 99999) == 2
    assert vh.nearest_index(_entries(["frequency_step_1.vtk"]), 500) == 0


def test_labels():
    ents = _entries([f"{f:05d}Hz.vtk" for f in (2700, 3000, 3300)] + ["frequency_step_1.vtk",
                                                                      "frequency_step_2.vtk"])
    assert vh.freq_label(ents[1]) == "3000 Hz"
    assert vh.band_label(ents, [0, 1, 2]) == "2700–3300 Hz"
    assert vh.band_label(ents, [1]) == ""
    assert vh.band_label(ents, [3, 4]) == "files 4–5"


# ------------------------------------------------------------------ power
def test_power_average_is_power_not_arithmetic():
    out = vh.power_average_db([np.array([0.0]), np.array([-20.0])])
    assert out[0] == pytest.approx(10 * np.log10(0.505), abs=1e-9)
    assert out[0] == pytest.approx(-2.97, abs=0.01)


def test_power_average_basics():
    a = np.array([-10.0, 3.0, -40.0], dtype=np.float32)
    keep = a.copy()
    out = vh.power_average_db([a, a, a])
    assert out.dtype == np.float64
    np.testing.assert_allclose(out, a, atol=1e-6)
    np.testing.assert_array_equal(a, keep)
    np.testing.assert_allclose(vh.power_average_db([a]), a, atol=1e-6)


def test_power_average_nan_and_floor():
    out = vh.power_average_db([np.array([0.0, np.nan, np.nan]), np.array([np.nan, -6.0, np.nan]),
                               np.array([-313.0, -6.0, np.nan])])
    assert out[0] == pytest.approx(-3.01, abs=0.01)   # floor counts as zero power
    assert out[1] == pytest.approx(-6.0, abs=1e-6)    # NaN ignored per cell
    assert np.isnan(out[2])                           # no valid sample
    assert vh.power_average_db([np.array([-np.inf]), np.array([-np.inf])])[0] == -np.inf


# ------------------------------------------------------------------ stats
def test_level_stats():
    db = np.array([np.nan, np.inf, -np.inf, -313.0, -250.0, -20.0, -10.0, 0.0, 6.0])
    s = vh.level_stats(db)
    assert (s.peak, s.n_valid) == (6.0, 4)
    assert s.median == pytest.approx(-5.0)
    assert s.anchor == 0.0                            # second-highest valid element
    assert vh.level_stats(np.array([np.nan, -300.0])) == (None, None, 0, None)


def test_level_stats_anchor_edge_cases():
    assert vh.level_stats(np.array([-5.0])).anchor == -5.0
    assert vh.level_stats(np.array([3.0, 3.0, 1.0])).anchor == 3.0


def test_colour_limits():
    db = np.array([-40.0, -20.0, -10.0, 0.0, 12.0])
    assert vh.colour_limits("relative", db, 60, -60, 20) == (-60.0, 0.0)   # anchor 0, not peak 12
    assert vh.colour_limits("absolute", db, 60, -50, 5) == (-50.0, 5.0)
    nan = np.array([np.nan, -400.0])
    assert vh.colour_limits("relative", nan, 60, -60, 20) == (-60.0, 20.0)
    lo, hi = vh.colour_limits("absolute", db, 60, 5, 5)
    assert hi - lo >= 1
    lo, hi = vh.colour_limits("absolute", db, 60, 10, -10)
    assert hi - lo >= 1


# ------------------------------------------------------------------ cache
def test_array_cache_hit_miss_and_invalidation(tmp_path):
    p = tmp_path / "a.vtk"
    p.write_text("x")
    c = vh.ArrayCache()
    assert c.get(str(p)) is None
    c.put(str(p), "cell", np.zeros(4, dtype=np.float32))
    meta, arr = c.get(str(p))
    assert meta == "cell" and arr.shape == (4,)
    p.write_text("changed content")          # size (and mtime) change
    assert c.get(str(p)) is None
    c.put(str(p), "cell", np.zeros(4, dtype=np.float32))
    assert len(c) == 1


def test_array_cache_evicts_by_byte_cap(tmp_path):
    paths = []
    for i in range(3):
        p = tmp_path / f"{i}.vtk"
        p.write_text("x")
        paths.append(str(p))
    c = vh.ArrayCache(max_bytes=2 * 400)
    for p in paths:
        c.put(p, "cell", np.zeros(100, dtype=np.float32))   # 400 bytes each
    assert len(c) == 2 and c.nbytes == 800
    assert c.get(paths[0]) is None and c.get(paths[2]) is not None


# ------------------------------------------------------------- camera views
def test_view_vector_ear_sides_opposite():
    (lv, lu), (rv, ru) = vh.view_vector("Ear", "Left"), vh.view_vector("Ear", "Right")
    assert lv == (0.0, 1.0, 0.0) and rv == (0.0, -1.0, 0.0)
    assert lu == ru == (0.0, 0.0, 1.0)


def test_view_vector_all_presets_unit_and_orthogonal():
    for preset in vh.VIEW_PRESETS:
        for ear in ("Left", "Right"):
            v, up = (np.array(a) for a in vh.view_vector(preset, ear))
            assert np.isclose(np.linalg.norm(v), 1.0)
            assert np.isclose(np.linalg.norm(up), 1.0)
            assert np.isclose(v @ up, 0.0)


def test_view_vector_top_nose_up_and_front_back():
    assert vh.view_vector("Top", "Left") == ((0.0, 0.0, 1.0), (1.0, 0.0, 0.0))
    assert vh.view_vector("front", "Left")[0] == (1.0, 0.0, 0.0)
    assert vh.view_vector("BACK", "Right")[0] == (-1.0, 0.0, 0.0)


def test_view_vector_unknown_raises():
    with pytest.raises(ValueError):
        vh.view_vector("Side", "Left")
    with pytest.raises(ValueError):
        vh.view_vector("Ear", "Middle")


def test_mirror_camera_negates_y_twice_is_identity_no_mutation():
    pos, foc, up = [1.0, 2.0, 3.0], [0.0, -0.5, 0.1], [0.0, 1.0, 0.0]
    orig = (list(pos), list(foc), list(up))
    m = vh.mirror_camera(pos, foc, up)
    assert m == ((1.0, -2.0, 3.0), (0.0, 0.5, 0.1), (0.0, -1.0, 0.0))
    assert [pos, foc, up] == list(orig)
    assert vh.mirror_camera(*m) == (tuple(pos), tuple(foc), tuple(up))


# ------------------------------------------------- persisted settings
def test_sanitize_defaults_for_garbage():
    for raw in (None, {}, [], "x", 5, {"color_mode": 3, "ear": None, "width": "2"}):
        assert vh.sanitize_viewer_settings(raw) == vh.VIEWER_DEFAULTS


def test_sanitize_valid_dict_unchanged_and_unknown_dropped():
    good = {"color_mode": "absolute", "range_db": 40, "abs_min_db": -80, "abs_max_db": 10,
            "ear": "Right", "width": 3, "mirror_on_ear_switch": False, "last_folder": "C:/x"}
    assert vh.sanitize_viewer_settings(good) == good
    assert "junk" not in vh.sanitize_viewer_settings(dict(good, junk=1))


def test_sanitize_clamps_and_wrong_types():
    s = vh.sanitize_viewer_settings({"range_db": 9999, "width": -4, "abs_min_db": -999,
                                     "abs_max_db": float("nan"), "mirror_on_ear_switch": "yes",
                                     "last_folder": 7, "color_mode": "bogus", "ear": "Mid"})
    assert s["range_db"] == vh.RANGE_SLIDER[1] and s["width"] == 0
    assert s["abs_min_db"] == vh.ABS_MIN_SLIDER[0]
    assert s["abs_max_db"] == vh.DEFAULT_ABS_MAX_DB
    assert s["mirror_on_ear_switch"] is True and s["last_folder"] == ""
    assert s["color_mode"] == "relative" and s["ear"] == "Left"
    assert vh.sanitize_viewer_settings({"range_db": True})["range_db"] == vh.DEFAULT_RANGE_DB


def test_sanitize_enforces_min_gap():
    s = vh.sanitize_viewer_settings({"abs_min_db": -10, "abs_max_db": -12})
    assert s["abs_max_db"] >= s["abs_min_db"] + vh.ABS_MIN_GAP_DB
    s = vh.sanitize_viewer_settings({"abs_min_db": 0, "abs_max_db": -40})
    assert s["abs_max_db"] >= s["abs_min_db"] + vh.ABS_MIN_GAP_DB
    assert vh.ABS_MIN_SLIDER[0] <= s["abs_min_db"] <= vh.ABS_MIN_SLIDER[1]
    assert vh.ABS_MAX_SLIDER[0] <= s["abs_max_db"] <= vh.ABS_MAX_SLIDER[1]


# ------------------------------------------------- off-screen smoke test
@pytest.mark.slow
def test_viewer_test_mode_smoke(tmp_path):
    """`_vtk_viewer.py --test-mode` must load every file and exit 0 (it used to
    hang on a modal dialog because test mode touched widgets that did not exist)."""
    pytest.importorskip("pyvista")
    pytest.importorskip("pyvistaqt")
    pytest.importorskip("PySide6")
    import pyvista as pv

    vtk = tmp_path / "VTK"
    for ear, shift in (("Left", 0.0), ("Right", 0.5)):
        (vtk / ear).mkdir(parents=True)
        for hz in (600, 750, 900, 1050):
            mesh = pv.Sphere(theta_resolution=8, phi_resolution=8)
            mesh.points += shift
            mesh.cell_data["20log(pressure/1)-source_1"] = (
                np.linspace(-40.0, 0.0, mesh.n_cells).astype(np.float32) + hz / 100.0)
            mesh.save(str(vtk / ear / f"{hz:05d}Hz.vtk"))
    settings = tmp_path / "settings"
    settings.mkdir()

    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", MESH2SOFA_SETTINGS_DIR=str(settings))
    r = subprocess.run([sys.executable, "-u", os.path.join(ROOT, "_vtk_viewer.py"), str(vtk),
                        "--test-mode"], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "All files loaded successfully" in r.stdout
    assert "view presets and mirror OK" in r.stdout
    assert list(settings.iterdir()) == []
