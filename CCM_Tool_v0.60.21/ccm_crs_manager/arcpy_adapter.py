# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""ArcPy integration for CCM CRS Manager v0.2.2.

ArcPy is imported lazily so portable unit tests can run without ArcGIS Pro.
"""

from __future__ import annotations

import hashlib
import copy
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .core import (
    bounding_box,
    extent_corners,
    buffered_extent,
    FAMILY_NONSPATIAL,
    FAMILY_RASTER,
    FAMILY_SPECIAL,
    FAMILY_VECTOR,
    canonical_catalog_path,
    choose_resampling,
    crs_fingerprint,
    dataset_id,
    grid_aligned,
    is_projected_metre,
    is_tool_artifact,
    normalize_wkt,
    raster_contract_findings,
    safe_relative_to,
    sha256_text,
)
from .models import DatasetRecord, RasterGrid, SpatialReferenceInfo, ValidationRecord


SPECIAL_EXTENSIONS = {
    ".dwg",
    ".dxf",
    ".dgn",
    ".las",
    ".lasd",
    ".slpk",
    ".tin",
    ".nc",
    ".hdf",
    ".h5",
    ".grib",
    ".grb",
}

WORKSPACE_SUFFIXES = {".gdb", ".geodatabase"}


class ArcPyUnavailableError(RuntimeError):
    """Raised when the ArcGIS Pro Python runtime is not active."""


class ArcPyAdapter:
    """Thin, auditable wrapper around ArcGIS Pro geoprocessing operations."""

    def __init__(self, messenger: Optional[Any] = None) -> None:
        try:
            import arcpy  # type: ignore
        except ImportError as exc:
            raise ArcPyUnavailableError(
                "ArcPy is unavailable. Run this operation from a dedicated clone of "
                "the ArcGIS Pro Python environment."
            ) from exc
        self.arcpy = arcpy
        self.messenger = messenger

    def message(self, text: str) -> None:
        if self.messenger is not None:
            self.messenger(text)
        else:
            try:
                self.arcpy.AddMessage(text)
            except Exception:
                print(text)

    def warning(self, text: str) -> None:
        try:
            self.arcpy.AddWarning(text)
        except Exception:
            self.message(f"WARNING: {text}")

    def error(self, text: str) -> None:
        try:
            self.arcpy.AddError(text)
        except Exception:
            self.message(f"ERROR: {text}")

    @staticmethod
    def _safe_attr(value: Any, name: str, default: Any = "") -> Any:
        try:
            result = getattr(value, name)
            return default if result is None else result
        except Exception:
            return default

    def spatial_reference_info(self, sr: Any) -> SpatialReferenceInfo:
        if sr is None:
            return SpatialReferenceInfo(
                name="Unknown",
                factory_code=0,
                sr_type="Unknown",
                linear_unit_name="",
                angular_unit_name="",
                datum_name="",
                wkt="",
                fingerprint="",
                is_unknown=True,
            )

        name = str(self._safe_attr(sr, "name", "Unknown"))
        factory_code = int(self._safe_attr(sr, "factoryCode", 0) or 0)
        sr_type = str(self._safe_attr(sr, "type", "Unknown"))
        linear_unit_name = str(self._safe_attr(sr, "linearUnitName", ""))
        angular_unit_name = str(self._safe_attr(sr, "angularUnitName", ""))
        datum_name = str(self._safe_attr(sr, "datumName", ""))
        if not datum_name:
            gcs = self._safe_attr(sr, "GCS", None)
            datum_name = str(self._safe_attr(gcs, "datumName", "")) if gcs else ""
        try:
            wkt = normalize_wkt(sr.exportToString())
        except Exception:
            wkt = ""
        is_unknown = name.strip().casefold() in {"", "unknown"} or not wkt
        return SpatialReferenceInfo(
            name=name,
            factory_code=factory_code,
            sr_type=sr_type,
            linear_unit_name=linear_unit_name,
            angular_unit_name=angular_unit_name,
            datum_name=datum_name,
            wkt=wkt,
            fingerprint=crs_fingerprint(wkt),
            is_unknown=is_unknown,
        )

    def spatial_reference_from_info(self, info: SpatialReferenceInfo) -> Any:
        sr = self.arcpy.SpatialReference()
        sr.loadFromString(info.wkt)
        return sr

    def parse_custom_spatial_reference(self, value: str) -> Tuple[Any, SpatialReferenceInfo]:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("Custom EPSG/WKT is required in Custom mode.")
        epsg_text = cleaned
        if cleaned.upper().startswith("EPSG:"):
            epsg_text = cleaned.split(":", 1)[1].strip()
        if epsg_text.isdigit():
            sr = self.arcpy.SpatialReference(int(epsg_text))
        else:
            sr = self.arcpy.SpatialReference()
            sr.loadFromString(cleaned)
        info = self.spatial_reference_info(sr)
        if info.is_unknown:
            raise ValueError("The custom EPSG/WKT could not be resolved to a known CRS.")
        return sr, info

    def describe_spatial_reference(self, path: str) -> Tuple[Any, SpatialReferenceInfo]:
        description = self.arcpy.Describe(path)
        sr = self._safe_attr(description, "spatialReference", None)
        return sr, self.spatial_reference_info(sr)

    def raster_evidence(self, record: DatasetRecord) -> Dict[str, Any]:
        """Read-only evidence for automatic raster classification.

        Reads the attribute-table type and a small sample of cell values. Nothing is
        written, and no statistics are computed (that could create sidecar files).
        """

        evidence: Dict[str, Any] = {
            "table_type": "",
            "sample_unique_count": None,
            "sample_all_whole": None,
        }
        grid = record.raster_grid
        if grid is None:
            return evidence
        try:
            band = self.arcpy.Describe(os.path.join(record.source_path, "Band_1"))
            evidence["table_type"] = str(self._safe_attr(band, "tableType", "") or "")
        except Exception:
            pass
        try:
            import numpy as np

            block = 256
            columns, rows = max(int(grid.width), 1), max(int(grid.height), 1)
            block_columns, block_rows = min(block, columns), min(block, rows)
            column_starts = sorted({0, max(columns - block_columns, 0), max((columns - block_columns) // 2, 0)})
            row_starts = sorted({0, max(rows - block_rows, 0), max((rows - block_rows) // 2, 0)})
            samples = []
            for row_start in row_starts:
                for column_start in column_starts:
                    x = grid.x_min + column_start * abs(grid.cell_width)
                    y = grid.y_max - (row_start + block_rows) * abs(grid.cell_height)
                    array = self.arcpy.RasterToNumPyArray(
                        record.source_path, self.arcpy.Point(x, y), block_columns, block_rows
                    )
                    if getattr(array, "ndim", 2) == 3:
                        array = array[0]
                    if hasattr(array, "compressed"):
                        samples.append(np.asarray(array.compressed()).ravel())
                    else:
                        samples.append(np.asarray(array).ravel())
            values = np.concatenate(samples) if samples else np.array([])
            floating = values.dtype.kind == "f"
            if floating:
                values = values[np.isfinite(values)]
            nodata_text = grid.no_data_value
            if nodata_text not in (None, ""):
                try:
                    nodata = float(nodata_text)
                    if floating:
                        values = values[~np.isclose(values, nodata, rtol=1e-6, atol=0.0)]
                    else:
                        values = values[values != nodata]
                except ValueError:
                    pass
            if values.size:
                evidence["sample_unique_count"] = int(np.unique(values).size)
                evidence["sample_all_whole"] = (
                    bool(np.all(np.mod(values, 1) == 0)) if floating else True
                )
        except Exception:
            pass
        return evidence

    def _metadata_files(self, path: str) -> List[str]:
        """Files whose size/time make up a dataset's change signature.

        Shapefile/raster sidecars (.dbf, .prj, .aux.xml, ...) are included so an
        attribute-only edit is noticed. A dataset inside a file geodatabase uses
        every file of that geodatabase (coarse but conservative).
        """

        lowered = path.casefold()
        index = lowered.find(".gdb")
        if index != -1:
            workspace = path[: index + 4]
            if os.path.isdir(workspace):
                found: List[str] = []
                for dirpath, _dirnames, names in os.walk(workspace):
                    for name in names:
                        if not name.lower().endswith(".lock"):
                            found.append(os.path.join(dirpath, name))
                return found
        index = lowered.find(".gpkg")
        if index != -1 and os.path.isfile(path[: index + 5]):
            return [path[: index + 5]]
        target = Path(path)
        if target.is_file():
            stem = target.stem.casefold()
            found = [str(target)]
            for sibling in target.parent.iterdir():
                if (
                    sibling.is_file()
                    and sibling != target
                    and sibling.name.casefold().startswith(stem + ".")
                ):
                    found.append(str(sibling))
            return found
        return []

    def _file_metadata(self, path: str) -> Tuple[Optional[int], Optional[str]]:
        try:
            from datetime import datetime, timezone

            files = self._metadata_files(path)
            if not files:
                return None, None
            total = 0
            newest = 0.0
            for item in files:
                stat = os.stat(item)
                total += stat.st_size
                newest = max(newest, stat.st_mtime)
            modified = datetime.fromtimestamp(newest, timezone.utc).replace(microsecond=0)
            return total, modified.isoformat().replace("+00:00", "Z")
        except OSError:
            return None, None

    def _extent_dict(self, extent: Any) -> Optional[Dict[str, float]]:
        if extent is None:
            return None
        try:
            values = {
                "x_min": float(extent.XMin),
                "y_min": float(extent.YMin),
                "x_max": float(extent.XMax),
                "y_max": float(extent.YMax),
            }
            return values if all(math.isfinite(value) for value in values.values()) else None
        except Exception:
            return None

    def _format_name(self, path: str, data_type: str) -> str:
        lowered = path.casefold()
        if ".gdb\\" in lowered or ".gdb/" in lowered:
            return "File Geodatabase"
        if ".geodatabase\\" in lowered or ".geodatabase/" in lowered:
            return "Mobile Geodatabase"
        if ".gpkg\\" in lowered or ".gpkg/" in lowered:
            return "GeoPackage"
        suffix = Path(path).suffix.lower()
        if suffix in {".tif", ".tiff"}:
            return "TIFF/GeoTIFF"
        if suffix == ".img":
            return "ERDAS IMAGINE"
        if suffix == ".shp":
            return "Shapefile"
        return data_type or suffix.lstrip(".") or "ArcGIS Dataset"

    def _record_signature_payload(self, record: DatasetRecord) -> Dict[str, Any]:
        return {
            "canonical_path": record.canonical_path.casefold(),
            "family": record.family,
            "data_type": record.data_type,
            "size_bytes": record.size_bytes,
            "modified_utc": record.modified_utc,
            "spatial_reference": (
                record.spatial_reference.fingerprint
                if record.spatial_reference is not None
                else ""
            ),
            "extent": record.extent,
            "raster_grid": (
                record.raster_grid.to_dict() if record.raster_grid is not None else None
            ),
            "feature_count": record.feature_count,
            "shape_type": record.shape_type,
        }

    def _describe_record(self, path: str, family_hint: str = "") -> DatasetRecord:
        description = self.arcpy.Describe(path)
        data_type = str(self._safe_attr(description, "dataType", "Unknown"))
        dataset_name = str(self._safe_attr(description, "baseName", Path(path).stem))
        if ".gpkg" in path.casefold():
            layer_name = str(self._safe_attr(description, "name", ""))
            if layer_name:
                dataset_name = layer_name.split(".", 1)[-1]
        canonical = canonical_catalog_path(path)
        source_id = dataset_id(canonical)
        size_bytes, modified_utc = self._file_metadata(path)
        spatial_reference = self.spatial_reference_info(
            self._safe_attr(description, "spatialReference", None)
        )
        extent = self._extent_dict(self._safe_attr(description, "extent", None))
        family = family_hint
        if not family:
            data_type_key = data_type.casefold()
            if "raster" in data_type_key:
                family = FAMILY_RASTER
            elif "feature" in data_type_key or data_type_key in {
                "shapefile",
                "featureclass",
            }:
                family = FAMILY_VECTOR
            elif "table" in data_type_key or data_type_key in {
                "textfile",
                "dbasetable",
            }:
                family = FAMILY_NONSPATIAL
            else:
                family = FAMILY_SPECIAL

        raster_grid: Optional[RasterGrid] = None
        feature_count: Optional[int] = None
        shape_type = ""
        has_z = False
        has_m = False

        if family == FAMILY_RASTER:
            raster_grid = RasterGrid(
                cell_width=float(self._safe_attr(description, "meanCellWidth", 0.0) or 0.0),
                cell_height=float(
                    self._safe_attr(description, "meanCellHeight", 0.0) or 0.0
                ),
                x_min=float(extent["x_min"]) if extent else 0.0,
                y_min=float(extent["y_min"]) if extent else 0.0,
                x_max=float(extent["x_max"]) if extent else 0.0,
                y_max=float(extent["y_max"]) if extent else 0.0,
                width=int(self._safe_attr(description, "width", 0) or 0),
                height=int(self._safe_attr(description, "height", 0) or 0),
                band_count=int(self._safe_attr(description, "bandCount", 1) or 1),
                pixel_type=str(self._safe_attr(description, "pixelType", "")),
                no_data_value=str(self._safe_attr(description, "noDataValue", "")) or None,
            )
        elif family == FAMILY_VECTOR:
            try:
                feature_count = int(self.arcpy.management.GetCount(path)[0])
            except Exception:
                feature_count = None
            shape_type = str(self._safe_attr(description, "shapeType", ""))
            has_z = bool(self._safe_attr(description, "hasZ", False))
            has_m = bool(self._safe_attr(description, "hasM", False))

        record = DatasetRecord(
            dataset_id=source_id,
            source_path=path,
            canonical_path=canonical,
            dataset_name=dataset_name,
            family=family,
            data_type=data_type,
            format_name=self._format_name(path, data_type),
            spatial_reference=spatial_reference,
            extent=extent,
            raster_grid=raster_grid,
            feature_count=feature_count,
            shape_type=shape_type,
            has_z=has_z,
            has_m=has_m,
            size_bytes=size_bytes,
            modified_utc=modified_utc,
            discovery_adapter="ArcPy Describe",
            signature="",
        )
        record.signature = sha256_text(
            json.dumps(
                self._record_signature_payload(record),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        return record

    def _is_excluded(self, path: str, excluded_roots: Sequence[str]) -> bool:
        for excluded in excluded_roots:
            if excluded and safe_relative_to(path, excluded):
                return True
        return False

    def _workspace_roots(self, root: str, excluded_roots: Sequence[str]) -> List[str]:
        workspaces: List[str] = []
        for directory, dirnames, filenames in os.walk(root, followlinks=False):
            if self._is_excluded(directory, excluded_roots):
                dirnames[:] = []
                continue
            retained: List[str] = []
            for dirname in dirnames:
                candidate = os.path.join(directory, dirname)
                if self._is_excluded(candidate, excluded_roots):
                    continue
                if Path(dirname).suffix.lower() in WORKSPACE_SUFFIXES:
                    workspaces.append(candidate)
                else:
                    retained.append(dirname)
            dirnames[:] = retained
            for filename in filenames:
                if Path(filename).suffix.lower() == ".gpkg":
                    candidate = os.path.join(directory, filename)
                    if not self._is_excluded(candidate, excluded_roots):
                        workspaces.append(candidate)
        return sorted(set(workspaces), key=str.casefold)

    def _special_files(
        self, root: str, excluded_roots: Sequence[str]
    ) -> Iterable[str]:
        for directory, dirnames, filenames in os.walk(root, followlinks=False):
            if self._is_excluded(directory, excluded_roots):
                dirnames[:] = []
                continue
            retained: List[str] = []
            for dirname in dirnames:
                candidate = os.path.join(directory, dirname)
                if self._is_excluded(candidate, excluded_roots):
                    continue
                if Path(dirname).suffix.lower() in WORKSPACE_SUFFIXES:
                    continue
                retained.append(dirname)
            dirnames[:] = retained
            for filename in filenames:
                candidate = os.path.join(directory, filename)
                if Path(filename).suffix.lower() in SPECIAL_EXTENSIONS:
                    yield candidate

    def discover(
        self,
        root: str,
        excluded_roots: Optional[Sequence[str]] = None,
        explicit_paths: Optional[Sequence[str]] = None,
    ) -> List[DatasetRecord]:
        """Discover supported spatial data and explicit unsupported spatial files."""

        root_path = str(Path(root).resolve())
        if not Path(root_path).is_dir():
            raise ValueError(f"Project root is not a directory: {root}")
        excluded = [str(Path(item).resolve()) for item in (excluded_roots or []) if item]
        walk_roots = [root_path] + self._workspace_roots(root_path, excluded)
        records: Dict[str, DatasetRecord] = {}

        for walk_root in walk_roots:
            if self._is_excluded(walk_root, excluded):
                continue
            try:
                iterator = self.arcpy.da.Walk(walk_root, followlinks=False)
                for directory, dirnames, filenames in iterator:
                    if self._is_excluded(directory, excluded):
                        dirnames[:] = []
                        continue
                    dirnames[:] = [
                        name
                        for name in dirnames
                        if not self._is_excluded(os.path.join(directory, name), excluded)
                    ]
                    for filename in filenames:
                        path = os.path.join(directory, filename)
                        if is_tool_artifact(filename) or self._is_excluded(path, excluded):
                            continue
                        canonical = canonical_catalog_path(path)
                        key = canonical.casefold()
                        if key in records:
                            continue
                        try:
                            records[key] = self._describe_record(path)
                        except Exception as exc:
                            self.warning(f"Unable to describe discovered dataset {path}: {exc}")
            except Exception as exc:
                self.warning(f"Unable to enumerate ArcGIS workspace {walk_root}: {exc}")

        for path in self._special_files(root_path, excluded):
            canonical = canonical_catalog_path(path)
            key = canonical.casefold()
            if key in records:
                continue
            size_bytes, modified_utc = self._file_metadata(path)
            source_id = dataset_id(canonical)
            payload = {
                "canonical_path": canonical.casefold(),
                "size_bytes": size_bytes,
                "modified_utc": modified_utc,
                "family": FAMILY_SPECIAL,
            }
            records[key] = DatasetRecord(
                dataset_id=source_id,
                source_path=path,
                canonical_path=canonical,
                dataset_name=Path(path).stem,
                family=FAMILY_SPECIAL,
                data_type="SpecialSpatialDataset",
                format_name=Path(path).suffix.lstrip(".").upper(),
                spatial_reference=None,
                extent=None,
                raster_grid=None,
                feature_count=None,
                shape_type="",
                has_z=False,
                has_m=False,
                size_bytes=size_bytes,
                modified_utc=modified_utc,
                discovery_adapter="Filesystem special-dataset detector",
                signature=sha256_text(json.dumps(payload, sort_keys=True)),
            )

        for explicit in explicit_paths or []:
            canonical = canonical_catalog_path(explicit)
            key = canonical.casefold()
            if key not in records:
                records[key] = self._describe_record(explicit)

        return sorted(records.values(), key=lambda item: item.canonical_path.casefold())

    def auto_target(
        self, dem_record: DatasetRecord, aoi_record: DatasetRecord
    ) -> Tuple[Any, SpatialReferenceInfo, str, List[str]]:
        warnings: List[str] = []
        if is_projected_metre(dem_record.spatial_reference):
            sr, info = self.describe_spatial_reference(dem_record.source_path)
            reason = (
                "The valid projected metre-based DEM CRS is retained as the presumptive "
                "target. The AOI remains the location and coverage co-reference."
            )
            if (
                aoi_record.spatial_reference
                and not aoi_record.spatial_reference.is_unknown
                and aoi_record.spatial_reference.fingerprint != info.fingerprint
            ):
                warnings.append(
                    "AOI and DEM CRS differ. Approval must confirm retention of the DEM CRS "
                    "and the selected AOI datum transformation."
                )
            return sr, info, reason, warnings

        if is_projected_metre(aoi_record.spatial_reference):
            sr, info = self.describe_spatial_reference(aoi_record.source_path)
            reason = (
                "The DEM does not provide a suitable projected metre-based CRS; the valid "
                "AOI CRS is proposed for review. The DEM will be projected first to create "
                "the authoritative target grid."
            )
            warnings.append(
                "The proposed AOI CRS changes the DEM CRS and therefore requires explicit approval."
            )
            return sr, info, reason, warnings

        if (
            aoi_record.spatial_reference is None
            or aoi_record.spatial_reference.is_unknown
            or aoi_record.extent is None
        ):
            raise ValueError(
                "Auto-detection cannot continue because neither the DEM nor AOI has a "
                "suitable known projected metre-based CRS. Supply a reviewed Custom EPSG/WKT."
            )

        aoi_sr, _ = self.describe_spatial_reference(aoi_record.source_path)
        combined_geometry = None
        with self.arcpy.da.SearchCursor(aoi_record.source_path, ["SHAPE@"]) as cursor:
            for row in cursor:
                geometry = row[0]
                if geometry is None or geometry.isEmpty:
                    continue
                combined_geometry = (
                    geometry
                    if combined_geometry is None
                    else combined_geometry.union(geometry)
                )
        if combined_geometry is None:
            raise ValueError("AOI contains no usable polygon geometry.")
        point_on_surface = combined_geometry.labelPoint
        center = self.arcpy.PointGeometry(point_on_surface, aoi_sr).projectAs(
            self.arcpy.SpatialReference(4326)
        )
        longitude = float(center.firstPoint.X)
        latitude = float(center.firstPoint.Y)
        zone = min(60, max(1, int((longitude + 180.0) // 6.0) + 1))
        epsg = (32600 if latitude >= 0 else 32700) + zone
        sr = self.arcpy.SpatialReference(epsg)
        info = self.spatial_reference_info(sr)
        reason = (
            f"The AOI point-on-location indicates UTM zone {zone}; EPSG:{epsg} is proposed "
            "only as a review candidate because neither reference supplied a suitable projected CRS."
        )
        warnings.append(
            "AOI-derived UTM is a candidate, not an automatic authority decision. Confirm datum, "
            "area of use, cross-zone coverage, and organizational CRS policy before approval."
        )
        return sr, info, reason, warnings

    def _area_of_interest(self, extent: Any, extent_sr: Any, source_sr: Any) -> Any:
        """Project the project extent into the source CRS for area-of-use filtering."""

        if not extent or extent_sr is None:
            return None
        try:
            box_sr = self.spatial_reference_from_info(extent_sr)
            box = self.arcpy.Extent(
                extent["x_min"], extent["y_min"], extent["x_max"], extent["y_max"]
            )
            box.spatialReference = box_sr
        except Exception:
            return None
        names: List[str] = []
        try:
            names = [str(t) for t in (self.arcpy.ListTransformations(box_sr, source_sr) or [])[:1]]
        except Exception:
            names = []
        for name in names + [""]:
            try:
                return box.projectAs(source_sr, name) if name else box.projectAs(source_sr)
            except Exception:
                continue
        return None

    def _candidate_spread(
        self,
        extent: Any,
        extent_sr: Any,
        source_sr: Any,
        target_sr: Any,
        candidates: Sequence[str],
    ) -> Optional[float]:
        """Largest position difference between candidates at the project centre."""

        try:
            box_sr = self.spatial_reference_from_info(extent_sr)
            centre = self.arcpy.PointGeometry(
                self.arcpy.Point(
                    (extent["x_min"] + extent["x_max"]) / 2.0,
                    (extent["y_min"] + extent["y_max"]) / 2.0,
                ),
                box_sr,
            )
            back = list(self.arcpy.ListTransformations(box_sr, source_sr) or [])
            origin = centre.projectAs(source_sr, back[0]) if back else centre.projectAs(source_sr)
            first = None
            widest = 0.0
            for name in list(candidates)[:8]:
                moved = origin.projectAs(target_sr, str(name)).firstPoint
                if first is None:
                    first = moved
                widest = max(widest, math.hypot(moved.X - first.X, moved.Y - first.Y))
            return widest
        except Exception:
            return None

    def select_transformation(
        self,
        source_info: SpatialReferenceInfo,
        target_info: SpatialReferenceInfo,
        extent: Any = None,
        extent_sr: Any = None,
    ) -> Tuple[str, List[str]]:
        if source_info.fingerprint == target_info.fingerprint:
            return "", []
        if source_info.datum_name and (
            source_info.datum_name.casefold() == target_info.datum_name.casefold()
        ):
            return "", []
        source_sr = self.spatial_reference_from_info(source_info)
        target_sr = self.spatial_reference_from_info(target_info)
        transformations: List[Any] = []
        area = self._area_of_interest(extent, extent_sr, source_sr)
        if area is not None:
            try:
                transformations = list(
                    self.arcpy.ListTransformations(source_sr, target_sr, area) or []
                )
            except Exception:
                transformations = []
        area_filtered = bool(transformations)
        if not transformations:
            transformations = list(self.arcpy.ListTransformations(source_sr, target_sr) or [])
        if not transformations:
            return "", [
                "No ArcGIS geographic transformation is available for datum change "
                f"{source_info.datum_name or source_info.name} -> "
                f"{target_info.datum_name or target_info.name}."
            ]
        selected = str(transformations[0])
        warnings: List[str] = []
        if len(transformations) > 1:
            text = (
                "Multiple geographic transformations are available. "
                + ("Area-filtered ArcGIS-ranked" if area_filtered else "Unfiltered ArcGIS-ranked")
                + f" first choice was selected for review: {selected}. Alternatives: "
                + ", ".join(str(item) for item in transformations[1:6])
            )
            spread = self._candidate_spread(
                extent, extent_sr, source_sr, target_sr, [str(t) for t in transformations]
            )
            if spread is not None:
                text += f" Candidate positions differ by up to {spread:.2f} m at the project centre."
            warnings.append(text)
        return selected, warnings

    def create_file_geodatabase(self, path: str) -> str:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise FileExistsError(f"Geodatabase already exists: {destination}")
        result = self.arcpy.management.CreateFileGDB(
            str(destination.parent), destination.name
        )
        return str(result[0])

    def _target_grid_properties(self, raster_path: str) -> RasterGrid:
        record = self._describe_record(raster_path, FAMILY_RASTER)
        if record.raster_grid is None:
            raise RuntimeError(f"Raster grid properties are unavailable: {raster_path}")
        return record.raster_grid

    def _clip_extent_in_crs(
        self,
        aoi_path: str,
        buffer_meters: float,
        source_info: Optional[SpatialReferenceInfo],
    ) -> Optional[Dict[str, float]]:
        """The AOI extent, buffered, expressed in ``source_info``'s CRS.

        Returns None when the extent cannot be determined (so the caller falls
        back to processing the dataset unclipped rather than guessing).
        """

        try:
            aoi_description = self.arcpy.Describe(aoi_path)
            aoi_extent = aoi_description.extent
            aoi_sr = aoi_description.spatialReference
            if not is_projected_metre(self.spatial_reference_info(aoi_sr)):
                raise ValueError("AOI must use a projected metre-based CRS for buffered clipping")
            target_box = bounding_box(
                [(aoi_extent.XMin, aoi_extent.YMin), (aoi_extent.XMax, aoi_extent.YMax)]
            )
            target_box = buffered_extent(target_box, buffer_meters)
            if source_info is None or source_info.is_unknown:
                raise ValueError("Source CRS is unknown")
            source_sr = self.spatial_reference_from_info(source_info)
            if source_sr.factoryCode and aoi_sr.factoryCode and source_sr.factoryCode == aoi_sr.factoryCode:
                return target_box
            transformations = self.arcpy.ListTransformations(aoi_sr, source_sr) or []
            transformation = transformations[0] if transformations else ""
            corners = extent_corners(target_box)
            projected: List[Tuple[float, float]] = []
            for x, y in corners:
                point = self.arcpy.PointGeometry(self.arcpy.Point(x, y), aoi_sr)
                moved = point.projectAs(source_sr, transformation) if transformation else point.projectAs(source_sr)
                projected.append((moved.firstPoint.X, moved.firstPoint.Y))
            return bounding_box(projected)
        except Exception:
            raise ValueError("Cannot safely calculate AOI clip extent; use a projected metre-based AOI or disable clipping")

    def _clip_raster_to_extent(
        self, source_path: str, extent: Dict[str, float], intermediate_path: str
    ) -> str:
        """Clip a raster to ``extent`` (in the raster's own CRS); return the usable path.

        If clipping fails for any reason, the original source path is returned so
        processing still proceeds on the unclipped data rather than failing the run.
        """

        rectangle = "{x_min} {y_min} {x_max} {y_max}".format(**extent)
        try:
            self.arcpy.management.Clip(
                source_path,
                rectangle,
                intermediate_path,
                "#",
                "",
                "NONE",
                "NO_MAINTAIN_EXTENT",
            )
            return intermediate_path
        except Exception as exc:
            raise RuntimeError(f"AOI clip failed for {source_path}: {exc}") from exc

    def _clip_vector_to_extent(
        self, source_path: str, extent: Dict[str, float], source_sr: Any, intermediate_path: str
    ) -> str:
        """Clip a feature class to ``extent`` (in the dataset's own CRS); return the usable path."""

        memory_fc = "memory\\ccm_clip_extent"
        try:
            if self.arcpy.Exists(memory_fc):
                self.arcpy.management.Delete(memory_fc)
            corners = extent_corners(extent)[::2]  # four true corners are enough for a rectangle
            ring = self.arcpy.Array([self.arcpy.Point(x, y) for x, y in corners] + [self.arcpy.Point(*corners[0])])
            polygon = self.arcpy.Polygon(ring, source_sr)
            self.arcpy.management.CopyFeatures([polygon], memory_fc)
            self.arcpy.analysis.Clip(source_path, memory_fc, intermediate_path)
            return intermediate_path
        except Exception as exc:
            self.warning(
                f"AOI clip failed for {source_path} ({exc}); processing the full source instead."
            )
            return source_path
        finally:
            try:
                if self.arcpy.Exists(memory_fc):
                    self.arcpy.management.Delete(memory_fc)
            except Exception:
                pass

    def _process_with_assumed_crs(self, record, output_path, process, args, kwargs):
        """Define an operator-supplied CRS on a staging copy, never the source."""
        if not record.source_crs_assumed:
            return process(record, output_path, *args, **kwargs)
        if record.spatial_reference is None:
            raise ValueError("Operator-supplied CRS has no spatial reference definition")
        temporary = self.arcpy.CreateUniqueName("ccm_assumed_crs", os.path.dirname(output_path))
        try:
            if record.family == FAMILY_RASTER:
                self.arcpy.management.CopyRaster(record.source_path, temporary)
            else:
                self.arcpy.management.CopyFeatures(record.source_path, temporary)
            self.arcpy.management.DefineProjection(
                temporary, self.spatial_reference_from_info(record.spatial_reference)
            )
            prepared = copy.copy(record)
            prepared.source_path = temporary
            prepared.source_crs_assumed = ""
            return process(prepared, output_path, *args, **kwargs)
        finally:
            if self.arcpy.Exists(temporary):
                self.arcpy.management.Delete(temporary)

    def process_raster(self, record, output_path, target_info, target_dem_path="", clip_aoi_path="", clip_buffer_meters=0.0):
        return self._process_with_assumed_crs(record, output_path, self._process_raster_prepared,
            (target_info, target_dem_path), {"clip_aoi_path": clip_aoi_path, "clip_buffer_meters": clip_buffer_meters})

    def process_vector(self, record, output_path, target_info, clip_aoi_path="", clip_buffer_meters=0.0):
        return self._process_with_assumed_crs(record, output_path, self._process_vector_prepared,
            (target_info,), {"clip_aoi_path": clip_aoi_path, "clip_buffer_meters": clip_buffer_meters})

    def _process_raster_prepared(
        self,
        record: DatasetRecord,
        output_path: str,
        target_info: SpatialReferenceInfo,
        target_dem_path: str = "",
        clip_aoi_path: str = "",
        clip_buffer_meters: float = 0.0,
    ) -> None:
        target_sr = self.spatial_reference_from_info(target_info)
        source_path = record.source_path
        if clip_aoi_path:
            extent = self._clip_extent_in_crs(clip_aoi_path, clip_buffer_meters, record.spatial_reference)
            if extent is not None:
                source_path = self._clip_raster_to_extent(
                    record.source_path, extent, output_path + "_srcclip"
                )
        try:
            if record.operation == "COPY_RASTER":
                self.arcpy.management.CopyRaster(source_path, output_path)
                return
            if record.operation != "PROJECT_RASTER":
                raise ValueError(f"Unsupported raster operation: {record.operation}")

            resampling = choose_resampling(record)
            transformation = record.transformation or ""
            input_sr = (
                self.spatial_reference_from_info(record.spatial_reference)
                if record.source_crs_assumed and record.spatial_reference is not None
                else ""
            )
            if target_dem_path:
                target_grid = self._target_grid_properties(target_dem_path)
                registration_point = f"{target_grid.x_min} {target_grid.y_min}"
                with self.arcpy.EnvManager(
                    overwriteOutput=False,
                    outputCoordinateSystem=target_sr,
                    snapRaster=target_dem_path,
                    cellSize=target_dem_path,
                ):
                    self.arcpy.management.ProjectRaster(
                        source_path,
                        output_path,
                        target_sr,
                        resampling,
                        abs(target_grid.cell_width),
                        transformation,
                        registration_point,
                        input_sr,
                    )
            else:
                with self.arcpy.EnvManager(
                    overwriteOutput=False,
                    outputCoordinateSystem=target_sr,
                ):
                    self.arcpy.management.ProjectRaster(
                        source_path,
                        output_path,
                        target_sr,
                        resampling,
                        "",
                        transformation,
                        "",
                        input_sr,
                    )

        finally:
            if source_path != record.source_path and self.arcpy.Exists(source_path):
                self.arcpy.management.Delete(source_path)

    def _process_vector_prepared(
        self,
        record: DatasetRecord,
        output_path: str,
        target_info: SpatialReferenceInfo,
        clip_aoi_path: str = "",
        clip_buffer_meters: float = 0.0,
    ) -> None:
        target_sr = self.spatial_reference_from_info(target_info)
        source_path = record.source_path
        if clip_aoi_path:
            extent = self._clip_extent_in_crs(clip_aoi_path, clip_buffer_meters, record.spatial_reference)
            if extent is not None:
                source_sr = (
                    self.spatial_reference_from_info(record.spatial_reference)
                    if record.spatial_reference is not None
                    else self.arcpy.Describe(record.source_path).spatialReference
                )
                source_path = self._clip_vector_to_extent(
                    record.source_path, extent, source_sr, output_path + "_srcclip"
                )
        if record.operation == "COPY_FEATURES":
            self.arcpy.management.CopyFeatures(source_path, output_path)
            return
        if record.operation != "PROJECT":
            raise ValueError(f"Unsupported vector operation: {record.operation}")
        input_sr = (
            self.spatial_reference_from_info(record.spatial_reference)
            if record.source_crs_assumed and record.spatial_reference is not None
            else ""
        )
        self.arcpy.management.Project(
            source_path,
            output_path,
            target_sr,
            record.transformation or "",
            input_sr,
        )

    def _raster_all_nodata(self, path: str, band_count: int) -> Tuple[List[str], List[str]]:
        """Return (all-NoData band labels, problems that prevented a check)."""

        empty: List[str] = []
        problems: List[str] = []
        labels = [""]
        if band_count > 1:
            labels = [f"Band_{index}" for index in range(1, band_count + 1)]
        for label in labels:
            try:
                if label:
                    result = self.arcpy.management.GetRasterProperties(
                        path, "ALLNODATA", label
                    )
                else:
                    result = self.arcpy.management.GetRasterProperties(path, "ALLNODATA")
                if str(result.getOutput(0)).strip().casefold() in {"1", "true"}:
                    empty.append(label or "Band_1")
            except Exception as exc:  # reported as a warning, never silently skipped
                problems.append(f"{label or 'raster'}: {exc}")
        return empty, problems

    def validate_output(
        self,
        source: DatasetRecord,
        output_path: str,
        target_info: SpatialReferenceInfo,
        target_dem_path: str,
    ) -> ValidationRecord:
        output = self._describe_record(output_path, source.family)
        output_fingerprint = (
            output.spatial_reference.fingerprint
            if output.spatial_reference is not None
            else ""
        )
        crs_match = output_fingerprint == target_info.fingerprint
        messages: List[str] = []
        warnings: List[str] = []
        if not crs_match:
            messages.append(
                "Output CRS fingerprint does not match the approved target CRS fingerprint."
            )

        grid_match: Optional[bool] = None
        feature_count_match: Optional[bool] = None
        contract_ok = True
        if source.family == FAMILY_RASTER:
            reference = self._describe_record(target_dem_path, FAMILY_RASTER)
            grid_match = grid_aligned(output.raster_grid, reference.raster_grid)
            if not grid_match:
                messages.append("Output raster does not match the authoritative DEM grid.")
            failures, contract_warnings = raster_contract_findings(
                source.raster_grid, output.raster_grid, source.raster_semantic
            )
            messages.extend(failures)
            warnings.extend(contract_warnings)
            band_count = output.raster_grid.band_count if output.raster_grid else 1
            empty_bands, problems = self._raster_all_nodata(output_path, band_count)
            if empty_bands:
                failures.append("Output raster is entirely NoData.")
                messages.append(
                    "Output raster is entirely NoData in: " + ", ".join(empty_bands) + "."
                )
            for problem in problems:
                warnings.append(f"All-NoData check could not be completed ({problem}).")
            contract_ok = not failures
        elif source.family == FAMILY_VECTOR:
            feature_count_match = (
                source.feature_count is not None
                and output.feature_count is not None
                and source.feature_count == output.feature_count
            )
            if not feature_count_match:
                messages.append(
                    "Output feature count does not equal the source feature count."
                )

        passed = (
            crs_match
            and grid_match is not False
            and feature_count_match is not False
            and contract_ok
        )
        return ValidationRecord(
            dataset_id=source.dataset_id,
            source_path=source.source_path,
            output_path=output_path,
            family=source.family,
            operation=source.operation,
            source_crs_fingerprint=(
                source.spatial_reference.fingerprint
                if source.spatial_reference is not None
                else ""
            ),
            expected_crs_fingerprint=target_info.fingerprint,
            output_crs_fingerprint=output_fingerprint,
            crs_match=crs_match,
            grid_match=grid_match,
            feature_count_match=feature_count_match,
            passed=passed,
            messages=messages,
            warnings=warnings,
        )

    def copy_workspace(self, source: str, destination: str) -> None:
        if Path(destination).exists():
            raise FileExistsError(f"Promotion destination already exists: {destination}")
        self.arcpy.management.Copy(source, destination, "Workspace")

    def geoprocessing_messages(self) -> str:
        try:
            return str(self.arcpy.GetMessages())
        except Exception:
            return ""

