"""Headless-ish smoke test for FullSimDialog (needs a display; skipped without)."""
import importlib.util
import os

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _prog(done, total, lo=None, hi=None):
    return {"done": done, "total": total, "sources": 1, "est_min_gb": lo,
            "est_max_gb": hi, "computing_s": 3600.0 * 2 if done else 0.0}


def _info(left, right, lock=None, machine="ok", est=(4.3, 18.3)):
    import numcalc_plan as plan
    mach = {"logical": 12, "physical": 6, "total_gb": 63.8, "free_gb": 49.0}
    return {"machine": mach if machine == "ok" else None,
            "plan": plan.run_plan(left, right), "left": left, "right": right,
            "est_range": est, "computing_s": 7200.0, "last": "Last run stopped on 2 Dec 2026 at 18:41.",
            "lock": lock, "saved": (11, 80),
            "project_line": "Project demo  -  Lowres @ 150 Hz, up to 16.05 kHz, skin boundary"}


@pytest.fixture(scope="module")
def gui():
    spec = importlib.util.spec_from_file_location("gui_full_sim",
                                                  os.path.join(REPO, "_project_manager_gui.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def root(gui):
    try:
        r = gui.ctk.CTk()
    except Exception as e:           # no display
        pytest.skip(f"no display: {e}")
    r.withdraw()
    yield r
    r.destroy()


def _buttons(dlg):
    out = []

    def walk(w):
        for c in w.winfo_children():
            if hasattr(c, "cget"):
                try:
                    out.append(c.cget("text"))
                except Exception:
                    pass
            walk(c)
    walk(dlg)
    return out


@pytest.mark.parametrize("left,right,expected,absent", [
    (_prog(0, 107), _prog(0, 107), ["Start Full NumCalc Simulation", "Cancel"],
     ["Resume NumCalc Simulation", "Restart NumCalc Simulation"]),
    (_prog(200, 200), _prog(63, 200), ["Resume NumCalc Simulation", "Restart NumCalc Simulation", "Cancel"],
     ["Start Full NumCalc Simulation"]),
    (_prog(200, 200), _prog(200, 200), ["Restart NumCalc Simulation", "Cancel"],
     ["Start Full NumCalc Simulation", "Resume NumCalc Simulation"]),
])
def test_footer_buttons_per_state(gui, root, left, right, expected, absent):
    got = []
    dlg = gui.FullSimDialog(root, _info(left, right), lambda *a: got.append(a))
    texts = _buttons(dlg)
    for t in expected:
        assert t in texts
    for t in absent:
        assert t not in texts
    dlg._flip()                                    # expand / collapse both work
    dlg._flip()
    dlg._reset()
    assert dlg._values() == (11, 80)
    dlg.destroy()


def test_start_passes_chosen_settings_and_restart_flag(gui, root):
    got = []
    dlg = gui.FullSimDialog(root, _info(_prog(0, 5), _prog(0, 5)), lambda *a: got.append(a))
    dlg.inst.set(4)
    dlg.ram.set(65)
    dlg._go(False)
    assert got == [(4, 65, False)]
    dlg = gui.FullSimDialog(root, _info(_prog(3, 5), _prog(3, 5)), lambda *a: got.append(a))
    dlg._go(True)
    assert got[-1] == (11, 80, True)


@pytest.mark.parametrize("kwargs,text", [
    (dict(lock=(4242, "2026-12-02T18:00:00")), "already running"),
    (dict(machine=None), "psutil"),
])
def test_blocked_states_offer_only_cancel(gui, root, kwargs, text):
    dlg = gui.FullSimDialog(root, _info(_prog(0, 5), _prog(0, 5), **kwargs), lambda *a: None)
    texts = _buttons(dlg)
    assert "Cancel" in texts and not any("NumCalc Simulation" in t for t in texts)
    assert any(text in t for t in texts)
    dlg.destroy()


def test_unknown_total_shows_error_state(gui, root):
    dlg = gui.FullSimDialog(root, _info(_prog(0, None), _prog(0, 5)), lambda *a: None)
    assert any("Cannot tell how many" in t for t in _buttons(dlg))
    dlg.destroy()


# --------------------------------------------------------------------------
# is_running guards: neither erase nor launch may happen while a task runs
# --------------------------------------------------------------------------

class _Entry:
    def __init__(self, v):
        self.v = v

    def get(self):
        return self.v


@pytest.fixture
def wired(gui, root, tmp_path, monkeypatch):
    """The real _run_numcalc_full / run_numcalc bound to the shared root, with
    erase/launch/messagebox recorded instead of executed."""
    import json
    import numcalc_plan as plan
    monkeypatch.setenv("MESH2SOFA_SETTINGS_DIR", str(tmp_path / "settings"))
    monkeypatch.setattr(plan, "_numcalc_processes", lambda projects: [])
    for ear in ("Left_Project", "Right_Project"):
        src = tmp_path / "Exports" / ear / "NumCalc" / "source_1"
        src.mkdir(parents=True)
        (tmp_path / "Exports" / ear / "parameters.json").write_text(json.dumps(
            {"numFrequencies": 3, "frequencies": [150, 300, 450]}))
        (src / "be.out" / "be.1").mkdir(parents=True)
        (src / "be.out" / "be.1" / "pEvalGrid").write_text("x")      # partly done
    calls = {"erase": [], "launch": [], "box": [], "logs": []}
    monkeypatch.setattr(plan, "erase_results_all",
                        lambda projects: calls["erase"].append(projects) or
                        [{"be_dirs": 0, "out_files": 0, "log_files": 0}] * 2)
    for kind in ("showwarning", "showerror", "showinfo"):
        monkeypatch.setattr(gui.messagebox, kind,
                            lambda title, msg, *a, _k=kind, **k: calls["box"].append((_k, msg)))
    for name, val in (("entry_base", _Entry(str(tmp_path))), ("is_running", False),
                      ("log", lambda m: calls["logs"].append(m)),
                      ("manual_refresh", lambda: None),
                      ("_run_numcalc_full",
                       lambda *a: gui.HRTFProjectManager._run_numcalc_full(root, *a)),
                      ("_launch_full_sim", lambda *a: calls["launch"].append(a))):
        monkeypatch.setattr(root, name, val, raising=False)
    return root, calls


def _open_and_go(gui, root, restart):
    gui.HRTFProjectManager._run_numcalc_full(root, "NumCalc.exe", "lowres", 150)
    dlgs = [w for w in root.winfo_children() if isinstance(w, gui.FullSimDialog)]
    dlg = dlgs[-1]
    dlg._go(restart)
    return dlg


@pytest.mark.parametrize("restart", [False, True])
def test_start_resume_restart_do_nothing_while_a_task_runs(gui, root, wired, restart):
    app, calls = wired
    app.is_running = True
    _open_and_go(gui, app, restart)
    assert calls["erase"] == [] and calls["launch"] == []
    assert calls["box"] and "Another task is still running" in calls["box"][0][1]


def test_restart_erases_then_launches_when_idle(gui, root, wired):
    app, calls = wired
    _open_and_go(gui, app, True)
    assert len(calls["erase"]) == 1 and len(calls["erase"][0]) == 2
    assert len(calls["launch"]) == 1 and calls["box"] == []


def test_run_numcalc_entry_refuses_while_a_task_runs(gui, root, wired):
    app, calls = wired
    app.is_running = True
    before = [w for w in app.winfo_children() if w.winfo_exists()]
    gui.HRTFProjectManager.run_numcalc(app)        # would crash on get_binary_path if it went on
    assert calls["box"] and "Another task is still running" in calls["box"][0][1]
    assert [w for w in app.winfo_children() if w.winfo_exists()] == before   # no dialog


def test_partial_erase_failure_message_is_honest(gui, root, wired, monkeypatch):
    import numcalc_plan as plan
    app, calls = wired

    def boom(projects):
        raise plan.EraseError("could not delete X: locked", partial=True)
    monkeypatch.setattr(plan, "erase_results_all", boom)
    _open_and_go(gui, app, True)
    assert calls["launch"] == []
    msg = calls["box"][0][1]
    assert "Could not erase everything: could not delete X: locked." in msg
    assert "Some results were already erased; nothing was started." in msg
    assert "choose Restart again (or Resume to redo only the missing steps)" in msg
