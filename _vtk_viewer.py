import sys
import os
import argparse

# Force PySide6 backend for pyvistaqt
os.environ["QT_API"] = "pyside6"

# Worker/library modules live in core/ (same trick as _project_manager_gui.py).
CORE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "core")
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

import re
import numpy as np
import pyvista as pv
from pyvistaqt import QtInteractor
from PySide6 import QtWidgets, QtCore, QtGui

import vtk_view_helpers as vh
import app_settings

# Appearance Settings (mimicking CustomTkinter Dark Theme)
BG_COLOR = "#1d1d1d"
PANEL_COLOR = "#2b2b2b"
TEXT_COLOR = "#ffffff"
ACCENT_COLOR = "#3B8ED0"
NAN_COLOR = "#555555"

MODE_RELATIVE = "relative"
MODE_ABSOLUTE = "absolute"
MIXED_NAMES_NOTE = "mixed file names: old export? re-export with v1.9.1+"


def natural_sort_key(s):
    """Key for natural sorting (e.g., '10' comes after '2')."""
    return [int(text) if text.isdigit() else text.lower() for text in re.split('([0-9]+)', s)]

def scan_vtk_files(root_folder):
    """Scan Left and Right subfolders for VTK files, searching recursively."""
    data = {"Left": [], "Right": []}
    for ear in ["Left", "Right"]:
        ear_path = os.path.join(root_folder, ear)
        if os.path.exists(ear_path):
            found_files = []
            for root, dirs, files in os.walk(ear_path):
                for f in files:
                    if f.lower().endswith(".vtk"):
                        found_files.append(os.path.join(root, f))

            # Sort naturally by filename only
            found_files.sort(key=lambda x: natural_sort_key(os.path.basename(x)))
            data[ear] = found_files
    return data


def _fmt_db(v):
    return f"{v:+.1f} dB"


class VTKViewerApp(QtWidgets.QMainWindow):
    def __init__(self, vtk_root=None, test_mode=False, ear=None, freq=None):
        super().__init__()
        self.vtk_root = vtk_root
        self.test_mode = test_mode
        self.entries = {"Left": [], "Right": []}
        self.all_ears = []

        # State variables
        self.current_ear = "Left"
        self.current_index = 0
        self.current_width = 0
        self.color_mode = vh.DEFAULT_MODE
        self.range_db = vh.DEFAULT_RANGE_DB
        self.abs_min = float(vh.DEFAULT_ABS_MIN_DB)
        self.abs_max = float(vh.DEFAULT_ABS_MAX_DB)
        self.cache = vh.ArrayCache()
        self.geom = {}  # ear -> (mesh, association, n_values)
        self.mirror_on_ear_switch = True
        self.load_notice = ""
        self._saved_ear = None
        self._last_folder = ""

        if not test_mode:
            self._load_saved_settings()

        # Debounce timer for rendering
        self.render_timer = QtCore.QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.timeout.connect(self.update_scene)

        if not self.test_mode:
            self.setup_ui()
            if self.vtk_root:
                self.load_vtk_root(self.vtk_root, ear=ear, freq=freq)
        else:
            if not self.vtk_root:
                raise ValueError("vtk_root required for test_mode")
            self.plotter = pv.Plotter(off_screen=True)
            self.load_vtk_root(self.vtk_root, ear=ear, freq=freq)
            self.run_test()

    # ------------------------------------------------------------ settings
    def _load_saved_settings(self):
        """Apply the persisted viewer settings to the state (never in test mode)."""
        settings, notes = app_settings.load()
        for n in notes:
            print(f"Note: {n}")
        s = vh.sanitize_viewer_settings(settings.get("vtk_viewer"))
        self.color_mode = s["color_mode"]
        self.range_db = float(s["range_db"])
        self.abs_min = float(s["abs_min_db"])
        self.abs_max = float(s["abs_max_db"])
        self.current_width = s["width"]
        self.mirror_on_ear_switch = s["mirror_on_ear_switch"]
        self._saved_ear = s["ear"]
        self._last_folder = s["last_folder"]

    def _settings_dict(self):
        return {
            "color_mode": self.color_mode,
            "range_db": int(self.range_db),
            "abs_min_db": int(self.abs_min),
            "abs_max_db": int(self.abs_max),
            "ear": self.current_ear,
            "width": int(self.current_width),
            "mirror_on_ear_switch": bool(self.mirror_on_ear_switch),
            "last_folder": self._last_folder,
        }

    def save_settings(self):
        if self.test_mode:
            return
        err = app_settings.update_user(
            {"vtk_viewer": vh.sanitize_viewer_settings(self._settings_dict())})
        if err:
            print(err)

    def closeEvent(self, event):
        self.save_settings()
        super().closeEvent(event)

    # ------------------------------------------------------------------ UI
    def setup_ui(self):
        self.setWindowTitle("Mesh2SOFA VTK Viewer (PySide6)")
        self.resize(900, 800)

        # Style the main window
        self.setStyleSheet(f"""
            QMainWindow {{ background-color: {BG_COLOR}; }}
            QWidget {{ background-color: {BG_COLOR}; color: {TEXT_COLOR}; font-family: 'Segoe UI', sans-serif; }}
            QSlider {{ background: transparent; }}
            QSlider::handle:horizontal {{ background: {ACCENT_COLOR}; width: 18px; margin: -5px 0; border-radius: 9px; }}
            QSlider::groove:horizontal {{ background: {BG_COLOR}; height: 8px; border-radius: 4px; }}
            QSlider::sub-page:horizontal {{ background: {ACCENT_COLOR}; border-radius: 4px; }}
            QSlider::add-page:horizontal {{ background: {BG_COLOR}; border-radius: 4px; }}
            QCheckBox {{ spacing: 10px; background: transparent; }}
            QCheckBox::indicator {{ width: 20px; height: 20px; }}
            QLabel {{ font-size: 13px; background: transparent; }}
            QPushButton {{ background: {ACCENT_COLOR}; border-radius: 5px; padding: 8px; font-weight: bold; min-width: 80px; color: white; border: 1px solid {ACCENT_COLOR}; }}
            QPushButton:hover {{ background: #4a8ecf; border-color: #4a8ecf; }}
            QPushButton:pressed {{ background: #2a6ebf; border-color: #2a6ebf; }}
            QComboBox {{ background: {PANEL_COLOR}; border: 1px solid #555; border-radius: 4px; padding: 3px 8px; }}
            QComboBox QAbstractItemView {{ background: {PANEL_COLOR}; selection-background-color: {ACCENT_COLOR}; }}
        """)

        # Central Widget
        central_widget = QtWidgets.QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QtWidgets.QVBoxLayout(central_widget)

        # 1. Rendering Area
        self.plotter = QtInteractor()
        main_layout.addWidget(self.plotter, 1)  # the 3D view takes all spare height

        # 2. Control Panel
        self.panel = QtWidgets.QFrame()
        self.panel.setObjectName("control_panel")
        self.panel.setStyleSheet(f"QFrame#control_panel {{ background-color: {PANEL_COLOR}; border-radius: 10px; }}")
        panel_layout = QtWidgets.QGridLayout(self.panel)
        self.panel.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred,
                                 QtWidgets.QSizePolicy.Policy.Maximum)
        main_layout.addWidget(self.panel, 0)

        # --- Row 0: Load Button & Frequency & Width ---
        self.btn_open = QtWidgets.QPushButton("Open VTK Folder")
        self.btn_open.setToolTip("<p>Open a folder containing exported Mesh2SOFA VTK files to begin visualization.</p>")
        self.btn_open.clicked.connect(self.open_folder)
        panel_layout.addWidget(self.btn_open, 0, 0)

        panel_layout.addWidget(QtWidgets.QLabel("Frequency:"), 0, 1)
        self.slider_freq = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_freq.setRange(0, 0)
        self.slider_freq.setToolTip("<p>Select the frequency to visualize.</p>")
        self.slider_freq.valueChanged.connect(self.on_freq_change)
        panel_layout.addWidget(self.slider_freq, 0, 2)
        self.lbl_freq_val = QtWidgets.QLabel("-")
        self.lbl_freq_val.setMinimumWidth(80)
        panel_layout.addWidget(self.lbl_freq_val, 0, 3)

        panel_layout.addWidget(QtWidgets.QLabel("Width (±):"), 0, 4)
        self.slider_width = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_width.setRange(*vh.WIDTH_SLIDER)
        self.slider_width.setValue(self.current_width)
        self.slider_width.setToolTip(
            "<p>Average the visualization across neighboring frequency files (± width). "
            "Averaging is done on power (not on the dB numbers) and never mixes the two ears.</p>")
        self.slider_width.valueChanged.connect(self.on_width_change)
        panel_layout.addWidget(self.slider_width, 0, 5)
        self.lbl_width_val = QtWidgets.QLabel(f"±{self.current_width}")
        panel_layout.addWidget(self.lbl_width_val, 0, 6)

        # --- Row 1: Ear checkbox, colour scale mode and its controls ---
        self.cb_ear = QtWidgets.QCheckBox("Right Ear")
        self.cb_ear.setChecked(self.current_ear == "Right")
        self.cb_ear.setToolTip("<p>Toggle between visualizing data for the Left or Right ear. The frequency is kept.</p>")
        self.cb_ear.toggled.connect(self.on_ear_change)
        panel_layout.addWidget(self.cb_ear, 1, 0, 1, 1, QtCore.Qt.AlignmentFlag.AlignCenter)

        panel_layout.addWidget(QtWidgets.QLabel("Colour scale:"), 1, 1)
        self.combo_mode = QtWidgets.QComboBox()
        self.combo_mode.addItem("Relative to peak", MODE_RELATIVE)
        self.combo_mode.addItem("Absolute", MODE_ABSOLUTE)
        self.combo_mode.setToolTip(
            "<p><b>Relative to peak:</b> the top of the scale follows the level shown (the second-highest "
            "element, so the single source element simply saturates) and the scale spans the chosen range "
            "below it. Frequencies stay comparable even though the source level rises about 6 dB per octave.</p>"
            "<p><b>Absolute:</b> a fixed dB scale.</p>")
        self.combo_mode.currentIndexChanged.connect(self.on_mode_change)
        panel_layout.addWidget(self.combo_mode, 1, 2)

        self.stack = QtWidgets.QStackedWidget()
        # One row tall, no frame/background of its own (it is a QFrame and would
        # otherwise pick up the dark frame style and stretch vertically).
        self.stack.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.stack.setStyleSheet("background: transparent;")
        self.stack.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                 QtWidgets.QSizePolicy.Policy.Maximum)
        panel_layout.addWidget(self.stack, 1, 3, 1, 4)

        # page 0: relative -> Range slider
        page_rel = QtWidgets.QWidget()
        lay_rel = QtWidgets.QHBoxLayout(page_rel)
        lay_rel.setContentsMargins(0, 0, 0, 0)
        lay_rel.addWidget(QtWidgets.QLabel("Range:"))
        rmin, rmax, rstep = vh.RANGE_SLIDER
        self.slider_range = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_range.setRange(rmin, rmax)
        self.slider_range.setSingleStep(rstep)
        self.slider_range.setPageStep(rstep)
        self.slider_range.setTickInterval(rstep)
        self.slider_range.setValue(int(self.range_db))
        self.slider_range.setToolTip("<p>How many dB below the scale top the colour scale reaches.</p>")
        self.slider_range.valueChanged.connect(self.on_range_change)
        lay_rel.addWidget(self.slider_range, 1)
        self.lbl_range_val = QtWidgets.QLabel(f"{int(self.range_db)} dB")
        self.lbl_range_val.setMinimumWidth(50)
        lay_rel.addWidget(self.lbl_range_val)
        self.stack.addWidget(page_rel)

        # page 1: absolute -> Min / Max sliders
        page_abs = QtWidgets.QWidget()
        lay_abs = QtWidgets.QHBoxLayout(page_abs)
        lay_abs.setContentsMargins(0, 0, 0, 0)
        lay_abs.addWidget(QtWidgets.QLabel("Min dB:"))
        self.slider_min = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_min.setRange(*vh.ABS_MIN_SLIDER)
        self.slider_min.setValue(int(self.abs_min))
        self.slider_min.setToolTip("<p>Set the minimum dB value for the color scale mapping.</p>")
        self.slider_min.valueChanged.connect(self.on_min_change)
        lay_abs.addWidget(self.slider_min, 1)
        self.lbl_min_val = QtWidgets.QLabel(str(int(self.abs_min)))
        self.lbl_min_val.setMinimumWidth(32)
        lay_abs.addWidget(self.lbl_min_val)
        lay_abs.addWidget(QtWidgets.QLabel("Max dB:"))
        self.slider_max = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider_max.setRange(*vh.ABS_MAX_SLIDER)
        self.slider_max.setValue(int(self.abs_max))
        self.slider_max.setToolTip("<p>Set the maximum dB value for the color scale mapping.</p>")
        self.slider_max.valueChanged.connect(self.on_max_change)
        lay_abs.addWidget(self.slider_max, 1)
        self.lbl_max_val = QtWidgets.QLabel(str(int(self.abs_max)))
        self.lbl_max_val.setMinimumWidth(32)
        lay_abs.addWidget(self.lbl_max_val)
        self.stack.addWidget(page_abs)

        self._apply_mode_to_ui()

        # --- Row 2: camera presets + mirror on ear switch ---
        panel_layout.addWidget(QtWidgets.QLabel("View:"), 2, 0, 1, 1, QtCore.Qt.AlignmentFlag.AlignCenter)
        view_row = QtWidgets.QHBoxLayout()
        view_row.setContentsMargins(0, 0, 0, 0)
        tips = {
            "Ear": "<p>Look at the current ear from the side (the Left ear from the left, the Right ear from the right).</p>",
            "Front": "<p>Look at the face from the front, z up.</p>",
            "Back": "<p>Look at the head from behind, z up.</p>",
            "Top": "<p>Look down on the head, nose up.</p>",
        }
        for name in vh.VIEW_PRESETS:
            b = QtWidgets.QPushButton(name)
            b.setToolTip(tips[name])
            b.clicked.connect(lambda _=False, n=name: self.apply_view(n))
            view_row.addWidget(b)
        btn_reset = QtWidgets.QPushButton("Reset")
        btn_reset.setToolTip("<p>Fit the whole model in view (default camera angle).</p>")
        btn_reset.clicked.connect(self.reset_view)
        view_row.addWidget(btn_reset)
        panel_layout.addLayout(view_row, 2, 1, 1, 4)

        self.cb_mirror = QtWidgets.QCheckBox("Mirror view on ear switch")
        self.cb_mirror.setChecked(self.mirror_on_ear_switch)
        self.cb_mirror.setToolTip(
            "<p>When switching ears, reflect the camera across the head's mid-plane so you keep "
            "looking at the ear's own side (not its shadowed far side). Turn off to keep the camera "
            "exactly where it is.</p>")
        self.cb_mirror.toggled.connect(self.on_mirror_toggle)
        panel_layout.addWidget(self.cb_mirror, 2, 5, 1, 2)

        # File Info Label
        self.lbl_info = QtWidgets.QLabel("<p>No VTK files loaded. Click 'Open VTK Folder' to load your Mesh2SOFA project's `\\Output\\VTK` Folder.</p>")
        self.lbl_info.setStyleSheet("font-weight: bold; color: #aaa;")
        self.lbl_info.setWordWrap(True)
        main_layout.addWidget(self.lbl_info)

        # Initialize Scene
        self.update_scene()
        self.show()

    def _apply_mode_to_ui(self):
        """Sync combo + stacked page with self.color_mode (signals blocked)."""
        idx = 1 if self.color_mode == MODE_ABSOLUTE else 0
        self.combo_mode.blockSignals(True)
        self.combo_mode.setCurrentIndex(idx)
        self.combo_mode.blockSignals(False)
        self.stack.setCurrentIndex(idx)

    # ------------------------------------------------------------- loading
    def open_folder(self):
        vtk_root = QtWidgets.QFileDialog.getExistingDirectory(self, "Select Mesh2SOFA VTK Folder", self.vtk_root or self._last_folder or "")
        if vtk_root:
            self.load_vtk_root(vtk_root)

    def load_vtk_root(self, vtk_root, ear=None, freq=None):
        """Scan a folder and show it. In test mode no widget is touched and
        problems raise instead of opening a dialog."""
        try:
            scanned = scan_vtk_files(vtk_root)
            new_entries = {e: vh.build_entries(files) for e, files in scanned.items()}
            new_ears = [e for e, ents in new_entries.items() if ents]

            if not new_ears:
                msg = "No VTK files found in 'Left' or 'Right' subfolders."
                if self.test_mode:
                    raise ValueError(msg)
                QtWidgets.QMessageBox.warning(self, "Empty Folder", msg)
                return

            self.vtk_root = vtk_root
            self.entries = new_entries
            self.all_ears = new_ears
            self.cache.clear()
            self.geom = {}

            # Reset state (CLI --ear / --freq honoured when available)
            self.load_notice = ""
            if ear is not None and ear not in self.all_ears:
                self.load_notice = (f"no {ear} ear in this folder; showing "
                                    f"{self.all_ears[0]} instead")
                print(f"Note: {self.load_notice}")
            if ear is None and self._saved_ear in self.all_ears:
                ear = self._saved_ear  # saved ear, only if this folder has it
            self._saved_ear = None  # applies to the first folder only
            self.current_ear = ear if ear in self.all_ears else self.all_ears[0]
            if not self.test_mode:
                self._last_folder = vtk_root
            ents = self.entries[self.current_ear]
            self.current_index = vh.nearest_index(ents, freq) if freq is not None else 0

            self.plotter.clear()
            self.plotter.enable_eye_dome_lighting()
            self.plotter.enable_depth_peeling(number_of_peels=4, occlusion_ratio=0.0)
            self.plotter.enable_anti_aliasing()

            if not self.test_mode:
                self._sync_ear_ui()
                self._sync_freq_slider()
            self.update_scene()
            self.apply_view("Ear")
            if not self.test_mode:
                self.plotter.render()

        except Exception as e:
            if self.test_mode:
                raise
            QtWidgets.QMessageBox.critical(self, "Error", f"Could not load VTK files: {e}")

    def _sync_ear_ui(self):
        """Checkbox state/enabled for the current ear and the ears that exist."""
        self.cb_ear.blockSignals(True)
        self.cb_ear.setChecked(self.current_ear == "Right")
        self.cb_ear.setEnabled(len(self.all_ears) > 1)
        self.cb_ear.blockSignals(False)

    def _sync_freq_slider(self):
        """Slider range/value/label for the current ear and index (signals blocked)."""
        ents = self.entries[self.current_ear]
        self.slider_freq.blockSignals(True)
        self.slider_freq.setRange(0, max(0, len(ents) - 1))
        self.slider_freq.setValue(self.current_index)
        self.slider_freq.blockSignals(False)
        self._update_freq_label()

    def _update_freq_label(self):
        ents = self.entries[self.current_ear]
        if not ents:
            return
        label = vh.freq_label(ents[max(0, min(self.current_index, len(ents) - 1))])
        self.lbl_freq_val.setText(label)
        self.slider_freq.setToolTip(f"<p>Frequency: {label}</p>")

    # -------------------------------------------------------------- data
    def _read_file(self, path):
        """Read a VTK file -> (mesh, association, float32 array)."""
        mesh = pv.read(path)
        scalars_key = None
        is_cell_data = False

        # Check both Point and Cell data
        for data_source, is_cell in [(mesh.point_data, False), (mesh.cell_data, True)]:
            # Find first array matching known patterns
            for name in data_source.keys():
                if "pressure_db" in name.lower() or "20log(pressure" in name.lower():
                    scalars_key = name
                    is_cell_data = is_cell
                    break
            if scalars_key:
                break

        # Fallback to first available array if no pattern match
        if not scalars_key:
            if mesh.point_data.keys():
                scalars_key = list(mesh.point_data.keys())[0]
                is_cell_data = False
            elif mesh.cell_data.keys():
                scalars_key = list(mesh.cell_data.keys())[0]
                is_cell_data = True
        if not scalars_key:
            raise ValueError(f"no scalar array in {os.path.basename(path)}")

        data_attr = mesh.cell_data if is_cell_data else mesh.point_data
        arr = np.asarray(data_attr[scalars_key], dtype=np.float32).copy()
        return mesh, ("cell" if is_cell_data else "point"), arr

    def _load_array(self, path):
        """-> (association, array, mesh or None); the mesh only on a cache miss."""
        hit = self.cache.get(path)
        if hit is not None:
            assoc, arr = hit
            return assoc, arr, None
        mesh, assoc, arr = self._read_file(path)
        self.cache.put(path, assoc, arr)
        return assoc, arr, mesh

    def _centre_mesh(self, ear, path, assoc, n, mesh):
        """Mesh used for drawing (kept per ear; re-read only if it doesn't fit)."""
        g = self.geom.get(ear)
        if g is not None and g[1] == assoc and g[2] == n:
            return g[0]
        if mesh is None:
            mesh = pv.read(path)
        self.geom[ear] = (mesh, assoc, n)
        return mesh

    def _scale_limits(self, db):
        return vh.colour_limits(self.color_mode, db, self.range_db, self.abs_min, self.abs_max)

    def update_scene(self):
        """Aggregates scalar data from neighbouring VTK files (power average)
        into a single opaque mesh coloured by the current scale."""
        if not self.all_ears or self.current_ear not in self.entries:
            return

        ear = self.current_ear
        ents = self.entries[ear]
        num_files = len(ents)
        if num_files == 0:
            return

        # Bound current_index
        self.current_index = max(0, min(self.current_index, num_files - 1))
        idxs = vh.window_indices(ents, self.current_index, self.current_width)
        centre = ents[self.current_index]
        info = None

        try:
            # 1. Centre file (hard error) and neighbours (skipped on error/mismatch)
            assoc, centre_arr, mesh = self._load_array(centre.path)
            arrays = [centre_arr]
            skipped = 0
            for i in idxs:
                if i == self.current_index:
                    continue
                try:
                    a_assoc, a_arr, _ = self._load_array(ents[i].path)
                except Exception:
                    skipped += 1
                    continue
                if a_assoc != assoc or a_arr.shape != centre_arr.shape:
                    skipped += 1
                    continue
                arrays.append(a_arr)

            # 2. Power average (a single file is shown as is)
            db = arrays[0] if len(arrays) == 1 else vh.power_average_db(arrays)

            # 3. Levels and colour limits
            stats = vh.level_stats(db)
            lo, hi = self._scale_limits(db)

            # 4. Draw. Non-valid values show as "no data" (grey).
            shown = np.asarray(db, dtype=np.float32).copy()
            shown[~(np.isfinite(shown) & (shown > vh.FLOOR_DB))] = np.nan
            draw_mesh = self._centre_mesh(ear, centre.path, assoc, len(shown), mesh)
            (draw_mesh.cell_data if assoc == "cell" else draw_mesh.point_data)["dB"] = shown

            self.plotter.clear()
            self.plotter.add_mesh(
                draw_mesh,
                scalars="dB",
                cmap="Spectral_r",
                clim=[lo, hi],
                nan_color=NAN_COLOR,
                opacity=1.0,
                name="main_mesh",
                show_scalar_bar=True,
                scalar_bar_args={"title": "dB re 1 Pa"},
                reset_camera=False,
                lighting=True,
                specular=0,
                smooth_shading=True
            )
            info = self._info_text(ear, ents, idxs, len(arrays), skipped, stats, lo, hi)

        except Exception as e:
            print(f"Error in update_scene: {e}")
            if self.test_mode:
                raise
            info = f"{ear} | {vh.freq_label(centre)}: could not load ({e})"

        # Update UI Labels
        if not self.test_mode:
            self.lbl_info.setText(info)
            self.plotter.render()

    def _info_text(self, ear, ents, idxs, n_used, skipped, stats, lo, hi):
        centre = ents[self.current_index]
        parts = [ear, f"{vh.freq_label(centre)} ({self.current_index + 1}/{len(ents)})"]
        if len(idxs) > 1:
            band = vh.band_label(ents, idxs)
            avg = f"avg {band} ({n_used} files, power"
            avg += f", {skipped} skipped)" if skipped else ")"
            parts.append(avg)
        if stats.peak is None:
            parts.append("peak n/a")
        else:
            peak = f"peak {_fmt_db(stats.peak)}"
            if self.color_mode == MODE_RELATIVE:
                peak += f" (scale top {_fmt_db(stats.anchor)})"
            parts.append(f"{peak}, median {_fmt_db(stats.median)}")
        parts.append(f"scale {lo:+.1f}…{hi:+.1f} dB")
        # Folder-level: Hz-named and other names anywhere (within or across ears).
        kinds = {e.freq_hz is not None for ents_ in self.entries.values() for e in ents_}
        if len(kinds) > 1:
            parts.append(MIXED_NAMES_NOTE)
        if self.load_notice:
            parts.append(self.load_notice)
        return " | ".join(parts)

    # ----------------------------------------------------------- handlers
    def on_freq_change(self, value):
        self.current_index = value
        if not self.test_mode:
            self._update_freq_label()
        self.render_timer.start(100)

    def on_width_change(self, value):
        self.current_width = value
        if not self.test_mode:
            self.lbl_width_val.setText(f"±{self.current_width}")
        self.render_timer.start(100)

    def on_mode_change(self, _):
        self.color_mode = self.combo_mode.currentData()
        self.stack.setCurrentIndex(1 if self.color_mode == MODE_ABSOLUTE else 0)
        self.render_timer.start(100)

    def on_range_change(self, value):
        self.range_db = float(value)
        self.lbl_range_val.setText(f"{int(value)} dB")
        self.render_timer.start(100)

    def _set_slider(self, slider, value):
        slider.blockSignals(True)
        slider.setValue(int(value))
        slider.blockSignals(False)

    def _abs_changed(self):
        self.abs_min = float(self.slider_min.value())
        self.abs_max = float(self.slider_max.value())
        self.lbl_min_val.setText(str(int(self.abs_min)))
        self.lbl_max_val.setText(str(int(self.abs_max)))
        self.render_timer.start(100)

    def on_min_change(self, value):
        if value > self.slider_max.value() - vh.ABS_MIN_GAP_DB:
            self._set_slider(self.slider_max, value + vh.ABS_MIN_GAP_DB)
        self._abs_changed()

    def on_max_change(self, value):
        if value < self.slider_min.value() + vh.ABS_MIN_GAP_DB:
            self._set_slider(self.slider_min, value - vh.ABS_MIN_GAP_DB)
        self._abs_changed()

    # ------------------------------------------------------------- camera
    def apply_view(self, preset):
        """Camera preset for the current ear (resets the camera distance too)."""
        vector, viewup = vh.view_vector(preset, self.current_ear)
        self.plotter.view_vector(vector, viewup)
        if not self.test_mode:
            self.plotter.render()

    def reset_view(self):
        self.plotter.reset_camera()
        self.plotter.render()

    def on_mirror_toggle(self, checked):
        self.mirror_on_ear_switch = bool(checked)

    def _mirror_camera(self):
        cam = self.plotter.camera
        pos, foc, up = vh.mirror_camera(cam.position, cam.focal_point, cam.up)
        cam.position, cam.focal_point, cam.up = pos, foc, up

    def on_ear_change(self, is_checked):
        new_ear = "Right" if is_checked else "Left"
        if new_ear not in self.all_ears:
            # Nothing to show for that ear: put the checkbox back.
            self._sync_ear_ui()
            return
        old_entries = self.entries[self.current_ear]
        new_entries = self.entries[new_ear]
        cur = old_entries[max(0, min(self.current_index, len(old_entries) - 1))]
        if cur.freq_hz is not None and any(e.freq_hz is not None for e in new_entries):
            self.current_index = vh.nearest_index(new_entries, cur.freq_hz)
        else:
            self.current_index = max(0, min(self.current_index, len(new_entries) - 1))
        self.current_ear = new_ear
        if self.mirror_on_ear_switch:
            self._mirror_camera()
            self.plotter.render()
        self._sync_freq_slider()
        self.render_timer.start(100)

    # ------------------------------------------------------------- tests
    def run_test(self):
        print(f"Test Mode: Scanning all files in {self.vtk_root}...")
        saved = (self.color_mode, self.current_width)
        for ear in self.all_ears:
            self.current_ear = ear
            num_files = len(self.entries[ear])
            print(f"  Testing {ear} ear ({num_files} files)...")
            for mode in (MODE_RELATIVE, MODE_ABSOLUTE):
                self.color_mode = mode
                for width in (0, 2):
                    self.current_width = width
                    for i in range(num_files):
                        self.current_index = i
                        self.update_scene()
        self.color_mode, self.current_width = saved
        for ear in self.all_ears:
            self.current_ear = ear
            for preset in vh.VIEW_PRESETS:
                self.apply_view(preset)
        self._mirror_camera()
        pos = self.plotter.camera.position
        assert all(np.isfinite(pos)), "camera position not finite after mirror"
        print("Test Mode: view presets and mirror OK.")
        print("Test Mode: All files loaded successfully.")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Mesh2SOFA VTK pressure viewer")
    p.add_argument("folder", nargs="?", help="Output/VTK folder of a project (contains Left/ and Right/)")
    p.add_argument("--test-mode", action="store_true", help="load every file off-screen, then exit")
    p.add_argument("--ear", choices=["Left", "Right"], help="ear to show first")
    p.add_argument("--freq", type=float, help="frequency in Hz to show first (nearest file)")
    return p.parse_args(argv)


def main():
    args = parse_args()
    vtk_root = args.folder if args.folder and os.path.isdir(args.folder) else None
    if args.folder and vtk_root is None:
        print(f"Error: not a folder: {args.folder}")
        sys.exit(1)

    app = QtWidgets.QApplication(sys.argv[:1])

    try:
        viewer = VTKViewerApp(vtk_root, test_mode=args.test_mode, ear=args.ear, freq=args.freq)
        if not args.test_mode:
            sys.exit(app.exec())
        else:
            sys.exit(0)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
