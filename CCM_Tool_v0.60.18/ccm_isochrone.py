# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""
ccm_isochrone.py
================
CCM Tool — Phase 2, Feature 6: Time-Distance Maps (Isochrones)
---------------------------------------------------------------
Generates isochrone polygons from a CCM speed-surface feature class.
An isochrone shows all locations reachable from a start point within a
given travel time (e.g. 30 min, 1 hr, 2 hr).

This is essential for mission timing and fuel planning because it
answers "How far can I get in 2 hours?" not just "Can I go there?"

Algorithm Overview
------------------
The isochrone is computed on the CCM speed surface using a
raster-based cost-distance approach:

  1. Convert the vector speed surface (speed_kmh field) to a raster
     COST surface (time_per_cell = cell_size_m / speed_ms).
  2. Run arcpy.sa.DistanceAccumulation() (Pro 3.5+) or CostDistance() (legacy) from the start point.
  3. Reclassify into time-bands (0–30min, 30–60min, 60–120min, etc.).
  4. Convert reclassified raster to polygon isochrone rings.
  5. Optionally smooth the polygons for display.

Requirements
------------
  - ArcGIS Pro Spatial Analyst extension (for DistanceAccumulation / CostDistance / raster ops)
  - OR fallback vector method using network traversal (slower, no extension)

The module detects licence availability and chooses automatically.

Usage
-----
    from ccm_isochrone import generate_isochrones

    generate_isochrones(
        speed_surface_fc = r"C:\\...\\speed_surface_LAV_moist",
        speed_field      = "SpeedKMH",
        start_point      = (45.42, -75.69),   # WGS84 lat, lon
        time_bands_min   = [30, 60, 120, 240],
        cell_size_m      = 50,
        output_fc        = r"C:\\...\\CCM_Output.gdb\\isochrones_LAV",
        scratch_gdb      = arcpy.env.scratchGDB,
    )
"""

VERSION = "0.60.18"  # v0.59.2 -- bumped by bump_version.py from v0.57. Review this line's comment.
# v0.54.6 — Reliability follow-up: a real ArcGIS Pro 3.7.1 re-run confirmed
#           the v0.54.5 mitigation (CalculateStatistics + single-threaded
#           retry against the SAVED raster path) fires correctly but does
#           NOT resolve ERROR 160333 — the retry hits the identical error.
#           Two further changes: (1) _reclassify_with_retry()'s primary
#           attempt now runs on the in-memory cost_dist Raster object
#           instead of re-reading it from disk immediately after saving
#           (a plausible geodatabase catalog-timing trigger), with the
#           v0.54.5 stats+single-thread retry kept as a second-line
#           fallback; (2) generate_isochrones() now falls back to the
#           already-proven vector method if the Spatial Analyst path fails
#           for any reason, so a real ArcGIS/licence issue no longer means
#           no isochrone output at all.
# v0.54.5 — Reliability fix: ERROR 160333 ("The table was not found") could
#           surface on Reclassify immediately after DistanceAccumulation, a
#           known but poorly-documented ArcGIS Pro raster issue (Esri KB
#           000027676; Esri Community thread on Pro 3.4.2 confirms no single
#           deterministic root cause is published). Two mitigations: (1)
#           cost_dist.save() now runs INSIDE the same EnvManager block as
#           DistanceAccumulation, since arcpy.sa rasters are evaluated lazily
#           and the previous scoping let the actual write happen under a
#           different parallel-processing setting than intended; (2) new
#           _reclassify_with_retry() rebuilds raster statistics and retries
#           once, single-threaded, if ERROR 160333 is hit.
# v0.46+ — Performance: DistanceAccumulation now runs inside
#           arcpy.EnvManager(parallelProcessingFactor="100%") to use all CPU
#           cores on large rasters (EnvManager auto-resets on exit).
# v0.46 — Bug fixes:
#          1. print() on ccm_coords import failure → arcpy.AddWarning().
#          2. Removed unused "SHAPE@XY" token from SearchCursor in
#             _snap_point_to_feature_class (only SHAPE@ is used).
#          3. VERSION bumped to align with full toolbox release.

import arcpy
import os
import sys
import math
from typing import List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_coords_mod = None
try:
    import ccm_coords as _coords_mod
except Exception as _e:
    arcpy.AddWarning(f"[CCM Isochrone] ccm_coords: {_e}")


# ---------------------------------------------------------------------------
# SECTION 1 — CONSTANTS & DEFAULTS
# ---------------------------------------------------------------------------

DEFAULT_TIME_BANDS_MIN = [30, 60, 120, 240]   # minutes
DEFAULT_CELL_SIZE_M    = 50                    # raster resolution
MIN_SPEED_KMH          = 0.1                   # avoid divide-by-zero
_NO_GO_LABEL           = "NO GO"               # speed = 0 / missing


# ---------------------------------------------------------------------------
# SECTION 2 — HELPER FUNCTIONS
# ---------------------------------------------------------------------------

def _check_spatial_analyst() -> bool:
    """Return True if the Spatial Analyst extension is available."""
    try:
        if arcpy.CheckExtension("Spatial") == "Available":
            arcpy.CheckOutExtension("Spatial")
            return True
        return False
    except Exception:
        return False


def _snap_point_to_feature_class(
    lat: float,
    lon: float,
    fc: str,
    snap_radius_m: float = 500,
) -> Tuple[float, float]:
    """
    Snap (lat, lon) to the nearest passable feature in fc.
    Returns snapped (x, y) in the FC's projected coordinate system.
    """
    sr_wgs84  = arcpy.SpatialReference(4326)
    pt_wgs84  = arcpy.PointGeometry(arcpy.Point(lon, lat), sr_wgs84)
    desc      = arcpy.Describe(fc)
    sr_proj   = desc.spatialReference
    pt_proj   = pt_wgs84.projectAs(sr_proj)

    closest_x, closest_y = pt_proj.centroid.X, pt_proj.centroid.Y
    closest_dist = math.inf

    with arcpy.da.SearchCursor(fc, ["SHAPE@"]) as cur:
        for row in cur:
            geom = row[0]
            if geom is None:
                continue
            dist = geom.distanceTo(pt_proj)
            if dist < closest_dist:
                closest_dist = dist
                cx, cy = geom.centroid.X, geom.centroid.Y
                closest_x, closest_y = cx, cy

    if closest_dist > snap_radius_m:
        arcpy.AddWarning(
            f"[CCM Isochrone] Nearest passable feature is {closest_dist:.0f}m away "
            f"from the start point — this may affect isochrone accuracy."
        )
    return closest_x, closest_y


def _speed_to_cost(speed_kmh: Optional[float], cell_size_m: float) -> float:
    """
    Convert speed (km/h) to travel cost (seconds per cell).

    Cost = cell_size_m / speed_m_per_s
         = cell_size_m / (speed_kmh * 1000 / 3600)

    No-go areas (speed = 0 or None) are assigned a very high cost
    (not NoData, so the cost surface stays contiguous).
    """
    if speed_kmh is None or speed_kmh <= 0:
        return 1e9   # effectively impassable
    speed_ms = max(speed_kmh, MIN_SPEED_KMH) * 1000.0 / 3600.0
    return cell_size_m / speed_ms


def _make_time_band_labels(time_bands_min: List[int]) -> List[str]:
    """Build human-readable labels for each time band."""
    labels = []
    prev = 0
    for t in sorted(time_bands_min):
        if t < 60:
            labels.append(f"{prev}–{t} min")
        else:
            h = t // 60
            m = t % 60
            if prev < 60:
                p_str = f"{prev} min"
            else:
                ph = prev // 60
                pm = prev % 60
                p_str = f"{ph}h{pm:02d}" if pm else f"{ph}h"
            t_str = f"{h}h{m:02d}" if m else f"{h}h"
            labels.append(f"{p_str}–{t_str}")
        prev = t
    labels.append(f"> {_format_time(sorted(time_bands_min)[-1])}")
    return labels


def _format_time(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min"
    h = minutes // 60
    m = minutes % 60
    return f"{h}h{m:02d}" if m else f"{h}h"


# ---------------------------------------------------------------------------
# SECTION 3 — SPATIAL ANALYST PATH (best quality)
# ---------------------------------------------------------------------------

def _arcpy_error_detail() -> str:
    """Full ArcGIS error text of the last failed tool (best effort)."""
    try:
        return " | ".join(
            line for line in arcpy.GetMessages(2).splitlines() if line.strip()
        )
    except Exception:
        return "(no further ArcGIS message available)"


def _raster_props(path: str) -> dict:
    """Read basic raster properties as strings; a property that cannot be
    read (for example MINIMUM on a raster with no statistics) is None."""
    props = {}
    for key in ("COLUMNCOUNT", "ROWCOUNT", "CELLSIZEX", "ALLNODATA",
                "MINIMUM", "MAXIMUM"):
        try:
            props[key] = str(
                arcpy.management.GetRasterProperties(path, key).getOutput(0)
            )
        except Exception:
            props[key] = None
    return props


def _log_raster_props(label: str, path: str) -> dict:
    """Log size / cell size / NoData / value range of a raster (diagnostics)."""
    props = _raster_props(path)
    arcpy.AddMessage(
        f"[CCM Isochrone] {label}: {props['COLUMNCOUNT']} x {props['ROWCOUNT']} "
        f"cells, cell size {props['CELLSIZEX']}, all-NoData={props['ALLNODATA']}, "
        f"min={props['MINIMUM']}, max={props['MAXIMUM']}."
    )
    return props


def _con_band_raster(
    cost_dist,
    band_limits_sec: List[float],
    out_path: str,
    as_float: bool = False,
):
    """
    Build the time-band raster with nested Con() instead of Reclassify and
    write it to ``out_path``.

    Band codes match the Reclassify remap: 1 .. n for cost <=
    band_limits_sec[i], n+1 for everything slower. NoData stays NoData.

    ``as_float`` (v0.60.15): write the codes as a FLOATING-POINT raster
    (1.0, 2.0, ...). On the affected ArcGIS Pro installs every attempt to save
    an INTEGER raster fails (ERROR 160333 from Reclassify, ERROR 010240 from
    Con() into a file geodatabase and into a GeoTIFF) while the floating-point
    cost-distance raster saves fine -- the integer path needs a value
    attribute table, a float raster does not. RasterToPolygon accepts the
    float raster and writes the whole-number codes to ``gridcode``.
    """
    import arcpy.sa as sa

    n = len(band_limits_sec)
    one = (lambda v: float(v)) if as_float else (lambda v: int(v))
    banded = sa.Con(cost_dist <= band_limits_sec[-1], one(n), one(n + 1))
    for i in range(n - 2, -1, -1):
        banded = sa.Con(cost_dist <= band_limits_sec[i], one(i + 1), banded)
    if as_float:
        banded = sa.Float(banded)
    if arcpy.Exists(out_path):
        arcpy.management.Delete(out_path)
    banded.save(out_path)
    return out_path


def _reclassify_with_retry(
    cost_dist,
    cost_dist_path: str,
    remap,
    reclass_path: str,
    band_limits_sec: Optional[List[float]] = None,
) -> str:
    """
    Produce the time-band raster and return the PATH to use.

    Order of attempts (v0.60.15):
      1. Reclassify on the in-memory cost-distance raster -> reclass_path.
      2. On ERROR 160333 only, nested Con() with FLOAT band codes saved next
         to reclass_path (no value table needed).
      3. Nested Con() with integer codes written as a GeoTIFF in the scratch
         folder.
      4. The older statistics-rebuild + single-threaded Reclassify retry.
    If every attempt fails the last exception is raised and the caller
    (generate_isochrones()) falls back to the vector method. Every failed
    attempt logs the full ArcGIS error text so the real cause is visible.

    Background: ERROR 160333 is a poorly-understood ArcGIS Pro raster error
    (Esri KB 000027676 documents only an unrelated pre-upgrade geodatabase
    cause); the v0.54.5/v0.54.6 mitigations never resolved it on a real
    Pro 3.7.1 run.
    """
    import arcpy.sa as sa
    try:
        reclass = sa.Reclassify(cost_dist, "Value", remap, "NODATA")
        reclass.save(reclass_path)
        return reclass_path
    except arcpy.ExecuteError as e:
        if "160333" not in str(e):
            raise
        arcpy.AddWarning(
            "[CCM Isochrone] Reclassify hit ERROR 160333 ('table was not "
            "found' - a known ArcGIS Pro raster issue). Detail: "
            + _arcpy_error_detail()
        )
        _log_raster_props("Cost-distance raster", cost_dist_path)

    if band_limits_sec:
        float_path = reclass_path + "_f"
        try:
            _con_band_raster(cost_dist, band_limits_sec, float_path, as_float=True)
            arcpy.AddMessage(
                "[CCM Isochrone] Time bands built with Con() as a floating-point raster."
            )
            return float_path
        except arcpy.ExecuteError as float_e:
            arcpy.AddWarning(
                f"[CCM Isochrone] Float Con() attempt failed: {float_e} | "
                + _arcpy_error_detail()
            )

        tif_dir = arcpy.env.scratchFolder or os.path.dirname(cost_dist_path)
        tif_path = os.path.join(tif_dir, "ccm_iso_bands.tif")
        try:
            _con_band_raster(cost_dist, band_limits_sec, tif_path)
            arcpy.AddMessage(
                "[CCM Isochrone] Con() time-band raster saved as GeoTIFF."
            )
            return tif_path
        except arcpy.ExecuteError as con_e:
            arcpy.AddWarning(
                f"[CCM Isochrone] Integer Con() GeoTIFF attempt failed: {con_e} | "
                + _arcpy_error_detail()
            )

    try:
        arcpy.management.CalculateStatistics(cost_dist_path)
    except Exception as stats_e:
        arcpy.AddWarning(
            f"[CCM Isochrone] CalculateStatistics retry step failed: {stats_e}"
        )
    with arcpy.EnvManager(parallelProcessingFactor="0"):
        reclass = sa.Reclassify(cost_dist_path, "Value", remap, "NODATA")
        reclass.save(reclass_path)
    arcpy.AddMessage("[CCM Isochrone] Reclassify fallback retry succeeded.")
    return reclass_path


def _generate_isochrones_sa(
    speed_surface_fc: str,
    speed_field:      str,
    start_xy:         Tuple[float, float],
    time_bands_min:   List[int],
    cell_size_m:      float,
    output_fc:        str,
    scratch_gdb:      str,
) -> str:
    """
    Generate isochrones using arcpy Spatial Analyst.

    Uses DistanceAccumulation (Pro 3.5+) when available — up to 50× faster
    than the legacy CostDistance tool on large rasters. Falls back to
    CostDistance on older Pro versions automatically.
    """
    import arcpy.sa as sa

    # DistanceAccumulation was introduced in Pro 3.5 and is dramatically faster.
    # Detect availability: if the function exists in arcpy.sa, use it.
    _use_dist_accum = hasattr(sa, "DistanceAccumulation")
    if _use_dist_accum:
        arcpy.AddMessage(
            "[CCM Isochrone] Using Spatial Analyst (DistanceAccumulation — Pro 3.5+)."
        )
    else:
        arcpy.AddMessage(
            "[CCM Isochrone] Using Spatial Analyst (CostDistance — legacy fallback)."
        )

    # ── Step 1: Convert speed surface to COST raster ─────────────────────
    arcpy.AddMessage("[CCM Isochrone] Converting speed surface to cost raster ...")

    cost_fc = os.path.join(scratch_gdb, "ccm_iso_cost_fc")
    if arcpy.Exists(cost_fc):
        arcpy.management.Delete(cost_fc)
    arcpy.management.CopyFeatures(speed_surface_fc, cost_fc)

    # Add a COST field
    arcpy.management.AddField(cost_fc, "ISO_COST", "DOUBLE")
    with arcpy.da.UpdateCursor(cost_fc, [speed_field, "ISO_COST"]) as cur:
        for row in cur:
            row[1] = _speed_to_cost(row[0], cell_size_m)
            cur.updateRow(row)

    cost_raster_path = os.path.join(scratch_gdb, "ccm_iso_cost_ras")
    arcpy.conversion.FeatureToRaster(
        cost_fc, "ISO_COST", cost_raster_path, cell_size_m
    )
    cost_raster = sa.Raster(cost_raster_path)

    # ── Step 2: Create source point raster ───────────────────────────────
    desc    = arcpy.Describe(speed_surface_fc)
    sr_proj = desc.spatialReference

    src_pt_fc = os.path.join(scratch_gdb, "ccm_iso_src")
    if arcpy.Exists(src_pt_fc):
        arcpy.management.Delete(src_pt_fc)
    arcpy.management.CreateFeatureclass(
        scratch_gdb, "ccm_iso_src", "POINT", spatial_reference=sr_proj
    )
    with arcpy.da.InsertCursor(src_pt_fc, ["SHAPE@XY"]) as cur:
        cur.insertRow([start_xy])

    # v0.60.16: build the source raster ON THE COST RASTER'S GRID. Previously
    # no analysis environment was set, so the one-cell source raster had its
    # own extent and grid origin; DistanceAccumulation then ran on the
    # intersection/misaligned grids (an empty or one-cell result) and every
    # later integer-raster save failed (ERRORs 160333 / 010240). The snap
    # raster, extent and cell size now come from the cost raster.
    grid_extent = cost_raster.extent
    src_raster_path = os.path.join(scratch_gdb, "ccm_iso_src_ras")
    with arcpy.EnvManager(
        snapRaster=cost_raster_path, extent=grid_extent, cellSize=cost_raster_path
    ):
        arcpy.conversion.FeatureToRaster(
            src_pt_fc, "OBJECTID", src_raster_path, cell_size_m
        )
    src_raster = sa.Raster(src_raster_path)
    _log_raster_props("Cost raster", cost_raster_path)
    _log_raster_props("Source raster", src_raster_path)

    # ── Step 3: Distance accumulation (Pro 3.5+) or legacy CostDistance ──────
    cost_dist_path = os.path.join(scratch_gdb, "ccm_iso_costdist")
    if _use_dist_accum:
        arcpy.AddMessage("[CCM Isochrone] Running DistanceAccumulation ...")
        # DistanceAccumulation replaces CostDistance in Pro 3.5+.
        # parallelProcessingFactor="100%" directs ArcGIS to use all available
        # CPU cores for raster traversal — up to 50× faster on large rasters.
        # EnvManager is a context manager; the environment resets automatically
        # on exit, so this does not bleed into any subsequent geoprocessing.
        # v0.54.5 fix: arcpy.sa rasters are evaluated LAZILY, so the actual
        # computation can be deferred until .save() forces materialisation.
        # .save() now stays INSIDE this block so the parallel-processing env
        # is still active when the raster is actually written — saving
        # outside it let the write happen under a different, inconsistent
        # setting, one known trigger for ERROR 160333 on the Reclassify below.
        with arcpy.EnvManager(
            parallelProcessingFactor="100%",
            extent=grid_extent, snapRaster=cost_raster_path,
            cellSize=cost_raster_path,
        ):
            cost_dist = sa.DistanceAccumulation(
                in_source_data          = src_raster,
                in_cost_raster          = cost_raster,
            )
            cost_dist.save(cost_dist_path)
    else:
        arcpy.AddMessage("[CCM Isochrone] Running CostDistance (legacy) ...")
        with arcpy.EnvManager(
            extent=grid_extent, snapRaster=cost_raster_path,
            cellSize=cost_raster_path,
        ):
            cost_dist = sa.CostDistance(src_raster, cost_raster)
            cost_dist.save(cost_dist_path)

    dist_props = _log_raster_props("Cost-distance raster", cost_dist_path)
    if str(dist_props.get("ALLNODATA")).strip().lower() in ("1", "true"):
        raise RuntimeError(
            "the cost-distance raster is entirely NoData -- the start point's "
            "cell has no value on the cost raster (check that the start point "
            "lies inside the speed surface)"
        )

    # ── Step 4: Reclassify into time bands (seconds) ──────────────────────
    arcpy.AddMessage("[CCM Isochrone] Reclassifying into time bands ...")
    sorted_bands = sorted(time_bands_min)
    # Build reclassify remap: 0 → band1_sec, band1_sec → band2_sec, etc.
    remap_ranges = []
    prev_sec = 0
    for i, t_min in enumerate(sorted_bands, start=1):
        t_sec = t_min * 60
        remap_ranges.append([prev_sec, t_sec, i])
        prev_sec = t_sec
    remap_ranges.append([prev_sec, 1e9, len(sorted_bands) + 1])

    remap = arcpy.sa.RemapRange(remap_ranges)
    reclass_path = os.path.join(scratch_gdb, "ccm_iso_reclass")
    # v0.54.6: primary attempt now runs on the in-memory cost_dist Raster
    # object rather than re-reading cost_dist_path from disk — see
    # _reclassify_with_retry()'s docstring for why. Only reclass_path (the
    # saved dataset) is used below, so the returned Raster object is
    # discarded.
    reclass_path = _reclassify_with_retry(
        cost_dist, cost_dist_path, remap, reclass_path,
        band_limits_sec=[t * 60 for t in sorted_bands],
    )

    # ── Step 5: Convert to polygon ────────────────────────────────────────
    arcpy.AddMessage("[CCM Isochrone] Converting to polygon isochrones ...")
    if arcpy.Exists(output_fc):
        arcpy.management.Delete(output_fc)

    arcpy.conversion.RasterToPolygon(
        reclass_path, output_fc, "NO_SIMPLIFY", "Value"
    )

    # ── Step 6: Add time-band label field ─────────────────────────────────
    arcpy.management.AddField(output_fc, "TIME_BAND",  "TEXT", field_length=40)
    arcpy.management.AddField(output_fc, "MAX_MIN",    "SHORT")
    arcpy.management.AddField(output_fc, "BAND_ORDER", "SHORT")

    labels = _make_time_band_labels(sorted_bands)
    band_map = {i + 1: (sorted_bands[i], labels[i]) for i in range(len(sorted_bands))}
    band_map[len(sorted_bands) + 1] = (9999, labels[-1])

    with arcpy.da.UpdateCursor(output_fc, ["gridcode", "TIME_BAND", "MAX_MIN", "BAND_ORDER"]) as cur:
        for row in cur:
            code = row[0]
            if code in band_map:
                t_min, label = band_map[code]
                row[1] = label
                row[2] = t_min
                row[3] = code
            else:
                row[1] = "Unknown"
                row[2] = -1
                row[3] = -1
            cur.updateRow(row)

    # Clean up scratch
    for tmp in [cost_fc, cost_raster_path, src_pt_fc, src_raster_path,
                cost_dist_path, reclass_path]:
        if arcpy.Exists(tmp):
            try:
                arcpy.management.Delete(tmp)
            except Exception:
                pass

    arcpy.AddMessage(f"[CCM Isochrone] Isochrones saved to: {output_fc}")
    return output_fc


# ---------------------------------------------------------------------------
# SECTION 4 — VECTOR FALLBACK PATH (no Spatial Analyst)
# ---------------------------------------------------------------------------

def _generate_isochrones_vector(
    speed_surface_fc: str,
    speed_field:      str,
    start_xy:         Tuple[float, float],
    time_bands_min:   List[int],
    output_fc:        str,
    scratch_gdb:      str,
) -> str:
    """
    Fallback isochrone method using vector polygon traversal.
    Works at all ArcGIS Pro licence levels (no Spatial Analyst needed).

    This method grows rings outward from the start point by iteratively
    selecting and dissolving adjacent polygons whose cumulative travel
    time falls within each band.

    Note: Less accurate than the raster method — polygon edges are used
    as travel boundaries.  Recommended cell_size fallback for raster is
    always preferred if SA is available.
    """
    arcpy.AddMessage(
        "[CCM Isochrone] Spatial Analyst not available. "
        "Using vector polygon traversal (fallback method)."
    )

    desc    = arcpy.Describe(speed_surface_fc)
    sr_proj = desc.spatialReference
    sorted_bands = sorted(time_bands_min)

    # ── Tag each polygon with travel time from start ──────────────────────
    # Strategy: BFS-style traversal.  Start from the polygon containing
    # the start point; measure time to adjacent polygons using their
    # centroid distances and average speeds.

    tagged_fc = os.path.join(scratch_gdb, "ccm_iso_tagged")
    if arcpy.Exists(tagged_fc):
        arcpy.management.Delete(tagged_fc)
    arcpy.management.CopyFeatures(speed_surface_fc, tagged_fc)
    arcpy.management.AddField(tagged_fc, "TRAVEL_MIN",  "DOUBLE")
    arcpy.management.AddField(tagged_fc, "ISO_VISITED", "SHORT")

    # Build dict: OID → (speed_kmh, centroid_xy, geometry)
    feat_data = {}
    with arcpy.da.SearchCursor(tagged_fc, ["OID@", speed_field, "SHAPE@XY", "SHAPE@"]) as cur:
        for oid, spd, cxy, geom in cur:
            feat_data[oid] = {
                "speed":    spd if (spd and spd > 0) else 0,
                "centroid": cxy,
                "geom":     geom,
            }

    # Find start OID
    start_pt = arcpy.PointGeometry(arcpy.Point(*start_xy), sr_proj)
    start_oid = None
    min_dist  = math.inf
    for oid, d in feat_data.items():
        g = d["geom"]
        if g is None:
            continue
        dist = g.distanceTo(start_pt)
        if dist < min_dist:
            min_dist  = dist
            start_oid = oid

    if start_oid is None:
        raise RuntimeError("[CCM Isochrone] Could not locate start point within speed surface.")
        return output_fc

    # BFS
    import heapq
    visited    = {}   # oid → min_travel_min
    heap       = [(0.0, start_oid)]
    visited[start_oid] = 0.0

    while heap:
        curr_time, curr_oid = heapq.heappop(heap)
        if curr_time > visited.get(curr_oid, math.inf):
            continue
        curr_data = feat_data[curr_oid]
        curr_geom = curr_data["geom"]
        if curr_geom is None:
            continue

        # Find touching neighbours
        for nb_oid, nb_data in feat_data.items():
            if nb_oid == curr_oid:
                continue
            nb_geom = nb_data["geom"]
            if nb_geom is None:
                continue
            if not curr_geom.touches(nb_geom) and not curr_geom.overlaps(nb_geom):
                continue

            nb_speed = nb_data["speed"]
            if nb_speed <= 0:
                continue

            # Time to traverse this neighbour polygon (centroid–centroid distance)
            dx = curr_data["centroid"][0] - nb_data["centroid"][0]
            dy = curr_data["centroid"][1] - nb_data["centroid"][1]
            dist_m    = math.hypot(dx, dy)
            speed_ms  = nb_speed * 1000.0 / 3600.0
            travel_s  = dist_m / speed_ms
            travel_min = curr_time + travel_s / 60.0

            if travel_min < visited.get(nb_oid, math.inf):
                visited[nb_oid] = travel_min
                heapq.heappush(heap, (travel_min, nb_oid))

    # Write travel times back
    with arcpy.da.UpdateCursor(tagged_fc, ["OID@", "TRAVEL_MIN"]) as cur:
        for row in cur:
            row[1] = visited.get(row[0], -1)
            cur.updateRow(row)

    # ── Dissolve into time bands ──────────────────────────────────────────
    if arcpy.Exists(output_fc):
        arcpy.management.Delete(output_fc)

    arcpy.management.AddField(tagged_fc, "TIME_BAND",  "TEXT", field_length=40)
    arcpy.management.AddField(tagged_fc, "BAND_ORDER", "SHORT")

    labels = _make_time_band_labels(sorted_bands)
    with arcpy.da.UpdateCursor(tagged_fc, ["TRAVEL_MIN", "TIME_BAND", "BAND_ORDER"]) as cur:
        for row in cur:
            t = row[0]
            if t < 0:
                row[1] = "Unreachable"
                row[2] = 99
            else:
                assigned = False
                for i, band_min in enumerate(sorted_bands):
                    if t <= band_min:
                        row[1] = labels[i]
                        row[2] = i + 1
                        assigned = True
                        break
                if not assigned:
                    row[1] = labels[-1]
                    row[2] = len(sorted_bands) + 1
            cur.updateRow(row)

    arcpy.management.Dissolve(
        tagged_fc, output_fc,
        dissolve_field=["TIME_BAND", "BAND_ORDER"],
        statistics_fields=[],
    )

    arcpy.management.AddField(output_fc, "MAX_MIN", "SHORT")
    with arcpy.da.UpdateCursor(output_fc, ["BAND_ORDER", "MAX_MIN"]) as cur:
        for row in cur:
            idx = row[0] - 1
            if 0 <= idx < len(sorted_bands):
                row[1] = sorted_bands[idx]
            else:
                row[1] = 9999
            cur.updateRow(row)

    if arcpy.Exists(tagged_fc):
        arcpy.management.Delete(tagged_fc)

    arcpy.AddMessage(f"[CCM Isochrone] Isochrones (vector method) saved to: {output_fc}")
    return output_fc


# ---------------------------------------------------------------------------
# SECTION 5 — MAIN PUBLIC FUNCTION
# ---------------------------------------------------------------------------

def generate_isochrones(
    speed_surface_fc: str,
    speed_field:      str,
    start_point:      Tuple[float, float],
    time_bands_min:   Optional[List[int]] = None,
    cell_size_m:      float = DEFAULT_CELL_SIZE_M,
    output_fc:        str   = "",
    scratch_gdb:      str   = "",
) -> str:
    """
    Generate isochrone time-band polygons from a CCM speed surface.

    Parameters
    ----------
    speed_surface_fc : str
        Path to the CCM output speed surface feature class.
    speed_field : str
        Name of the field containing vehicle speed (km/h).
    start_point : (lat, lon)
        WGS84 decimal degrees of the origin point.
    time_bands_min : list of int, optional
        Travel time cut-offs in minutes.  Default: [30, 60, 120, 240].
    cell_size_m : float, optional
        Raster cell size in metres (Spatial Analyst path only).  Default: 50.
    output_fc : str, optional
        Path for the output isochrone feature class.  Auto-generated if empty.
    scratch_gdb : str, optional
        Scratch workspace.  Uses arcpy.env.scratchGDB if empty.

    Returns
    -------
    str  — path to the output isochrone feature class.
    """
    if time_bands_min is None:
        time_bands_min = DEFAULT_TIME_BANDS_MIN

    if not scratch_gdb:
        # v0.60.10: ArcGIS Pro can expose scratchGDB as an ordinary
        # filesystem folder in headless propy.bat runs. Use the speed
        # surface's verified geodatabase for intermediates so AddField,
        # FeatureToRaster, and RasterToPolygon receive real geodatabase
        # datasets on every licence tier.
        scratch_gdb = os.path.dirname(speed_surface_fc)

    if not output_fc:
        gdb  = os.path.dirname(speed_surface_fc)
        base = os.path.basename(speed_surface_fc)
        output_fc = os.path.join(gdb, f"iso_{base}")

    arcpy.AddMessage(
        f"[CCM Isochrone] Generating isochrones from '{speed_surface_fc}'. "
        f"Time bands: {time_bands_min} min."
    )

    # ── Snap start point to nearest passable feature ──────────────────────
    arcpy.SetProgressorLabel("Isochrone: Locating start point …")
    start_xy = _snap_point_to_feature_class(
        start_point[0], start_point[1], speed_surface_fc
    )
    arcpy.AddMessage(
        f"[CCM Isochrone] Start point snapped to "
        f"({start_xy[0]:.1f}, {start_xy[1]:.1f}) in projected CRS."
    )

    # ── Choose method ─────────────────────────────────────────────────────
    arcpy.SetProgressorLabel("Isochrone: Computing travel cost …")
    if _check_spatial_analyst():
        try:
            return _generate_isochrones_sa(
                speed_surface_fc, speed_field, start_xy,
                time_bands_min, cell_size_m, output_fc, scratch_gdb,
            )
        except Exception as exc:
            # v0.54.6: the Spatial Analyst path (DistanceAccumulation +
            # Reclassify) can hit ERROR 160333 ("The table was not found")
            # — a real, Esri-acknowledged but non-deterministic ArcGIS Pro
            # raster issue with no published root cause and no known fix;
            # two independent mitigations inside _reclassify_with_retry()
            # already ran and both failed if this is reached. Rather than
            # return no isochrone output at all, fall back to the vector
            # method — licence-independent, already used automatically
            # when Spatial Analyst isn't available, and proven by its own
            # code path. It is less precise (time bands are bounded by
            # polygon edges, not raster cells) but real output beats none.
            arcpy.AddWarning(
                f"[CCM Isochrone] Spatial Analyst method failed ({exc}); "
                "falling back to the vector method so an isochrone is "
                "still produced. This result uses polygon boundaries "
                "rather than raster cells and may be less precise."
            )
            return _generate_isochrones_vector(
                speed_surface_fc, speed_field, start_xy,
                time_bands_min, output_fc, scratch_gdb,
            )
    else:
        return _generate_isochrones_vector(
            speed_surface_fc, speed_field, start_xy,
            time_bands_min, output_fc, scratch_gdb,
        )


# ---------------------------------------------------------------------------
# SECTION 6 — ARCGIS TOOLBOX TOOL WRAPPER
# ---------------------------------------------------------------------------

class CCMIsochroneTool:
    """ArcGIS Python Toolbox tool for CCM isochrone generation."""

    def __init__(self):
        self.label       = "4.  Show Travel Time Zones"
        self.description = (
            "Creates isochrone polygons showing how far a vehicle can travel "
            "from a start point within given time bands (e.g. 30 min, 1 hr, "
            "2 hr).  Run this after the main CCM tool."
        )
        self.canRunInBackground = False

    def getParameterInfo(self):
        p0 = arcpy.Parameter(
            displayName="CCM Speed Surface Feature Class",
            name="speed_surface_fc",
            datatype="DEFeatureClass",
            parameterType="Required",
            direction="Input",
        )
        p1 = arcpy.Parameter(
            displayName="Speed Field (km/h)",
            name="speed_field",
            datatype="Field",
            parameterType="Required",
            direction="Input",
        )
        p1.parameterDependencies = [p0.name]

        p2 = arcpy.Parameter(
            displayName=(
                "Start Point  — enter in any coordinate format\n"
                "(MGRS, Decimal Degrees, DMS, DDM, or UTM)"
            ),
            name="start_point",
            datatype="GPString",
            parameterType="Required",
            direction="Input",
        )

        p2b = arcpy.Parameter(
            displayName="↳ Coordinate Equivalents  (auto-computed — all formats)",
            name="start_point_display",
            datatype="GPString",
            parameterType="Optional",
            direction="Input",
        )

        p3 = arcpy.Parameter(
            displayName="Time Bands (minutes, semicolon-separated)",
            name="time_bands",
            datatype="GPString",
            parameterType="Required",
            direction="Input",
        )
        p3.value = "30;60;120;240"

        p4 = arcpy.Parameter(
            displayName="Raster Cell Size (m)",
            name="cell_size_m",
            datatype="GPDouble",
            parameterType="Optional",
            direction="Input",
        )
        p4.value = 50

        p5 = arcpy.Parameter(
            displayName="Output Isochrone Feature Class",
            name="output_fc",
            datatype="DEFeatureClass",
            parameterType="Required",
            direction="Output",
        )
        # p0=speed_fc, p1=speed_field, p2=start_point, p2b=start_display,
        # p3=time_bands, p4=cell_size, p5=output_fc
        return [p0, p1, p2, p2b, p3, p4, p5]

    def isLicensed(self):
        return True

    def updateParameters(self, parameters):
        # Populate coordinate display field
        if _coords_mod:
            raw = (parameters[2].valueAsText or "").strip()
            if raw:
                try:
                    lat, lon = _coords_mod.any_to_latlon(raw)
                    fmt = _coords_mod.detect_format(raw)
                    parameters[3].value = _coords_mod.format_coord_display(lat, lon, fmt)
                except Exception as e:
                    parameters[3].value = f"(Cannot convert: {e})"
            else:
                parameters[3].value = ""

    def updateMessages(self, parameters):
        # Validate coordinate input (any format)
        if _coords_mod:
            raw = (parameters[2].valueAsText or "").strip()
            if raw:
                fmt = _coords_mod.detect_format(raw)
                if fmt == "Unknown":
                    parameters[2].setErrorMessage(
                        f"Cannot recognise coordinate format: {raw!r}\n"
                        "Accepted: MGRS, DD, DMS, DDM, UTM"
                    )

        # Validate time bands (index shifted by 1 due to display field — now p4)
        tb_param = parameters[4]
        if tb_param.altered:
            raw = tb_param.valueAsText or ""
            try:
                bands = [int(x.strip()) for x in raw.split(";") if x.strip()]
                if not bands:
                    raise ValueError
            except ValueError:
                tb_param.setErrorMessage(
                    "Enter time bands as integers separated by semicolons, "
                    "e.g. 30;60;120;240"
                )

    def execute(self, parameters, messages):
        arcpy.SetLogMetadata(False)  # Prevent GDB history metadata accumulation (perf)
        # Indices: 0=speed_fc        # Indices: 0=speed_fc, 1=speed_field, 2=start_point, 3=start_display,
        #          4=time_bands, 5=cell_size, 6=output_fc
        speed_fc  = parameters[0].valueAsText
        speed_fld = parameters[1].valueAsText
        start_raw = parameters[2].valueAsText
        bands_raw = parameters[4].valueAsText or "30;60;120;240"
        cell_size = float(parameters[5].value or 50)
        output_fc = parameters[6].valueAsText

        if _coords_mod:
            lat, lon = _coords_mod.any_to_latlon(start_raw)
        else:
            parts = [p.strip() for p in start_raw.replace(",", " ").split() if p.strip()]
            lat, lon = float(parts[0]), float(parts[1])

        time_bands = [int(x.strip()) for x in bands_raw.split(";") if x.strip()]

        result_fc = generate_isochrones(
            speed_surface_fc = speed_fc,
            speed_field      = speed_fld,
            start_point      = (lat, lon),
            time_bands_min   = time_bands,
            cell_size_m      = cell_size,
            output_fc        = output_fc,
        )

        arcpy.AddMessage("=" * 62)
        arcpy.AddMessage("  ISOCHRONE COMPLETE")
        arcpy.AddMessage(f"  Output : {result_fc}")
        arcpy.AddMessage(f"  Bands  : {time_bands} min")
        arcpy.AddMessage("  >>> Open the layer in ArcGIS Pro to view travel time zones.")
        arcpy.AddMessage("=" * 62)

# <<< END OF FILE >>>
