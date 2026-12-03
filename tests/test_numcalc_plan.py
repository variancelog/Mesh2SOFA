"""Tests for core/numcalc_plan.py (Full Sim dialog helpers) and the worker's
default instance cap."""
import datetime
import json
import os
import subprocess
import sys
import types

import pytest

import app_settings
import numcalc_plan as plan
import run_numcalc_full as rnf

GB = 1024 ** 3
DONE_OUT = "Start time: x\nThe whole job                          : %d\nEnd time: y\n"


def make_project(tmp_path, name="Left_Project", n=3, sources=1, memory=None):
    proj = tmp_path / "Exports" / name
    for s in range(1, sources + 1):
        src = proj / "NumCalc" / f"source_{s}"
        src.mkdir(parents=True)
        if memory is not None:
            (src / "Memory.txt").write_text(
                "".join(f"{i} {150 * i} {gb}\n" for i, gb in memory))
    if n is not None:
        (proj / "parameters.json").write_text(json.dumps(
            {"numFrequencies": n, "frequencies": [150 * i for i in range(1, n + 1)]}))
    return proj


def finish(proj, step, secs=100, source=1):
    src = proj / "NumCalc" / f"source_{source}"
    (src / "be.out" / f"be.{step}").mkdir(parents=True, exist_ok=True)
    (src / "be.out" / f"be.{step}" / "pEvalGrid").write_text("x")
    (src / f"NC{step}-{step}.out").write_text(DONE_OUT % secs)


# --------------------------------------------------------------------------
# progress
# --------------------------------------------------------------------------

def test_progress_fresh_without_memory(tmp_path):
    p = make_project(tmp_path)
    r = plan.project_progress(str(p))
    assert (r["done"], r["total"]) == (0, 3)
    assert r["est_min_gb"] is None and r["est_max_gb"] is None
    assert r["computing_s"] == 0


def test_progress_partial_with_memory_and_computing_time(tmp_path):
    p = make_project(tmp_path, memory=[(1, 2.0), (2, 4.0), (3, 8.0)])
    finish(p, 1, 100)
    finish(p, 2, 250)
    r = plan.project_progress(str(p))
    assert (r["done"], r["total"]) == (2, 3)
    assert r["computing_s"] == 350
    assert r["est_min_gb"] == r["est_max_gb"] == 8.0      # remaining step only


def test_progress_complete_uses_all_rows_for_estimates(tmp_path):
    p = make_project(tmp_path, memory=[(1, 2.0), (2, 4.0), (3, 8.0)])
    for s in (1, 2, 3):
        finish(p, s)
    r = plan.project_progress(str(p))
    assert (r["done"], r["total"]) == (3, 3)
    assert (r["est_min_gb"], r["est_max_gb"]) == (2.0, 8.0)


def test_progress_unfinished_out_is_not_done(tmp_path):
    p = make_project(tmp_path)
    finish(p, 1)
    (p / "NumCalc" / "source_1" / "NC1-1.out").write_text("Start time: x\n")
    assert plan.project_progress(str(p))["done"] == 0


def test_progress_several_sources(tmp_path):
    p = make_project(tmp_path, n=2, sources=2)
    finish(p, 1, source=2)
    r = plan.project_progress(str(p))
    assert (r["done"], r["total"], r["sources"]) == (1, 4, 2)


def test_progress_total_from_memory_without_parameters_json(tmp_path):
    p = make_project(tmp_path, n=None, memory=[(1, 1.0), (2, 2.0)])
    assert plan.project_progress(str(p))["total"] == 2


def test_progress_unknown_total(tmp_path):
    p = make_project(tmp_path, n=None)
    assert plan.project_progress(str(p))["total"] is None
    assert plan.project_progress(str(tmp_path / "nope"))["total"] is None


def test_progress_ignores_memory_that_does_not_match_parameters(tmp_path):
    p = make_project(tmp_path, n=3, memory=[(1, 2.0), (3, 8.0)])      # gap
    r = plan.project_progress(str(p))
    assert r["total"] == 3 and r["est_min_gb"] is None


def test_run_plan_states():
    def prog(d, t):
        return {"done": d, "total": t}
    assert plan.run_plan(prog(0, 107), prog(0, 107))["state"] == "fresh"
    r = plan.run_plan(prog(200, 200), prog(63, 200))
    assert (r["state"], r["left"], r["done"], r["total"]) == ("partial", 137, 263, 400)
    assert plan.run_plan(prog(200, 200), prog(200, 200))["state"] == "complete"
    assert plan.run_plan(prog(0, None), prog(0, 5))["state"] == "error"


# --------------------------------------------------------------------------
# last_run_text
# --------------------------------------------------------------------------

def _touch(path, when):
    path.write_text("x")
    ts = when.timestamp()
    os.utime(path, (ts, ts))


def test_last_run_text_variants(tmp_path):
    ex = tmp_path / "Exports"
    p = make_project(tmp_path)
    assert plan.last_run_text(str(ex), False) == ""
    _touch(p / "NumCalc" / "source_1" / "NC1-1.out", datetime.datetime(2026, 1, 5, 9, 3))
    assert plan.last_run_text(str(ex), False) == "Last run stopped on 5 Jan 2026 at 09:03."
    _touch(ex / "manage_numcalc_a.txt", datetime.datetime(2026, 11, 20, 12, 0))
    assert plan.last_run_text(str(ex), False) == "Last run stopped on 20 Nov 2026 at 12:00."
    _touch(ex / "numcalc_run_old.txt", datetime.datetime(2026, 12, 1, 8, 0))
    _touch(ex / "numcalc_run_new.txt", datetime.datetime(2026, 12, 2, 18, 41))
    assert plan.last_run_text(str(ex), False) == "Last run stopped on 2 Dec 2026 at 18:41."
    _touch(ex / "numcalc_run_new.txt", datetime.datetime(2026, 12, 3, 7, 12))
    assert plan.last_run_text(str(ex), True) == "Finished on 3 Dec 2026 at 07:12."


# --------------------------------------------------------------------------
# erase_results
# --------------------------------------------------------------------------

def _decoy_project(tmp_path):
    p = make_project(tmp_path, n=2, memory=[(1, 1.0), (2, 1.0)])
    src = p / "NumCalc" / "source_1"
    for s in (1, 2):
        finish(p, s)
        (src / f"NC{s}-{s}_log.txt").write_text("log")
    (src / "be.out" / "keep").mkdir()
    (src / "be.out" / "keep" / "f.txt").write_text("k")
    for name in ("NC.inp", "NC.out", "NC1-1.out.bak", "NC1-1_log.txt.bak", "notes.txt"):
        (src / name).write_text("keep")
    (src / "ObjectMeshes").mkdir()
    (src / "ObjectMeshes" / "m.txt").write_text("keep")
    (p / "Output2HRTF").mkdir()
    (p / "Output2HRTF" / "x.txt").write_text("keep")
    (tmp_path / "Exports" / "numcalc_run_1.txt").write_text("keep")
    return p, src


def test_erase_results_deletes_exactly_the_listed_things(tmp_path):
    p, src = _decoy_project(tmp_path)
    counts = plan.erase_results(str(p))
    assert counts == {"be_dirs": 2, "out_files": 2, "log_files": 2}
    assert sorted(os.listdir(src / "be.out")) == ["keep"]
    assert (src / "be.out" / "keep" / "f.txt").exists()
    assert sorted(n for n in os.listdir(src)) == sorted(
        ["be.out", "Memory.txt", "NC.inp", "NC.out", "NC1-1.out.bak",
         "NC1-1_log.txt.bak", "notes.txt", "ObjectMeshes"])
    assert (p / "parameters.json").exists() and (p / "Output2HRTF" / "x.txt").exists()
    assert (tmp_path / "Exports" / "numcalc_run_1.txt").exists()
    assert plan.erase_results(str(p)) == {"be_dirs": 0, "out_files": 0, "log_files": 0}


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_erase_results_does_not_follow_symlinks(tmp_path):
    p, src = _decoy_project(tmp_path)
    outside = tmp_path / "outside"
    (outside / "be.5").mkdir(parents=True)
    (outside / "be.5" / "pEvalGrid").write_text("precious")
    os.symlink(outside / "be.5", src / "be.out" / "be.5")
    plan.erase_results(str(p))
    assert (outside / "be.5" / "pEvalGrid").exists()


def test_erase_results_refuses_under_live_lock(tmp_path):
    p, src = _decoy_project(tmp_path)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)",
                               "run_numcalc_full"])
    try:
        (p / rnf.LOCK_NAME).write_text(json.dumps({"pid": holder.pid, "started": "t"}))
        assert plan.live_lock_info(str(p))[0] == holder.pid
        with pytest.raises(RuntimeError):
            plan.erase_results(str(p))
        assert (src / "be.out" / "be.1" / "pEvalGrid").exists()      # nothing deleted
    finally:
        holder.kill()


def test_erase_results_ignores_stale_lock(tmp_path):
    p, src = _decoy_project(tmp_path)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (p / rnf.LOCK_NAME).write_text(json.dumps({"pid": dead.pid, "started": "t"}))
    assert plan.live_lock_info(str(p)) is None
    assert plan.erase_results(str(p))["be_dirs"] == 2


# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------

def test_sanitize_numcalc_settings():
    s = plan.sanitize_numcalc_settings
    assert s(None, 12) == (11, 80)
    assert s({}, 12) == (11, 80)
    assert s({"max_instances": None, "ram_percent": 80}, 12) == (11, 80)
    assert s({"max_instances": 99, "ram_percent": 99}, 12) == (12, 90)
    assert s({"max_instances": 0, "ram_percent": 10}, 12) == (1, 40)
    assert s({"max_instances": "x", "ram_percent": "y"}, 12) == (11, 80)
    assert s({"max_instances": True, "ram_percent": True}, 12) == (11, 80)
    assert s({"max_instances": 4, "ram_percent": 67}, 12) == (4, 65)
    assert s({"max_instances": 4, "ram_percent": 68}, 12) == (4, 70)
    assert s({"max_instances": 5}, 1) == (1, 80)
    assert s("garbage", 8) == (7, 80)


def test_settings_round_trip_keeps_other_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("MESH2SOFA_SETTINGS_DIR", str(tmp_path))
    app_settings.update_user({"vtk_viewer": {"width": 3}, "blender_path": "B"})
    assert plan.load_numcalc_settings(12) == (11, 80)
    assert plan.save_numcalc_settings(6, 70, 12) is None
    assert plan.load_numcalc_settings(12) == (6, 70)
    stored = json.load(open(app_settings.user_settings_path()))
    assert stored["numcalc"] == {"max_instances": 6, "ram_percent": 70}
    assert stored["vtk_viewer"] == {"width": 3} and stored["blender_path"] == "B"
    # the auto value is stored as null so it follows the machine
    assert plan.save_numcalc_settings(11, 80, 12) is None
    assert json.load(open(app_settings.user_settings_path()))["numcalc"] == {
        "max_instances": None, "ram_percent": 80}
    assert plan.load_numcalc_settings(8) == (7, 80)


# --------------------------------------------------------------------------
# texts
# --------------------------------------------------------------------------

FIRST_WAVE = ("Until the first step has finished, fewer run at once (possibly "
              "just one) while its real RAM use is measured; with a large step "
              "that can take a long while.")


def test_describe_settings_resume_scenario_from_the_mock():
    d = plan.describe_settings(11, 80, 63.8, 31.0, 12, (4.3, 18.3))
    assert d["summary"] == "11 steps at once  -  up to 51 GB of RAM (80%)"
    # free RAM (31 GB - 3.2 GB keep-free) binds, not the 51 GB budget
    assert d["effect"] == ("Expect about 1 of the largest steps or up to 5 of the "
                           "smallest at once - RAM is the limit here, not the "
                           "thread count. " + FIRST_WAVE)
    assert d["warnings"] == [
        "Other programs are using 33 GB right now, so only about 28 GB of the "
        "51 GB can be used. Closing other programs lets more steps run at once."]


def test_describe_settings_macos_tester_case():
    d = plan.describe_settings(9, 80, 32.0, 23.3, 10, (3.26, 13.75))
    assert d["effect"] == ("Expect about 1 of the largest steps or up to 5 of the "
                           "smallest at once - RAM is the limit here, not the "
                           "thread count. " + FIRST_WAVE)
    assert d["warnings"] == [
        "Other programs are using 9 GB right now, so only about 21 GB of the "
        "26 GB can be used. Closing other programs lets more steps run at once."]


def test_describe_settings_plentiful_free_ram():
    d = plan.describe_settings(11, 80, 63.8, 60.0, 12, (4.3, 18.3))
    assert d["effect"] == ("Expect about 2 of the largest steps or up to 10 of the "
                           "smallest at once - RAM is the limit here, not the "
                           "thread count. " + FIRST_WAVE)
    assert d["warnings"] == []


def test_describe_settings_fresh_scenario_and_variants():
    d = plan.describe_settings(11, 80, 63.8, 49.2, 12, None, restart_only=True)
    assert d["summary"] == ("If you restart: 11 steps at once  -  up to 51 GB of "
                            "RAM (80%)")
    assert d["effect"] == "Up to 11 steps at once, fewer whenever RAM is the limit."
    # free RAM (49.2 - 3.2 keep-free = 46 GB) is now below the 51 GB budget
    assert d["warnings"] == [
        "Other programs are using 15 GB right now, so only about 46 GB of the "
        "51 GB can be used. Closing other programs lets more steps run at once."]
    d = plan.describe_settings(4, 90, 64, 64, 12, (1.0, 5.0))
    assert d["effect"] == "Expect 4 steps at once throughout."
    assert d["warnings"] == ["Above 80% leaves little room for anything else on this computer."]
    d = plan.describe_settings(12, 80, 64, 64, 12, (1.0, 18.0))
    assert d["effect"] == ("Expect about 2 at once for the largest steps, rising to 12 "
                           "for smaller ones. " + FIRST_WAVE)
    # plenty of RAM: no first-wave caveat
    d = plan.describe_settings(4, 90, 64, 64, 12, (1.0, 5.0))
    assert d["effect"] == "Expect 4 steps at once throughout."


def test_labels_and_lines():
    assert plan.instances_label(12, 12) == "12  (all threads)"
    assert plan.instances_label(11, 12) == "11"
    assert plan.ram_label(80, 63.8) == "80%  =  51 GB"
    assert plan.ear_line("Left", 0, 107) == "Left ear:  107 steps to run"
    assert plan.ear_line("Left", 200, 200) == "Left ear:  complete (200/200)"
    assert plan.ear_line("Right", 63, 200) == "Right ear:  137 steps to run (63/200 done)"
    assert plan.est_line((4.3, 18.3)) == "RAM per step: 4.3 to 18.3 GB (NumCalc's estimate)"
    assert "estimated when the run starts" in plan.est_line(None)
    assert plan.short_boundary("admittance on Skin") == "skin boundary"
    assert plan.short_boundary("admittance on Skin, Hair") == "skin + hair boundary"
    assert plan.short_boundary("rigid") == "rigid boundary"
    assert plan.short_boundary("unknown (NC.inp not found)") == "boundary unknown"


def test_project_line_prefers_export_parameters(tmp_path):
    p = make_project(tmp_path)
    (p / "parameters.json").write_text(json.dumps(
        {"numFrequencies": 3, "maxFrequency": 16050, "frequencyStepSize": 150}))
    s = plan.project_line("head_only", "lowres", 150, str(tmp_path / "Exports"),
                          "admittance on Skin")
    assert s.startswith("Project head_only  -  ")
    assert s.endswith("@ 150 Hz, up to 16.05 kHz, skin boundary")


def test_restart_confirm_text_and_computing_text():
    assert plan.computing_text(None) is None and plan.computing_text(0) is None
    assert plan.computing_text(31 * 3600) == "about 31 hours"
    assert plan.computing_text(40 * 60) == "about 40 minutes"
    t = plan.restart_confirm_text(263, 400, 31 * 3600)
    assert "all 263 finished frequency steps in this project (about 31 hours of computing)." in t
    assert "All 400 steps will then be simulated again" in t
    assert "SOFA files you already generated in the Output folder are not touched." in t
    assert "(" not in plan.restart_confirm_text(5, 10, None)
    assert "137 steps" in plan.resume_hint(137)


# --------------------------------------------------------------------------
# worker default
# --------------------------------------------------------------------------

def test_default_max_instances_is_threads_minus_one(monkeypatch):
    fake = types.SimpleNamespace(cpu_count=lambda logical=True: 12 if logical else 6)
    monkeypatch.setattr(rnf, "psutil", fake)
    assert rnf.default_max_instances() == 11
    monkeypatch.setattr(rnf, "psutil", types.SimpleNamespace(cpu_count=lambda logical=True: 1))
    assert rnf.default_max_instances() == 1
    assert rnf.auto_instances(2) == 1 and rnf.auto_instances(0) == 1


def test_describe_settings_singular_wording():
    d = plan.describe_settings(1, 80, 8.0, 6.0, 1, None)
    assert d["summary"] == "1 step at once  -  up to 6 GB of RAM (80%)"
    assert d["effect"] == "Up to 1 step at once, fewer whenever RAM is the limit."
    assert plan.describe_settings(1, 80, 64, 64, 1, (1.0, 2.0))["effect"] == \
        "Expect 1 step at once throughout."
    line = plan.machine_line({"logical": 1, "physical": 1, "total_gb": 8.0, "free_gb": 6.0})
    assert line.startswith("1 processor thread (1 core)   -   8.0 GB RAM")
    assert plan.machine_line({"logical": 12, "physical": 6, "total_gb": 63.8,
                              "free_gb": 49.0}).startswith("12 processor threads (6 cores)")


def test_sanitize_handles_inf_nan_and_huge_values():
    s = plan.sanitize_numcalc_settings
    assert s({"ram_percent": float("inf")}, 12) == (11, 80)
    assert s({"ram_percent": float("nan"), "max_instances": float("inf")}, 12) == (11, 80)
    assert s(json.loads('{"ram_percent": 1e999, "max_instances": 1e999}'), 12) == (11, 80)
    assert s({"ram_percent": 10 ** 400}, 12)[1] in (80, 90)      # no OverflowError
    assert s({"max_instances": 10 ** 400}, 12)[0] == 12


# --------------------------------------------------------------------------
# start_blockers, erase preflight, pEvalGrid-first ordering
# --------------------------------------------------------------------------

def test_start_blockers(tmp_path, monkeypatch):
    monkeypatch.setattr(plan, "_numcalc_processes", lambda projects: [])
    a, b = make_project(tmp_path, "Left_Project"), make_project(tmp_path, "Right_Project")
    assert plan.start_blockers(False, [str(a), str(b)]) == []
    assert plan.start_blockers(True, [str(a), str(b)]) == [plan.BUSY_MESSAGE]
    monkeypatch.setattr(plan, "_numcalc_processes", lambda projects: [(4321, "cwd")])
    r = plan.start_blockers(False, [str(a), str(b)])
    assert r == ["NumCalc is still running in this project (PID 4321). Stop it first."]


def _two_projects(tmp_path):
    l, _ = _decoy_project(tmp_path)
    r = make_project(tmp_path, "Right_Project", n=2, memory=[(1, 1.0), (2, 1.0)])
    for s in (1, 2):
        finish(r, s)
    return l, r


def test_erase_preflight_covers_both_projects(tmp_path, monkeypatch):
    left, right = _two_projects(tmp_path)
    # NumCalc running in the RIGHT project only: nothing may be deleted in either
    monkeypatch.setattr(plan, "_numcalc_processes",
                        lambda projects: [(777, str(right / "NumCalc" / "source_1"))])
    with pytest.raises(plan.EraseError) as ei:
        plan.erase_results_all([str(left), str(right)])
    assert "NumCalc is still running in this project (PID 777). Stop it first." in str(ei.value)
    assert ei.value.partial is False
    for proj in (left, right):
        assert (proj / "NumCalc" / "source_1" / "be.out" / "be.1" / "pEvalGrid").exists()
        assert (proj / "NumCalc" / "source_1" / "NC1-1.out").exists()


def test_numcalc_process_helper_filters_by_name_and_cwd(tmp_path, monkeypatch):
    inside = tmp_path / "Exports" / "Left_Project" / "NumCalc" / "source_1"
    inside.mkdir(parents=True)

    class P:
        def __init__(self, pid, name, cwd, deny=False):
            self.pid, self.info, self._cwd, self._deny = pid, {"name": name}, cwd, deny

        def cwd(self):
            if self._deny:
                raise PermissionError
            return self._cwd
    procs = [P(1, "NumCalc.exe", str(inside)), P(2, "numcalc", str(tmp_path / "other")),
             P(3, "python.exe", str(inside)), P(4, "NumCalc.exe", "x", deny=True)]
    monkeypatch.setattr(plan.psutil, "process_iter", lambda attrs=None: iter(procs))
    found = plan._numcalc_processes([str(tmp_path / "Exports" / "Left_Project")])
    assert [pid for pid, _ in found] == [1]


def test_erase_locked_pevalgrid_leaves_step_intact_and_done(tmp_path, monkeypatch):
    left, right = _two_projects(tmp_path)
    monkeypatch.setattr(plan, "_numcalc_processes", lambda projects: [])
    src = left / "NumCalc" / "source_1"
    real_remove = os.remove

    def remove(path, *a, **k):
        if os.path.basename(path) == "pEvalGrid" and os.path.basename(os.path.dirname(path)) == "be.1":
            raise PermissionError(32, "locked")
        return real_remove(path, *a, **k)
    monkeypatch.setattr(plan.os, "remove", remove)
    (src / "be.out" / "be.1" / "extra.bin").write_text("data")
    with pytest.raises(plan.EraseError):
        plan.erase_results_all([str(left), str(right)])
    assert sorted(os.listdir(src / "be.out" / "be.1")) == ["extra.bin", "pEvalGrid"]
    assert rnf.step_done(str(src), 1)                       # still a complete step
    assert (right / "NumCalc" / "source_1" / "be.out" / "be.1").exists()


def test_erase_locked_other_file_leaves_step_not_done(tmp_path, monkeypatch):
    left, right = _two_projects(tmp_path)
    monkeypatch.setattr(plan, "_numcalc_processes", lambda projects: [])
    src = left / "NumCalc" / "source_1"
    (src / "be.out" / "be.1" / "locked.bin").write_text("data")
    real_rmtree = plan.shutil.rmtree

    def rmtree(path, *a, **k):
        if os.path.basename(path) == "be.1":
            raise PermissionError(32, "locked")
        return real_rmtree(path, *a, **k)
    monkeypatch.setattr(plan.shutil, "rmtree", rmtree)
    with pytest.raises(plan.EraseError) as ei:
        plan.erase_results_all([str(left), str(right)])
    assert ei.value.partial is False                          # nothing fully deleted yet
    assert not (src / "be.out" / "be.1" / "pEvalGrid").exists()
    assert not rnf.step_done(str(src), 1)                     # must re-run, never "done"
