# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""Scan, plan, reproject, validate, and report for CCM CRS Manager v0.2.2."""

from __future__ import annotations

import csv
import json
import os
import shutil
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .arcpy_adapter import ArcPyAdapter
from .core import (
    DISPOSITION_NONSPATIAL,
    FAMILY_RASTER,
    FAMILY_SPECIAL,
    FAMILY_VECTOR,
    SCHEMA_VERSION,
    SUPPORTED_TARGET_MODES,
    TOOL_VERSION,
    RasterClassification,
    apply_raster_semantics,
    build_output_name,
    canonical_catalog_path,
    classify_dataset,
    SKIPPED_DISPOSITIONS,
    apply_source_crs_overrides,
    extent_hint,
    load_exclusions,
    skip_decision,
    inventory_identity,
    is_projected_metre,
    load_source_crs_overrides,
    should_clip_to_aoi,
    suggest_inputs,
    load_raster_classification,
    plan_hash,
    safe_relative_to,
    utc_now_text,
    validate_accounting,
)
from .models import CRSPlan, DatasetRecord, RunResult, ValidationRecord


class CRSManagerError(RuntimeError):
    """Base error for an unsafe or incomplete CRS Manager operation."""


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as stream:
        return json.load(stream)


def _write_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(value)


def save_plan(plan: CRSPlan, destination: str) -> str:
    path = Path(destination).resolve()
    if path.suffix.casefold() != ".json":
        raise ValueError("Plan output must use a .json extension.")
    _write_json(path, plan.to_dict())
    return str(path)


def load_plan(source: str) -> CRSPlan:
    path = Path(source).resolve()
    plan = CRSPlan.from_dict(_read_json(path))
    expected = plan_hash(plan.to_dict(include_hash=False))
    if expected != plan.plan_hash:
        raise CRSManagerError(
            "Plan integrity check failed. The plan content changed after creation. Rescan."
        )
    if plan.tool_version != TOOL_VERSION:
        raise CRSManagerError(
            f"Plan version {plan.tool_version} does not match tool version {TOOL_VERSION}. Rescan."
        )
    return plan


def _find_record(records: Sequence[DatasetRecord], path: str) -> DatasetRecord:
    key = canonical_catalog_path(path).casefold()
    matches = [item for item in records if item.canonical_path.casefold() == key]
    if len(matches) != 1:
        raise CRSManagerError(
            f"Expected exactly one discovered record for {path}; found {len(matches)}."
        )
    return matches[0]


def _normalized_target_mode(value: str) -> str:
    cleaned = (value or "").strip()
    if cleaned.casefold() in {"auto", SUPPORTED_TARGET_MODES["AUTO"].casefold()}:
        return "AUTO"
    if cleaned.casefold() in {"custom", SUPPORTED_TARGET_MODES["CUSTOM"].casefold()}:
        return "CUSTOM"
    raise ValueError(
        "Target mode must be 'Auto-detect from AOI (review required)' or 'Custom EPSG/WKT'."
    )


def _action_identity(
    records: Sequence[DatasetRecord],
) -> List[Tuple[str, str, str, str, str, str, str]]:
    return sorted(
        (
            item.dataset_id,
            item.disposition,
            item.operation,
            item.transformation,
            item.output_name,
            item.raster_semantic,
            item.resampling,
            item.clip_to_aoi,
        )
        for item in records
    )


def create_plan(
    project_root: str,
    primary_dem: str,
    aoi: str,
    target_mode: str,
    custom_crs_input: str,
    output_root: str,
    adapter: Optional[ArcPyAdapter] = None,
    raster_classification_path: str = "",
    extra_warnings: Sequence[str] = (),
    auto_classify: bool = True,
    source_crs_path: str = "",
    exclusions_path: str = "",
    created_by: str = "manual",
    clip_enabled: bool = True,
    clip_buffer_meters: float = 500.0,
) -> CRSPlan:
    """Perform a read-only scan and build the review-required action plan."""

    active_adapter = adapter or ArcPyAdapter()
    root = str(Path(project_root).resolve())
    outputs = str(Path(output_root).resolve())
    if not Path(root).is_dir():
        raise ValueError(f"Project root is not a directory: {project_root}")
    if Path(outputs) == Path(root):
        raise ValueError("Output root cannot be the same directory as the project root.")
    if safe_relative_to(root, outputs):
        raise ValueError("Project root cannot be inside the managed output root.")

    mode = _normalized_target_mode(target_mode)
    classification: Optional[RasterClassification] = None
    classification_path = ""
    if raster_classification_path:
        candidate = Path(raster_classification_path).resolve()
        if not candidate.is_file():
            raise ValueError(
                f"Raster classification file was not found: {raster_classification_path}"
            )
        classification = load_raster_classification(str(candidate))
        classification_path = str(candidate)
    active_adapter.message("Scanning supported spatial datasets and workspaces...")
    records = active_adapter.discover(
        root,
        excluded_roots=[outputs],
        explicit_paths=[primary_dem, aoi],
    )
    if not records:
        raise CRSManagerError("No spatial datasets were discovered.")

    dem_record = _find_record(records, primary_dem)
    aoi_record = _find_record(records, aoi)
    if dem_record.family != FAMILY_RASTER:
        raise CRSManagerError("Primary DEM must resolve to a raster dataset.")
    if aoi_record.family != FAMILY_VECTOR:
        raise CRSManagerError("AOI must resolve to a vector feature class.")

    warnings: List[str] = []
    blockers: List[str] = []
    if mode == "AUTO":
        _, target_info, target_reason, target_warnings = active_adapter.auto_target(
            dem_record, aoi_record
        )
        warnings.extend(target_warnings)
    else:
        _, target_info = active_adapter.parse_custom_spatial_reference(custom_crs_input)
        target_reason = (
            "The operator supplied a Custom EPSG/WKT. It must be reviewed against the DEM, "
            "AOI, area of use, units, and datum transformations before execution."
        )
        if (
            dem_record.spatial_reference is not None
            and dem_record.spatial_reference.fingerprint != target_info.fingerprint
        ):
            warnings.append(
                "The custom target differs from the DEM CRS. Approval authorizes DEM "
                "reprojection and creation of a new authoritative raster grid."
            )

    if not is_projected_metre(target_info):
        blockers.append(
            "The target CRS must be a known projected metre-based CRS for this release."
        )
    if target_info.fingerprint.startswith("raw:"):
        warnings.append(
            "The target CRS definition could not be reduced to canonical form. CRS "
            "comparison falls back to exact WKT text and may report false differences."
        )

    classified: List[DatasetRecord] = []
    source_crs = None
    source_crs_file = ""
    if source_crs_path:
        candidate_file = Path(source_crs_path).resolve()
        if not candidate_file.is_file():
            raise ValueError(f"Source CRS file was not found: {source_crs_path}")
        source_crs = load_source_crs_overrides(str(candidate_file))
        source_crs_file = str(candidate_file)
        blockers.extend(source_crs.problems)
        found_warnings, found_blockers = apply_source_crs_overrides(
            records,
            source_crs,
            lambda text: active_adapter.parse_custom_spatial_reference(text)[1],
        )
        warnings.extend(found_warnings)
        blockers.extend(found_blockers)

    exclusions = None
    exclusions_file = ""
    if exclusions_path:
        exclusions_candidate = Path(exclusions_path).resolve()
        if not exclusions_candidate.is_file():
            raise ValueError(f"Exclusion file was not found: {exclusions_path}")
        exclusions = load_exclusions(str(exclusions_candidate))
        exclusions_file = str(exclusions_candidate)
        blockers.extend(exclusions.problems)

    for record in records:
        classified_record = classify_dataset(
            record,
            target_info,
            dem_record,
            primary_dem,
            aoi,
        )
        skipped = skip_decision(classified_record, exclusions, [primary_dem, aoi])
        if skipped is not None:
            classified_record.disposition, explanation = skipped
            classified_record.operation = "NONE"
            classified_record.operation_reason = explanation
            classified_record.blockers = []
            classified_record.warnings = [explanation]
            classified.append(classified_record)
            continue
        classified_record.output_name = build_output_name(
            classified_record.source_path, classified_record.dataset_id
        )
        if (
            classified_record.family in {FAMILY_RASTER, FAMILY_VECTOR}
            and classified_record.spatial_reference is not None
            and not classified_record.spatial_reference.is_unknown
            and classified_record.spatial_reference.fingerprint
            != target_info.fingerprint
        ):
            transformation, transformation_warnings = active_adapter.select_transformation(
                classified_record.spatial_reference,
                target_info,
                extent=dem_record.extent,
                extent_sr=dem_record.spatial_reference,
            )
            classified_record.transformation = transformation
            classified_record.warnings.extend(transformation_warnings)
            if (
                classified_record.spatial_reference.datum_name
                and target_info.datum_name
                and classified_record.spatial_reference.datum_name.casefold()
                != target_info.datum_name.casefold()
                and not transformation
            ):
                classified_record.blockers.append(
                    "A datum change is required but no explicit geographic transformation "
                    "was selected."
                )
        classified.append(classified_record)

    collector = getattr(active_adapter, "raster_evidence", None) if auto_classify else None
    if collector is not None:
        for item in classified:
            if (
                item.family == FAMILY_RASTER
                and item.operation == "PROJECT_RASTER"
                and item.raster_grid is not None
                and item.raster_grid.sample_unique_count is None
                and not item.raster_grid.table_type
            ):
                try:
                    found = collector(item)
                    item.raster_grid.table_type = str(found.get("table_type") or "")
                    item.raster_grid.sample_unique_count = found.get("sample_unique_count")
                    item.raster_grid.sample_all_whole = found.get("sample_all_whole")
                except Exception as exc:
                    warnings.append(
                        f"Could not read raster values for automatic classification of {item.source_path}: {exc}"
                    )
    warnings.extend(
        apply_raster_semantics(classified, classification, primary_dem, auto_classify)
    )
    warnings.extend(extra_warnings)
    if classification is not None:
        blockers.extend(classification.problems)
    for classified_record in classified:
        warnings.extend(classified_record.warnings)
        blockers.extend(classified_record.blockers)

    dem_record = _find_record(classified, primary_dem)
    aoi_record = _find_record(classified, aoi)
    for item in classified:
        item.clip_to_aoi = should_clip_to_aoi(
            item, dem_record.dataset_id, aoi_record.dataset_id, clip_enabled
        )

    if any(item.clip_to_aoi for item in classified) and not is_projected_metre(aoi_record.spatial_reference):
        blockers.append("Raster clipping requires an AOI in a projected metre-based CRS. Reproject the AOI or disable clipping and rescan.")

    blockers.extend(validate_accounting(classified))
    dataset_ids = [item.dataset_id for item in classified]
    if len(dataset_ids) != len(set(dataset_ids)):
        blockers.append("Dataset ID reconciliation failed because duplicate IDs exist.")

    plan = CRSPlan(
        schema_version=SCHEMA_VERSION,
        tool_version=TOOL_VERSION,
        plan_id=str(uuid.uuid4()),
        created_utc=utc_now_text(),
        project_root=root,
        output_root=outputs,
        primary_dem=canonical_catalog_path(primary_dem),
        aoi=canonical_catalog_path(aoi),
        target_mode=mode,
        custom_crs_input=custom_crs_input or "",
        target_crs=target_info,
        target_reason=target_reason,
        datasets=classified,
        blockers=sorted(set(blockers)),
        warnings=sorted(set(warnings)),
        approval_required=True,
        raster_classification_path=classification_path,
        raster_classification_sha256=classification.sha256 if classification else "",
        auto_classify=auto_classify,
        source_crs_path=source_crs_file,
        source_crs_sha256=source_crs.sha256 if source_crs else "",
        exclusions_path=exclusions_file,
        exclusions_sha256=exclusions.sha256 if exclusions else "",
        created_by=created_by,
        clip_enabled=clip_enabled,
        clip_buffer_meters=clip_buffer_meters,
    )
    plan.plan_hash = plan_hash(plan.to_dict(include_hash=False))
    return plan


def _plan_markdown(plan: CRSPlan, template_path: str = "", source_template_path: str = "") -> str:
    lines = [
        "# CCM CRS Manager Plan Review",
        "",
        f"- Tool version: {plan.tool_version}",
        f"- Plan ID: {plan.plan_id}",
        f"- Plan hash: `{plan.plan_hash}`",
        f"- Created: {plan.created_utc}",
        f"- Project root: `{plan.project_root}`",
        f"- Primary DEM: `{plan.primary_dem}`",
        f"- AOI: `{plan.aoi}`",
        f"- Target mode: {SUPPORTED_TARGET_MODES[plan.target_mode]}",
        f"- Target CRS: {plan.target_crs.name}",
        f"- Target EPSG/factory code: {plan.target_crs.factory_code}",
        f"- Target fingerprint: `{plan.target_crs.fingerprint}`",
        "",
        "## Target decision",
        "",
        plan.target_reason,
        "",
        "## Blocking conditions",
        "",
    ]
    if plan.blockers:
        lines.extend(f"- {item}" for item in plan.blockers)
    else:
        lines.append("- None. Execution still requires explicit approval.")
    lines.extend(["", "## Warnings", ""])
    if plan.warnings:
        lines.extend(f"- {item}" for item in plan.warnings)
    else:
        lines.append("- None.")
    unclassified = [
        item
        for item in plan.datasets
        if item.family == FAMILY_RASTER
        and item.operation == "PROJECT_RASTER"
        and not item.raster_semantic
    ]
    if source_template_path:
        lines.extend(
            [
                "",
                "## Datasets without a CRS",
                "",
                f"- Template written to `{source_template_path}`. Fill in the `crs` column "
                "(for example `EPSG:4269`), save it as `ccm_crs_source_crs.csv` in the project "
                "root, and run Step 0 again. The CRS is used only as the input CRS during "
                "reprojection; the source data is not modified.",
            ]
        )
    clipped_count = sum(1 for item in plan.datasets if item.clip_to_aoi)
    lines.extend(
        [
            "",
            "## Extent / clip policy",
            "",
            f"- Clip to AOI extent before processing: {'enabled' if plan.clip_enabled else 'disabled'}",
            f"- Buffer around the AOI: {plan.clip_buffer_meters:g} m",
            f"- Datasets that will be clipped: {clipped_count}",
            "- Only non-DEM rasters are clipped; vectors and the primary DEM remain whole.",
            "- The AOI must use a projected metre-based CRS; clipping failures stop the run.",
        ]
    )
    lines.extend(["", "## Raster classification", ""])
    lines.append(
        f"- Classification file: `{plan.raster_classification_path}`"
        if plan.raster_classification_path
        else "- Classification file: none supplied."
    )
    lines.append(f"- Rasters still awaiting classification: {len(unclassified)}")
    if template_path:
        lines.append(
            f"- Template written to `{template_path}`. Fill in the `class` column "
            "(CONTINUOUS, CATEGORICAL, or BINARY), then create a new plan with this file."
        )
    lines.extend(
        [
            "",
            "## Dataset action plan",
            "",
            "| Dataset | Family | Source CRS | Action | Tool | Transformation | Raster class | Resampling |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for record in plan.datasets:
        source_crs = (
            record.spatial_reference.name if record.spatial_reference else "Not available"
        )
        lines.append(
            "| {dataset} | {family} | {source_crs} | {action} | {tool} | {transform} | {semantic} | {method} |".format(
                dataset=record.source_path.replace("|", "\\|"),
                family=record.family,
                source_crs=source_crs.replace("|", "\\|"),
                action=record.disposition,
                tool=record.operation,
                transform=(record.transformation or "None").replace("|", "\\|"),
                semantic=(
                    f"{record.raster_semantic} ({record.classification_basis})"
                    if record.raster_semantic and record.classification_basis
                    else (record.raster_semantic or "-")
                ),
                method=(
                    record.resampling
                    if record.operation == "PROJECT_RASTER" and record.resampling
                    else "-"
                ),
            )
        )
    lines.extend(
        [
            "",
            "Execution is prohibited until this exact plan hash is reviewed and an approver "
            "name plus justification are supplied.",
            "",
        ]
    )
    return "\n".join(lines)


def raster_template_path(json_path: str) -> str:
    """Return where the raster-classification template for a plan is written."""

    path = Path(json_path)
    return str(path.with_name(path.stem + "_raster_classification_template.csv"))


def write_raster_classification_template(plan: CRSPlan, json_path: str) -> str:
    """Write a CSV listing rasters that need an operator decision; return its path.

    The ``class`` column is left blank on purpose. The hint column describes the
    pixel type only and is never applied automatically.
    """

    pending = [
        item
        for item in plan.datasets
        if item.family == FAMILY_RASTER
        and item.operation == "PROJECT_RASTER"
        and not item.raster_semantic
    ]
    if not pending:
        stale = Path(raster_template_path(json_path))
        if stale.is_file():
            stale.unlink()  # the tool's own file from an earlier run; no longer needed
        return ""
    destination = Path(raster_template_path(json_path))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            ["dataset", "class", "resampling", "dataset_name", "pixel_type", "hint_not_applied"]
        )
        for item in pending:
            pixel_type = item.raster_grid.pixel_type if item.raster_grid else ""
            grid = item.raster_grid
            hint = "attribute table=%s; distinct values in sample=%s" % (
                (grid.table_type if grid and grid.table_type else "none"),
                (grid.sample_unique_count if grid and grid.sample_unique_count is not None else "unknown"),
            )
            writer.writerow([item.source_path, "", "", item.dataset_name, pixel_type, hint])
    return str(destination)


def source_crs_template_path(json_path: str) -> str:
    path = Path(json_path)
    return str(path.with_name(path.stem + "_source_crs_template.csv"))


def write_source_crs_template(plan: CRSPlan, json_path: str) -> str:
    """List datasets that carry no CRS; the operator fills the ``crs`` column."""

    pending = [
        item
        for item in plan.datasets
        if item.family in (FAMILY_RASTER, FAMILY_VECTOR)
        and item.disposition == "QUARANTINE_UNRESOLVED"
    ]
    destination = Path(source_crs_template_path(json_path))
    if not pending:
        if destination.is_file():
            destination.unlink()
        return ""
    with destination.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["dataset", "crs", "dataset_name", "coordinate_hint"])
        for item in pending:
            writer.writerow([item.source_path, "", item.dataset_name, extent_hint(item)])
    return str(destination)


def write_plan_evidence(plan: CRSPlan, json_path: str) -> Tuple[str, str]:
    saved_json = save_plan(plan, json_path)
    template_path = write_raster_classification_template(plan, saved_json)
    source_template = write_source_crs_template(plan, saved_json)
    markdown_path = str(Path(saved_json).with_suffix(".md"))
    _write_text(Path(markdown_path), _plan_markdown(plan, template_path, source_template))
    return saved_json, markdown_path


def _failed_validation(record: DatasetRecord, output_path: str, message: str) -> ValidationRecord:
    return ValidationRecord(
        dataset_id=record.dataset_id,
        source_path=record.source_path,
        output_path=output_path,
        family=record.family,
        operation=record.operation,
        source_crs_fingerprint=(
            record.spatial_reference.fingerprint
            if record.spatial_reference is not None
            else ""
        ),
        expected_crs_fingerprint="",
        output_crs_fingerprint="",
        crs_match=False,
        grid_match=False if record.family == FAMILY_RASTER else None,
        feature_count_match=False if record.family == FAMILY_VECTOR else None,
        passed=False,
        messages=[message],
    )


def _report_markdown(result: RunResult, target_name: str) -> str:
    lines = [
        "# CCM CRS Manager Run Report",
        "",
        f"**Status:** {result.status}",
        "",
        ("**Next step:** Results passed validation. Review warnings before using the promoted geodatabase."
         if result.status in {"PASS", "PASS_WITH_WARNINGS"}
         else "**Next step:** Do not use this run. Review the errors below and rerun after fixing them."),
        "",
        f"**Final output:** `{result.promoted_geodatabase or 'Not available'}`",
        f"**Validated datasets:** {result.promoted_spatial_count} / {result.required_spatial_count}",
        "",
        f"- Tool version: {result.tool_version}",
        f"- Run ID: {result.run_id}",
        f"- Plan ID: {result.plan_id}",
        f"- Approved plan hash: `{result.plan_hash}`",
        f"- Approver: {result.approver}",
        f"- Target CRS: {target_name}",
        f"- Started: {result.started_utc}",
        f"- Completed: {result.completed_utc}",
        f"- Discovered logical datasets: {result.discovered_count}",
        f"- Required spatial datasets: {result.required_spatial_count}",
        f"- Validated staged spatial datasets: {result.staged_validated_count}",
        f"- Validated promoted spatial datasets: {result.promoted_spatial_count}",
        f"- Distinct output CRS fingerprints: {len(result.distinct_output_crs_fingerprints)}",
        f"- Promoted geodatabase: {result.promoted_geodatabase or 'none (not promoted)'}",
        f"- Quarantined geodatabase: {result.quarantined_geodatabase or 'none'}",
        "",
        "## Projection Uniformity Matrix",
        "",
        "| Source | Family | Tool | CRS match | Grid match | Feature count match | Result | Output |",
        "|---|---|---|---:|---:|---:|---|---|",
    ]
    for validation in result.validations:
        lines.append(
            "| {source} | {family} | {tool} | {crs} | {grid} | {count} | {status} | {output} |".format(
                source=validation.source_path.replace("|", "\\|"),
                family=validation.family,
                tool=validation.operation,
                crs="PASS" if validation.crs_match else "FAIL",
                grid=(
                    "N/A"
                    if validation.grid_match is None
                    else ("PASS" if validation.grid_match else "FAIL")
                ),
                count=(
                    "N/A"
                    if validation.feature_count_match is None
                    else ("PASS" if validation.feature_count_match else "FAIL")
                ),
                status="PASS" if validation.passed else "FAIL",
                output=validation.output_path.replace("|", "\\|"),
            )
        )
    lines.extend(["", "## Errors", ""])
    lines.extend(f"- {item}" for item in result.errors) if result.errors else lines.append(
        "- None."
    )
    lines.extend(["", "## Warnings", ""])
    lines.extend(f"- {item}" for item in result.warnings) if result.warnings else lines.append(
        "- None."
    )
    lines.extend(
        [
            "",
            "## Acceptance boundary",
            "",
            "This report records backend ArcPy processing and validation. It does not replace "
            "the required signed-in ArcGIS Pro interactive smoke test or certify source-data "
            "survey accuracy.",
            "",
        ]
    )
    return "\n".join(lines)


def _write_validation_csv(path: Path, validations: Sequence[ValidationRecord]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "dataset_id",
        "source_path",
        "output_path",
        "family",
        "operation",
        "source_crs_fingerprint",
        "expected_crs_fingerprint",
        "output_crs_fingerprint",
        "crs_match",
        "grid_match",
        "feature_count_match",
        "passed",
        "messages",
        "warnings",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in validations:
            row = item.to_dict()
            row["messages"] = " | ".join(item.messages)
            row["warnings"] = " | ".join(item.warnings)
            writer.writerow(row)


def _quarantine_promoted(promoted_gdb: str, quarantine_dir: Path) -> Tuple[str, str]:
    """Move an invalid promoted geodatabase out of 02_harmonized.

    Returns ``(new_path, error_text)``. A failed run must never leave data in the
    folder that downstream CCM steps read.
    """

    source = Path(promoted_gdb)
    if not source.exists():
        return "", ""
    destination = quarantine_dir / "harmonized_FAILED.gdb"
    try:
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise FileExistsError(f"quarantine destination already exists: {destination}")
        shutil.move(str(source), str(destination))
        return str(destination), ""
    except Exception as exc:
        return "", (
            f"Failed promotion could not be quarantined and still exists at {promoted_gdb}: "
            f"{exc}"
        )


def execute_plan(
    plan_path: str,
    approver: str,
    approval_reason: str,
    adapter: Optional[ArcPyAdapter] = None,
) -> RunResult:
    """Re-scan, execute the approved plan, validate outputs, and promote on success.

    Order of operations (v0.1.1): stage -> validate staging -> verify sources ->
    promote -> validate promoted -> verify sources again. If anything fails after
    promotion, the promoted geodatabase is moved to ``03_quarantine``.
    """

    active_adapter = adapter or ArcPyAdapter()
    plan = load_plan(plan_path)
    approver_value = (approver or "").strip()
    reason_value = (approval_reason or "").strip()
    if not approver_value:
        raise CRSManagerError("Approver name or account is required.")
    if len(reason_value) < 10:
        raise CRSManagerError("Approval justification must contain at least 10 characters.")
    if plan.created_by != "step0":
        raise CRSManagerError(
            "This plan was not produced by the scan tool, so the project settings files were "
            "not applied. Run the scan tool (step 0) and then run this tool again."
        )
    if plan.blockers:
        raise CRSManagerError(
            "The plan contains blocking conditions and cannot execute:\n- "
            + "\n- ".join(plan.blockers)
            + "\n\nNothing was changed. Resolve the item(s) above using the settings files in the "
            "project root (ccm_crs_source_crs.csv to state a CRS, ccm_crs_exclude.csv to leave a "
            "dataset out), then run the scan tool again until its status is READY."
        )

    active_adapter.message("Re-scanning sources to verify the approved inventory...")
    current_plan = create_plan(
        project_root=plan.project_root,
        primary_dem=plan.primary_dem,
        aoi=plan.aoi,
        target_mode=plan.target_mode,
        custom_crs_input=plan.custom_crs_input,
        output_root=plan.output_root,
        adapter=active_adapter,
        raster_classification_path=plan.raster_classification_path,
        auto_classify=plan.auto_classify,
        source_crs_path=plan.source_crs_path,
        exclusions_path=plan.exclusions_path,
        created_by=plan.created_by,
        clip_enabled=plan.clip_enabled,
        clip_buffer_meters=plan.clip_buffer_meters,
    )
    if inventory_identity(current_plan.datasets) != inventory_identity(plan.datasets):
        raise CRSManagerError(
            "Source inventory changed after approval. Create and approve a new plan."
        )
    if current_plan.target_crs.fingerprint != plan.target_crs.fingerprint:
        raise CRSManagerError(
            "Target CRS recommendation changed after approval. Create and approve a new plan."
        )
    if current_plan.exclusions_sha256 != plan.exclusions_sha256:
        raise CRSManagerError(
            "The exclusion file changed after approval. Create and approve a new plan."
        )
    if current_plan.source_crs_sha256 != plan.source_crs_sha256:
        raise CRSManagerError(
            "The source CRS file changed after approval. Create and approve a new plan."
        )
    if current_plan.raster_classification_sha256 != plan.raster_classification_sha256:
        raise CRSManagerError(
            "The raster classification file changed after approval. "
            "Create and approve a new plan."
        )
    if _action_identity(current_plan.datasets) != _action_identity(plan.datasets):
        raise CRSManagerError(
            "Dataset actions, raster classifications, or datum transformations changed "
            "after approval. Create and approve a new plan."
        )

    started = utc_now_text()
    run_id = (
        started.replace("-", "").replace(":", "").replace("T", "_").replace("Z", "")
        + "_"
        + uuid.uuid4().hex[:8]
    )
    run_root = (
        Path(plan.output_root)
        / f"CCM_CRS_Manager_v{TOOL_VERSION.replace('.', '_')}_{run_id}"
    )
    manifest_dir = run_root / "00_manifest"
    staging_dir = run_root / "01_staging"
    harmonized_dir = run_root / "02_harmonized"
    quarantine_dir = run_root / "03_quarantine"
    validation_dir = run_root / "04_validation"
    logs_dir = run_root / "05_logs"
    reports_dir = run_root / "06_reports"
    for directory in (
        manifest_dir,
        staging_dir,
        harmonized_dir,
        quarantine_dir,
        validation_dir,
        logs_dir,
        reports_dir,
    ):
        directory.mkdir(parents=True, exist_ok=False)

    _write_json(manifest_dir / "approved_plan.json", plan.to_dict())
    approval_record = {
        "schema_version": SCHEMA_VERSION,
        "tool_version": TOOL_VERSION,
        "run_id": run_id,
        "plan_id": plan.plan_id,
        "plan_hash": plan.plan_hash,
        "approved": True,
        "approver": approver_value,
        "approval_reason": reason_value,
        "approved_utc": utc_now_text(),
        "target_crs_fingerprint": plan.target_crs.fingerprint,
        "raster_classification_sha256": plan.raster_classification_sha256,
    }
    _write_json(manifest_dir / "approval.json", approval_record)
    _write_json(
        manifest_dir / "source_inventory.json",
        [item.to_dict() for item in plan.datasets],
    )

    staged_gdb = str(staging_dir / "harmonized_staging.gdb")
    promoted_gdb = str(harmonized_dir / "harmonized.gdb")
    active_adapter.create_file_geodatabase(staged_gdb)

    spatial_records = [
        item
        for item in plan.datasets
        if item.family in {FAMILY_RASTER, FAMILY_VECTOR}
        and item.disposition not in SKIPPED_DISPOSITIONS
    ]
    dem_record = _find_record(plan.datasets, plan.primary_dem)
    ordered = [dem_record] + [
        item for item in spatial_records if item.dataset_id != dem_record.dataset_id
    ]
    output_names: Dict[str, str] = {}
    staging_validations: List[ValidationRecord] = []
    errors: List[str] = []
    warnings = list(plan.warnings)
    target_dem_staging = os.path.join(staged_gdb, dem_record.output_name)

    for record in ordered:
        output_path = os.path.join(staged_gdb, record.output_name)
        output_names[record.dataset_id] = record.output_name
        active_adapter.message(
            f"{record.operation}: {record.source_path} -> {output_path}"
        )
        try:
            clip_aoi_path = plan.aoi if record.clip_to_aoi else ""
            if record.family == FAMILY_RASTER:
                active_adapter.process_raster(
                    record,
                    output_path,
                    plan.target_crs,
                    "" if record.dataset_id == dem_record.dataset_id else target_dem_staging,
                    clip_aoi_path=clip_aoi_path,
                    clip_buffer_meters=plan.clip_buffer_meters,
                )
            elif record.family == FAMILY_VECTOR:
                active_adapter.process_vector(
                    record,
                    output_path,
                    plan.target_crs,
                    clip_aoi_path=clip_aoi_path,
                    clip_buffer_meters=plan.clip_buffer_meters,
                )
            else:
                continue
            staging_validations.append(
                active_adapter.validate_output(
                    record,
                    output_path,
                    plan.target_crs,
                    target_dem_staging,
                )
            )
        except Exception as exc:
            message = f"{record.operation} failed for {record.source_path}: {exc}"
            gp_messages = active_adapter.geoprocessing_messages().strip()
            if gp_messages:
                message += f" | ArcGIS messages: {gp_messages}"
            errors.append(message)
            failed = _failed_validation(record, output_path, message)
            failed.expected_crs_fingerprint = plan.target_crs.fingerprint
            staging_validations.append(failed)
            if record.dataset_id == dem_record.dataset_id:
                errors.append(
                    "Primary DEM processing failed; dependent raster processing cannot continue."
                )
                break

    def verify_sources() -> None:
        try:
            after_records = active_adapter.discover(
                plan.project_root,
                excluded_roots=[plan.output_root],
                explicit_paths=[plan.primary_dem, plan.aoi],
            )
            if inventory_identity(after_records) != inventory_identity(plan.datasets):
                errors.append("Source inventory changed during processing.")
        except Exception as exc:
            errors.append(f"Source preservation verification failed: {exc}")

    all_staging_passed = (
        len(staging_validations) == len(spatial_records)
        and all(item.passed for item in staging_validations)
    )
    final_validations: List[ValidationRecord] = staging_validations
    promoted_validations: List[ValidationRecord] = []
    sources_verified = False

    if all_staging_passed and not errors:
        active_adapter.message("Verifying that source inventory is unchanged before promotion...")
        verify_sources()
        sources_verified = True

    if all_staging_passed and not errors:
        active_adapter.message("Promoting validated staging geodatabase...")
        try:
            active_adapter.copy_workspace(staged_gdb, promoted_gdb)
            target_dem_promoted = os.path.join(promoted_gdb, dem_record.output_name)
            for record in ordered:
                final_path = os.path.join(promoted_gdb, output_names[record.dataset_id])
                promoted_validations.append(
                    active_adapter.validate_output(
                        record,
                        final_path,
                        plan.target_crs,
                        target_dem_promoted,
                    )
                )
            final_validations = promoted_validations
        except Exception as exc:
            errors.append(f"Promotion or promoted-output validation failed: {exc}")
        active_adapter.message("Verifying that source inventory is unchanged after promotion...")
        verify_sources()
    elif not sources_verified:
        active_adapter.message("Verifying that source inventory remained unchanged...")
        verify_sources()

    required_spatial_count = len(spatial_records)
    staged_validated_count = sum(1 for item in staging_validations if item.passed)
    promoted_spatial_count = sum(1 for item in promoted_validations if item.passed)
    fingerprints = sorted(
        {
            item.output_crs_fingerprint
            for item in final_validations
            if item.output_crs_fingerprint
        }
    )
    uniform_target = fingerprints == [plan.target_crs.fingerprint]
    if not uniform_target:
        errors.append(
            "Projection uniformity failed: promoted outputs do not resolve to exactly one "
            "approved target CRS fingerprint."
        )
    if promoted_spatial_count != required_spatial_count:
        errors.append(
            "Dataset completeness failed: not every required spatial dataset has a validated output."
        )
    if any(not item.passed for item in final_validations):
        errors.append("One or more dataset validation records failed.")
    for validation in final_validations:
        warnings.extend(validation.warnings)

    errors = sorted(set(errors))
    quarantined_gdb = ""
    if errors and Path(promoted_gdb).exists():
        quarantined_gdb, quarantine_error = _quarantine_promoted(promoted_gdb, quarantine_dir)
        if quarantine_error:
            errors = sorted(set(errors + [quarantine_error]))
    if errors:
        status = "FAIL"
    elif warnings:
        status = "PASS_WITH_WARNINGS"
    else:
        status = "PASS"
    downstream_allowed = status in {"PASS", "PASS_WITH_WARNINGS"}

    result = RunResult(
        schema_version=SCHEMA_VERSION,
        tool_version=TOOL_VERSION,
        run_id=run_id,
        status=status,
        started_utc=started,
        completed_utc=utc_now_text(),
        plan_id=plan.plan_id,
        plan_hash=plan.plan_hash,
        approver=approver_value,
        approval_reason=reason_value,
        run_root=str(run_root),
        staged_geodatabase=staged_gdb,
        promoted_geodatabase=(
            promoted_gdb if downstream_allowed and Path(promoted_gdb).exists() else ""
        ),
        validations=final_validations,
        errors=errors,
        warnings=sorted(set(warnings)),
        discovered_count=len(plan.datasets),
        required_spatial_count=required_spatial_count,
        promoted_spatial_count=promoted_spatial_count,
        distinct_output_crs_fingerprints=fingerprints,
        staged_validated_count=staged_validated_count,
        quarantined_geodatabase=quarantined_gdb,
    )

    _write_json(validation_dir / "validation_results.json", result.to_dict())
    _write_validation_csv(validation_dir / "projection_uniformity_matrix.csv", final_validations)
    _write_json(logs_dir / "errors.json", errors)
    _write_json(logs_dir / "warnings.json", result.warnings)
    _write_json(
        logs_dir / "geoprocessing_messages.json",
        {"messages": active_adapter.geoprocessing_messages()},
    )
    _write_json(
        run_root / "run_status.json",
        {
            "schema_version": SCHEMA_VERSION,
            "tool_version": TOOL_VERSION,
            "run_id": run_id,
            "status": status,
            "downstream_use_allowed": downstream_allowed,
            "promoted_geodatabase": result.promoted_geodatabase,
            "quarantined_geodatabase": quarantined_gdb,
            "plan_hash": plan.plan_hash,
            "target_crs_fingerprint": plan.target_crs.fingerprint,
            "completed_utc": result.completed_utc,
        },
    )
    report_path = reports_dir / "CCM_CRS_Manager_Report.md"
    _write_text(report_path, _report_markdown(result, plan.target_crs.name))
    active_adapter.message(f"CCM CRS Manager completed with status {status}.")
    active_adapter.message(f"Report: {report_path}")
    return result


# --------------------------------------------------------------------------- Step 0 automation
PLAN_FILE_NAME = "ccm_crs_plan.json"
CLASSES_FILE_NAME = "ccm_crs_raster_classes.csv"
CANDIDATES_FILE_NAME = "ccm_crs_candidates.md"


SETTINGS_FILES = {
    "ccm_crs_exclude.csv": (
        "dataset,reason\n"
        "# Leave a dataset out of the run. 'dataset' is a name or a full path. Remove the # to use a line.\n"
        "#waterbody2,damaged download - not needed\n"
    ),
    "ccm_crs_source_crs.csv": (
        "dataset,crs\n"
        "# State the CRS of a dataset that has none (never used for a dataset that already has one).\n"
        "#waterbody2,EPSG:4269\n"
    ),
    "ccm_crs_raster_classes.csv": (
        "dataset,class,resampling\n"
        "# Override the automatic raster class: CONTINUOUS, CATEGORICAL or BINARY.\n"
        "#soil_map,CATEGORICAL,\n"
    ),
}


def ensure_settings_files(project_root: str) -> List[str]:
    """Create the editable settings files in the project root when they are missing.

    Existing files are never touched. Returns the names that were created.
    """

    root = Path(project_root).resolve()
    created: List[str] = []
    for name, text in SETTINGS_FILES.items():
        target = root / name
        if not target.exists():
            target.write_text(text, encoding="utf-8")
            created.append(name)
    return created


def default_plan_path(project_root: str) -> str:
    return str(Path(project_root).resolve() / PLAN_FILE_NAME)


def default_classes_path(project_root: str) -> str:
    return str(Path(project_root).resolve() / CLASSES_FILE_NAME)


def default_output_root(project_root: str) -> str:
    """Sibling folder next to the project root, so outputs never mix with sources."""

    root = Path(project_root).resolve()
    return str(root.parent / f"{root.name}_CCM_Output")


@dataclass
class Step0Result:
    status: str  # READY or BLOCKED
    plan_json: str
    report_md: str
    template_csv: str
    source_crs_template: str
    created_files: List[str]
    classes_csv: str
    dem: str
    aoi: str
    output_root: str
    plan_hash: str
    dataset_count: int
    blockers: List[str]
    warnings: List[str]


def _write_candidates(project_root: Path, suggestion) -> str:
    path = project_root / CANDIDATES_FILE_NAME
    lines = ["# CCM CRS Manager: input candidates", ""]
    lines.append("Step 0 could not choose every input on its own.")
    lines.extend(["", "## Problems", ""])
    lines.extend(f"- {item}" for item in suggestion.problems)
    lines.extend(["", "## DEM candidates", ""])
    lines.extend(f"- `{item}`" for item in suggestion.dem_candidates or ["(none)"])
    lines.extend(["", "## AOI candidates", ""])
    lines.extend(f"- `{item}`" for item in suggestion.aoi_candidates or ["(none)"])
    lines.extend(["", "Set Primary DEM and/or AOI in Step 0 and run it again.", ""])
    _write_text(path, "\n".join(lines))
    return str(path)


def step0_scan(
    project_root: str,
    adapter: Optional[ArcPyAdapter] = None,
    primary_dem: str = "",
    aoi: str = "",
    output_root: str = "",
    target_mode: str = "auto",
    custom_crs_input: str = "",
    raster_classification_path: str = "",
    auto_classify: bool = True,
    source_crs_path: str = "",
    exclusions_path: str = "",
    clip_enabled: bool = True,
    clip_buffer_meters: float = 500.0,
) -> Step0Result:
    """One-step automated scan: only the project root is required.

    Detects the DEM and AOI when they are not given, picks the sibling output
    folder and the classification file by convention, and writes the review plan
    (JSON, Markdown, classification template) into the project root.
    """

    root = Path(project_root).resolve()
    if not root.is_dir():
        raise CRSManagerError(f"Project root folder was not found: {project_root}")
    active_adapter = adapter or ArcPyAdapter()
    created_files = ensure_settings_files(str(root))
    out_root = str(Path(output_root).resolve()) if output_root else default_output_root(str(root))

    classes = raster_classification_path
    if not classes and os.path.isfile(default_classes_path(str(root))):
        classes = default_classes_path(str(root))

    source_crs = source_crs_path
    if not source_crs and os.path.isfile(str(root / "ccm_crs_source_crs.csv")):
        source_crs = str(root / "ccm_crs_source_crs.csv")

    exclude_file = exclusions_path
    if not exclude_file and os.path.isfile(str(root / "ccm_crs_exclude.csv")):
        exclude_file = str(root / "ccm_crs_exclude.csv")

    notes: List[str] = []
    dem, area = primary_dem, aoi
    if not dem or not area:
        active_adapter.message("Step 0: scanning the project to find the DEM and AOI...")
        records = active_adapter.discover(str(root), excluded_roots=[out_root])
        suggestion = suggest_inputs(records)
        dem = dem or suggestion.dem
        area = area or suggestion.aoi
        problems = [
            p
            for p in suggestion.problems
            if (not dem and "DEM" in p) or (not area and "AOI" in p)
        ]
        if problems:
            report = _write_candidates(root, suggestion)
            raise CRSManagerError(
                "Step 0 could not choose every input automatically:\n- "
                + "\n- ".join(problems)
                + f"\nCandidates are listed in {report}"
            )
        notes.extend(
            n
            for n in suggestion.notes
            if (not primary_dem and "DEM" in n) or (not aoi and "AOI" in n)
        )
    notes.append(f"Managed output root: {out_root}")
    if classes:
        notes.append(f"Raster classification file in use: {classes}")

    plan = create_plan(
        project_root=str(root),
        primary_dem=dem,
        aoi=area,
        target_mode=target_mode,
        custom_crs_input=custom_crs_input,
        output_root=out_root,
        adapter=active_adapter,
        raster_classification_path=classes,
        extra_warnings=notes,
        auto_classify=auto_classify,
        source_crs_path=source_crs,
        exclusions_path=exclude_file,
        created_by="step0",
        clip_enabled=clip_enabled,
        clip_buffer_meters=clip_buffer_meters,
    )
    json_path, markdown_path = write_plan_evidence(plan, default_plan_path(str(root)))
    template = raster_template_path(json_path)
    source_template = source_crs_template_path(json_path)
    return Step0Result(
        status="BLOCKED" if plan.blockers else "READY",
        plan_json=json_path,
        report_md=markdown_path,
        template_csv=template if os.path.isfile(template) else "",
        source_crs_template=source_template if os.path.isfile(source_template) else "",
        created_files=created_files,
        classes_csv=classes,
        dem=dem,
        aoi=area,
        output_root=out_root,
        plan_hash=plan.plan_hash,
        dataset_count=len(plan.datasets),
        blockers=list(plan.blockers),
        warnings=list(plan.warnings),
    )
