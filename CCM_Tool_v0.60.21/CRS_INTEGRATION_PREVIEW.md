# CCM Tool v0.60.21 - CRS integration preview

**Status: integration preview.** A licensed synthetic end-to-end test passed
in ArcGIS Pro 3.8.1. This single fixture does not establish suitability for
all data formats, datum transformations or real projects.
Use v0.60.18 for operational work until the integrated workflow is tested.
The older CCM and standalone CRS Manager installations are unchanged.

The CCM toolbox now lists Step 0c (CRS scan and plan) and Step 0d (execute
and validate the reviewed plan). Step 0d records approval just as the
standalone CRS Manager does. Resolve blockers and review the plan first.

In Step 1, the optional “Validated CRS Manager Run Folder” is the run folder
returned by Step 0d, not its .gdb. For explicit supported datasets selected in
Step 1, the tool resolves the source to its validated output. It rejects runs
from another project, failed or inconsistent reports, changed inventories or
settings, missing outputs, and selected spatial inputs lacking a mapping.
Folder- or geodatabase-based soil workflows are not supported by this hand-off
and are blocked when the run folder is selected. Clear the run-folder option to
use the existing CCM workflow. The original source data is not overwritten.

Step 1 rechecks selected outputs against the approved plan and verifies their
CRS, raster alignment and other validation checks at hand-off. These checks do
not prove that pixel values, attributes or geometries have not changed; keep
the promoted geodatabase protected from edits and rerun the CRS workflow if
it has been changed. The integration does not establish all data fitness: review manager warnings,
raster classification, transformations, vertical units and coverage. Some
preprocessing creates new datasets; CCM still validates and normalizes those
when needed. An existing same-CRS validated harmonized dataset can be reused.
The toolbox loaded in ArcGIS Pro 3.8.1, an existing Ottawa DEM mapping was
checked read-only, and a synthetic project passed scan, execute, Step 1 and
Step 2. The synthetic inputs shared a CRS; differing datums, additional soil
formats, full GUI operation and a complete Ottawa analysis remain unverified.

## Further verification required

Open/sign in to ArcGIS Pro. In a disposable project with representative vector,
raster, mismatched datum, missing CRS, and duplicate names, test scan, plan
review, execute, output mapping, Step 1 preprocessing and Step 2. Confirm
inputs/outputs and CRS, transformations, field retention and report warnings.
Also test changed sources, deleted outputs, wrong project and failed runs.
Do not treat the portable tests as evidence of licensed geoprocessing.
