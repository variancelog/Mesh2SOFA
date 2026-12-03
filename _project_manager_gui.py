import customtkinter as ctk
import json
import math
import os
import shutil
from tkinter import filedialog, messagebox
import subprocess
import sys
import threading
import queue
import ctypes
import types

# Worker/library modules live in core/. Put it on sys.path so the flat imports
# below (and any core module imported directly) resolve when the GUI runs from root.
CORE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core")
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

import app_settings
from project_store import (ProjectStore, CleanState, MESH_ALIGNED, MESH_GRADED,
                           RESOLUTION_MODES, resolution_mode, DEFAULT_STEP_HZ,
                           normalize_step, frequency_plan, export_step_hz)
from inspect_flow import InspectFlow, step2_state
from generate_vtk_outputs import get_freq_steps
from binary_paths import binary_candidates
import numcalc_plan
from run_numcalc_full import auto_instances

# Hide the console window so running as .py looks like .pyw (no terminal).
# A real (hidden) console still exists, so child processes (e.g. NumCalc.exe)
# can inherit it without spawning their own console windows.
if sys.platform == 'win32':
    _hwnd = ctypes.windll.kernel32.GetConsoleWindow()
    if _hwnd:
        ctypes.windll.user32.ShowWindow(_hwnd, 0)  # SW_HIDE

CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0


def describe_export_boundary(project_dir):
    """One-line description of the boundary condition written to a Mesh2HRTF
    export (set in the Blender add-on), read from NumCalc/source_1/NC.inp."""
    nc_inp = os.path.join(project_dir, "NumCalc", "source_1", "NC.inp")
    try:
        with open(nc_inp, "r", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return "unknown (NC.inp not found)"
    if not any(l.strip() == "BOUNDARY" for l in lines):
        return "unknown (NC.inp incomplete)"
    admi, current = [], None
    for line in lines:
        line = line.strip()
        if line.startswith("# Material:"):
            current = line[len("# Material:"):].strip()
        elif line.startswith("ELEM") and " ADMI " in f" {line} ":
            admi.append(current or "unnamed")
            current = None
    if not admi:
        return "rigid"
    return "admittance on " + ", ".join(admi)

# Appearance Settings
ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

# --- COLOR CONSTANTS ---
COLOR_ACTIVE = "#2CC985"
COLOR_DONE = "#3B8ED0"
COLOR_LOCKED = "gray25"
COLOR_ERROR = "#C0392B"
HOVER_ACTIVE = "#209F69"
HOVER_DONE = "#36719F"

class Tooltip:
    """Lightweight tooltip bound to any tkinter/CTk widget."""
    def __init__(self, widget, text):
        self._widget = widget
        self._text = text
        self._tip_win = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")

    def _show(self, event=None):
        if self._tip_win or not self._text:
            return
        x = self._widget.winfo_rootx() + 20
        y = self._widget.winfo_rooty() + self._widget.winfo_height() + 4
        self._tip_win = tw = __import__("tkinter").Toplevel(self._widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        import tkinter as tk
        lbl = tk.Label(
            tw, text=self._text, justify="left",
            background="#2b2b2b", foreground="#e0e0e0",
            relief="solid", borderwidth=1,
            font=("Roboto", 10), wraplength=280, padx=6, pady=4
        )
        lbl.pack()

    def _hide(self, event=None):
        if self._tip_win:
            self._tip_win.destroy()
            self._tip_win = None


class MoveCopyDialog(ctk.CTkToplevel):
    """Dialog to ask user whether to Move or Copy a file."""
    def __init__(self, parent, filename, callback):
        super().__init__(parent)
        self.callback = callback
        self.result = None
        
        self.title("Import Mesh")
        self.geometry("400x180")
        self.resizable(False, False)
        
        # Make modal
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()
        
        # UI
        lbl = ctk.CTkLabel(self, text=f"The file '{filename}' is outside the project folder.\n\nWould you like to MOVE or COPY it\nto the project 'Meshes' folder?", font=("Roboto", 13))
        lbl.pack(pady=20, padx=20)
        
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=10, fill="x")
        
        # Buttons
        btn_cancel = ctk.CTkButton(btn_frame, text="Cancel", fg_color="transparent", border_width=1, text_color=("gray10", "#DCE4EE"), command=self.on_cancel)
        btn_cancel.pack(side="right", padx=10)
        
        btn_move = ctk.CTkButton(btn_frame, text="Move", fg_color="#C0392B", hover_color="#A93226", command=self.on_move)
        btn_move.pack(side="right", padx=10)
        
        btn_copy = ctk.CTkButton(btn_frame, text="Copy", fg_color="#2CC985", hover_color="#209F69", command=self.on_copy)
        btn_copy.pack(side="right", padx=10)

    def on_copy(self):
        self.result = "copy"
        self.callback(self.result)
        self.destroy()

    def on_move(self):
        self.result = "move"
        self.callback(self.result)
        self.destroy()

    def on_cancel(self):
        self.result = None
        self.destroy()

class BlenderOpenDialog(ctk.CTkToplevel):
    """Asks whether to overwrite the existing project .blend or open it as-is."""
    def __init__(self, parent, proj_name, callback):
        super().__init__(parent)
        self.callback = callback
        self.title("Open in Blender")
        self.geometry("440x190")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()

        lbl = ctk.CTkLabel(self,
            text=f"A Blender file for '{proj_name}' already exists.\n\n"
                 "Open the existing file without changes?\n"
                 "or Overwrite it (delete and re-import the graded meshes),\n"
                 ,
            font=("Roboto", 13))
        lbl.pack(pady=20, padx=20)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=10, fill="x")

        ctk.CTkButton(btn_frame, text="Cancel", fg_color="transparent", border_width=1,
                      text_color=("gray10", "#DCE4EE"), command=self.on_cancel).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Overwrite Existing", fg_color="#C0392B",
                      hover_color="#A93226", command=self.on_overwrite).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Open Existing", fg_color="#2CC985",
                      hover_color="#209F69", command=self.on_open).pack(side="right", padx=10)

    def on_overwrite(self): self.callback("overwrite"); self.destroy()
    def on_open(self):      self.callback("open");      self.destroy()
    def on_cancel(self):    self.destroy()

class NumCalcOptionsDialog(ctk.CTkToplevel):
    """Asks whether to run a stability test, the full simulation, or cancel."""
    def __init__(self, parent, freq_label, callback):
        super().__init__(parent)
        self.callback = callback
        self.title("Run NumCalc Simulation")
        self.geometry("460x210")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()

        lbl = ctk.CTkLabel(self,
            text=f"Run a quick STABILITY TEST ({freq_label}) on both ears,\n"
                 "or start the FULL simulation?\n\n"
                 "(The full simulation is very compute-intensive and\n"
                 "can take 8-24 hours.)",
            font=("Roboto", 13))
        lbl.pack(pady=20, padx=20)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=10, fill="x")

        ctk.CTkButton(btn_frame, text="Cancel", fg_color="transparent", border_width=1,
                      text_color=("gray10", "#DCE4EE"), command=self.on_cancel).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Full Sim", fg_color="#C0392B",
                      hover_color="#A93226", command=self.on_full).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Test Only", fg_color="#2CC985",
                      hover_color="#209F69", command=self.on_test).pack(side="right", padx=10)

    def on_test(self):   self.callback("test"); self.destroy()
    def on_full(self):   self.callback("full"); self.destroy()
    def on_cancel(self): self.destroy()

class FullSimDialog(ctk.CTkToplevel):
    """Full NumCalc simulation: what will run, a one-line settings summary,
    collapsible Advanced settings, and Start / Resume / Restart. All numbers and
    texts come from core/numcalc_plan.py. on_start(n, pct, restart) is called
    after the dialog closed (restart already confirmed by the user)."""
    WIDTH = 560
    WARN = "#E0A030"
    GREY = ("gray35", "gray65")
    OUTLINE_TXT = ("gray10", "#DCE4EE")

    def __init__(self, parent, info, on_start):
        super().__init__(parent)
        self.info = info
        self.on_start = on_start
        self.parent_app = parent
        self.mach = info["machine"]
        self.plan = info["plan"]
        self.F, self.FB, self.FS = ("Roboto", 13), ("Roboto Medium", 14), ("Roboto", 11)
        self.title("Full NumCalc Simulation")
        self.geometry(f"{self.WIDTH}x10")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()
        self._open = False
        self._build()

    # --- helpers -----------------------------------------------------------
    def _section(self, title, parent=None):
        fr = ctk.CTkFrame(parent or self)
        fr.pack(fill="x", padx=16 if parent is None else 0, pady=(12, 0))
        ctk.CTkLabel(fr, text=title, font=self.FB, anchor="w").pack(fill="x", padx=12, pady=(8, 2))
        return fr

    def _line(self, parent, text, font=None, color=None, pady=1):
        kw = {"text_color": color} if color else {}
        lb = ctk.CTkLabel(parent, text=text, font=font or self.F, anchor="w",
                          justify="left", wraplength=500, **kw)
        lb.pack(fill="x", padx=12, pady=pady)
        return lb

    def _fit(self, win=None, width=None):
        win = win or self
        win.update_idletasks()
        sc = ctk.ScalingTracker.get_window_scaling(win)
        win.geometry(f"{width or self.WIDTH}x{int(win.winfo_reqheight() / sc) + 4}")

    def _outline_btn(self, parent, text, command, **kw):
        return ctk.CTkButton(parent, text=text, fg_color="transparent", border_width=1,
                             text_color=self.OUTLINE_TXT, command=command, **kw)

    # --- layout ------------------------------------------------------------
    def _build(self):
        info, pl = self.info, self.plan
        # Blocking states: nothing to offer except Cancel.
        blocked = None
        if info.get("lock"):
            pid, started = info["lock"]
            blocked = (f"A full NumCalc simulation is already running on this project "
                       f"(PID {pid}, started {started}). Stop it first (Stop button, or "
                       f"Task Manager / kill {pid}), or wait for it to finish.")
        elif self.mach is None:
            blocked = ("The Python package 'psutil' is required to run the simulation "
                       "safely (it watches memory). Install it with: pip install psutil")
        elif pl["state"] == "error":
            blocked = ("Cannot tell how many frequency steps this export has "
                       "(parameters.json is missing or unreadable). Re-export the "
                       "project from Blender.")
        if blocked:
            s = self._section("Cannot start")
            self._line(s, blocked, color=self.WARN, pady=(2, 8))
            btns = ctk.CTkFrame(self, fg_color="transparent")
            btns.pack(fill="x", padx=16, pady=14)
            self._outline_btn(btns, "Cancel", self.destroy, height=36, width=80).pack(side="left")
            self._fit()
            return

        done, total, left = pl["done"], pl["total"], pl["left"]
        state = pl["state"]
        s1 = self._section("What will run")
        if state == "fresh":
            self._line(s1, f"{total} frequency steps to run", font=("Roboto Medium", 13))
            self._line(s1, "Nothing has been simulated for this export yet.", font=self.FS, color=self.GREY)
        elif state == "complete":
            self._line(s1, f"All {total} frequency steps are complete", font=("Roboto Medium", 13),
                       color=COLOR_ACTIVE)
            pb = ctk.CTkProgressBar(s1, height=10, progress_color=COLOR_ACTIVE)
            pb.set(1.0)
            pb.pack(fill="x", padx=12, pady=(2, 4))
            self._line(s1, (info["last"] + " " if info["last"] else "") +
                       "There is nothing left to run - continue with Step 7 to generate the SOFA files.",
                       font=self.FS, color=self.GREY)
        else:
            self._line(s1, f"{left} of {total} frequency steps remaining", font=("Roboto Medium", 13))
            pb = ctk.CTkProgressBar(s1, height=10)
            pb.set(done / total)
            pb.pack(fill="x", padx=12, pady=(2, 4))
            self._line(s1, (info["last"] + " " if info["last"] else "") +
                       "Resume keeps the finished steps and runs only what is left.",
                       font=self.FS, color=self.GREY)
        for name, prog in (("Left", info["left"]), ("Right", info["right"])):
            self._line(s1, numcalc_plan.ear_line(name, prog["done"], prog["total"]))
        self._line(s1, info["project_line"], font=self.FS, color=self.GREY)
        self._line(s1, numcalc_plan.est_line(info["est_range"]), font=self.FS, color=self.GREY)
        ctk.CTkLabel(s1, text="", height=2).pack()

        # Collapsed summary + Advanced toggle
        self.logical = self.mach["logical"]
        self.n0, self.pct0 = info["saved"]
        self.default_n = auto_instances(self.logical)
        self.restart_only = state == "complete"
        self.bar = ctk.CTkFrame(self, fg_color="transparent")
        self.bar.pack(fill="x", padx=16, pady=(12, 0))
        self.summary = ctk.CTkLabel(self.bar, text="", font=self.F, anchor="w", justify="left")
        self.summary.pack(side="left", padx=12)
        self.toggle = ctk.CTkButton(self.bar, text="", width=150, height=26, fg_color="transparent",
                                    border_width=1, text_color=self.OUTLINE_TXT, font=self.FS,
                                    command=self._flip)
        self.toggle.pack(side="right")
        self.warn_out = ctk.CTkLabel(self, text="", font=self.FS, text_color=self.WARN, anchor="w",
                                     justify="left", wraplength=510)
        self.adv = ctk.CTkFrame(self, fg_color="transparent")

        s2 = self._section("This computer", self.adv)
        m = self.mach
        self._line(s2, numcalc_plan.machine_line(m))
        ctk.CTkLabel(s2, text="", height=2).pack()

        s3 = self._section("Settings (only used if you restart)" if self.restart_only
                           else "Settings for this run", self.adv)
        row1 = ctk.CTkFrame(s3, fg_color="transparent")
        row1.pack(fill="x", padx=12, pady=(4, 0))
        ctk.CTkLabel(row1, text="Steps to run at once", font=self.F, width=170, anchor="w").pack(side="left")
        self.inst_val = ctk.CTkLabel(row1, text="", font=("Roboto Medium", 13), width=130, anchor="e")
        self.inst_val.pack(side="right")
        if self.logical > 1:
            self.inst = ctk.CTkSlider(row1, from_=1, to=self.logical, number_of_steps=self.logical - 1,
                                      command=self._refresh)
            self.inst.set(self.n0)
            self.inst.pack(side="left", fill="x", expand=True, padx=8)
            self._line(s3, "More at once finishes sooner. Leaving one thread free keeps the computer "
                           "usable while it runs.", font=self.FS, color=self.GREY)
        else:
            self.inst = None     # single-thread machine: nothing to choose
            self._line(s3, "This computer has a single processor thread, so steps run one at a time.",
                       font=self.FS, color=self.GREY)
        row2 = ctk.CTkFrame(s3, fg_color="transparent")
        row2.pack(fill="x", padx=12, pady=(8, 0))
        ctk.CTkLabel(row2, text="RAM NumCalc may use", font=self.F, width=170, anchor="w").pack(side="left")
        self.ram_val = ctk.CTkLabel(row2, text="", font=("Roboto Medium", 13), width=130, anchor="e")
        self.ram_val.pack(side="right")
        self.ram = ctk.CTkSlider(row2, from_=numcalc_plan.MIN_RAM_PERCENT, to=numcalc_plan.MAX_RAM_PERCENT,
                                 number_of_steps=(numcalc_plan.MAX_RAM_PERCENT - numcalc_plan.MIN_RAM_PERCENT) // 5,
                                 command=self._refresh)
        self.ram.set(self.pct0)
        self.ram.pack(side="left", fill="x", expand=True, padx=8)
        self._line(s3, "Steps only start when their estimated RAM fits inside this limit.",
                   font=self.FS, color=self.GREY)
        self.effect = self._line(s3, "", pady=(8, 2))
        self.warn = self._line(s3, "", font=self.FS, color=self.WARN)
        bot = ctk.CTkFrame(s3, fg_color="transparent")
        bot.pack(fill="x", padx=12, pady=(2, 8))
        self._outline_btn(bot, "Reset to defaults", self._reset, width=130, height=24,
                          font=self.FS).pack(side="left")
        ctk.CTkLabel(bot, text="Your choices are remembered for next time.", font=self.FS,
                     text_color=self.GREY).pack(side="right")

        # Footer
        self._line(self, "The computer is kept awake during the run. Progress appears in the log and is saved "
                         "in the Exports folder. You can stop at any time and resume later.",
                   font=self.FS, color=self.GREY, pady=(10, 0)).pack_configure(padx=28)
        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=16, pady=14)
        green = dict(fg_color=COLOR_ACTIVE, hover_color=HOVER_ACTIVE, text_color="#10241B", height=36,
                     font=("Roboto Medium", 14))
        if state == "fresh":
            ctk.CTkButton(btns, text="Start Full NumCalc Simulation", command=lambda: self._go(False),
                          **green).pack(side="right")
        elif state == "partial":
            ctk.CTkButton(btns, text="Resume NumCalc Simulation", command=lambda: self._go(False),
                          **green).pack(side="right")
        if state != "fresh":
            ctk.CTkButton(btns, text="Restart NumCalc Simulation", fg_color="transparent", border_width=1,
                          border_color=COLOR_ERROR, text_color="#E36A5C", hover_color="#3A1F1C", height=36,
                          font=("Roboto Medium", 13), command=self._confirm_restart).pack(side="right", padx=10)
        self._outline_btn(btns, "Cancel", self.destroy, height=36, width=80).pack(side="left")
        self._refresh()

    # --- behaviour -----------------------------------------------------------
    def _values(self):
        n = int(round(self.inst.get())) if self.inst is not None else 1
        pct = int(round(self.ram.get() / 5) * 5)
        return n, pct

    def _refresh(self, *_):
        n, pct = self._values()
        m, i = self.mach, self.info
        d = numcalc_plan.describe_settings(n, pct, m["total_gb"], m["free_gb"], self.logical,
                                           i["est_range"], restart_only=self.restart_only)
        self.inst_val.configure(text=numcalc_plan.instances_label(n, self.logical))
        self.ram_val.configure(text=numcalc_plan.ram_label(pct, m["total_gb"]))
        self.summary.configure(text=d["summary"])
        self.effect.configure(text=d["effect"])
        text = "\n".join(d["warnings"])
        self.warn.configure(text=text)
        self.warn_out.configure(text=text)
        self._layout()

    def _layout(self):
        self.toggle.configure(text="Hide advanced settings  ^" if self._open else "Advanced settings  v")
        self.adv.pack_forget()
        self.warn_out.pack_forget()
        if self._open:
            self.adv.pack(fill="x", padx=16, after=self.bar)
        elif self.warn_out.cget("text"):
            self.warn_out.pack(fill="x", padx=28, pady=(4, 0), after=self.bar)
        self._fit()

    def _flip(self):
        self._open = not self._open
        self._layout()

    def _reset(self):
        if self.inst is not None:
            self.inst.set(self.default_n)
        self.ram.set(numcalc_plan.DEFAULT_RAM_PERCENT)
        self._refresh()

    def _go(self, restart):
        n, pct = self._values()
        cb = self.on_start
        self.destroy()
        cb(n, pct, restart)

    def _confirm_restart(self):
        pl, info = self.plan, self.info
        win = ctk.CTkToplevel(self)
        win.title("Restart NumCalc Simulation?")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.grab_set()
        ctk.CTkLabel(win, text="Erase the previous simulation and start again?",
                     font=("Roboto Medium", 15), anchor="w").pack(fill="x", padx=20, pady=(18, 6))
        body = numcalc_plan.restart_confirm_text(pl["done"], pl["total"], info["computing_s"])
        ctk.CTkLabel(win, text=body, font=self.F, anchor="w", justify="left",
                     wraplength=440).pack(fill="x", padx=20)
        if pl["left"]:
            ctk.CTkLabel(win, text=numcalc_plan.resume_hint(pl["left"]), font=self.FS,
                         text_color=self.WARN, anchor="w", justify="left",
                         wraplength=440).pack(fill="x", padx=20, pady=(10, 0))
        b = ctk.CTkFrame(win, fg_color="transparent")
        b.pack(fill="x", padx=16, pady=16)
        ctk.CTkButton(b, text="Erase and Restart", fg_color=COLOR_ERROR, hover_color="#A93226",
                      height=34, font=("Roboto Medium", 13),
                      command=lambda: (win.destroy(), self._go(True))).pack(side="right")
        self._outline_btn(b, "Keep my results", win.destroy, height=34).pack(side="right", padx=10)
        self._fit(win, width=480)


class TiltSettingsDialog(ctk.CTkToplevel):
    """Popup window for DFHRTF Generation (Spectral Tilt)"""
    def __init__(self, parent, callback):
        super().__init__(parent)
        self.callback = callback
        self.title("Generate Extras")
        self.geometry("400x250")
        
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        
        self.lbl = ctk.CTkLabel(self, text="Spectral Tilt Settings", font=("Roboto Medium", 16))
        self.lbl.pack(pady=20)

        self.frame = ctk.CTkFrame(self)
        self.frame.pack(pady=10, padx=20, fill="x")

        self.lbl_tilt = ctk.CTkLabel(self.frame, text="Tilt (dB/octave):")
        self.lbl_tilt.grid(row=0, column=0, padx=10, pady=20)
        
        self.entry_tilt = ctk.CTkEntry(self.frame, placeholder_text="0.0")
        self.entry_tilt.grid(row=0, column=1, padx=10, pady=20)
        self.entry_tilt.insert(0, "0.0") # Default

        self.btn_run = ctk.CTkButton(self, text="Generate CSV & Plot", fg_color="green", command=self.on_confirm)
        self.btn_run.pack(pady=20, padx=20, fill="x")

    def on_confirm(self):
        try:
            val = float(self.entry_tilt.get())
            self.callback(val)
            self.destroy()
        except ValueError:
            messagebox.showerror("Error", "Please enter a valid number for tilt (e.g. -1.0 or 0).")

def step_summary(mode, step):
    """One-line description of the frequency plan for a mode and step, e.g.
    'Standard @ 100 Hz: 180 frequencies up to 18 kHz, 512-sample SOFAs'."""
    plan = frequency_plan(mode, step)
    name = resolution_mode(mode)["label"].split(" (")[0]
    smp = 512 if plan["double_length"] else 256
    return (f"{name} @ {plan['step_hz']} Hz: {plan['num_freqs']} frequencies "
            f"up to {plan['max_hz'] / 1000:g} kHz, {smp}-sample SOFAs")


class StepSizeDialog(ctk.CTkToplevel):
    """Popup to choose the per-project frequency step (150 / 100 Hz)."""
    def __init__(self, parent, current_step, mode, base_path, callback):
        super().__init__(parent)
        self.callback = callback
        self.mode = mode
        self.export_step = export_step_hz(base_path) if base_path else None
        self.title("Frequency Step Size")
        self.geometry("440x330")

        self.lift()
        self.attributes("-topmost", True)
        self.focus()

        ctk.CTkLabel(self, text="Frequency Step Size", font=("Roboto Medium", 16)).pack(pady=(15, 8))

        self.seg = ctk.CTkSegmentedButton(self, values=["150 Hz", "100 Hz"], command=self._refresh)
        self.seg.pack(pady=5)
        self.seg.set(f"{normalize_step(current_step)} Hz")

        ctk.CTkLabel(
            self, wraplength=390, justify="left",
            text=("150 Hz is sufficient for DFHRTF. 100 Hz gives a finer frequency grid "
                  "and 512-sample SOFAs, but simulates 1.5x more frequencies (about 1.5x "
                  "NumCalc time and more total disk).")).pack(pady=8, padx=20)

        self.lbl_summary = ctk.CTkLabel(self, wraplength=390, justify="left")
        self.lbl_summary.pack(pady=4, padx=20)
        self.lbl_export = ctk.CTkLabel(self, wraplength=390, justify="left", text_color="#E0A030")
        self.lbl_export.pack(pady=4, padx=20)

        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(pady=12)
        ctk.CTkButton(row, text="Apply", fg_color="green", width=100, command=self.on_apply).pack(side="left", padx=8)
        ctk.CTkButton(row, text="Cancel", width=100, command=self.destroy).pack(side="left", padx=8)
        self._refresh()

    def _selected(self):
        return 100 if self.seg.get().startswith("100") else 150

    def _refresh(self, _value=None):
        step = self._selected()
        self.lbl_summary.configure(text=step_summary(self.mode, step))
        if self.export_step is not None and self.export_step != step:
            self.lbl_export.configure(text=(
                f"The existing export uses {self.export_step} Hz. Delete Exports/Left_Project "
                "and Right_Project and re-export from Blender."))
        else:
            self.lbl_export.configure(text="")

    def on_apply(self):
        self.callback(self._selected())
        self.destroy()


class VTKSettingsDialog(ctk.CTkToplevel):
    """Popup window for VTK Export (Frequency Range)"""
    def __init__(self, parent, callback, export_info="", default_max=16000.0, validate=None):
        super().__init__(parent)
        self.callback = callback
        # validate(min_hz, max_hz) -> error text or None (checks the export grid)
        self.validate = validate
        self.title("Generate Paraview VTK Files")
        self.geometry("400x250")
        
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        
        self.lbl = ctk.CTkLabel(self, text="VTK Export Settings", font=("Roboto Medium", 16))
        self.lbl.pack(pady=(20, 5 if export_info else 20))
        if export_info:
            ctk.CTkLabel(self, text=export_info).pack(pady=(0, 5))

        self.frame = ctk.CTkFrame(self)
        self.frame.pack(pady=10, padx=20, fill="x")

        # Min Freq
        self.lbl_min = ctk.CTkLabel(self.frame, text="Min Freq (Hz):")
        self.lbl_min.grid(row=0, column=0, padx=10, pady=10, sticky="w")
        self.entry_min = ctk.CTkEntry(self.frame, placeholder_text="1000")
        self.entry_min.grid(row=0, column=1, padx=10, pady=10, sticky="ew")
        self.entry_min.insert(0, "1000")

        # Max Freq
        self.lbl_max = ctk.CTkLabel(self.frame, text="Max Freq (Hz):")
        self.lbl_max.grid(row=1, column=0, padx=10, pady=10, sticky="w")
        self.entry_max = ctk.CTkEntry(self.frame, placeholder_text=f"{default_max:g}")
        self.entry_max.grid(row=1, column=1, padx=10, pady=10, sticky="ew")
        self.entry_max.insert(0, f"{default_max:g}")

        self.frame.grid_columnconfigure(1, weight=1)

        self.btn_run = ctk.CTkButton(self, text="Generate VTK Files", fg_color="green", command=self.on_confirm)
        self.btn_run.pack(pady=10, padx=20, fill="x")

    def on_confirm(self):
        try:
            min_freq = float(self.entry_min.get())
            max_freq = float(self.entry_max.get())
            if not (math.isfinite(min_freq) and math.isfinite(max_freq))                     or min_freq < 0 or max_freq < min_freq:
                raise ValueError
        except ValueError:
            messagebox.showerror("Error", "Please enter valid positive numbers (Min <= Max).",
                                 parent=self)
            return
        err = self.validate(min_freq, max_freq) if self.validate else None
        if err:
            messagebox.showerror("Error", err, parent=self)
            return
        self.callback(min_freq, max_freq)
        self.destroy()

class VTKDoneDialog(ctk.CTkToplevel):
    """Shown after a VTK export that wrote at least one ear: OK, or open the result
    straight in the VTK viewer."""
    def __init__(self, parent, message, on_open, warning=False):
        super().__init__(parent)
        self.on_open = on_open
        self.title("VTK Export")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()

        ctk.CTkLabel(self, text=message, font=("Roboto", 13), justify="left",
                     text_color=("#B9770E", "#F5B041") if warning else None,
                     wraplength=420).pack(pady=(20, 10), padx=20)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=(5, 15), fill="x")
        ctk.CTkButton(btn_frame, text="OK", width=80, fg_color="transparent", border_width=1,
                      text_color=("gray10", "#DCE4EE"), command=self.destroy).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Open in VTK Viewer", fg_color="#2CC985",
                      hover_color="#209F69", command=self.on_open_click).pack(side="right", padx=10)
        self.bind("<Return>", lambda _e: self.on_open_click())
        self.bind("<Escape>", lambda _e: self.destroy())

    def on_open_click(self):
        self.destroy()
        self.on_open()


class GridSelectionDialog(ctk.CTkToplevel):
    """Dialog to allow multi-selection of evaluation grids."""
    def __init__(self, parent, available_grids, selected_grids_str, callback):
        super().__init__(parent)
        self.callback = callback
        self.title("Select Evaluation Grids")
        self.geometry("350x400")
        
        self.attributes('-topmost', True)
        self.focus_force()
        self.grab_set()

        self.lbl_title = ctk.CTkLabel(self, text="Select Grids to Process:", font=("Roboto", 14, "bold"))
        self.lbl_title.pack(pady=15)

        self.scroll_frame = ctk.CTkScrollableFrame(self, width=300, height=250)
        self.scroll_frame.pack(pady=10, padx=20, fill="both", expand=True)

        self.checkboxes = {}
        selected_list = [g.strip() for g in selected_grids_str.split(",")] if selected_grids_str else []

        for grid in available_grids:
            var = ctk.StringVar(value="on" if grid in selected_list else "off")
            cb = ctk.CTkCheckBox(self.scroll_frame, text=grid, variable=var, onvalue="on", offvalue="off")
            cb.pack(pady=5, anchor="w")
            self.checkboxes[grid] = var

        self.btn_save = ctk.CTkButton(self, text="Save Selection", fg_color="green", command=self.on_save)
        self.btn_save.pack(pady=15)

    def on_save(self):
        selected = [grid for grid, var in self.checkboxes.items() if var.get() == "on"]
        self.callback(",".join(selected))
        self.destroy()

class MeshQualityDialog(ctk.CTkToplevel):
    """Dialog shown when graded meshes have critical quality issues (blocks Blender)."""
    def __init__(self, parent, mesh_path, callback):
        super().__init__(parent)
        self.callback = callback
        self.mesh_path = mesh_path
        self.title("Mesh Quality Issues — Blender Blocked")
        self.geometry("500x210")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()

        lbl = ctk.CTkLabel(self,
            text="One or more graded meshes have critical quality issues.\n"
                 "The Blender step is blocked until they are resolved.\n\n"
                 "Repair automatically, or open the problem viewer to inspect.",
            font=("Roboto", 13))
        lbl.pack(pady=20, padx=20)

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=10, fill="x")

        ctk.CTkButton(btn_frame, text="Cancel", fg_color="transparent", border_width=1,
                      text_color=("gray10", "#DCE4EE"), command=self.on_cancel).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Visualize Problems", fg_color="#C0392B",
                      hover_color="#A93226", command=self.on_visualize).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Attempt Repair", fg_color="#2CC985",
                      hover_color="#209F69", command=self.on_repair).pack(side="right", padx=10)

    def on_repair(self):    self.callback("repair", self.mesh_path);    self.destroy()
    def on_visualize(self): self.callback("visualize", self.mesh_path); self.destroy()
    def on_cancel(self):    self.destroy()


class InspectStuckDialog(ctk.CTkToplevel):
    """Shown by the one-click Step 2 when the automatic repair could not fix the
    mesh. Plain sentences only; "Try repair again" re-runs the repair, "Close"
    leaves the mesh as it is. (The tunnel fixer is never offered here: it needs a
    watertight, manifold mesh.)"""
    def __init__(self, parent, sentences, on_retry):
        super().__init__(parent)
        self.on_retry = on_retry
        self.title("Inspect & Fix - the mesh needs more work")
        self.geometry("520x280")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()

        ctk.CTkLabel(self, text="The automatic repair couldn't fix these problems:",
                     font=("Roboto", 13), justify="left").pack(pady=(16, 6), padx=20, anchor="w")
        box = ctk.CTkTextbox(self, height=120, width=480)
        box.pack(pady=6, padx=20, fill="both", expand=False)
        box.insert("end", "\n".join("- " + s for s in sentences))
        box.configure(state="disabled")

        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=10, fill="x")
        ctk.CTkButton(btn_frame, text="Close", fg_color="transparent", border_width=1,
                      text_color=("gray10", "#DCE4EE"), command=self.destroy).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Try repair again", fg_color="#2CC985",
                      hover_color="#209F69", command=self.on_try_again).pack(side="right", padx=10)

    def on_try_again(self):
        self.destroy()
        self.on_retry()


class NextDefectDialog(ctk.CTkToplevel):
    """After a kept hole fix when more see-through holes remain (rest clean)."""
    def __init__(self, parent, sentences, on_fix_next):
        super().__init__(parent)
        self.on_fix_next = on_fix_next
        self.title("Hole fixed - more to do")
        self.geometry("480x220")
        self.resizable(False, False)
        self.lift()
        self.attributes("-topmost", True)
        self.focus()
        self.grab_set()
        ctk.CTkLabel(self, text="The fix was saved. " + " ".join(sentences),
                     font=("Roboto", 13), justify="left", wraplength=430
                     ).pack(pady=(24, 10), padx=20, anchor="w")
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(pady=10, fill="x", side="bottom")
        ctk.CTkButton(btn_frame, text="Later", fg_color="transparent", border_width=1,
                      text_color=("gray10", "#DCE4EE"), command=self.destroy).pack(side="right", padx=10)
        ctk.CTkButton(btn_frame, text="Fix the next defect", fg_color="#C0392B",
                      hover_color="#A93226", command=self.on_next).pack(side="right", padx=10)

    def on_next(self):
        self.destroy()
        self.on_fix_next()


class HRTFProjectManager(ctk.CTk):
    def __init__(self):
        super().__init__()

        # Window Setup
        self.title("Mesh2SOFA")
        self.geometry("800x800")
        
        self.app_settings = dict(app_settings.DEFAULTS)
        self._settings_notes = []
        self.load_app_settings()

        # Data State
        self.project_data = {
            "base_path": "",
            "project_resolution": "standard", # Default: standard | lowres | hires
            "step_size": DEFAULT_STEP_HZ,     # Frequency step: 150 (default) | 100
            "scripts_path": os.path.dirname(os.path.abspath(__file__)),       
            "eval_grid": "",                   
            "raw_scan": "",
            "progress": 0 
        }

        # Process Management
        self.current_process = None
        self.log_queue = queue.Queue()
        self.is_running = False
        self._numcalc_active = False   # a NumCalc run (test or full) is in progress

        # Closing the window while NumCalc runs asks first.
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        # Layout Configuration
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=0) 
        self.grid_rowconfigure(1, weight=0) 
        self.grid_rowconfigure(2, weight=1) 
        
        self.create_widgets()
        self.update_ui_from_data()
        
        # Start checking the log queue
        self.check_log_queue()

    def create_widgets(self):
        # --- TITLE AREA ---
        self.frame_top = ctk.CTkFrame(self, fg_color="transparent")
        self.frame_top.grid(row=0, column=0, pady=20, padx=20, sticky="ew")
        
        self.lbl_title = ctk.CTkLabel(self.frame_top, text="No Project Loaded", font=("Roboto Medium", 24))
        self.lbl_title.pack(side="left")
        self.lbl_title.bind("<Button-1>", self.open_project_folder)
        self.lbl_title.bind("<Enter>", lambda e: self.lbl_title.configure(cursor="hand2", text_color="#7ecfad"))
        self.lbl_title.bind("<Leave>", lambda e: self.lbl_title.configure(cursor="", text_color="white"))

        self.frame_controls = ctk.CTkFrame(self.frame_top, fg_color="transparent")
        self.frame_controls.pack(side="right")
        
        self.btn_refresh = ctk.CTkButton(self.frame_controls, text="Refresh", width=80, command=self.manual_refresh)
        self.btn_refresh.pack(side="right", padx=5)

        self.btn_load = ctk.CTkButton(self.frame_controls, text="Open", width=80, fg_color="#444", command=self.load_project_json)
        self.btn_load.pack(side="right", padx=5)

        self.btn_new = ctk.CTkButton(self.frame_controls, text="New", width=80, fg_color="#28a745", hover_color="#218838", command=self.create_new_project)
        self.btn_new.pack(side="right", padx=5)

        # --- SECTION 1: PATHS & CONFIG ---
        self.tabview_config = ctk.CTkTabview(self, height=0)
        self.tabview_config.grid(row=1, column=0, padx=20, pady=(10, 0), sticky="ew")
        
        self.tabview_config.add("  App Settings  ")
        self.tabview_config.add("  Project Settings  ")
        self.tabview_config.set("  App Settings  ")

        tab_app = self.tabview_config.tab("  App Settings  ")
        tab_app.grid_columnconfigure(1, weight=1)
        
        tab_proj = self.tabview_config.tab("  Project Settings  ")
        tab_proj.grid_columnconfigure(1, weight=1)

        # APP TAB PATH BUTTONS
        self.add_config_row(0, "Mesh2HRTF Root:", "entry_m2h", "C:/Mesh2HRTF", browse_cmd=self.browse_m2h, parent_frame=tab_app)
        self.add_config_row(1, "Blender Executable:", "entry_blender", "Path to blender.exe...", browse_cmd=self.browse_blender, parent_frame=tab_app)
        self.add_config_row(2, "Mesh Grading Tool Bin:", "entry_bins", os.getcwd(), browse_cmd=self.browse_bins, parent_frame=tab_app)

        # PROJECT TAB PATH BUTTONS
        # entry_base must exist for all base-path readers (.get()/.insert()), but the
        # folder is no longer user-selectable — it is derived from project.json location.
        self.entry_base = ctk.CTkEntry(tab_proj, placeholder_text="Select project root...")
        # (intentionally not gridded — kept hidden as the base-path store)

        # Resolution mode toggle (replaces the old Project Folder row)
        _MODE_LABELS = {k: RESOLUTION_MODES[k]["label"]
                        for k in ("lowres", "standard", "hires")}
        self._mode_label_to_value = {v: k for k, v in _MODE_LABELS.items()}
        self._mode_value_to_label = _MODE_LABELS

        lbl_mode = ctk.CTkLabel(tab_proj, text="Project Mode:")
        lbl_mode.grid(row=0, column=0, padx=10, pady=5, sticky="w")

        self.seg_mode = ctk.CTkSegmentedButton(
            tab_proj,
            values=list(_MODE_LABELS.values()),
            command=self.on_mode_changed,
        )
        self.seg_mode.grid(row=0, column=1, padx=10, pady=5, sticky="ew")
        self.seg_mode.set(_MODE_LABELS["standard"])  # default; updated in update_ui_from_data

        self.btn_step = ctk.CTkButton(tab_proj, text=f"Step: {DEFAULT_STEP_HZ} Hz", width=80,
                                      command=self.open_step_dialog)
        self.btn_step.grid(row=0, column=2, padx=10, pady=5)
        Tooltip(self.btn_step, "Frequency step size for the simulation.")

        # Tooltips are attached after the widget is rendered so _buttons_dict is populated.
        self.after(100, self._attach_mode_tooltips)

        lbl_grid = ctk.CTkLabel(tab_proj, text="Evaluation Grid(s):")
        lbl_grid.grid(row=1, column=0, padx=10, pady=5, sticky="w")
        self.entry_grid = ctk.CTkEntry(tab_proj, placeholder_text="Set Mesh2HRTF Path first...", state="disabled")
        self.entry_grid.grid(row=1, column=1, padx=10, pady=5, sticky="ew")
        self.btn_select_grids = ctk.CTkButton(tab_proj, text="Select Grids", width=80, command=self.open_grid_dialog)
        self.btn_select_grids.grid(row=1, column=2, padx=10, pady=5)

        self.add_config_row(2, "Raw Mesh:", "entry_raw", "Browse to import a raw mesh (.obj/.ply/.stl)...", browse_cmd=self.browse_raw, parent_frame=tab_proj)
        # Read-only: the only way to set a raw mesh is via Browse → import.
        # Freetyping does nothing (the field is only ever read, never triggers
        # import), and now disabling the field makes that explicit.
        self.entry_raw.configure(state="disabled")

        # --- SECTION 2: WORKFLOW ACTIONS ---
        self.frame_actions = ctk.CTkFrame(self)
        self.frame_actions.grid(row=2, column=0, padx=20, pady=(5, 20), sticky="nsew")
        
        self.lbl_workflow = ctk.CTkLabel(self.frame_actions, text="Workflow Steps", font=("Roboto Medium", 18))
        self.lbl_workflow.grid(row=0, column=0, padx=10, pady=5, sticky="w")

        # Restore (tunnel fix undo). Lives in the header row of the workflow
        # frame, next to the steps; shown only while the backup made by the
        # first in-app tunnel fix exists (see update_workflow_state).
        self.btn_restore_tunnel = ctk.CTkButton(
            self.frame_actions, text="Restore mesh from before Step 2 fixes",
            width=250, height=26, fg_color="transparent", border_width=1,
            text_color=("gray10", "#DCE4EE"), command=self.restore_pre_tunnel_mesh)
        self.btn_restore_tunnel.grid(row=0, column=1, padx=10, pady=5, sticky="e")
        self.btn_restore_tunnel.grid_remove()

        # WORKFLOW BUTTONS
        self.btn_align = ctk.CTkButton(self.frame_actions, text="1. Align Mesh", command=self.run_alignment)
        self.btn_align.grid(row=1, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.btn_inspect = ctk.CTkButton(self.frame_actions, text="2. Inspect & Fix Mesh", command=self.run_inspect_fix)
        self.btn_inspect.grid(row=2, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.btn_process = ctk.CTkButton(self.frame_actions, text="3. Process & Grade Mesh", command=self.run_processing)
        self.btn_process.grid(row=3, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.btn_blender = ctk.CTkButton(self.frame_actions, text="4. Open Graded Meshes in Blender (Setup Scene)", command=self.run_blender_setup)
        self.btn_blender.grid(row=4, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.btn_export = ctk.CTkButton(self.frame_actions, text="5. Export Project Folders (Manual/Script)", state="disabled", fg_color="gray30", text_color="gray")
        self.btn_export.grid(row=5, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.btn_numcalc = ctk.CTkButton(self.frame_actions, text="6. Run NumCalc Simulation", command=self.run_numcalc)
        self.btn_numcalc.grid(row=6, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.btn_sofa = ctk.CTkButton(self.frame_actions, text="7. Generate Mastered SOFA Files", command=self.run_sofa_generation)
        self.btn_sofa.grid(row=7, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        # EXTRAS SECTION
        self.lbl_extras_spacer = ctk.CTkLabel(self.frame_actions, text="EXTRAS", font=("Roboto Medium", 12))
        self.lbl_extras_spacer.grid(row=8, column=0, columnspan=2, pady=(10, 0))

        self.frame_extras = ctk.CTkFrame(self.frame_actions, fg_color="transparent")
        self.frame_extras.grid(row=9, column=0, columnspan=2, padx=10, pady=5, sticky="ew")
        self.frame_extras.grid_columnconfigure(0, weight=1)
        self.frame_extras.grid_columnconfigure(1, weight=1)

        self.btn_extras = ctk.CTkButton(self.frame_extras, text="Generate DFHRTF Files", command=self.open_tilt_dialog)
        self.btn_extras.grid(row=0, column=0, padx=(0, 5), sticky="ew")

        self.btn_vtk = ctk.CTkButton(self.frame_extras, text="Generate Paraview VTK Files", command=self.open_vtk_dialog)
        self.btn_vtk.grid(row=0, column=1, padx=(5, 0), sticky="ew")

        # LOGGING AREA
        self.textbox = ctk.CTkTextbox(self.frame_actions, height=150)
        self.textbox.grid(row=10, column=0, columnspan=2, padx=10, pady=10, sticky="nsew")
        self._flush_settings_notes()

        self.btn_stop = ctk.CTkButton(self.frame_actions, text="STOP PROCESS", fg_color=COLOR_ERROR, state="disabled", command=self.kill_process)
        self.btn_stop.grid(row=11, column=0, columnspan=2, padx=10, pady=5, sticky="ew")

        self.frame_actions.grid_rowconfigure(10, weight=1)
        self.frame_actions.grid_columnconfigure(0, weight=1)

    def add_config_row(self, row, label_text, attr_name, placeholder, browse_cmd=None, parent_frame=None):
        parent = parent_frame if parent_frame else self.frame_config
        lbl = ctk.CTkLabel(parent, text=label_text)
        lbl.grid(row=row, column=0, padx=10, pady=5, sticky="w")
        entry = ctk.CTkEntry(parent, placeholder_text=placeholder)
        entry.grid(row=row, column=1, padx=10, pady=5, sticky="ew")
        setattr(self, attr_name, entry)
        if browse_cmd:
            btn = ctk.CTkButton(parent, text="Browse", width=80, command=browse_cmd)
            btn.grid(row=row, column=2, padx=10, pady=5)

    # --- PROCESS & LOGGING ENGINE ---
    
    def run_external_command(self, cmd_list, cwd=None, shell=False, on_done=None):
        """Standard runner for single process. on_done(rc), if given, is called on
        the GUI thread after the process ended and the log has drained."""
        if self.is_running: return self.log("[!] Process running...")
        self._on_done = on_done
        
        def target():
            self.is_running = True
            self.btn_stop.configure(state="normal")
            rc = None
            try:
                # stdin=DEVNULL: a worker that prompts with input() must fail
                # fast instead of waiting forever on the GUI's hidden console.
                self.current_process = subprocess.Popen(
                    cmd_list, cwd=cwd, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1, universal_newlines=True, shell=shell, creationflags=CREATE_NO_WINDOW
                )
                for line in iter(self.current_process.stdout.readline, ''):
                    self.log_queue.put(line.strip())
                self.current_process.stdout.close()
                rc = self.current_process.wait()
                if rc == 0: self.log_queue.put("[+] Success.")
                else: self.log_queue.put(f"[X] Failed (Code {rc}).")
            except Exception as e:
                self.log_queue.put(f"[!] Error: {str(e)}")
            finally:
                self.current_process = None
                self.is_running = False
                self._last_rc = rc
                self.log_queue.put("DONE")
        
        t = threading.Thread(target=target, daemon=True)
        t.start()

    def run_sequential_commands(self, cmd_list_of_lists):
        """Runs multiple commands sequentially in the same thread (for NumCalc Left then Right)"""
        if self.is_running: return self.log("[!] Process running...")

        def target():
            self.is_running = True
            self.btn_stop.configure(state="normal")
            
            for cmd in cmd_list_of_lists:
                if not self.is_running: break # Stop requested
                
                try:
                    # Log which script is starting (e.g. Left or Right)
                    desc = "NumCalc Step"
                    if "Left" in str(cmd): desc = "Left Ear Simulation"
                    elif "Right" in str(cmd): desc = "Right Ear Simulation"
                    
                    self.log_queue.put(f"--> Starting: {desc}...")
                    
                    self.current_process = subprocess.Popen(
                        cmd, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, bufsize=1, universal_newlines=True, creationflags=CREATE_NO_WINDOW
                    )
                    
                    for line in iter(self.current_process.stdout.readline, ''):
                        self.log_queue.put(line.strip())
                    
                    self.current_process.stdout.close()
                    rc = self.current_process.wait()
                    
                    if rc != 0:
                        self.log_queue.put(f"[!] Step failed with code {rc}")
                        break
                        
                except Exception as e:
                    self.log_queue.put(f"[!] Execution Error: {e}")
                    break
            
            self.current_process = None
            self.is_running = False
            self.log_queue.put("DONE")

        t = threading.Thread(target=target, daemon=True)
        t.start()

    def check_log_queue(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                if msg == "DONE":
                    self._numcalc_active = False
                    self.manual_refresh()
                    self.btn_stop.configure(state="disabled")
                    if getattr(self, '_pending_mesh_check', False):
                        self._pending_mesh_check = False
                        self.after(200, self._check_mesh_quality_result)
                    if getattr(self, '_pending_import_check', False):
                        self._pending_import_check = False
                        self.after(200, self._check_import_result)
                    cb = getattr(self, '_on_done', None)
                    if cb is not None:
                        self._on_done = None
                        rc = getattr(self, '_last_rc', None)
                        self.after(200, lambda cb=cb, rc=rc: cb(rc))
                else:
                    self.log(msg, timestamp=False)
        except queue.Empty:
            pass
        self.after(100, self.check_log_queue)

    def on_close(self):
        """Window close: confirm first if a NumCalc run is in progress."""
        if self._numcalc_active and self.is_running:
            if not messagebox.askyesno(
                    "Mesh2SOFA",
                    "Warning: Closing Mesh2SOFA will stop the running NumCalc "
                    "simulation. (Stopped simulations can be resumed later.) "
                    "Do you want to stop the running simulation?",
                    icon="warning"):
                return
            self.kill_process()
        self.destroy()

    def _start_numcalc_worker(self, cmd):
        """run_external_command for a NumCalc worker, tracking 'run in progress'."""
        started = not self.is_running
        self.run_external_command(cmd)
        if started:
            self._numcalc_active = True

    def kill_process(self):
        self.is_running = False # Flags the loops to stop
        proc = self.current_process
        if proc:
            self.log("[!] Attempting to stop script...")
            if sys.platform != 'win32':
                # Polite stop first: the worker's SIGTERM handler kills its
                # NumCalc children and logs "Interrupted".
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            # Kill the worker's children first (NumCalc on macOS/Linux), while
            # the parent still exists to enumerate them.
            try:
                import psutil
                for child in psutil.Process(proc.pid).children(recursive=True):
                    try: child.kill()
                    except Exception: pass
            except Exception:
                pass
            try: proc.kill()
            except: pass
        
        # FORCE KILL NUMCALC (Windows)
        if sys.platform == 'win32':
            subprocess.run("taskkill /F /IM NumCalc.exe", shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
            self.log("[!] Terminated NumCalc.exe background processes.")

    def log(self, message, timestamp=True):
        self.textbox.configure(state="normal")
        if timestamp:
            from datetime import datetime
            prefix = datetime.now().strftime("[%H:%M:%S] ")
            self.textbox.insert("end", f"{prefix}{message}\n")
        else:
            self.textbox.insert("end", f"{message}\n")
        self.textbox.see("end")
        self.textbox.configure(state="disabled")

    # --- SETTINGS HANDLERS ---
    def update_settings(self, new_res):
        self.project_data["project_resolution"] = new_res
        self.log(f"Project Resolution set to: {new_res.upper()}")
        self.save_project_json(silent=True)

    def _refresh_step_button(self):
        step = normalize_step(self.project_data.get("step_size", DEFAULT_STEP_HZ))
        self.btn_step.configure(text=f"Step: {step} Hz")

    def open_step_dialog(self):
        mode = self.project_data.get("project_resolution", "standard")
        step = normalize_step(self.project_data.get("step_size", DEFAULT_STEP_HZ))
        StepSizeDialog(self, step, mode, self.entry_base.get(), self.update_step).grab_set()

    def update_step(self, step):
        self.project_data["step_size"] = normalize_step(step)
        self.log(f"Frequency step set to: {self.project_data['step_size']} Hz")
        self.save_project_json(silent=True)
        self._refresh_step_button()

    def on_mode_changed(self, label):
        """Called when the user clicks a segment on the Project Mode toggle."""
        value = self._mode_label_to_value.get(label, "standard")
        self.update_settings(value)

    def _attach_mode_tooltips(self):
        """Bind tooltips to each internal segment button after they are rendered."""
        _tips = {
            RESOLUTION_MODES["standard"]["label"]: (
                "Standard mode: outputs up to 18 kHz.\n"
                "Higher mesh resolution — requires more RAM and longer NumCalc simulation time."
            ),
            RESOLUTION_MODES["lowres"]["label"]: (
                "Lowres mode: outputs up to 16 kHz.\n"
                "Lower mesh resolution — uses less RAM and runs faster."
            ),
            RESOLUTION_MODES["hires"]["label"]: (
                "HiRes mode: outputs up to 20 kHz (19.95 kHz at 150 Hz steps).\n"
                "Same mesh as Standard — 18–20 kHz accuracy is experimental.\n"
                "More RAM at top frequencies."
            ),
        }
        try:
            for label, tip_text in _tips.items():
                btn = self.seg_mode._buttons_dict.get(label)
                if btn:
                    Tooltip(btn, tip_text)
        except Exception:
            pass  # Gracefully ignore if internal CTk API changes

    def open_project_folder(self, event=None):
        """Open the current project folder in the OS file browser (cross-platform)."""
        path = self.entry_base.get()
        if not path or not os.path.isdir(path):
            self.log("[!] No project folder loaded.")
            return
        try:
            if sys.platform == "win32":
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            self.log(f"[!] Could not open folder: {e}")

    # --- PROJECT CREATION & PATHS ---
    def create_new_project(self):
        target_dir = filedialog.askdirectory(title="Select Folder for New Project")
        if not target_dir: return

        folders = ["Meshes", "Exports", "Output"]
        created_log = []
        for folder in folders:
            path = os.path.join(target_dir, folder)
            if not os.path.exists(path):
                try:
                    os.makedirs(path)
                    created_log.append(folder)
                except Exception as e:
                    self.log(f"Error creating {folder}: {e}")
        
        self.log(f"Project created at: {target_dir}")
        self.project_data["step_size"] = DEFAULT_STEP_HZ
        self._refresh_step_button()
        self.entry_base.delete(0, "end")
        self.entry_base.insert(0, target_dir)
        self._set_entry_raw()
        
        self.save_project_json(silent=True)
        self.update_workflow_state()

    def get_project_name(self):
        base_path = self.entry_base.get()
        if base_path and os.path.isdir(base_path):
            return os.path.basename(os.path.normpath(base_path))
        return "Project"

    def get_mesh_dir(self):
        return ProjectStore(self.entry_base.get()).mesh_dir

    def _set_entry_raw(self, value=""):
        """Write to the read-only Raw Mesh field (briefly enable → set → disable)."""
        self.entry_raw.configure(state="normal")
        self.entry_raw.delete(0, "end")
        if value:
            self.entry_raw.insert(0, value)
        self.entry_raw.configure(state="disabled")

    def _rel_to_base(self, abs_path, base):
        """Convert abs_path to a path relative to base, if it's under base."""
        try:
            if abs_path and os.path.isabs(abs_path) and base:
                rel = os.path.relpath(abs_path, base)
                if not rel.startswith(".."):   # only if actually inside base
                    return rel
        except ValueError:
            pass  # different drive on Windows — fall through
        return abs_path

    def _abs_from_base(self, stored, base):
        """Resolve a stored (possibly relative) raw_scan path back to absolute."""
        if stored and not os.path.isabs(stored) and base:
            return os.path.normpath(os.path.join(base, stored))
        return stored

    # --- SMART MESH2HRTF LOGIC ---
    def get_valid_m2h_input_path(self):
        raw_path = self.entry_m2h.get()
        if not raw_path or not os.path.exists(raw_path): return None
        
        candidate_1 = os.path.join(raw_path, "mesh2hrtf", "Mesh2Input")
        if os.path.exists(candidate_1): return candidate_1
        
        candidate_2 = os.path.join(raw_path, "Mesh2Input")
        if os.path.exists(candidate_2): return candidate_2
        
        return None

    def get_available_grids(self):
        m2h_input = self.get_valid_m2h_input_path()
        if not m2h_input:
            self.log("Error: Could not locate 'Mesh2Input' folder in Mesh2HRTF path.")
            return []

        grid_path = os.path.join(m2h_input, "EvaluationGrids", "Data")

        if os.path.exists(grid_path):
            folders = [f for f in os.listdir(grid_path) if os.path.isdir(os.path.join(grid_path, f))]
            return folders
        else:
            self.log(f"Error: Could not find grids at {grid_path}")
            return []

    def open_grid_dialog(self):
        available_grids = self.get_available_grids()
        if not available_grids:
            return
            
        def on_grids_selected(selected_grids_str):
            self.entry_grid.configure(state="normal")
            self.entry_grid.delete(0, "end")
            self.entry_grid.insert(0, selected_grids_str)
            self.entry_grid.configure(state="disabled")
            self.save_project_json()

        GridSelectionDialog(self, available_grids, self.entry_grid.get(), on_grids_selected)

    def get_binary_path(self, tool_name):
        root = os.path.normpath(self.entry_m2h.get())
        for p in binary_candidates(root, tool_name):
            if os.path.isfile(p): return p
        return None

    # --- BROWSERS ---
    def browse_base(self): self._browse_dir(self.entry_base)
    def browse_m2h(self): self._browse_dir(self.entry_m2h)
    # --- Hopefully now works on both Mac & Windows ---
    def browse_bins(self):
        # 1. Determine expected binary name for the title
        bin_name = "hrtf_mesh_grading.exe" if sys.platform == "win32" else "hrtf_mesh_grading"
        
        # 2. Set filetypes
        if sys.platform == "win32":
            filetypes = [("Executables", "*.exe"), ("All Files", "*.*")]
        else:
            filetypes = [("All Files", "*.*")]

        # 3. Ask for the FILE, not the directory
        kwargs = {"title": f"Select {bin_name}", "filetypes": filetypes}
        current_path = self.entry_bins.get()
        if current_path and os.path.exists(os.path.dirname(current_path)):
            kwargs["initialdir"] = os.path.dirname(current_path)
            
        path = filedialog.askopenfilename(**kwargs)

        if path:
            self.entry_bins.delete(0, "end")
            self.entry_bins.insert(0, path)
            self.save_project_json()
    
    def _browse_dir(self, entry_widget):
        kwargs = {}
        current_path = entry_widget.get()
        if current_path and os.path.isdir(current_path):
            kwargs["initialdir"] = current_path
        elif current_path and os.path.exists(os.path.dirname(current_path)):
            kwargs["initialdir"] = os.path.dirname(current_path)
            
        path = filedialog.askdirectory(**kwargs)
        if path:
            entry_widget.delete(0, "end")
            entry_widget.insert(0, path)
            self.update_workflow_state()
    
    # --- Hopefully now works on both Mac & Windows ---
    def browse_blender(self):
        # 1. Define filetypes based on OS
        if sys.platform == "win32":
            filetypes = [("Executables", "*.exe"), ("All Files", "*.*")]
        else:
            # On macOS/Linux, allow all files so we can select binaries with no extension
            filetypes = [("All Files", "*.*")]

        kwargs = {"title": "Select Blender Executable", "filetypes": filetypes}
        current_path = self.entry_blender.get()
        if current_path and os.path.exists(os.path.dirname(current_path)):
            kwargs["initialdir"] = os.path.dirname(current_path)

        path = filedialog.askopenfilename(**kwargs)
        
        if path:
            # 2. Smart handling for macOS .app bundles
            # If the user selected 'Blender.app', we point to the internal binary
            if sys.platform == "darwin" and path.endswith(".app"):
                potential_binary = os.path.join(path, "Contents", "MacOS", "Blender")
                if os.path.exists(potential_binary):
                    path = potential_binary
            
            self.entry_blender.delete(0, "end")
            self.entry_blender.insert(0, path)
            self.save_project_json()

    # --- Formal mesh import: Browse → Move/Copy → inspect+dissolve+repair ---
    def browse_raw(self):
        # 1. Check project folder
        if not self.entry_base.get():
            return messagebox.showerror("Error", "Please define a Project Folder first.")

        # 2. Hard-require Blender (sliver dissolve only works via Blender).
        blender_exe = self.entry_blender.get()
        if not blender_exe or not os.path.exists(blender_exe):
            return messagebox.showerror(
                "Blender Required",
                "A valid Blender path must be set in App Settings before importing a mesh.\n\n"
                "Blender is required to remove tiny sliver triangles that pymeshlab\n"
                "cannot fix. Please configure 'Blender Executable' above and try again.",
            )

        # 3. Open file dialog
        kwargs = {"filetypes": [("3D Mesh", "*.obj *.ply *.stl")]}
        current_path = self.entry_raw.get()
        base_path = self.entry_base.get()
        if current_path and os.path.exists(os.path.dirname(current_path)):
            kwargs["initialdir"] = os.path.dirname(current_path)
        elif base_path and os.path.isdir(base_path):
            kwargs["initialdir"] = base_path

        src_path = filedialog.askopenfilename(**kwargs)
        if not src_path:
            return

        # 4. Determine destination in Meshes/
        project_mesh_dir = self.get_mesh_dir()
        if not os.path.exists(project_mesh_dir):
            os.makedirs(project_mesh_dir, exist_ok=True)

        src_dir  = os.path.dirname(os.path.normpath(src_path))
        dest_dir = os.path.normpath(project_mesh_dir)
        filename = os.path.basename(src_path)
        dest_path = os.path.join(dest_dir, filename)

        # 4b. Warn before discarding prior pipeline work for this project.
        existing_artifacts = self._store(project_mesh_dir).list_mesh_artifacts()
        if existing_artifacts:
            artifact_list = "\n  ".join(existing_artifacts)
            if not messagebox.askyesno(
                "Replace Current Mesh?",
                "Importing a new mesh will DELETE the existing aligned / graded / "
                "inspection files in the Meshes folder:\n\n"
                f"  {artifact_list}\n\n"
                "Alignment and Inspect & Fix (including any see-through-hole fix) must be redone for the "
                "new mesh.\n\nContinue?",
            ):
                return

        # 5. After the file lands in Meshes/, run the import worker.
        def finalize_selection(final_path):
            self._set_entry_raw(final_path)
            # New base mesh — prior alignment / inspection / grading no longer
            # apply.  Clear them so Align + Inspect & Fix must be redone.
            removed = self._store(project_mesh_dir).reset_mesh_artifacts()
            if self._store(project_mesh_dir).clear_import_report():
                removed.append("import_report.json")
            if removed:
                self.log(
                    "--> Cleared prior mesh artifacts: "
                    + ", ".join(removed)
                )
            self.save_project_json(silent=True)
            self.update_workflow_state()

            # Guard: don't queue a second process if one is already running.
            if self.is_running:
                self.log("[!] A process is already running — import queued next time.")
                return

            scripts_dir = os.path.dirname(os.path.abspath(__file__))
            inspector = os.path.join(CORE_DIR, "mesh_inspector.py")
            self.log(f"--> Importing mesh: {os.path.basename(final_path)} "
                     "(inspect → Blender dissolve → repair)...")
            self._pending_import_check = True
            cmd = [sys.executable, "-u", inspector, "import_mesh", final_path, blender_exe]
            self.run_external_command(cmd)

        # 6. Move/Copy or use in place
        if src_dir == dest_dir:
            finalize_selection(src_path)
        else:
            def on_dialog_result(action):
                if not action:
                    return
                try:
                    if action == "copy":
                        self.log(f"Copying {filename} to Meshes folder...")
                        shutil.copy2(src_path, dest_path)
                    elif action == "move":
                        self.log(f"Moving {filename} to Meshes folder...")
                        shutil.move(src_path, dest_path)
                    finalize_selection(dest_path)
                except Exception as e:
                    self.log(f"[!] Error during {action}: {e}")
                    messagebox.showerror("File Error", str(e))

            MoveCopyDialog(self, filename, on_dialog_result)

    # --- STATE MANAGEMENT ---
    def load_app_settings(self):
        self.app_settings, notes = app_settings.load()
        if not self.app_settings.get("grading_bin_path"):
            self.app_settings["grading_bin_path"] = os.getcwd()
        # The log widget may not exist yet (called from __init__); flush later.
        self._settings_notes = list(notes)
        self._flush_settings_notes()

    def _flush_settings_notes(self):
        if self._settings_notes and hasattr(self, "textbox"):
            for n in self._settings_notes:
                self.log("[i] " + n)
            self._settings_notes = []

    def save_app_settings(self):
        owned = {
            "mesh2hrtf_path": self.entry_m2h.get(),
            "blender_path": self.entry_blender.get(),
            "grading_bin_path": self.entry_bins.get()
        }
        self.app_settings.update(owned)
        # Persist only the keys the GUI owns (other programs, e.g. the VTK viewer,
        # keep theirs).
        err = app_settings.update_user(owned)
        if err:
            self.log("[!] " + err)

    def update_ui_from_data(self):
        d = self.project_data
        app = self.app_settings
        self.entry_base.delete(0, "end"); self.entry_base.insert(0, d.get("base_path", ""))
        self.entry_m2h.delete(0, "end"); self.entry_m2h.insert(0, app.get("mesh2hrtf_path", ""))
        self.entry_blender.delete(0, "end"); self.entry_blender.insert(0, app.get("blender_path", ""))
        self.entry_bins.delete(0, "end"); self.entry_bins.insert(0, app.get("grading_bin_path", ""))
        self._set_entry_raw(self._abs_from_base(d.get("raw_scan", ""), d.get("base_path", "")))
        self.entry_grid.configure(state="normal")
        self.entry_grid.delete(0, "end")
        if d.get("eval_grid"): self.entry_grid.insert(0, d.get("eval_grid"))
        self.entry_grid.configure(state="disabled")
        # Sync resolution toggle
        res = d.get("project_resolution", "standard")
        self.seg_mode.set(self._mode_value_to_label.get(res, RESOLUTION_MODES["standard"]["label"]))
        self._refresh_step_button()
        self.update_workflow_state()

    def load_project_json(self):
        path = filedialog.askopenfilename(filetypes=[("JSON Project", "*.json")])
        if not path: return
        try:
            base = os.path.dirname(os.path.abspath(path))
            data = ProjectStore(base).load_project()
            self.project_data.update(data)
            # Cleanup old keys if they exist in a legacy project.json
            for k in ["mesh2hrtf_path", "blender_path", "grading_bin_path"]:
                if k in self.project_data:
                    del self.project_data[k]

            # Decide on the FILE dict: self.project_data still holds the previous
            # project's values after update().
            if "project_resolution" not in data:
                self.project_data["project_resolution"] = "standard"
            if "step_size" in data:
                self.project_data["step_size"] = normalize_step(data["step_size"])
            else:
                self.project_data["step_size"] = DEFAULT_STEP_HZ
                self.log(f"No step size in project.json; using {DEFAULT_STEP_HZ} Hz")

            # base_path is authoritative from the file's own location, so the
            # project folder can be moved/renamed without breaking anything.
            self.project_data["base_path"] = base

            self.update_ui_from_data()
            self.log(f"Loaded project: {path} ({self.project_data['project_resolution']}, {self.project_data['step_size']} Hz)")
            # Self-heal: write the corrected base_path back to disk immediately.
            self.save_project_json(silent=True)
        except Exception as e:
            self.log(f"Error loading project: {e}")

    def save_project_json(self, silent=False):
        self.save_app_settings()
        
        base = self.entry_base.get()
        self.project_data.update({
            "base_path": base,
            "scripts_path": os.path.dirname(os.path.abspath(__file__)), # AUTO-DETECTED
            "eval_grid": self.entry_grid.get(),
            "raw_scan": self._rel_to_base(self.entry_raw.get(), base)
        })
        if not os.path.exists(self.project_data["base_path"]):
            return

        store = ProjectStore(self.project_data["base_path"])
        try:
            store.write_project(self.project_data)
            if not silent: self.log(f"Settings saved to {store.project_json_path}")
        except Exception as e:
            if not silent: self.log(f"Error saving: {e}")

    def manual_refresh(self):
        self.save_project_json(silent=True)
        self.update_workflow_state()
        self.log("Refreshed & saved.")

    # --- MESH QUALITY HELPERS ---

    def _watch_viewer(self, proc, on_close):
        """Poll a detached viewer subprocess every second; call on_close() when
        it exits so the GUI picks up any mesh/check-file changes it made.
        Uses `after()` — no threads, no is_running block."""
        if proc.poll() is None:
            self.after(1000, lambda: self._watch_viewer(proc, on_close))
        else:
            on_close()

    def _store(self, mesh_path=None):
        """ProjectStore anchored at the current project; mesh_path pins the mesh
        dir for callers that already resolved it via get_mesh_dir()."""
        return ProjectStore(self.entry_base.get(), mesh_dir=mesh_path)

    def _mesh_check_passed(self, mesh_path):
        """Return True if mesh_check.json is absent (backward compat) or has no critical severity."""
        return self._store(mesh_path).read_check(MESH_GRADED) != CleanState.CRITICAL

    def _step2_state(self, mesh_path):
        """"needed" or "done" (core/inspect_flow.step2_state): does Step 2 still
        need doing? Gates Process & Grade. Reads aligned_check.json and
        import_report.json; a missing/unreadable file is passed as None."""
        report = None
        try:
            with open(os.path.join(mesh_path, "import_report.json")) as f:
                report = json.load(f)
        except Exception:
            report = None
        return step2_state(report, self._store(mesh_path).read_check_data(MESH_ALIGNED),
                           os.path.basename(self.entry_raw.get() or ""))

    # --- ONE-CLICK STEP 2 (decision logic lives in core/inspect_flow.py) ---

    def _inspect_flow_io(self, mesh_dir):
        """Callbacks InspectFlow needs, bound to the GUI."""
        inspector = os.path.join(CORE_DIR, "mesh_inspector.py")
        viewer = os.path.join(CORE_DIR, "mesh_problem_viewer.py")
        ply = os.path.join(mesh_dir, "aligned_head.ply")
        sentinel = os.path.join(mesh_dir, "cutpatch_report.json")

        def run(kind, then):
            sub = "inspect_aligned" if kind == "inspect" else "repair_aligned"
            self.run_external_command([sys.executable, "-u", inspector, sub, mesh_dir],
                                      on_done=then)

        def read_check():
            data = self._store(mesh_dir).read_check_data(MESH_ALIGNED)
            return data

        def open_viewer(then):
            if not os.path.exists(ply):
                return self.log("Error: aligned_head.ply not found.")
            try:
                os.remove(sentinel)       # a stale sentinel must not count as a kept fix
            except FileNotFoundError:
                pass
            except Exception:
                pass
            self.log("--> In the fixer, choose 'Fill the hole' or 'Remove the bridge' for "
                     "each defect (click a card, or Space / Tab), then Apply (C) and "
                     "Keep. The window closes and the mesh is re-checked automatically.")
            proc = subprocess.Popen([sys.executable, viewer, ply],
                                    creationflags=CREATE_NO_WINDOW)

            def closed():
                kept = os.path.exists(sentinel)
                if kept:
                    try:
                        os.remove(sentinel)
                    except Exception:
                        pass
                then(kept)
            self._watch_viewer(proc, closed)

        return types.SimpleNamespace(
            run=run, read_check=read_check,
            clear_check=lambda: self._store(mesh_dir).clear_check(MESH_ALIGNED),
            log=self.log, open_viewer=open_viewer,
            show_stuck=lambda sentences, retry: InspectStuckDialog(self, sentences, retry),
            info=lambda title, text: messagebox.showinfo(title, text),
            offer_next=lambda sentences, fix_next: NextDefectDialog(self, sentences, fix_next),
            warn=lambda title, text: messagebox.showwarning(title, text),
            refresh=self.update_workflow_state,
        )

    def _check_import_result(self):
        """Called after an import_mesh run — reads import_report.json and shows
        a summary popup. Tunnels (genus>0) show a warning; everything else that
        was fixable is fixed before this is called."""
        mesh_dir = self.get_mesh_dir()
        report_path = os.path.join(mesh_dir, "import_report.json")
        self.update_workflow_state()

        if not os.path.exists(report_path):
            self.log("[!] import_report.json not found — import may have failed. "
                     "Check the log above for details.")
            return

        try:
            with open(report_path) as f:
                data = json.load(f)
        except Exception as e:
            self.log(f"[!] Could not read import report: {e}")
            return

        filename = data.get("filename", "mesh")
        after    = data.get("after", {})
        critical = after.get("critical", [])

        # Separate tunnel (genus) warnings from other residual criticals.
        tunnel_issues     = [c for c in critical
                             if "tunnel" in c.get("issue", "").lower()
                             or "genus" in c.get("issue", "").lower()]
        non_tunnel_issues = [c for c in critical if c not in tunnel_issues]

        base_msg = f"Mesh imported as '{filename}'."
        if data.get("message"):
            # repair refused (e.g. several large separate pieces): say why, plainly
            base_msg += "\n\n" + data["message"]

        if non_tunnel_issues:
            # Geometry criticals survived auto-repair — unusual, surface them.
            issues_txt = "\n".join(f"  - {c['issue']}" for c in non_tunnel_issues)
            messagebox.showwarning(
                "Import Complete — Issues Remain",
                f"{base_msg}\n\nResidual critical issues after auto-repair:\n{issues_txt}\n\n"
                "Run Step 2 (Inspect & Fix Mesh) after alignment to address these; "
                "Process & Grade stays locked until it is done.",
            )
        elif tunnel_issues:
            # Tunnels detected but not removable before alignment.
            messagebox.showwarning(
                "Import Complete — See-through Hole Detected",
                f"{base_msg}\n\n"
                "A see-through hole through the mesh (a topological tunnel, genus>0) "
                "was detected. This is a scanning artifact that cannot be removed on "
                "the raw mesh.\n\n"
                "After running Step 1 (Align), use Step 2 (Inspect & Fix Mesh) to "
                "fix it: the fixer shows where it is and offers 'Fill the hole' or "
                "'Remove the bridge'.",
            )
        else:
            messagebox.showinfo("Import Complete", base_msg)

    def _check_mesh_quality_result(self):
        """Called after a process_and_grade run — shows MeshQualityDialog if criticals found."""
        mesh_path = self.get_mesh_dir()
        if self._store(mesh_path).read_check(MESH_GRADED) == CleanState.CRITICAL:
            MeshQualityDialog(self, mesh_path, self._on_mesh_quality_action)

    def _on_mesh_quality_action(self, action, mesh_path):
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        inspector = os.path.join(CORE_DIR, "mesh_inspector.py")

        if action == "repair":
            self.log("--> Attempting mesh repair on graded files...")
            self._pending_mesh_check = True
            cmd = [sys.executable, "-u", inspector, "repair_graded", mesh_path]
            self.run_external_command(cmd)

        elif action == "visualize":
            viewer = os.path.join(CORE_DIR, "mesh_problem_viewer.py")
            try:
                data = self._store(mesh_path).read_check_data(MESH_GRADED) or {}
                for side, side_data in data.items():
                    if side_data.get("severity") == "critical":
                        ply = os.path.join(mesh_path, f"{side.capitalize()}_Graded.ply")
                        if os.path.exists(ply):
                            proc = subprocess.Popen([sys.executable, viewer, ply],
                                                    creationflags=CREATE_NO_WINDOW)
                            def _on_close_graded():
                                self.update_workflow_state()
                                self._check_mesh_quality_result()
                            self._watch_viewer(proc, _on_close_graded)
            except Exception as e:
                self.log(f"[!] Could not launch viewer: {e}")

    def update_workflow_state(self):
        base_path = self.entry_base.get()
        proj_name = self.get_project_name()
        
        if base_path and os.path.isdir(base_path):
            self.lbl_title.configure(text=proj_name)
            self.title(f"Mesh2SOFA ({base_path})")
        else:
            self.lbl_title.configure(text="No Project Loaded")
            self.title("Mesh2SOFA")

        mesh_path = self.get_mesh_dir()

        # Step 0: Align needs a loaded project and a raw mesh whose import
        # (inspect -> Blender cleanup -> repair) has FINISHED. The import worker
        # writes import_report.json last, and Browse deletes any old report
        # before starting, so the report is the "import complete" marker.
        # Projects aligned before Step 0 existed have no report: an existing
        # aligned_head.ply also counts, so they can still be re-aligned.
        raw_mesh = self.entry_raw.get()
        import_finished = (os.path.exists(os.path.join(mesh_path, "import_report.json"))
                           or os.path.exists(os.path.join(mesh_path, "aligned_head.ply")))
        step_import_done = bool(base_path and os.path.isdir(base_path)
                                and raw_mesh and os.path.isfile(raw_mesh)
                                and import_finished
                                and not getattr(self, "_pending_import_check", False))

        step_align_done = os.path.exists(os.path.join(mesh_path, "aligned_head.ply"))
        # Step 2 gates Process & Grade: it is "done" when the aligned check is
        # non-critical, or (no check yet) the import report was clean.
        step_inspect_done = step_align_done and self._step2_state(mesh_path) == "done"
        step_grade_done = (step_align_done
                           and os.path.exists(os.path.join(mesh_path, "Left_Graded.ply"))
                           and self._mesh_check_passed(mesh_path))

        blend_file = os.path.join(base_path, f"{proj_name}.blend")
        step_blender_done = step_grade_done and os.path.exists(blend_file)

        step_export_done = step_blender_done and os.path.exists(os.path.join(base_path, "Exports", "Left_Project"))

        nc_log_left = os.path.join(base_path, "Exports", "Left_Project", "NumCalc", "source_1", "NC.out")
        step_numcalc_done = step_export_done and os.path.exists(nc_log_left)

        output_dir = os.path.join(base_path, "Output")
        step_sofa_done = step_numcalc_done and os.path.exists(output_dir) and any(f.endswith(".sofa") for f in os.listdir(output_dir))

        # Linear progress for the MAIN path (Inspect is off this path).
        progress_index = 0
        if step_align_done: progress_index = 1
        if step_grade_done: progress_index = 2
        if step_blender_done: progress_index = 3
        if step_export_done: progress_index = 4
        if step_numcalc_done: progress_index = 5
        if step_sofa_done: progress_index = 6

        # While Step 2 is needed the next step is Step 2 itself, never a later
        # one (even if graded meshes exist from an earlier run).
        if step_align_done and not step_inspect_done:
            progress_index = min(progress_index, 1)

        self.project_data["progress"] = progress_index

        def set_btn(btn, state_idx):
            if state_idx < progress_index:
                btn.configure(state="normal", fg_color=COLOR_DONE, hover_color=HOVER_DONE, text_color="white")
            elif state_idx == progress_index:
                btn.configure(state="normal", fg_color=COLOR_ACTIVE, hover_color=HOVER_ACTIVE, text_color="black")
            else:
                btn.configure(state="disabled", fg_color=COLOR_LOCKED, text_color="grey")

        if step_import_done:
            set_btn(self.btn_align, 0)
        else:
            self.btn_align.configure(state="disabled", fg_color=COLOR_LOCKED, text_color="grey")
        if step_align_done and not step_inspect_done:
            # Step 2 still needs doing: Process & Grade stays locked.
            self.btn_process.configure(state="disabled", fg_color=COLOR_LOCKED, text_color="grey")
        else:
            set_btn(self.btn_process, 1)
        set_btn(self.btn_blender, 2)
        set_btn(self.btn_numcalc, 4)
        set_btn(self.btn_sofa, 5)

        # Inspect & Fix: active (green) while it still needs doing, done (blue,
        # still clickable to re-check) otherwise.
        if not step_align_done:
            self.btn_inspect.configure(state="disabled", fg_color=COLOR_LOCKED, text_color="grey")
        elif step_inspect_done:
            self.btn_inspect.configure(state="normal", fg_color=COLOR_DONE, hover_color=HOVER_DONE, text_color="white")
        else:
            self.btn_inspect.configure(state="normal", fg_color=COLOR_ACTIVE, hover_color=HOVER_ACTIVE, text_color="black")

        # Restore button: visible only while the pre-tunnel-fix backup exists.
        if self._store(mesh_path).has_aligned_backup():
            self.btn_restore_tunnel.grid()
        else:
            self.btn_restore_tunnel.grid_remove()

        if step_sofa_done:
            self.btn_extras.configure(state="normal", fg_color=COLOR_ACTIVE, text_color="black")
            self.btn_vtk.configure(state="normal", fg_color=COLOR_ACTIVE, text_color="black")
        else:
            self.btn_extras.configure(state="disabled", fg_color=COLOR_LOCKED)
            self.btn_vtk.configure(state="disabled", fg_color=COLOR_LOCKED)

    # --- WORKFLOW RUNNERS ---

    def run_alignment(self):
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(CORE_DIR, "align_head.py")
        raw_mesh = self.entry_raw.get()
        if not raw_mesh or not os.path.exists(raw_mesh): return self.log("Error: Select a raw mesh first.")
        
        mesh_dir = self.get_mesh_dir()
        if not os.path.exists(mesh_dir): os.makedirs(mesh_dir) 
        
        output_mesh = os.path.join(mesh_dir, "aligned_head.ply")
        
        if not os.path.exists(script_path): return self.log(f"Error: {script_path} missing")
        
        self.log("--> Starting Alignment Step...")
        # Added -u for unbuffered output
        cmd = [sys.executable, "-u", script_path, raw_mesh, output_mesh]
        self.run_external_command(cmd)

    def run_inspect_fix(self):
        """Step 2, one click: inspect -> (auto-repair once) -> tunnel fixer or
        done. The decisions live in core/inspect_flow.py."""
        inspector = os.path.join(CORE_DIR, "mesh_inspector.py")
        mesh_dir = self.get_mesh_dir()
        aligned = os.path.join(mesh_dir, "aligned_head.ply")
        if not os.path.exists(aligned):
            return self.log("Error: Run '1. Align Mesh' first (aligned_head.ply not found).")
        if not os.path.exists(inspector):
            return self.log(f"Error: {inspector} missing")

        if self.is_running:
            return self.log("[!] Process running...")
        self._inspect_flow = InspectFlow(self._inspect_flow_io(mesh_dir))
        self._inspect_flow.start()

    def restore_pre_tunnel_mesh(self):
        """Put aligned_head.pre_cutpatch.ply (the mesh from before the first
        in-app tunnel fix since the last alignment) back as aligned_head.ply.
        The aligned check is cleared, so Step 2 is judged again from the import
        report (Process & Grade stays locked unless that was clean)."""
        mesh_dir = self.get_mesh_dir()
        store = self._store(mesh_dir)
        if not store.has_aligned_backup():
            self.update_workflow_state()
            return self.log("No backup from before the Step 2 fixes found; nothing to restore.")
        if not messagebox.askyesno(
                "Restore mesh from before Step 2 fixes",
                "Replace aligned_head.ply with the backup made before the first "
                "Step 2 fix (automatic repair or hole fix)?\n\nAll Step 2 fixes since "
                "then are undone, and the mesh will count as not inspected (Step 2)."):
            return
        try:
            store.restore_aligned_backup()
        except Exception as e:
            messagebox.showerror("Restore failed",
                                 f"Could not restore the backup:\n{e}\n\n"
                                 "aligned_head.ply was not changed.")
            return self.log(f"[!] Restore failed: {e}")
        self.log("--> Restored aligned_head.ply from aligned_head.pre_cutpatch.ply "
                 "(mesh from before the Step 2 fixes). Aligned check cleared - run "
                 "'2. Inspect & Fix Mesh' again.")
        self.update_workflow_state()

    # --- Updated to work with new browse_blender and brows_bins functions ---
    def run_processing(self):
        mesh_dir = self.get_mesh_dir()
        aligned_mesh = os.path.join(mesh_dir, "aligned_head.ply")
        if not os.path.exists(aligned_mesh):
            return self.log("Error: Run '1. Align Mesh' first (aligned_head.ply not found).")

        # Silent guard: the button is locked while Step 2 is needed, so this only
        # triggers if some other path calls us.
        if self._step2_state(mesh_dir) != "done":
            return self.log("Process & Grade is locked until '2. Inspect & Fix Mesh' is done.")
        self._launch_processing(mesh_dir, aligned_mesh)

    def _launch_processing(self, mesh_dir, aligned_mesh):
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(CORE_DIR, "process_and_grade.py")
        # --- Hopefully now works on both Mac & Windows ---
        grading_exe = self.entry_bins.get()
        # Fallback: If the user manually entered a folder path, try to find the binary
        if os.path.isdir(grading_exe):
            binary_name = "hrtf_mesh_grading.exe" if sys.platform == "win32" else "hrtf_mesh_grading"
            grading_exe = os.path.join(grading_exe, binary_name)

        if not os.path.exists(grading_exe): return self.log(f"Error: Grading binary missing at {grading_exe}")

        self.log("--> Starting Processing & Grading...")
        self._pending_mesh_check = True
        cmd = [sys.executable, "-u", script_path, aligned_mesh, grading_exe]
        self.run_external_command(cmd)

    def run_blender_setup(self):
        blender_exe = self.entry_blender.get()
        if not blender_exe or not os.path.exists(blender_exe):
            return self.log("[ERROR] Blender path is invalid. Please configure it above.")

        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(scripts_dir, "blender_scripts", "setup_blender_scene.py")
        ref_blend   = os.path.join(scripts_dir, "3d_Reference.blend")
        base_folder = os.path.normpath(self.entry_base.get())
        proj_name   = self.get_project_name()
        proj_blend  = os.path.join(base_folder, f"{proj_name}.blend")

        if os.path.exists(proj_blend):
            def on_choice(action):
                if action == "overwrite":
                    self._launch_blender(blender_exe, proj_blend, ref_blend, script_path, fresh=True)
                elif action == "open":
                    self._launch_blender(blender_exe, proj_blend, ref_blend, script_path, fresh=False)
            BlenderOpenDialog(self, proj_name, on_choice)
        else:
            self._launch_blender(blender_exe, proj_blend, ref_blend, script_path, fresh=True)

    def _launch_blender(self, blender_exe, proj_blend, ref_blend, script_path, fresh):
        # DETACHED_PROCESS on Windows: no console is attached, so Blender's
        # Window > Toggle System Console (AllocConsole) works on demand.
        blender_flags = subprocess.DETACHED_PROCESS if sys.platform == 'win32' else 0

        if fresh:
            try:
                if os.path.exists(proj_blend):
                    os.remove(proj_blend)
                shutil.copy(ref_blend, proj_blend)
                self.log(f"   [i] Created {os.path.basename(proj_blend)}")
            except Exception as e:
                return self.log(f"[ERROR] Copy failed: {e}")
            mesh_folder = self.get_mesh_dir()
            cmd = [blender_exe, proj_blend, "--python", script_path, "--", mesh_folder]
            self.log("--> Launching Blender (fresh import)...")
        else:
            cmd = [blender_exe, proj_blend]
            self.log("--> Opening existing Blender file...")

        subprocess.Popen(cmd, creationflags=blender_flags)
        self.log("[i] Blender launched separately.")

    def run_numcalc(self):
        if self.is_running:
            return messagebox.showwarning("NumCalc", numcalc_plan.BUSY_MESSAGE)
        numcalc_exe = self.get_binary_path("NumCalc")
        if not numcalc_exe: return self.log("[ERROR] NumCalc executable not found in the Mesh2HRTF folder "
                                         "(expected NumCalc/bin/NumCalc" + (".exe" if sys.platform == "win32" else "") + "). "
                                         "Compile NumCalc first (see README).")

        res_mode = self.project_data.get("project_resolution", "standard")
        step = normalize_step(self.project_data.get("step_size", DEFAULT_STEP_HZ))
        freq_label = f"{frequency_plan(res_mode, step)['max_hz'] / 1000:g} kHz"

        if not self._check_export_matches_project():
            self.log("--> NumCalc cancelled (export does not match the project settings).")
            return

        def on_choice(action):
            if action == "test":
                self._run_numcalc_test(numcalc_exe, freq_label)
            elif action == "full":
                self._run_numcalc_full(numcalc_exe, res_mode, step)

        NumCalcOptionsDialog(self, freq_label, on_choice)

    def _check_export_matches_project(self):
        """Compare the Blender export's frequency range (both ears'
        parameters.json) with the project's mode and step. Always logs what it
        found; on a mismatch asks warn-but-allow. Returns False only if the user
        cancels."""
        res_mode = self.project_data.get("project_resolution", "standard")
        step = normalize_step(self.project_data.get("step_size", DEFAULT_STEP_HZ))
        plan = frequency_plan(res_mode, step)
        mode_name = resolution_mode(res_mode)["label"].split(" (")[0]
        want = f"{plan['max_hz'] / 1000:g} kHz / {plan['step_hz']:g} Hz"
        project = f"{mode_name} @ {step} Hz"
        base_folder = os.path.normpath(self.entry_base.get())
        found, mismatched = [], []
        for side in ("Left", "Right"):
            params_path = os.path.join(base_folder, "Exports", f"{side}_Project", "parameters.json")
            try:
                with open(params_path, "r") as fh:
                    params = json.load(fh)
                max_hz = float(params["maxFrequency"])
                step_hz = float(params["frequencyStepSize"])
            except OSError:
                found.append(f"{side}: parameters.json not found")
                continue
            except (ValueError, KeyError, TypeError) as e:
                found.append(f"{side}: parameters.json unreadable ({e})")
                continue
            got = f"{max_hz / 1000:g} kHz / {step_hz:g} Hz"
            found.append(f"{side}: {got}")
            if abs(max_hz - plan["max_hz"]) > 0.5 or abs(step_hz - plan["step_hz"]) > 0.5:
                mismatched.append(f"{side} export is {got}")

        self.log(f"[i] Export frequency range: {'; '.join(found)} (project {project}: {want})")
        if not mismatched:
            return True
        return messagebox.askyesno(
            "Export does not match project settings",
            f"{'; '.join(mismatched)}, but the project is {project} ({want}).\n\n"
            "Delete Exports/Left_Project and Exports/Right_Project and re-export from "
            "Blender (Mesh2HRTF will not overwrite an existing export). If it still "
            "mismatches, reinstall the Mesh2SOFA add-on in Blender (add-on v1.3.0 or "
            "later is needed for the step size).\n\n"
            "Run NumCalc on the current export anyway?",
            icon="warning", parent=self)

    def _run_numcalc_test(self, numcalc_exe, freq_label):
        base_folder = os.path.normpath(self.entry_base.get())
        left_proj   = os.path.join(base_folder, "Exports", "Left_Project")
        right_proj  = os.path.join(base_folder, "Exports", "Right_Project")
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        test_script = os.path.join(CORE_DIR, "run_numcalc_test.py")

        self.log(f"[i] Boundary condition in export: {describe_export_boundary(left_proj)}")
        self.log(f"--> Running Stability Test on both ears ({freq_label})...")
        # One worker runs both ears in parallel (RAM-watchdog falls back to
        # sequential) and prints phase/heartbeat progress into the log.
        cmd = [sys.executable, "-u", test_script, "--numcalc", numcalc_exe,
               left_proj, right_proj]
        self._start_numcalc_worker(cmd)

    def _run_numcalc_full(self, numcalc_exe, res_mode, step):
        """Open the Full Sim dialog (what will run + settings); the run starts
        from its buttons."""
        base_folder = os.path.normpath(self.entry_base.get())
        exports_dir = os.path.join(base_folder, "Exports")
        left_proj = os.path.join(exports_dir, "Left_Project")
        right_proj = os.path.join(exports_dir, "Right_Project")
        machine = numcalc_plan.machine_info()
        prog_l = numcalc_plan.project_progress(left_proj)
        prog_r = numcalc_plan.project_progress(right_proj)
        pl = numcalc_plan.run_plan(prog_l, prog_r)
        mins = [p["est_min_gb"] for p in (prog_l, prog_r) if p["est_min_gb"] is not None]
        maxs = [p["est_max_gb"] for p in (prog_l, prog_r) if p["est_max_gb"] is not None]
        info = {
            "machine": machine, "plan": pl, "left": prog_l, "right": prog_r,
            "est_range": (min(mins), max(maxs)) if mins and maxs else None,
            "computing_s": prog_l["computing_s"] + prog_r["computing_s"],
            "last": numcalc_plan.last_run_text(exports_dir, pl["state"] == "complete"),
            "lock": numcalc_plan.live_lock_info(left_proj) or numcalc_plan.live_lock_info(right_proj),
            "saved": (numcalc_plan.load_numcalc_settings(machine["logical"]) if machine else (1, 80)),
            "project_line": numcalc_plan.project_line(
                os.path.basename(base_folder), res_mode, step, exports_dir,
                describe_export_boundary(left_proj)),
        }

        def on_start(n, pct, restart):
            # Re-check right before doing anything: the dialog may have been
            # open while another task started (or NumCalc is still running).
            reasons = numcalc_plan.start_blockers(self.is_running, [left_proj, right_proj])
            if reasons:
                messagebox.showwarning("NumCalc", "\n\n".join(reasons), parent=self)
                return
            if restart:
                try:
                    c1, c2 = numcalc_plan.erase_results_all([left_proj, right_proj])
                except numcalc_plan.EraseError as e:
                    if e.partial:
                        messagebox.showerror(
                            "Restart NumCalc Simulation",
                            f"Could not erase everything: {e}. Some results were already "
                            "erased; nothing was started. Close whatever is using the files, "
                            "then choose Restart again (or Resume to redo only the missing "
                            "steps).", parent=self)
                    else:
                        messagebox.showerror("Restart NumCalc Simulation",
                                             f"Nothing was erased and nothing was started.\n\n{e}",
                                             parent=self)
                    self.manual_refresh()
                    self._run_numcalc_full(numcalc_exe, res_mode, step)   # fresh numbers
                    return
                self.log(f"[i] Erased previous NumCalc results: "
                         f"{c1['be_dirs'] + c2['be_dirs']} step folders, "
                         f"{c1['out_files'] + c2['out_files']} NC logs.")
            err = numcalc_plan.save_numcalc_settings(n, pct, machine["logical"])
            if err:
                self.log(f"[!] {err}")
            self._launch_full_sim(numcalc_exe, res_mode, step, n, pct, machine["total_gb"])

        FullSimDialog(self, info, on_start)

    def _launch_full_sim(self, numcalc_exe, res_mode, step, n, pct, total_gb):
        base_folder = os.path.normpath(self.entry_base.get())
        self.log(f"[i] Boundary condition in export: "
                 f"{describe_export_boundary(os.path.join(base_folder, 'Exports', 'Left_Project'))}")
        self.log(f"--> Starting Full Simulation ({res_mode.upper()} @ {step} Hz)...")
        self.log(f"[i] Full simulation settings: {n} steps at once, up to {pct}% of RAM "
                 f"({total_gb * pct / 100:.0f} GB)")

        # Reservation-based scheduler (core/run_numcalc_full.py) instead of
        # Mesh2HRTF's manage_numcalc_script.py, which overcommits RAM.
        full_script = os.path.join(CORE_DIR, "run_numcalc_full.py")
        left_proj = os.path.join(base_folder, "Exports", "Left_Project")
        right_proj = os.path.join(base_folder, "Exports", "Right_Project")
        cmd = [sys.executable, "-u", full_script, "--numcalc", numcalc_exe,
               "--max-instances", str(n), "--ram-fraction", f"{pct / 100:g}",
               left_proj, right_proj]
        self._start_numcalc_worker(cmd)

    def run_sofa_generation(self):
        m2h_input_root = self.get_valid_m2h_input_path()
        if not m2h_input_root: return self.log("[ERROR] Mesh2HRTF/Mesh2Input not found.")
        m2h_root = self.entry_m2h.get()

        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(CORE_DIR, "generate_sofa_outputs.py")

        base_folder = os.path.normpath(self.entry_base.get())
        output_dir = os.path.join(base_folder, "Output")
        os.makedirs(output_dir, exist_ok=True)
        
        left_proj = os.path.join(base_folder, "Exports", "Left_Project")
        right_proj = os.path.join(base_folder, "Exports", "Right_Project")
        
        self.log("--> Generating SOFA Files...")
        cmd = [sys.executable, "-u", script_path, "--left", left_proj, "--right", right_proj, "--m2h_path", m2h_root, "--output", output_dir]
        if export_step_hz(base_folder) == 100:
            cmd.append("--double-length")
            self.log("[i] 512-sample SOFAs (export is 100 Hz)")
        else:
            self.log("[i] 256-sample SOFAs")
        self.run_external_command(cmd)

    def open_tilt_dialog(self):
        TiltSettingsDialog(self, self.run_extras_script).grab_set()

    def run_extras_script(self, tilt_value):
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(CORE_DIR, "generate_extras.py")
        base_folder = os.path.normpath(self.entry_base.get())
        output_dir = os.path.join(base_folder, "Output")
        
        if not os.path.exists(output_dir):
            return self.log("[ERROR] Output folder missing. Please run Step 7 first.")
            
        # Find all 48000Hz sofa files
        sofa_files = [f for f in os.listdir(output_dir) if f.endswith("48000Hz.sofa")]
        
        if not sofa_files:
            return self.log("[ERROR] No 48000Hz SOFA files found. Please run Step 7 first.")
            
        cmds = []
        for sf_file in sofa_files:
            input_sofa = os.path.join(output_dir, sf_file)
            self.log(f"--> Queueing Extras for {sf_file} (Tilt: {tilt_value})...")
            cmd = [sys.executable, "-u", script_path, "--input", input_sofa, "--output_dir", output_dir, "--tilt", str(tilt_value)]
            cmds.append(cmd)
            
        self.run_sequential_commands(cmds)

    def open_vtk_dialog(self):
        base_folder = os.path.normpath(self.entry_base.get())
        info = ""
        default_max = 16000.0
        try:
            with open(os.path.join(base_folder, "Exports", "Left_Project", "parameters.json"), "r") as fh:
                p = json.load(fh)
            default_max = float(p['maxFrequency'])
            info = f"Export grid: {float(p['frequencyStepSize']):g} Hz steps, up to {default_max:g} Hz"
        except (OSError, ValueError, KeyError, TypeError):
            pass

        def validate(min_freq, max_freq):
            """Both ears must have at least one simulated frequency in range."""
            empty = []
            for side in ("Left", "Right"):
                steps, _ = get_freq_steps(
                    os.path.join(base_folder, "Exports", f"{side}_Project"), min_freq, max_freq)
                if not steps:
                    empty.append(side)
            if not empty:
                return None
            what = " and ".join(empty) + (" exports" if len(empty) > 1 else " export")
            return (f"No simulated frequency of the {what} lies in "
                    f"{min_freq:g}-{max_freq:g} Hz." + (f"\n\n{info}" if info else ""))

        VTKSettingsDialog(self, self.run_vtk_script, info, default_max, validate).grab_set()

    def run_vtk_script(self, min_freq, max_freq):
        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(CORE_DIR, "generate_vtk_outputs.py")
        
        m2h_root = self.entry_m2h.get()
        base_folder = os.path.normpath(self.entry_base.get())
        output_dir = os.path.join(base_folder, "Output")
        os.makedirs(output_dir, exist_ok=True)
        
        left_proj = os.path.join(base_folder, "Exports", "Left_Project")
        right_proj = os.path.join(base_folder, "Exports", "Right_Project")
        
        self.log(f"--> Starting VTK Export ({min_freq}Hz to {max_freq}Hz)...")
        cmd = [
            sys.executable, "-u", script_path, 
            "--left", left_proj, 
            "--right", right_proj, 
            "--m2h_path", m2h_root, 
            "--output", output_dir,
            "--min_freq", str(min_freq),
            "--max_freq", str(max_freq)
        ]

        def report(rc):
            # The worker clears both Output/VTK/<side> folders before exporting, so
            # a side's step_to_freq_map.json exists only if that side succeeded now.
            ok = [s for s in ("Left", "Right") if os.path.isfile(
                os.path.join(output_dir, "VTK", s, "step_to_freq_map.json"))]
            failed = [s for s in ("Left", "Right") if s not in ok]
            vtk_dir = os.path.join(output_dir, "VTK")
            if rc == 0 and not failed:
                VTKDoneDialog(self, f"VTK files written to:\n{vtk_dir}",
                              lambda: self.open_vtk_viewer(vtk_dir))
            elif ok:
                VTKDoneDialog(
                    self, f"Only the {ok[0]} ear was exported; the {failed[0]} ear "
                    "failed (its VTK folder is empty). See the log for the reason.",
                    lambda: self.open_vtk_viewer(vtk_dir, ear=ok[0]), warning=True)
            else:
                messagebox.showerror("VTK Export", "VTK export failed for both ears. "
                                     "See the log for the reason.")

        self.run_external_command(cmd, on_done=report)

    def open_vtk_viewer(self, vtk_dir, ear=None):
        """Launch _vtk_viewer.py on a project's Output/VTK folder (own process, so
        the GUI stays usable while the viewer is open)."""
        viewer = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vtk_viewer.py")
        cmd = [sys.executable, viewer, vtk_dir]
        if ear:
            cmd += ["--ear", ear]
        try:
            subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
            self.log(f"--> Opening VTK Viewer on {vtk_dir}")
        except OSError as e:
            messagebox.showerror("VTK Viewer", f"Could not start the VTK viewer:\n{e}")

if __name__ == "__main__":
    app = HRTFProjectManager()
    app.mainloop()
