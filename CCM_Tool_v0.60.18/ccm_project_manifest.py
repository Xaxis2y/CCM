# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
# -*- coding: utf-8 -*-
"""
CCM v0.60.12 canonical project layout and path-resolution service.

The project root is the only folder an operator should select.  This module
owns the relationship between that root and the managed folders used by every
CCM step:

    <root>/
        ccm_project.json
        01_Input_Data/          operator-owned source data
        02_Scan_Index/          scan and validation reports
        03_Project.gdb/         CCM project geodatabase
        04_Normalized_Data/     safe, CRS-normalized working copies

The public config keeps legacy absolute path fields for compatibility with
ArcGIS Pro tools, but also records relative_paths.  When a project is copied
or moved, missing absolute paths are repaired from their managed-folder
relative location instead of silently pointing at the old machine path.
"""

from __future__ import annotations

import datetime
import json
import os
import tempfile


VERSION = "0.60.18"
LAYOUT_VERSION = 2
CONFIG_FILENAME = "ccm_project.json"
INPUT_DIRNAME = "01_Input_Data"
SCAN_DIRNAME = "02_Scan_Index"
GDB_NAME = "03_Project.gdb"
NORMALIZED_DIRNAME = "04_Normalized_Data"
LEGACY_NORMALIZED_NAMES = ("04_Reprojected_EPSG2959",)

PATH_KEYS = (
    "extent_fc", "dem_path", "slope_fc", "contours_fc", "soil_fc",
    "veg_fc", "hydro_fcs", "vehicle_csv", "geomorphon_ras", "mobility_map_fc",
    "last_run_output", "data_catalog_json", "data_quality_scores",
    "data_fitness_scores", "data_confidence_scores", "data_readiness_scores",
    "data_recommendations", "data_recommendations_report",
)

REPORT_BASENAMES = {
    "data_catalog_json": "ccm_data_catalog.json",
    "data_quality_scores": "ccm_quality_scores.json",
    "data_fitness_scores": "ccm_fitness_scores.json",
    "data_confidence_scores": "ccm_confidence_scores.json",
    "data_readiness_scores": "ccm_readiness_scores.json",
    "data_recommendations": "ccm_recommendations.json",
    "data_recommendations_report": "CCM_Recommendations_Report.html",
}


def _absolute(path):
    return os.path.abspath(os.path.expanduser(os.fspath(path)))


def canonical_project_root(path):
    """Return the actual project root for a selected root or managed folder."""
    root = _absolute(path)
    if os.path.isfile(root):
        root = os.path.dirname(root)
    base = os.path.basename(os.path.normpath(root)).casefold()
    if base in {INPUT_DIRNAME.casefold(), NORMALIZED_DIRNAME.casefold(),
                *(name.casefold() for name in LEGACY_NORMALIZED_NAMES)}:
        parent = os.path.dirname(root)
        if os.path.isfile(os.path.join(parent, CONFIG_FILENAME)):
            return parent
    return root


def layout_paths(project_root):
    """Return absolute paths for the canonical managed project layout."""
    root = canonical_project_root(project_root)
    return {
        "project_root": root,
        "data_root": os.path.join(root, INPUT_DIRNAME),
        "scan_index_dir": os.path.join(root, SCAN_DIRNAME),
        "project_gdb": os.path.join(root, GDB_NAME),
        "normalized_data_root": os.path.join(root, NORMALIZED_DIRNAME),
        "config_path": os.path.join(root, CONFIG_FILENAME),
    }


def ensure_layout(project_root, create_gdb=False, arcpy_module=None):
    """Create safe folder components without creating a fake geodatabase."""
    paths = layout_paths(project_root)
    os.makedirs(paths["project_root"], exist_ok=True)
    os.makedirs(paths["data_root"], exist_ok=True)
    os.makedirs(paths["scan_index_dir"], exist_ok=True)
    os.makedirs(paths["normalized_data_root"], exist_ok=True)

    if create_gdb and not os.path.isdir(paths["project_gdb"]):
        if arcpy_module is None:
            raise RuntimeError(
                "ArcPy is required to create the project geodatabase; "
                "never create a plain Windows folder named 03_Project.gdb."
            )
        arcpy_module.management.CreateFileGDB(
            paths["project_root"], GDB_NAME)
    return paths


def _parts(path):
    value = os.path.normpath(str(path)).replace("/", "\\")
    drive, tail = os.path.splitdrive(value)
    return drive, [part for part in tail.split("\\") if part]


def _managed_relative_path(root, value):
    """Recover a root-relative suffix from an old absolute project path."""
    if not value:
        return None
    _, parts = _parts(value)
    lower = [part.casefold() for part in parts]
    markers = [
        NORMALIZED_DIRNAME.casefold(),
        *[name.casefold() for name in LEGACY_NORMALIZED_NAMES],
        INPUT_DIRNAME.casefold(),
        SCAN_DIRNAME.casefold(),
        GDB_NAME.casefold(),
    ]
    for marker in markers:
        if marker in lower:
            index = lower.index(marker)
            suffix = parts[index:]
            if suffix[0].casefold() in {name.casefold() for name in LEGACY_NORMALIZED_NAMES}:
                suffix[0] = NORMALIZED_DIRNAME
            return os.path.join(root, *suffix)
    return None


def resolve_path(project_root, value, key=None):
    """Resolve a config path and repair a moved project when possible."""
    if not value:
        return value, False
    root = canonical_project_root(project_root)
    raw = os.fspath(value)
    if not os.path.isabs(raw):
        candidate = os.path.abspath(os.path.join(root, raw))
        if os.path.exists(candidate):
            return candidate, candidate != raw
        return raw, False

    absolute = _absolute(raw)
    repaired = _managed_relative_path(root, absolute)
    if repaired and os.path.exists(repaired):
        if os.path.normcase(repaired) != os.path.normcase(absolute):
            return repaired, True
        return repaired, False
    if os.path.exists(absolute):
        return raw, False

    basename = REPORT_BASENAMES.get(key)
    if basename:
        candidate = os.path.join(root, SCAN_DIRNAME, basename)
        if os.path.isfile(candidate):
            return candidate, True

    return raw, False


def _under_root(root, value):
    if not value or not isinstance(value, str):
        return None
    try:
        relative = os.path.relpath(value, root)
    except (TypeError, ValueError):
        return None
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return None
    return relative.replace(os.sep, "/")


def _normalise_config(project_root, config):
    """Return resolved config plus changed path names."""
    root = canonical_project_root(project_root)
    paths = layout_paths(root)
    result = dict(config or {})
    changed = []

    for key in PATH_KEYS:
        value = result.get(key)
        if isinstance(value, list):
            resolved = []
            list_changed = False
            for item in value:
                item_path, item_changed = resolve_path(root, item, key)
                resolved.append(item_path)
                list_changed = list_changed or item_changed
            if list_changed:
                changed.append(key)
            result[key] = resolved
        elif value:
            resolved, item_changed = resolve_path(root, value, key)
            result[key] = resolved
            if item_changed:
                changed.append(key)

    # These four locations are never allowed to drift from the chosen root.
    for key in ("project_root", "project_folder"):
        if result.get(key) != root:
            result[key] = root
            changed.append(key)

    for key in ("data_root", "scan_index_dir", "normalized_data_root"):
        expected = paths[key]
        if result.get(key) != expected:
            result[key] = expected
            changed.append(key)

    if result.get("project_gdb"):
        expected_gdb = paths["project_gdb"]
        if result.get("project_gdb") != expected_gdb and (
                os.path.basename(str(result["project_gdb"])).casefold()
                == GDB_NAME.casefold()):
            result["project_gdb"] = expected_gdb
            changed.append("project_gdb")

    relative_paths = {}
    for key in PATH_KEYS + ("project_root", "project_folder", "data_root",
                            "scan_index_dir", "project_gdb",
                            "normalized_data_root"):
        value = result.get(key)
        if isinstance(value, list):
            relative_paths[key] = [
                _under_root(root, item) or item for item in value]
        elif value:
            relative_paths[key] = _under_root(root, value) or value

    if result.get("relative_paths") != relative_paths:
        result["relative_paths"] = relative_paths
        changed.append("relative_paths")

    if result.get("layout_version") != LAYOUT_VERSION:
        result["layout_version"] = LAYOUT_VERSION
        changed.append("layout_version")
    if result.get("path_contract_version") != 2:
        result["path_contract_version"] = 2
        changed.append("path_contract_version")

    result["path_trace"] = {
        "project_root": root,
        "input_root": paths["data_root"],
        "scan_index": paths["scan_index_dir"],
        "project_gdb": paths["project_gdb"],
        "normalized_data_root": paths["normalized_data_root"],
    }
    return result, sorted(set(changed))


def _atomic_write(path, payload):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".ccm_project_", suffix=".json", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def prepare_for_save(project_root, config):
    """Prepare a config for canonical save and return (config, paths)."""
    root = canonical_project_root(project_root)
    paths = ensure_layout(root)
    normalised, _ = _normalise_config(root, config)
    normalised["project_root"] = root
    normalised["project_folder"] = root
    normalised["data_root"] = paths["data_root"]
    normalised["scan_index_dir"] = paths["scan_index_dir"]
    if normalised.get("project_gdb") is None and config.get("project_gdb") is not None:
        normalised["project_gdb"] = paths["project_gdb"]
    normalised["last_path_repair"] = {
        "at_utc": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "changed": [],
    }
    normalised, changed = _normalise_config(root, normalised)
    normalised["last_path_repair"]["changed"] = changed
    return normalised, paths


def load_and_repair(project_root, config):
    """Resolve config paths and persist repairs when the file needs them."""
    root = canonical_project_root(project_root)
    normalised, changed = _normalise_config(root, config)
    if changed:
        normalised["last_path_repair"] = {
            "at_utc": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
            "changed": changed,
        }
        path = os.path.join(root, CONFIG_FILENAME)
        try:
            _atomic_write(path, normalised)
        except OSError:
            pass
    return normalised


def write_manifest(project_root, config):
    """Write a canonical manifest and return its path."""
    root = canonical_project_root(project_root)
    normalised, _ = _normalise_config(root, config)
    path = os.path.join(root, CONFIG_FILENAME)
    _atomic_write(path, normalised)
    return path


def source_trace(config):
    """Return an operator-facing path trace for logs and ArcGIS messages."""
    trace = config.get("path_trace") or {}
    return {
        "project_root": trace.get("project_root") or config.get("project_root"),
        "input_root": trace.get("input_root") or config.get("data_root"),
        "scan_index": trace.get("scan_index") or config.get("scan_index_dir"),
        "project_gdb": trace.get("project_gdb") or config.get("project_gdb"),
        "normalized_data_root": trace.get("normalized_data_root") or config.get("normalized_data_root"),
        "analysis_extent": config.get("extent_fc"),
        "project_crs": config.get("project_crs_epsg") or config.get("project_crs_name"),
        "soil": config.get("soil_fc"),
        "vegetation": config.get("veg_fc"),
        "slope": config.get("slope_fc"),
        "hydrology": config.get("hydro_fcs") or [],
    }


def format_source_trace(config):
    """Format source_trace() as stable, readable lines."""
    trace = source_trace(config)
    lines = [
        "[CCM Path Trace] Project Root: %s" % (trace.get("project_root") or "<unset>"),
        "[CCM Path Trace] Input Root: %s" % (trace.get("input_root") or "<unset>"),
        "[CCM Path Trace] Scan Index: %s" % (trace.get("scan_index") or "<unset>"),
        "[CCM Path Trace] Project GDB: %s" % (trace.get("project_gdb") or "<unset>"),
        "[CCM Path Trace] Normalized Data: %s" % (trace.get("normalized_data_root") or "<unset>"),
        "[CCM Path Trace] Analysis Extent: %s" % (trace.get("analysis_extent") or "<unset>"),
        "[CCM Path Trace] Project CRS: %s" % (trace.get("project_crs") or "<unset>"),
        "[CCM Path Trace] Vegetation: %s" % (trace.get("vegetation") or "<unset>"),
        "[CCM Path Trace] Slope: %s" % (trace.get("slope") or "<unset>"),
        "[CCM Path Trace] Hydrology: %d layer(s)" % len(trace.get("hydrology") or []),
    ]
    return lines


# <<< END OF FILE >>>
