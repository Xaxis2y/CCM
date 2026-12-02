# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""Data contracts for CCM CRS Manager v0.2.2."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SpatialReferenceInfo:
    """Serializable spatial-reference description."""

    name: str
    factory_code: int
    sr_type: str
    linear_unit_name: str
    angular_unit_name: str
    datum_name: str
    wkt: str
    fingerprint: str
    is_unknown: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SpatialReferenceInfo":
        return cls(**data)


@dataclass
class RasterGrid:
    """Raster grid properties needed for deterministic alignment checks."""

    cell_width: float
    cell_height: float
    x_min: float
    y_min: float
    x_max: float
    y_max: float
    width: int
    height: int
    band_count: int
    pixel_type: str
    no_data_value: Optional[str] = None
    # Evidence for automatic classification (filled only for rasters that must be resampled)
    table_type: str = ""
    sample_unique_count: Optional[int] = None
    sample_all_whole: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RasterGrid":
        return cls(**data)


@dataclass
class DatasetRecord:
    """One logical dataset discovered beneath the project root."""

    dataset_id: str
    source_path: str
    canonical_path: str
    dataset_name: str
    family: str
    data_type: str
    format_name: str
    spatial_reference: Optional[SpatialReferenceInfo]
    extent: Optional[Dict[str, float]]
    raster_grid: Optional[RasterGrid]
    feature_count: Optional[int]
    shape_type: str
    has_z: bool
    has_m: bool
    size_bytes: Optional[int]
    modified_utc: Optional[str]
    discovery_adapter: str
    signature: str
    required: bool = True
    disposition: str = "UNCLASSIFIED"
    operation: str = ""
    operation_reason: str = ""
    transformation: str = ""
    output_name: str = ""
    warnings: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    raster_semantic: str = ""
    resampling: str = ""
    classification_basis: str = ""
    source_crs_assumed: str = ""
    clip_to_aoi: bool = False

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DatasetRecord":
        copied = dict(data)
        if copied.get("spatial_reference") is not None:
            copied["spatial_reference"] = SpatialReferenceInfo.from_dict(
                copied["spatial_reference"]
            )
        if copied.get("raster_grid") is not None:
            copied["raster_grid"] = RasterGrid.from_dict(copied["raster_grid"])
        return cls(**copied)


@dataclass
class CRSPlan:
    """Approved-plan candidate produced by the read-only scan phase."""

    schema_version: str
    tool_version: str
    plan_id: str
    created_utc: str
    project_root: str
    output_root: str
    primary_dem: str
    aoi: str
    target_mode: str
    custom_crs_input: str
    target_crs: SpatialReferenceInfo
    target_reason: str
    datasets: List[DatasetRecord]
    blockers: List[str]
    warnings: List[str]
    approval_required: bool
    plan_hash: str = ""
    raster_classification_path: str = ""
    raster_classification_sha256: str = ""
    auto_classify: bool = True
    source_crs_path: str = ""
    source_crs_sha256: str = ""
    exclusions_path: str = ""
    exclusions_sha256: str = ""
    created_by: str = "manual"
    clip_enabled: bool = True
    clip_buffer_meters: float = 500.0

    def to_dict(self, include_hash: bool = True) -> Dict[str, Any]:
        data = asdict(self)
        if not include_hash:
            data.pop("plan_hash", None)
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CRSPlan":
        copied = dict(data)
        copied["target_crs"] = SpatialReferenceInfo.from_dict(copied["target_crs"])
        copied["datasets"] = [DatasetRecord.from_dict(item) for item in copied["datasets"]]
        return cls(**copied)


@dataclass
class ValidationRecord:
    """Validation result for one staged or promoted dataset."""

    dataset_id: str
    source_path: str
    output_path: str
    family: str
    operation: str
    source_crs_fingerprint: str
    expected_crs_fingerprint: str
    output_crs_fingerprint: str
    crs_match: bool
    grid_match: Optional[bool]
    feature_count_match: Optional[bool]
    passed: bool
    messages: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RunResult:
    """Serializable end-to-end execution result."""

    schema_version: str
    tool_version: str
    run_id: str
    status: str
    started_utc: str
    completed_utc: str
    plan_id: str
    plan_hash: str
    approver: str
    approval_reason: str
    run_root: str
    staged_geodatabase: str
    promoted_geodatabase: str
    validations: List[ValidationRecord]
    errors: List[str]
    warnings: List[str]
    discovered_count: int
    required_spatial_count: int
    promoted_spatial_count: int
    distinct_output_crs_fingerprints: List[str]
    staged_validated_count: int = 0
    quarantined_geodatabase: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

