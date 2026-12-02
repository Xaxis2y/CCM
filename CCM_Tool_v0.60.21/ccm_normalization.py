# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
# -*- coding: utf-8 -*-
"""Safe CRS normalization for CCM Step 1.

All source data remains in 01_Input_Data.  This module creates deterministic
working copies under 04_Normalized_Data and returns the paths that later CCM
steps must consume.  It deliberately refuses to guess an unknown source CRS.
"""

from __future__ import annotations

import os
import re


VERSION = "0.60.21"


class NormalizationError(RuntimeError):
    """Raised when a source cannot be normalized safely."""


def _safe_name(value):
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "dataset"))
    return name.strip("_") or "dataset"


def _sr_info(arcpy_module, path):
    try:
        sr = arcpy_module.Describe(path).spatialReference
    except Exception as exc:
        raise NormalizationError(
            "Cannot read the source CRS for %s: %s" % (path, exc)) from exc
    name = str(getattr(sr, "name", "") or "Unknown")
    if not name or name.casefold() in {"unknown", "undefined"}:
        raise NormalizationError(
            "Source CRS is unknown for %s. Define the true source CRS first; "
            "CCM will not guess or silently assign one." % path)
    return sr


def _same_crs(left, right):
    left_code = getattr(left, "factoryCode", None)
    right_code = getattr(right, "factoryCode", None)
    try:
        if left_code and right_code:
            return int(left_code) == int(right_code)
    except (TypeError, ValueError):
        pass
    try:
        left_wkt = str(left.exportToString() or "").strip()
        right_wkt = str(right.exportToString() or "").strip()
        if left_wkt and right_wkt:
            return left_wkt == right_wkt
    except Exception:
        pass
    return str(getattr(left, "name", "")).casefold() == str(
        getattr(right, "name", "")).casefold()


def _delete_if_exists(arcpy_module, path):
    if arcpy_module.Exists(path):
        arcpy_module.management.Delete(path)


def _make_output_folder(root, role):
    folder = os.path.join(root, _safe_name(role))
    os.makedirs(folder, exist_ok=True)
    return folder


def normalize_vector(arcpy_module, source_path, target_sr, output_root, role,
                     output_name=None, log=None):
    """Project one vector source into the managed normalized-data folder."""
    source_sr = _sr_info(arcpy_module, source_path)
    if (os.path.basename(os.path.dirname(str(source_path))).casefold() == "harmonized.gdb"
            and _same_crs(source_sr, target_sr)):
        if log:
            log("[Step 1] Reusing %s in the target CRS: %s" % (role, source_path))
        return str(source_path)
    folder = _make_output_folder(output_root, role)
    stem = output_name or os.path.splitext(os.path.basename(str(source_path)))[0]
    stem = _safe_name(stem)
    output_path = os.path.join(folder, stem + ".shp")
    _delete_if_exists(arcpy_module, output_path)
    arcpy_module.management.Project(source_path, output_path, target_sr)
    result_sr = _sr_info(arcpy_module, output_path)
    if not _same_crs(result_sr, target_sr):
        raise NormalizationError(
            "Projected output CRS verification failed for %s. Expected %s; "
            "found %s." % (
                output_path, getattr(target_sr, "name", "target"),
                getattr(result_sr, "name", "unknown")))
    if log:
        log("[Step 1] Normalized %s: %s -> %s" % (
            role, getattr(source_sr, "name", "unknown"), output_path))
    return output_path


def normalize_vectors(arcpy_module, source_paths, target_sr, output_root, role,
                      log=None):
    """Project all vector sources and return a de-duplicated path list."""
    outputs = []
    seen = set()
    used_names = set()
    for source_path in source_paths or []:
        if not source_path:
            continue
        key = os.path.normcase(os.path.abspath(str(source_path)))
        if key in seen:
            continue
        seen.add(key)
        source_stem = _safe_name(
            os.path.splitext(os.path.basename(str(source_path)))[0])
        output_name = source_stem
        if output_name.casefold() in used_names:
            suffix = 2
            while "%s_%d" % (source_stem, suffix) in used_names:
                suffix += 1
            output_name = "%s_%d" % (source_stem, suffix)
        used_names.add(output_name.casefold())
        outputs.append(normalize_vector(
            arcpy_module, str(source_path), target_sr, output_root, role,
            output_name=output_name, log=log))
    return outputs


def normalize_raster(arcpy_module, source_path, target_sr, output_root, role,
                     resampling="BILINEAR", log=None):
    """Project one raster using an explicit safe resampling method."""
    source_sr = _sr_info(arcpy_module, source_path)
    if (os.path.basename(os.path.dirname(str(source_path))).casefold() == "harmonized.gdb"
            and _same_crs(source_sr, target_sr)):
        if log:
            log("[Step 1] Reusing %s in the target CRS: %s" % (role, source_path))
        return str(source_path)
    folder = _make_output_folder(output_root, role)
    stem = _safe_name(os.path.splitext(os.path.basename(str(source_path)))[0])
    output_path = os.path.join(folder, stem + ".tif")
    _delete_if_exists(arcpy_module, output_path)
    arcpy_module.management.ProjectRaster(
        source_path, output_path, target_sr, resampling)
    result_sr = _sr_info(arcpy_module, output_path)
    if not _same_crs(result_sr, target_sr):
        raise NormalizationError(
            "Projected raster CRS verification failed for %s. Expected %s; "
            "found %s." % (
                output_path, getattr(target_sr, "name", "target"),
                getattr(result_sr, "name", "unknown")))
    if log:
        log("[Step 1] Normalized %s (%s): %s -> %s" % (
            role, resampling, getattr(source_sr, "name", "unknown"),
            output_path))
    return output_path


def normalize_project_inputs(arcpy_module, config, extent_fc, dem_path,
                             contours_fc, soil_fc, veg_fc, slope_fc,
                             hydro_fcs, normalized_root, log=None):
    """Normalize every active Step 2 input and return updated config fields."""
    target_sr = _sr_info(arcpy_module, extent_fc)
    if str(getattr(target_sr, "type", "")).casefold() != "projected":
        raise NormalizationError(
            "Analysis Extent must use a projected CRS before normalization; "
            "found %s." % getattr(target_sr, "type", "unknown"))
    linear_unit = str(getattr(target_sr, "linearUnitName", "") or "").casefold()
    if "meter" not in linear_unit and "metre" not in linear_unit:
        raise NormalizationError(
            "Analysis Extent horizontal units must be metres; found %s."
            % (getattr(target_sr, "linearUnitName", "unknown"),))

    os.makedirs(normalized_root, exist_ok=True)
    updates = {
        "normalized_data_root": normalized_root,
        "normalization_target_crs_epsg": getattr(target_sr, "factoryCode", None),
        "normalization_target_crs_name": getattr(target_sr, "name", None),
    }

    if soil_fc:
        updates["soil_fc"] = normalize_vector(
            arcpy_module, soil_fc, target_sr, normalized_root, "Soil", log=log)
    if veg_fc:
        updates["veg_fc"] = normalize_vector(
            arcpy_module, veg_fc, target_sr, normalized_root, "Vegetation", log=log)
    if slope_fc:
        updates["slope_fc"] = normalize_vector(
            arcpy_module, slope_fc, target_sr, normalized_root, "Slope", log=log)
    if contours_fc:
        updates["contours_fc"] = normalize_vector(
            arcpy_module, contours_fc, target_sr, normalized_root, "Contours", log=log)
    if hydro_fcs:
        updates["hydro_fcs"] = normalize_vectors(
            arcpy_module, hydro_fcs, target_sr, normalized_root, "Hydro", log=log)
    if dem_path:
        updates["dem_path"] = normalize_raster(
            arcpy_module, dem_path, target_sr, normalized_root, "DEM",
            resampling="BILINEAR", log=log)

    return updates


# <<< END OF FILE >>>
