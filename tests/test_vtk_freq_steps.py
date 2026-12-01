"""generate_vtk_outputs must map Mesh2HRTF frequency steps to Hz in ASCENDING
order (frequency_step_N.vtk = frequencies[N-1]) for both step grids, and must
copy only the requested steps (Mesh2HRTF leaves stale files in its vtk folder)."""
import json
import os

import pytest

from generate_vtk_outputs import (collect_vtk_files, freq_filename, get_freq_steps,
                                  run_export)


def _export(tmp_path, step, max_hz):
    freqs = list(range(step, max_hz + 1, step))
    (tmp_path / "parameters.json").write_text(json.dumps(
        {"frequencyStepSize": step, "maxFrequency": max_hz, "frequencies": freqs}))
    return str(tmp_path), freqs


@pytest.mark.parametrize("step,max_hz", [(150, 16050), (150, 18000), (150, 19950),
                                         (100, 16000), (100, 18000), (100, 20000)])
def test_ascending_map(tmp_path, step, max_hz):
    proj, freqs = _export(tmp_path, step, max_hz)
    steps, step_to_freq = get_freq_steps(proj, 1000, 16000)
    want = [f for f in freqs if 1000 <= f <= 16000]
    assert steps == list(range(freqs.index(want[0]) + 1, freqs.index(want[-1]) + 2))
    assert [step_to_freq[s] for s in steps] == want
    # step N is the N-th frequency, i.e. N * step on these grids
    assert all(step_to_freq[s] == s * step for s in steps)


def test_off_grid_bounds_150(tmp_path):
    proj, _ = _export(tmp_path, 150, 18000)
    steps, step_to_freq = get_freq_steps(proj, 1000, 16000)
    assert step_to_freq[steps[0]] == 1050
    assert step_to_freq[steps[-1]] == 15900


def test_freq_filename():
    assert freq_filename(600.0) == "00600Hz.vtk"
    assert freq_filename(16050.0) == "16050Hz.vtk"


def test_collect_skips_stale_steps(tmp_path):
    src = tmp_path / "vtk" / "Reference_pressure_db"
    src.mkdir(parents=True)
    for n in range(1, 81):  # an earlier, wider export left steps 1..80 behind
        (src / f"frequency_step_{n}.vtk").write_text(str(n))
    dst = tmp_path / "out" / "Left"
    dst.mkdir(parents=True)
    (dst / "old.vtk").write_text("stale")

    step_to_freq = {n: n * 150.0 for n in range(4, 67)}
    copied, missing = collect_vtk_files(str(tmp_path / "vtk"), str(dst), step_to_freq)

    out = dst / "Reference_pressure_db"
    names = sorted(p.name for p in out.iterdir())
    assert copied == 63 and missing == []
    assert names == sorted(freq_filename(f) for f in step_to_freq.values())
    assert not (dst / "old.vtk").exists()
    assert (out / "00600Hz.vtk").read_text() == "4"   # ascending: step 4 -> 600 Hz
    assert (out / "09900Hz.vtk").read_text() == "66"


def test_collect_reports_missing(tmp_path):
    src = tmp_path / "vtk" / "Reference_pressure_db"
    src.mkdir(parents=True)
    (src / "frequency_step_4.vtk").write_text("4")
    copied, missing = collect_vtk_files(str(tmp_path / "vtk"), str(tmp_path / "o"),
                                        {4: 600.0, 5: 750.0})
    assert copied == 1 and missing == [5]


# --- run_export: each ear independent, no stale batch survives -------------

def _stub_vtk_export(folder, mode, dB, frequency_steps):
    """Writes frequency_step_N.vtk like mesh2hrtf.export_vtk (content = N)."""
    out = os.path.join(folder, "Output2HRTF", "vtk", "Reference_pressure_db")
    os.makedirs(out, exist_ok=True)
    for n in range(frequency_steps[0], frequency_steps[1] + 1):
        with open(os.path.join(out, f"frequency_step_{n}.vtk"), "w") as f:
            f.write(str(n))


def _ear(tmp_path, side, step=150, max_hz=16050):
    proj = tmp_path / f"{side}_Project"
    proj.mkdir()
    _export(proj, step, max_hz)
    return str(proj)


def _old_batch(output):
    for side in ("Left", "Right"):
        d = output / "VTK" / side / "Reference_pressure_db"
        d.mkdir(parents=True)
        (d / "01000Hz.vtk").write_text("old")


def test_run_export_both_ears(tmp_path):
    out = tmp_path / "Output"
    _old_batch(out)
    sides = [(_ear(tmp_path, "Left"), "Left"), (_ear(tmp_path, "Right", 100, 16000), "Right")]
    res = run_export(sides, str(out), 1000, 2000, _stub_vtk_export)
    assert res["Left"][0] and res["Right"][0]
    left = sorted(p.name for p in (out / "VTK" / "Left" / "Reference_pressure_db").iterdir())
    right = sorted(p.name for p in (out / "VTK" / "Right" / "Reference_pressure_db").iterdir())
    assert left == [freq_filename(f) for f in range(1050, 2000, 150)]
    assert right == [freq_filename(f) for f in range(1000, 2001, 100)]
    assert (out / "VTK" / "Left" / "Reference_pressure_db" / "01050Hz.vtk").read_text() == "7"


def test_run_export_failed_ear_leaves_no_stale_files(tmp_path):
    out = tmp_path / "Output"
    _old_batch(out)
    right = tmp_path / "Right_Project"
    right.mkdir()  # no parameters.json
    sides = [(_ear(tmp_path, "Left"), "Left"), (str(right), "Right")]
    res = run_export(sides, str(out), 1000, 2000, _stub_vtk_export)
    assert res["Left"][0] and not res["Right"][0]
    assert not (out / "VTK" / "Right").exists()
    assert (out / "VTK" / "Left" / "step_to_freq_map.json").is_file()


def test_run_export_empty_left_still_exports_right(tmp_path):
    out = tmp_path / "Output"
    sides = [(_ear(tmp_path, "Left", 150, 900), "Left"), (_ear(tmp_path, "Right"), "Right")]
    res = run_export(sides, str(out), 1000, 2000, _stub_vtk_export)
    assert not res["Left"][0] and "no simulated frequency" in res["Left"][1]
    assert res["Right"][0]
    assert not (out / "VTK" / "Left").exists()


def test_run_export_mesh2hrtf_error(tmp_path):
    def boom(**_kw):
        raise ValueError("frequency_steps must contain two values")
    out = tmp_path / "Output"
    _old_batch(out)
    res = run_export([(_ear(tmp_path, "Left"), "Left")], str(out), 1000, 2000, boom)
    assert not res["Left"][0] and "frequency_steps" in res["Left"][1]
    assert not (out / "VTK" / "Left").exists()


def test_bad_frequencies_entry_is_handled(tmp_path):
    (tmp_path / "parameters.json").write_text(json.dumps({"frequencies": ["x", 150]}))
    assert get_freq_steps(str(tmp_path), 0, 1000) == ([], {})
