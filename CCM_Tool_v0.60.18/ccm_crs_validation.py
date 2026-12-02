# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
# -*- coding: utf-8 -*-
"""
ccm_crs_validation.py
CCM Step 1 and Step 2 CRS validation gate.

VERSION = "0.60.18"

This module validates the spatial inputs that CCM Step 2 actually consumes:
the Analysis Extent, pre-processed soil, pre-processed vegetation, slope
regions, and every hydrology feature class.  Step 1 calls it after saving its
outputs so the analyst receives a clear report.  Step 2 calls it again and
blocks the mobility run when an active layer has an incompatible CRS, a
non-metre horizontal unit, or no AOI overlap.

The original source datasets are deliberately not modified.  A geographic DEM
can be projected temporarily by Step 1 while deriving slope regions; therefore
the gate validates the resulting slope feature class rather than treating the
untouched source DEM as a Step 2 input.
"""

from __future__ import annotations

import datetime as _datetime
import json
import os

VERSION = "0.60.18"


_METRE_NAMES = {
    "meter", "meters", "metre", "metres", "m", "international meter",
    "international metres", "international metre",
}

_LAYER_KEYS = (
    ("soil_fc", "Pre-processed Soil"),
    ("veg_fc", "Pre-processed Vegetation"),
    ("slope_fc", "Slope Regions"),
)


def _normalise_text(value):
    """Return a comparison-safe string without raising on ArcPy objects."""
    return str(value or "").strip().casefold()


def _is_metre_unit(unit_name):
    """True only for recognised metre spellings used by ArcGIS CRS objects."""
    normalised = _normalise_text(unit_name)
    return normalised in _METRE_NAMES or "metre" in normalised or "meter" in normalised


def _sr_identifier(sr):
    """Return an auditable CRS description for messages and JSON reports."""
    code = getattr(sr, "factoryCode", None)
    try:
        code = int(code) if code else None
    except (TypeError, ValueError):
        code = None
    return {
        "name": str(getattr(sr, "name", "Unknown") or "Unknown"),
        "type": str(getattr(sr, "type", "Unknown") or "Unknown"),
        "epsg": code,
        "linear_unit": str(getattr(sr, "linearUnitName", "") or ""),
    }


def _same_crs(reference_sr, candidate_sr):
    """Compare CRS objects without accepting similarly named but different CRS."""
    reference = _sr_identifier(reference_sr)
    candidate = _sr_identifier(candidate_sr)
    if reference["epsg"] and candidate["epsg"]:
        return reference["epsg"] == candidate["epsg"]
    try:
        reference_wkt = str(reference_sr.exportToString() or "").strip()
        candidate_wkt = str(candidate_sr.exportToString() or "").strip()
        if reference_wkt and candidate_wkt:
            return reference_wkt == candidate_wkt
    except Exception:
        pass
    return _normalise_text(reference["name"]) == _normalise_text(candidate["name"])


def _safe_describe(arcpy_module, path):
    """Describe a registered layer, returning an error string instead of raising."""
    try:
        return arcpy_module.Describe(path), None
    except Exception as exc:
        return None, str(exc)


def _extent_overlaps(a, b):
    """Fast envelope overlap test for two extents already in the same CRS."""
    try:
        return not (
            a.XMax < b.XMin or a.XMin > b.XMax or
            a.YMax < b.YMin or a.YMin > b.YMax
        )
    except Exception:
        return None


def _has_aoi_intersection(arcpy_module, layer_path, extent_fc, layer_desc, extent_desc):
    """Return (intersects, diagnostic). Use a geometry selection when possible."""
    envelope_result = _extent_overlaps(layer_desc.extent, extent_desc.extent)
    if envelope_result is False:
        return False, "layer envelope does not overlap the Analysis Extent"

    layer_name = "ccm_crs_validation_layer"
    try:
        if arcpy_module.Exists(layer_name):
            arcpy_module.management.Delete(layer_name)
        arcpy_module.management.MakeFeatureLayer(layer_path, layer_name)
        arcpy_module.management.SelectLayerByLocation(
            layer_name, "INTERSECT", extent_fc, selection_type="NEW_SELECTION")
        count = int(arcpy_module.management.GetCount(layer_name)[0])
        arcpy_module.management.Delete(layer_name)
        if count <= 0:
            return False, "no feature intersects the Analysis Extent"
        return True, "%d intersecting feature(s)" % count
    except Exception as exc:
        if envelope_result is True:
            return True, "envelope overlap confirmed; geometry check unavailable (%s)" % exc
        return None, "overlap could not be verified (%s)" % exc


def _vertical_unit_note(dem_desc):
    """Inspect exposed vertical-unit metadata without guessing raster value units."""
    sr = getattr(dem_desc, "spatialReference", None)
    for owner in (dem_desc, sr):
        if owner is None:
            continue
        for attribute in ("verticalUnitName", "zUnitName", "ZUnitName"):
            value = getattr(owner, attribute, None)
            if value:
                return str(value), True
    return None, False


def _record(result, severity, layer, message, path=None, details=None):
    """Append one machine-readable validation finding."""
    result["findings"].append({
        "severity": severity,
        "layer": layer,
        "message": message,
        "path": str(path) if path else None,
        "details": details or {},
    })
    if severity == "ERROR":
        result["errors"].append("%s: %s" % (layer, message))
    elif severity == "WARNING":
        result["warnings"].append("%s: %s" % (layer, message))


def validate_step2_inputs(config, arcpy_module):
    """Validate active Step 2 spatial inputs and return a structured result.

    The caller supplies ArcPy explicitly so this module stays importable by
    non-ArcPy tests.  A missing optional layer is reported as a warning because
    Step 2 already supports omitted soil, vegetation, slope, or hydrology.
    """
    result = {
        "status": "PASS",
        "checked_at_utc": _datetime.datetime.now(_datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "reference_crs": None,
        "errors": [],
        "warnings": [],
        "findings": [],
    }
    extent_fc = config.get("extent_fc")
    if not extent_fc:
        _record(result, "ERROR", "Analysis Extent", "no Analysis Extent is registered in ccm_project.json")
        result["status"] = "BLOCKED"
        return result
    if not arcpy_module.Exists(extent_fc):
        _record(result, "ERROR", "Analysis Extent", "registered dataset does not exist", extent_fc)
        result["status"] = "BLOCKED"
        return result

    extent_desc, describe_error = _safe_describe(arcpy_module, extent_fc)
    if describe_error:
        _record(result, "ERROR", "Analysis Extent", "could not read spatial reference: %s" % describe_error, extent_fc)
        result["status"] = "BLOCKED"
        return result
    extent_sr = getattr(extent_desc, "spatialReference", None)
    extent_info = _sr_identifier(extent_sr)
    result["reference_crs"] = extent_info

    if extent_info["type"] != "Projected":
        _record(result, "ERROR", "Analysis Extent", "must use a projected CRS; found %s" % extent_info["type"], extent_fc, extent_info)
    if not _is_metre_unit(extent_info["linear_unit"]):
        _record(result, "ERROR", "Analysis Extent", "horizontal unit must be metres; found %s" % (extent_info["linear_unit"] or "unknown"), extent_fc, extent_info)

    active_layers = list(_LAYER_KEYS)
    for hydro_path in config.get("hydro_fcs") or []:
        active_layers.append((str(hydro_path), "Hydrology"))

    for config_key, label in active_layers:
        path = config.get(config_key) if config_key in dict(_LAYER_KEYS) else config_key
        if not path:
            _record(result, "WARNING", label, "not supplied; Step 2 will use its documented fallback")
            continue
        if not arcpy_module.Exists(path):
            _record(result, "WARNING", label, "registered dataset does not exist and will not be used", path)
            continue
        layer_desc, describe_error = _safe_describe(arcpy_module, path)
        if describe_error:
            _record(result, "ERROR", label, "could not read spatial reference: %s" % describe_error, path)
            continue
        layer_sr = getattr(layer_desc, "spatialReference", None)
        layer_info = _sr_identifier(layer_sr)
        if layer_info["type"] != "Projected":
            _record(result, "ERROR", label, "must use the projected Analysis Extent CRS; found %s" % layer_info["type"], path, layer_info)
            continue
        if not _is_metre_unit(layer_info["linear_unit"]):
            _record(result, "ERROR", label, "horizontal unit must be metres; found %s" % (layer_info["linear_unit"] or "unknown"), path, layer_info)
        if not _same_crs(extent_sr, layer_sr):
            _record(result, "ERROR", label, "CRS differs from Analysis Extent", path, {
                "layer_crs": layer_info,
                "analysis_extent_crs": extent_info,
            })
            continue
        intersects, overlap_note = _has_aoi_intersection(
            arcpy_module, path, extent_fc, layer_desc, extent_desc)
        if intersects is False:
            _record(result, "ERROR", label, overlap_note, path)
        elif intersects is None:
            _record(result, "WARNING", label, overlap_note, path)

    dem_path = config.get("dem_path")
    if dem_path and arcpy_module.Exists(dem_path):
        dem_desc, describe_error = _safe_describe(arcpy_module, dem_path)
        if describe_error:
            _record(result, "WARNING", "DEM", "vertical-unit metadata could not be read: %s" % describe_error, dem_path)
        else:
            vertical_unit, is_known = _vertical_unit_note(dem_desc)
            if is_known and not _is_metre_unit(vertical_unit):
                _record(result, "ERROR", "DEM", "vertical elevation unit must be metres; found %s" % vertical_unit, dem_path)
            elif is_known:
                _record(result, "INFO", "DEM", "vertical elevation unit is %s" % vertical_unit, dem_path)
            else:
                _record(result, "WARNING", "DEM", "vertical elevation unit is not exposed by dataset metadata; CCM requires metre-valued elevations", dem_path)

    if result["errors"]:
        result["status"] = "BLOCKED"
    elif result["warnings"]:
        result["status"] = "PASS_WITH_WARNINGS"
    return result


def write_validation_report(result, scan_index_dir):
    """Write an auditable JSON report and return its path, or None on failure."""
    if not scan_index_dir:
        return None
    try:
        os.makedirs(scan_index_dir, exist_ok=True)
        report_path = os.path.join(scan_index_dir, "ccm_crs_validation.json")
        with open(report_path, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(result, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        return report_path
    except Exception:
        return None


def emit_messages(result, message_sink):
    """Emit a compact ArcGIS-friendly summary using an ArcPy-like message sink."""
    status = result.get("status", "UNKNOWN")
    message_sink.AddMessage("[CRS Validation] Status: %s" % status)
    reference = result.get("reference_crs") or {}
    if reference:
        suffix = " EPSG:%s" % reference["epsg"] if reference.get("epsg") else ""
        message_sink.AddMessage(
            "[CRS Validation] Analysis Extent: %s%s; horizontal unit: %s" % (
                reference.get("name", "Unknown"), suffix,
                reference.get("linear_unit") or "unknown"))
    for error in result.get("errors", []):
        message_sink.AddError("[CRS Validation] " + error)
    for warning in result.get("warnings", []):
        message_sink.AddWarning("[CRS Validation] " + warning)


# <<< END OF FILE >>>
