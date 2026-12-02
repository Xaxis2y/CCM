# CCM Tool v0.60.21 - Step-by-Step Workflow

**CRS integration is a preview.** Read `CRS_INTEGRATION_PREVIEW.md` before
using Step 0c/0d or the optional validated run folder in Step 1. Results must
be reviewed, including warnings. Representative operational data and the
full ArcGIS GUI workflow still require verification.

This release uses one Project Root Folder for the complete CCM workflow. Do
not select a different folder for different steps.

## Step 1 — Prepare the environment

Open Anaconda Prompt. Do not install CCM dependencies into the `base`
environment.

```bat
cd /d C:\path\to\CCM_Tool_v0.60.21
CCM_anaconda.bat
```

The launcher creates or refreshes the dedicated `ccm_tool` environment.

## Step 2 — Create or choose the Project Root Folder

Choose one empty or project-specific folder, for example:

```text
C:\GIS\Ottawa_CCM
```

Run the standalone Project Initializer, or start Step 0 in ArcGIS Pro. The
tool creates this layout automatically:

```text
Ottawa_CCM/
  ccm_project.json
  01_Input_Data/          source data supplied by the operator
  02_Scan_Index/          reports and validation evidence
  03_Project.gdb/         CCM project geodatabase
  04_Normalized_Data/     CRS-normalized working copies made by Step 1
```

Place source data only under `01_Input_Data`. The tool does not use
`04_Reprojected_EPSG2959` as an input folder. That legacy folder is ignored.

## Step 3 — Fill the source-data folders

Use the standard folders below where applicable:

```text
01_Input_Data/
  MGCP/
  Soil/
  DEM/
  Contours/
  Vegetation/
  Hydro/
  Vehicle/
  Extent/
```

The Analysis Extent/AOI is required. Supply either a DEM or pre-computed
Slope Regions. Soil, vegetation, contours, hydrology, and vehicle data are
optional unless the intended analysis requires them.

## Step 4 — Run Step 0

In ArcGIS Pro, open the v0.60.21 toolbox and run **Step 0 - Load MGCP Data**.

1. Set **Project Root Folder** to the project root itself.
2. Leave the data-root field at its automatic value.
3. If MGCP data exists under `01_Input_Data/MGCP`, allow the tool to detect it.
4. Confirm that the output geodatabase is `<Project Root>\\03_Project.gdb`.
5. Run the tool.

Step 0 may create the layout and the project geodatabase. It never changes the
source CRS of files under `01_Input_Data`.

## Step 5 — Run Step 0b Data Intelligence

Run **Step 0b — Data Intelligence Scan**.

1. Set **Project Root Folder** to exactly the same root used in Step 0.
2. Leave the deprecated project-folder override blank.
3. Optionally provide the AOI from `01_Input_Data/Extent`.
4. Run the scan.

The scan always uses `<Project Root>\\01_Input_Data` when that folder exists.
Reports are written to `<Project Root>\\02_Scan_Index`.

## Step 6 — Run Step 1 and normalize the project

Run **Step 1 — Project Setup & Pre-process**.

1. Set **Project Root Folder** to the same root again.
2. Select the Analysis Extent/AOI.
3. Confirm that the AOI has the correct source CRS.
4. Use a projected CRS with metre-based horizontal units.
5. Review the automatically detected DEM, soil, vegetation, contours,
   hydrology, and vehicle sources.
6. Run the tool.

Step 1 now creates safe working copies under:

```text
<Project Root>\\04_Normalized_Data\\DEM
<Project Root>\\04_Normalized_Data\\Soil
<Project Root>\\04_Normalized_Data\\Vegetation
<Project Root>\\04_Normalized_Data\\Slope
<Project Root>\\04_Normalized_Data\\Contours
<Project Root>\\04_Normalized_Data\\Hydro
```

The original files remain unchanged. Step 1 records the normalized paths in
`ccm_project.json`; Step 2 and Step 3 use those registered paths only.

If the source CRS is unknown, Step 1 stops. Define the true source CRS first.
Do not assign a CRS merely because the file coordinates appear to be in the
right area.

## Step 7 — Read the path trace

Every step prints a path trace. Confirm that it shows the intended root:

```text
[CCM Path Trace] Project Root:       <your project root>
[CCM Path Trace] Input Root:         <root>\\01_Input_Data
[CCM Path Trace] Scan Index:         <root>\\02_Scan_Index
[CCM Path Trace] Project GDB:        <root>\\03_Project.gdb
[CCM Path Trace] Normalized Data:    <root>\\04_Normalized_Data
```

This trace is the authoritative answer to which folder CCM is reading.

## Step 8 — Confirm the CRS gate

Open:

```text
<Project Root>\\02_Scan_Index\\ccm_crs_validation.json
```

Continue only when the status is `PASS` or `PASS_WITH_WARNINGS`.

`BLOCKED` means at least one active layer has a CRS mismatch, non-metre
horizontal units, no AOI overlap, or unreadable spatial metadata. Step 2 will
refuse to run until the issue is corrected.

## Step 9 — Run Step 2

Run **Step 2 — Generate Mobility Map**.

1. Select the same Project Root Folder.
2. Choose a vehicle.
3. Confirm the path trace.
4. Run the mobility analysis.

Step 2 revalidates the normalized inputs before modelling. It does not scan
both `01_Input_Data` and `04_Normalized_Data` and it does not guess between
old project folders.

## Step 10 — Run Step 3

Run **Step 3 — Advanced Analysis** with the same Project Root Folder. Step 3
loads the mobility result registered by Step 2 and uses the same project AOI,
GDB, CRS, and normalized-data manifest.

## If the project folder was moved

Open the moved project root, not the old path. v0.60.12 repairs managed
project-relative paths in `ccm_project.json`. It reports the repaired fields in
`last_path_repair` and rewrites report paths under the current root.

External paths, such as a custom vehicle CSV outside the project root, are not
guessed. Re-select those files in Step 1 if they no longer exist.

## Verification

From Anaconda Prompt, in the dedicated environment:

```bat
RUN_TESTS.bat
```

The portable tests do not prove ArcGIS Pro acceptance. Run the licensed ArcGIS
smoke test only from an available signed-in ArcGIS Pro environment:

```bat
RUN_ARCGIS_SMOKE_TEST.bat
```

Never treat a pure-Python pass as proof that ArcGIS Pro Step 1, Step 2, or
Step 3 has passed.

# <<< END OF FILE >>>
