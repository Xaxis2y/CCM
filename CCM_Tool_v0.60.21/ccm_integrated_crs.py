# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
# CCM CRS Manager v0.2.2
# ArcGIS Pro Python toolbox for automatic scan, reprojection, and validation.

from __future__ import annotations

import getpass
import os
import sys

TOOLBOX_ROOT = os.path.dirname(os.path.abspath(__file__))

# ArcGIS Pro keeps Python modules for the whole session. If another version of this
# toolbox was loaded earlier, its "ccm_crs_manager" package is still cached and would
# be imported instead of this folder's copy. Drop any cached copy that came from a
# different folder, then make this folder win the import search.
for _module_name in [
    _name for _name in list(sys.modules) if _name == "ccm_crs_manager" or _name.startswith("ccm_crs_manager.")
]:
    _module_file = getattr(sys.modules[_module_name], "__file__", None) or ""
    if not os.path.abspath(_module_file).startswith(TOOLBOX_ROOT):
        del sys.modules[_module_name]
if TOOLBOX_ROOT in sys.path:
    sys.path.remove(TOOLBOX_ROOT)
sys.path.insert(0, TOOLBOX_ROOT)

import arcpy

from ccm_crs_manager.arcpy_adapter import ArcPyAdapter
from ccm_crs_manager.engine import (
    CRSManagerError,
    default_plan_path,
    execute_plan,
    step0_scan,
)


def named(parameters):
    """Address parameters by name. Index-based access caused real defects."""

    return {parameter.name: parameter for parameter in parameters}


class Toolbox:
    def __init__(self):
        self.label = "CCM CRS Manager v0.2.2"
        self.alias = "ccm_crs_manager_v0_2_1"
        self.tools = [ScanAndPlan, ExecuteAndValidate]


class ScanAndPlan:
    def __init__(self):
        self.label = "1 - Scan and Create Plan"
        self.description = (
            "Only the project root folder is required. Finds the DEM and AOI, classifies "
            "rasters from their data, applies the project settings files, and writes "
            "ccm_crs_plan.json and a review report into the project root. Your data is "
            "never changed. Run this until the status is READY."
        )
        self.canRunInBackground = False

    def getParameterInfo(self):
        project_root = arcpy.Parameter(
            displayName="Project Root Folder",
            name="project_root",
            datatype="DEFolder",
            parameterType="Required",
            direction="Input",
        )
        primary_dem = arcpy.Parameter(
            displayName="Primary DEM (optional: auto-detected when empty)",
            name="primary_dem",
            datatype="DERasterDataset",
            parameterType="Optional",
            direction="Input",
            category="Advanced",
        )
        aoi = arcpy.Parameter(
            displayName="AOI Polygon (optional: auto-detected when empty)",
            name="aoi",
            datatype="DEFeatureClass",
            parameterType="Optional",
            direction="Input",
            category="Advanced",
        )
        output_root = arcpy.Parameter(
            displayName="Managed Output Root (optional: default is <project>_CCM_Output beside the project)",
            name="output_root",
            datatype="DEFolder",
            parameterType="Optional",
            direction="Input",
            category="Advanced",
        )
        auto_classify = arcpy.Parameter(
            displayName="Classify rasters automatically from their data (recommended)",
            name="auto_classify",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
            category="Advanced",
        )
        auto_classify.value = True
        clip_enabled = arcpy.Parameter(
            displayName=(
                "Clip non-DEM rasters to the AOI extent before processing (recommended: "
                "large or global source data is only processed over the project area)"
            ),
            name="clip_enabled",
            datatype="GPBoolean",
            parameterType="Optional",
            direction="Input",
        )
        clip_enabled.value = True
        clip_buffer = arcpy.Parameter(
            displayName="AOI clip buffer (metres)",
            name="clip_buffer",
            datatype="GPDouble",
            parameterType="Optional",
            direction="Input",
        )
        clip_buffer.value = 500.0
        clip_buffer.filter.type = "Range"
        clip_buffer.filter.list = [0.0, 100000.0]
        target_mode = arcpy.Parameter(
            displayName="Target Coordinate System Mode",
            name="target_mode",
            datatype="GPString",
            parameterType="Required",
            direction="Input",
        )
        target_mode.filter.type = "ValueList"
        target_mode.filter.list = ["Auto-detect from AOI (review required)", "Custom EPSG/WKT"]
        target_mode.value = "Auto-detect from AOI (review required)"
        custom_crs = arcpy.Parameter(
            displayName="Custom EPSG or WKT",
            name="custom_crs",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
        )
        custom_crs.enabled = False
        plan_json = arcpy.Parameter(
            displayName="Plan JSON",
            name="plan_json",
            datatype="DEFile",
            parameterType="Derived",
            direction="Output",
        )
        report = arcpy.Parameter(
            displayName="Review Report",
            name="report",
            datatype="DEFile",
            parameterType="Derived",
            direction="Output",
        )
        status = arcpy.Parameter(
            displayName="Plan Status",
            name="status",
            datatype="GPString",
            parameterType="Derived",
            direction="Output",
        )
        return [
            project_root,
            target_mode,
            custom_crs,
            clip_enabled,
            clip_buffer,
            primary_dem,
            aoi,
            output_root,
            auto_classify,
            plan_json,
            report,
            status,
        ]

    def isLicensed(self):
        return True

    def updateParameters(self, parameters):
        values = named(parameters)
        custom_selected = values["target_mode"].valueAsText == "Custom EPSG/WKT"
        values["custom_crs"].enabled = custom_selected
        if not custom_selected:
            values["custom_crs"].value = None

    def updateMessages(self, parameters):
        values = named(parameters)
        if values["target_mode"].valueAsText == "Custom EPSG/WKT" and not values["custom_crs"].valueAsText:
            values["custom_crs"].setErrorMessage("Enter an EPSG code or complete WKT definition.")

    def execute(self, parameters, messages):
        values = named(parameters)
        adapter = ArcPyAdapter(messenger=arcpy.AddMessage)
        auto_value = values["auto_classify"].value
        clip_value = values["clip_enabled"].value
        try:
            result = step0_scan(
                project_root=values["project_root"].valueAsText,
                adapter=adapter,
                primary_dem=values["primary_dem"].valueAsText or "",
                aoi=values["aoi"].valueAsText or "",
                output_root=values["output_root"].valueAsText or "",
                target_mode=values["target_mode"].valueAsText,
                custom_crs_input=values["custom_crs"].valueAsText or "",
                auto_classify=True if auto_value is None else bool(auto_value),
                clip_enabled=True if clip_value is None else bool(clip_value),
                clip_buffer_meters=(
                    float(values["clip_buffer"].value) if values["clip_buffer"].value is not None else 500.0
                ),
            )
        except CRSManagerError as exc:
            arcpy.AddError(str(exc))
            raise arcpy.ExecuteError
        values["plan_json"].value = result.plan_json
        values["report"].value = result.report_md
        values["status"].value = result.status
        if result.created_files:
            arcpy.AddMessage(
                "Created settings files in the project root (edit them, then run this tool again): "
                + ", ".join(result.created_files)
            )
        arcpy.AddMessage(f"DEM: {result.dem}")
        arcpy.AddMessage(f"AOI: {result.aoi}")
        arcpy.AddMessage(f"Output root: {result.output_root}")
        arcpy.AddMessage(f"Datasets found: {result.dataset_count}")
        arcpy.AddMessage(
            "Clip to AOI: "
            + (
                f"enabled, {float(values['clip_buffer'].value if values['clip_buffer'].value is not None else 500.0):g} m buffer"
                if (True if clip_value is None else bool(clip_value))
                else "disabled"
            )
        )
        arcpy.AddMessage(f"Review report: {result.report_md}")
        if result.template_csv:
            arcpy.AddWarning(
                "Some rasters could not be classified automatically. Open "
                f"{result.template_csv}, copy the rows you need into ccm_crs_raster_classes.csv "
                "in the project root with a class (CONTINUOUS, CATEGORICAL or BINARY), then run "
                "this tool again."
            )
        if result.source_crs_template:
            arcpy.AddWarning(
                "Some datasets have no CRS. Either state it in ccm_crs_source_crs.csv in the "
                "project root (for example: waterbody2,EPSG:4269), or leave the dataset out by "
                f"adding its name to ccm_crs_exclude.csv. Hints: {result.source_crs_template}"
            )
        if result.blockers:
            arcpy.AddWarning("Plan status: BLOCKED. Tool 2 will refuse to run until this is resolved.")
            for blocker in result.blockers:
                arcpy.AddWarning(blocker)
        else:
            arcpy.AddMessage(
                "Plan status: READY. Read the review report, then run "
                "'2 - Execute Plan and Validate' with the same Project Root Folder."
            )


class ExecuteAndValidate:
    def __init__(self):
        self.label = "2 - Execute Plan and Validate"
        self.description = (
            "Reads ccm_crs_plan.json from the project root, reprojects all supported spatial "
            "data to the planned CRS, aligns rasters to the DEM grid, validates every output, "
            "and promotes results only after validation. Your source data is never changed. "
            "Running this tool is your approval of the plan: read the review report first."
        )
        self.canRunInBackground = False

    def getParameterInfo(self):
        project_root = arcpy.Parameter(
            displayName="Project Root Folder (the same folder used in tool 1)",
            name="project_root",
            datatype="DEFolder",
            parameterType="Required",
            direction="Input",
        )
        approver = arcpy.Parameter(
            displayName="Approver (default: your Windows user name)",
            name="approver",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
            category="Advanced",
        )
        approver.value = getpass.getuser()
        approval_reason = arcpy.Parameter(
            displayName="Approval Justification",
            name="approval_reason",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
            category="Advanced",
        )
        approval_reason.value = "Reviewed ccm_crs_plan.md and approved"
        run_root = arcpy.Parameter(
            displayName="Run Output Folder",
            name="run_root",
            datatype="DEFolder",
            parameterType="Derived",
            direction="Output",
        )
        status = arcpy.Parameter(
            displayName="Final Status",
            name="status",
            datatype="GPString",
            parameterType="Derived",
            direction="Output",
        )
        harmonized = arcpy.Parameter(
            displayName="Harmonized Geodatabase",
            name="harmonized",
            datatype="DEWorkspace",
            parameterType="Derived",
            direction="Output",
        )
        return [project_root, approver, approval_reason, run_root, status, harmonized]

    def isLicensed(self):
        return True

    def updateMessages(self, parameters):
        values = named(parameters)
        reason = values["approval_reason"].valueAsText
        if reason and len(reason.strip()) < 10:
            values["approval_reason"].setErrorMessage(
                "Approval justification must contain at least 10 characters."
            )
        root = values["project_root"].valueAsText
        if root and not os.path.isfile(default_plan_path(root)):
            values["project_root"].setErrorMessage(
                "No ccm_crs_plan.json in this folder. Run '1 - Scan and Create Plan' first."
            )

    def execute(self, parameters, messages):
        values = named(parameters)
        adapter = ArcPyAdapter(messenger=arcpy.AddMessage)
        plan_path = default_plan_path(values["project_root"].valueAsText)
        if not os.path.isfile(plan_path):
            arcpy.AddError(f"Plan file not found: {plan_path}")
            arcpy.AddError("Run '1 - Scan and Create Plan' on this folder first.")
            raise arcpy.ExecuteError
        try:
            result = execute_plan(
                plan_path=plan_path,
                approver=values["approver"].valueAsText or getpass.getuser(),
                approval_reason=(
                    values["approval_reason"].valueAsText or "Reviewed ccm_crs_plan.md and approved"
                ),
                adapter=adapter,
            )
        except CRSManagerError as exc:
            arcpy.AddError(str(exc))
            raise arcpy.ExecuteError
        values["run_root"].value = result.run_root
        values["status"].value = result.status
        values["harmonized"].value = result.promoted_geodatabase or None
        if result.status not in {"PASS", "PASS_WITH_WARNINGS"}:
            for error_text in result.errors:
                arcpy.AddError(error_text)
            if result.quarantined_geodatabase:
                arcpy.AddWarning(
                    "The promoted geodatabase was moved to quarantine: "
                    + result.quarantined_geodatabase
                )
            arcpy.AddError(
                "CCM CRS Manager failed validation. Nothing was promoted for downstream use. "
                f"Review the run report: {result.run_root}"
            )
            raise arcpy.ExecuteError
        for warning_text in result.warnings:
            arcpy.AddWarning(warning_text)
        arcpy.AddMessage(f"Status: {result.status}")
        arcpy.AddMessage(f"Harmonized data: {result.promoted_geodatabase}")
        arcpy.AddMessage(f"Run folder: {result.run_root}")

# <<< END OF FILE >>>
