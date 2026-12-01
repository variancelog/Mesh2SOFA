# VTK Export Workflow in Mesh2SOFA

![VTK Viewer](screenshot_vtk_viewer.png)

Here is a step-by-step breakdown of how the VTK export workflow operates in Mesh2SOFA:

### 1. User Input (The GUI)
*   The workflow begins in the main project manager interface (`_project_manager_gui.py`).
*   When the user initiates a VTK export, a popup dialog (`VTKSettingsDialog`) appears. It shows the export's frequency grid (step size and maximum frequency, read from `Exports/Left_Project/parameters.json`).
*   The user enters a **Min Freq (Hz)** (default: 1000) and a **Max Freq (Hz)** (default: the export's maximum frequency, e.g. 16050, 18000 or 20000 Hz).
*   Upon clicking "Generate VTK Files", the GUI checks that both values are finite, non-negative numbers with Min <= Max, and that **both** ears' exports have at least one simulated frequency inside the range. The range is inclusive and does not need to sit on the frequency grid: with 150 Hz steps, 1000-16000 Hz selects 1050-15900 Hz.

### 2. Launching the Export Script
*   The GUI gathers all necessary paths: the main project base folder, the paths to the `Left_Project` and `Right_Project` (inside the `Exports` folder), and the user's defined Mesh2HRTF root path.
*   It then spawns a separate background process, running `core/generate_vtk_outputs.py` with the paths and the selected frequency range as command-line arguments.

### 3. Parsing Parameters & Step Mapping
Inside `generate_vtk_outputs.py`, each ear is mapped on its own:
*   The script reads that ear's `parameters.json` to retrieve the full list of simulated frequencies.
*   It keeps the frequencies that fall within `min_freq`..`max_freq`.
*   Mesh2HRTF numbers frequency steps from 1, in **ascending** order: step `N` is the `N`-th entry of `frequencies` (`frequency_step_N.vtk` = `frequencies[N-1]`). On the standard grids that means step `N` = `N` x step size (e.g. step 80 = 12000 Hz at 150 Hz steps).

### 4. Why the Mapping is Ascending
The chain was verified on real project data:
*   NumCalc solves "Step N" at the N-th frequency of `NC.inp` (its `NC.out` log lists `Step N, Frequency = ... Hz`) and writes the result to `NumCalc/source_1/be.out/be.N`.
*   `mesh2hrtf.export_vtk` loads `be.N` into position `N-1` and writes it to `frequency_step_N.vtk`.

There is no reversal. (Mesh2SOFA versions before v1.9.1 assumed a "reverse order" quirk and mislabeled every VTK file, e.g. `00600Hz.vtk` held the 12000 Hz field. Re-export any VTK output made with those versions.)

### 5. Executing the Mesh2HRTF Export
*   The script imports the `mesh2hrtf` Python library from the user-specified root path.
*   Both `Output/VTK/Left` and `Output/VTK/Right` are deleted **first**, so a previous batch can never sit next to a new one.
*   For each ear it calls Mesh2HRTF's `export_vtk` in `pressure` mode, in decibels (`dB=True`), for the first..last selected step. Mesh2HRTF writes `frequency_step_N.vtk` files into the ear project's `Output2HRTF/vtk/Reference_pressure_db/` folder. It never clears that folder, so it can also hold files from earlier exports.

### 6. Copying and Formatting the Output
*   **Copying:** only the selected steps are copied from `Output2HRTF/vtk` to `<project_base>/Output/VTK/Left` (and `Right`), renamed to **`<frequency>Hz.vtk`** with leading zeros (e.g. `01050Hz.vtk`). Older files left in Mesh2HRTF's folder are ignored.
*   A `step_to_freq_map.json` report (requested range, step range, `step_to_freq_hz`) is saved in each ear's folder.
*   **Per-ear results:** each ear succeeds or fails on its own. The script ends with a `[RESULT] Left/Right: OK/FAILED - ...` line per ear and exits with code 1 if either failed. A failed ear's `Output/VTK/<side>` folder stays empty. The GUI shows a popup saying whether both ears, one ear, or neither was exported.

This leaves a neatly organized `Output/VTK` folder of correctly named files, ready for ParaView or Mesh2SOFA's `_vtk_viewer.py`.

### 7. Viewing the Files
The viewer can also be started on its own; pass the `Output/VTK` folder of a project:
```bash
python _vtk_viewer.py <project_base>/Output/VTK
```
