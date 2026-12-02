# CCM Tool v0.60.20 verification — 2026-12-02

Status: **integration preview; further operational testing required**. Original v0.60.19 is retained.

## Changes

- Step 1 checks that each CRS validation mapping matches the approved plan and revalidates selected output CRS, raster grid and the applicable existing dataset contracts before using it. These checks cannot detect every geometry, attribute or pixel-value edit.
- Step 0b displays the completed text report, including scores and recommendations, in both the ArcGIS messages and CLI instead of rendering an earlier factual-only view.
- The release verification includes the CRS hand-off tests; the test supports ArcPy installations whose license cannot initialize.
- Integration scripts use the current folder and propagate failures. Quick-start guidance identifies the preview and older Word manual.

## Results

- Release verifier: passed; 350 automated tests passed, 3 skipped, static checks and pyflakes passed. Synthetic Step 0b generated its report and recommendation outputs.
- Signed-in ArcGIS Pro 3.8.1 Python window: synthetic scan/plan READY, execute PASS_WITH_WARNINGS, 6 of 6 spatial datasets validated, mapped inputs accepted by Step 1, and Step 2 speed-surface output created. The two recorded warnings state the managed output root and raster classification file. These test datasets used the same CRS.
- ArcGIS toolbox and Step 1 hand-off parameter loaded; an existing Ottawa DEM output was mapped and revalidated read-only. This was not a full Ottawa analysis.
- The report message fix was verified in the command-line synthetic scan; its ArcGIS message-pane presentation was not separately exercised after the fix.

## Remaining limits

Different datum transformations, unknown CRS, multiple soil formats, complete GUI workflows, full Ottawa analysis, Step 3 and real-world mobility accuracy have not been comprehensively verified in this review. Validation checks cannot prove the promoted outputs were not edited. Review PASS_WITH_WARNINGS reports; preserve inputs and protect outputs. Use v0.60.18 for operational work until representative workflows are validated. The Word manual predates the integrated CRS workflow.

The ArcGIS test evidence is in `arcgis_end_to_end_result.txt` and `integration_arcgis_check.txt`. The synthetic project and run report remain under the `ccm_integration_...` folder for inspection.
