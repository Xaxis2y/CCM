# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""Pure-Python rules for CCM CRS Manager v0.2.2.

This module intentionally has no ArcPy dependency so its safety rules can be
tested in a normal dedicated Conda environment.

v0.1.1 changes in this module:
  * ``crs_fingerprint`` hashes a canonical semantic CRS key (projection,
    parameters, datum, spheroid, prime meridian, units) instead of raw WKT text.
  * Raster resampling is never guessed from a file name. The operator supplies
    an explicit CONTINUOUS / CATEGORICAL / BINARY classification.
  * ``raster_contract_findings`` checks band count, pixel type, and NoData.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .models import DatasetRecord, RasterGrid, SpatialReferenceInfo


SCHEMA_VERSION = "1.1"
TOOL_VERSION = "0.2.2"

FAMILY_VECTOR = "VECTOR"
FAMILY_RASTER = "RASTER"
FAMILY_SPECIAL = "SPECIAL"
FAMILY_NONSPATIAL = "NONSPATIAL"

DISPOSITION_REFERENCE_DEM = "REFERENCE_DEM"
DISPOSITION_REFERENCE_AOI = "REFERENCE_AOI"
DISPOSITION_COPY_COMPLIANT = "COPY_ALREADY_COMPLIANT"
DISPOSITION_REPROJECT_RASTER = "REPROJECT_RASTER"
DISPOSITION_REPROJECT_VECTOR = "REPROJECT_VECTOR"
DISPOSITION_NONSPATIAL = "NOT_APPLICABLE_TO_CRS"
DISPOSITION_QUARANTINE = "QUARANTINE_UNRESOLVED"
DISPOSITION_UNSUPPORTED_HOLD = "UNSUPPORTED_HOLD"

SUPPORTED_TARGET_MODES = {
    "AUTO": "Auto-detect from AOI (review required)",
    "CUSTOM": "Custom EPSG/WKT",
}


def utc_now_text() -> str:
    """Return an RFC 3339-style UTC timestamp without local-time ambiguity."""

    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def canonical_json(value: Any) -> str:
    """Serialize a value deterministically for hashes and evidence files."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_wkt(wkt: str) -> str:
    """Normalize non-semantic whitespace without rewriting CRS semantics."""

    value = (wkt or "").strip()
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s*([,\[\]])\s*", r"\1", value)
    return value


class _WKTNode:
    """Minimal WKT syntax-tree node."""

    __slots__ = ("name", "args")

    def __init__(self, name: str, args: List[Any]) -> None:
        self.name = name
        self.args = args


_WKT_TOKEN = re.compile(r'"((?:[^"]|"")*)"|([\[\](),])|([^\s\[\](),"]+)')


def _wkt_tokens(text: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    position = 0
    for match in _WKT_TOKEN.finditer(text):
        if text[position : match.start()].strip():
            raise ValueError("Unexpected text inside WKT.")
        position = match.end()
        if match.group(1) is not None:
            tokens.append(("str", match.group(1).replace('""', '"')))
        elif match.group(2):
            tokens.append(("punc", match.group(2)))
        else:
            tokens.append(("word", match.group(3)))
    if text[position:].strip():
        raise ValueError("Unexpected trailing text inside WKT.")
    return tokens


def _parse_wkt_node(tokens: List[Tuple[str, str]], index: int) -> Tuple[_WKTNode, int]:
    kind, keyword = tokens[index]
    if kind != "word":
        raise ValueError("WKT node must start with a keyword.")
    index += 1
    opening = (("punc", "["), ("punc", "("))
    if index >= len(tokens) or tokens[index] not in opening:
        raise ValueError("WKT keyword has no argument list.")
    index += 1
    args: List[Any] = []
    while True:
        if index >= len(tokens):
            raise ValueError("Unterminated WKT argument list.")
        kind, value = tokens[index]
        if kind == "punc" and value in ("]", ")"):
            index += 1
            break
        if kind == "punc" and value == ",":
            index += 1
            continue
        if kind == "str":
            args.append(value)
            index += 1
            continue
        if kind == "word":
            following = tokens[index + 1] if index + 1 < len(tokens) else None
            if following in opening:
                child, index = _parse_wkt_node(tokens, index)
                args.append(child)
            else:
                args.append(value)
                index += 1
            continue
        raise ValueError("Unexpected WKT token.")
    return _WKTNode(keyword.upper(), args), index


def _parse_wkt(text: str) -> _WKTNode:
    tokens = _wkt_tokens((text or "").strip())
    if not tokens:
        raise ValueError("Empty WKT.")
    node, index = _parse_wkt_node(tokens, 0)
    if index != len(tokens):
        raise ValueError("Trailing WKT content.")
    return node


def _wkt_children(node: _WKTNode, name: str) -> List[_WKTNode]:
    return [item for item in node.args if isinstance(item, _WKTNode) and item.name == name]


def _wkt_child(node: _WKTNode, *names: str) -> Optional[_WKTNode]:
    for name in names:
        found = _wkt_children(node, name)
        if found:
            return found[0]
    return None


def _label(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).casefold())


def _number(value: Any, places: int) -> str:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite number inside WKT.")
    rounded = round(number, places)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:.{places}f}"


def _geographic_parts(gcs: _WKTNode) -> List[str]:
    datum = _wkt_child(gcs, "DATUM")
    if datum is None or not datum.args:
        raise ValueError("WKT geographic CRS has no datum.")
    datum_label = _label(re.sub(r"^D_", "", str(datum.args[0]), flags=re.IGNORECASE))
    spheroid = _wkt_child(datum, "SPHEROID", "ELLIPSOID")
    if spheroid is None or len(spheroid.args) < 3:
        raise ValueError("WKT datum has no spheroid.")
    primem = _wkt_child(gcs, "PRIMEM")
    meridian = (
        _number(primem.args[1], 9)
        if primem is not None and len(primem.args) > 1
        else _number(0, 9)
    )
    unit = _wkt_child(gcs, "UNIT")
    if unit is None or len(unit.args) < 2:
        raise ValueError("WKT geographic CRS has no angular unit.")
    return [
        f"DATUM={datum_label}",
        f"SPH={_number(spheroid.args[1], 4)}/{_number(spheroid.args[2], 9)}",
        f"PM={meridian}",
        f"GU={_number(unit.args[1], 12)}",
    ]


def crs_definition_text(wkt: str) -> str:
    """Return only the CRS definition, dropping ArcGIS's trailing XY-domain block.

    ``SpatialReference.exportToString()`` appends ``;<xy origin and scale>;...;
    IsHighPrecision`` after the WKT. That block describes storage precision, not
    the CRS, and it differs between shapefiles, rasters and geodatabases for the
    same CRS. The cut is made at the first semicolon outside a quoted name.
    """

    text = wkt or ""
    in_quote = False
    for index, character in enumerate(text):
        if character == '"':
            in_quote = not in_quote
        elif character == ";" and not in_quote:
            return text[:index].strip()
    return text.strip()


def semantic_crs_key(wkt: str) -> str:
    """Return a canonical horizontal-CRS key, or raise ValueError.

    The key keeps everything that changes coordinates (projection method,
    projection parameters, linear unit, datum, spheroid, prime meridian,
    angular unit, axes) and drops labels that vary between data sources
    (CRS names, AUTHORITY tags, EXTENSION blocks, number formatting, parameter
    order, vertical CRS parts).
    """

    root = _parse_wkt(crs_definition_text(wkt))
    if root.name == "COMPD_CS":
        horizontal = _wkt_child(root, "PROJCS", "GEOGCS")
        if horizontal is None:
            raise ValueError("Compound CRS has no horizontal component.")
        root = horizontal
    if root.name == "PROJCS":
        gcs = _wkt_child(root, "GEOGCS")
        projection = _wkt_child(root, "PROJECTION")
        units = _wkt_children(root, "UNIT")
        if gcs is None or projection is None or not projection.args:
            raise ValueError("Projected CRS is missing its projection or base CRS.")
        if not units or len(units[0].args) < 2:
            raise ValueError("Projected CRS has no linear unit.")
        parameters = []
        for parameter in _wkt_children(root, "PARAMETER"):
            if len(parameter.args) < 2:
                raise ValueError("Projection parameter has no value.")
            parameters.append((_label(parameter.args[0]), _number(parameter.args[1], 9)))
        parts = ["PROJCS", f"PROJ={_label(projection.args[0])}"]
        parts.extend(f"P:{name}={value}" for name, value in sorted(parameters))
        parts.append(f"U={_number(units[0].args[1], 12)}")
        axes = [
            f"{_label(axis.args[0])}:{_label(axis.args[1])}"
            for axis in _wkt_children(root, "AXIS")
            if len(axis.args) >= 2
        ]
        if axes:
            parts.append("AX=" + ",".join(axes))
        parts.extend(_geographic_parts(gcs))
        return "|".join(parts)
    if root.name == "GEOGCS":
        return "|".join(["GEOGCS"] + _geographic_parts(root))
    raise ValueError(f"Unsupported WKT root: {root.name}")


def crs_fingerprint(wkt: str) -> str:
    """Create a stable horizontal-CRS fingerprint.

    ``v2:`` fingerprints hash the canonical semantic key. When the text cannot
    be parsed, ``raw:`` fingerprints hash the whitespace-normalized text; they
    only ever match identical text, so the fallback can never create a false
    match.
    """

    definition = crs_definition_text(wkt)
    normalized = normalize_wkt(definition)
    if not normalized:
        return ""
    try:
        return "v2:" + sha256_text(semantic_crs_key(definition))
    except (ValueError, IndexError):
        return "raw:" + sha256_text(normalized)


def plan_hash(plan_without_hash: Dict[str, Any]) -> str:
    """Hash the immutable plan payload used for operator approval."""

    copied = dict(plan_without_hash)
    copied.pop("plan_hash", None)
    return sha256_text(canonical_json(copied))


def dataset_id(canonical_path: str) -> str:
    return sha256_text(canonical_path.casefold())[:20]


def canonical_catalog_path(path: str) -> str:
    """Normalize catalog paths without requiring the dataset leaf to be a file."""

    return str(Path(path).expanduser().absolute()).replace("/", "\\")


def build_output_name(source_path: str, dataset_id_value: str, limit: int = 58) -> str:
    """Create a collision-resistant file-geodatabase-compatible dataset name."""

    raw = Path(source_path).stem
    name = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    name = re.sub(r"_+", "_", name).strip("_")
    if not name:
        name = "dataset"
    if name[0].isdigit():
        name = "d_" + name
    suffix = re.sub(r"[^A-Za-z0-9]", "", dataset_id_value)[:8] or "id"
    maximum_base = max(1, limit - len(suffix) - 1)
    return f"{name[:maximum_base]}_{suffix}"


def is_projected_metre(sr: Optional[SpatialReferenceInfo]) -> bool:
    if sr is None or sr.is_unknown:
        return False
    if sr.sr_type.casefold() != "projected":
        return False
    normalized = sr.linear_unit_name.casefold().replace(" ", "")
    return normalized in {"meter", "metre", "meters", "metres", "m"}


SEMANTIC_CONTINUOUS = "CONTINUOUS"
SEMANTIC_CATEGORICAL = "CATEGORICAL"
SEMANTIC_BINARY = "BINARY"
RASTER_SEMANTICS = (SEMANTIC_CONTINUOUS, SEMANTIC_CATEGORICAL, SEMANTIC_BINARY)

RESAMPLING_BY_SEMANTIC = {
    SEMANTIC_CONTINUOUS: "BILINEAR",
    SEMANTIC_CATEGORICAL: "NEAREST",
    SEMANTIC_BINARY: "NEAREST",
}
_SEMANTIC_ALIASES = {
    "continuous": SEMANTIC_CONTINUOUS,
    "categorical": SEMANTIC_CATEGORICAL,
    "binary": SEMANTIC_BINARY,
    "mask": SEMANTIC_BINARY,
}
_ALLOWED_RESAMPLING = {"BILINEAR", "CUBIC", "NEAREST"}

# ArcGIS data types that hold no spatial data of their own (found by the v0.1.1
# fixture test: layer files and relationship classes wrongly blocked whole plans).
AUXILIARY_DATA_TYPES = {
    "layer",
    "relationshipclass",
    "map",
    "toolbox",
    "style",
    "locator",
    "tool",
    "trackinglayer",
}


def _data_type_key(value: Any) -> str:
    return re.sub(r"[^a-z]", "", str(value).casefold())


@dataclass
class RasterClassification:
    """Operator-supplied raster semantics loaded from a reviewed CSV file.

    Entries map a lookup key to ``(semantic, resampling, original_text)``.
    """

    by_path: Dict[str, Tuple[str, str, str]] = field(default_factory=dict)
    by_name: Dict[str, Tuple[str, str, str]] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    sha256: str = ""
    source_path: str = ""


def load_raster_classification(path: str) -> RasterClassification:
    """Load ``dataset,class[,resampling]`` rows from a CSV file.

    ``dataset`` is a full catalog path or a dataset name. ``class`` is
    CONTINUOUS, CATEGORICAL, BINARY, or MASK. ``resampling`` is optional and
    may only select CUBIC for a CONTINUOUS raster. Rows whose ``class`` is blank
    stay unclassified, so an unedited template never approves anything.
    """

    result = RasterClassification(source_path=str(path))
    raw = Path(path).read_bytes()
    result.sha256 = hashlib.sha256(raw).hexdigest()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    columns = {(name or "").strip().casefold(): name for name in (reader.fieldnames or [])}
    if "dataset" not in columns or "class" not in columns:
        result.problems.append(
            "Raster classification file must have 'dataset' and 'class' columns."
        )
        return result
    for line_number, row in enumerate(reader, start=2):
        dataset_text = (row.get(columns["dataset"]) or "").strip()
        class_text = (row.get(columns["class"]) or "").strip()
        method_text = (
            (row.get(columns["resampling"]) or "").strip() if "resampling" in columns else ""
        )
        if dataset_text.startswith("#"):
            continue
        if not dataset_text and not class_text:
            continue
        if not dataset_text:
            result.problems.append(f"Classification line {line_number} has no dataset.")
            continue
        if not class_text:
            continue
        semantic = _SEMANTIC_ALIASES.get(class_text.casefold())
        if semantic is None:
            result.problems.append(
                f"Classification line {line_number}: unknown class '{class_text}'. "
                "Use CONTINUOUS, CATEGORICAL, or BINARY."
            )
            continue
        resampling = RESAMPLING_BY_SEMANTIC[semantic]
        if method_text:
            method = method_text.upper()
            if (semantic == SEMANTIC_CONTINUOUS and method in {"BILINEAR", "CUBIC"}) or (
                semantic in {SEMANTIC_CATEGORICAL, SEMANTIC_BINARY} and method == "NEAREST"
            ):
                resampling = method
            else:
                result.problems.append(
                    f"Classification line {line_number}: resampling '{method_text}' is "
                    f"not allowed for a {semantic} raster."
                )
                continue
        is_path = any(character in dataset_text for character in ("\\", "/", ":"))
        key = (
            canonical_catalog_path(dataset_text).casefold()
            if is_path
            else dataset_text.casefold()
        )
        table = result.by_path if is_path else result.by_name
        if key in table:
            result.problems.append(
                f"Classification line {line_number}: duplicate entry for {dataset_text}."
            )
            continue
        table[key] = (semantic, resampling, dataset_text)
    return result


@dataclass(frozen=True)
class SemanticInference:
    semantic: str
    basis: str
    confident: bool


def infer_raster_semantic(grid: Optional[RasterGrid]) -> Optional[SemanticInference]:
    """Infer CONTINUOUS / CATEGORICAL / BINARY from data evidence, never from names.

    Evidence: attribute-table type, pixel type, and a read-only sample of cell
    values (distinct count, whole-number test). Only clear cases are "confident".
    Every other case gets NEAREST resampling, which never invents values, and is
    flagged in the plan. Returns None when there is no usable evidence.
    """

    if grid is None:
        return None
    pixel = str(grid.pixel_type or "").strip().casefold()
    table = str(grid.table_type or "").strip().casefold()
    unique = grid.sample_unique_count
    whole = grid.sample_all_whole

    if table == "thematic":
        return SemanticInference(SEMANTIC_CATEGORICAL, "auto: thematic attribute table", True)
    if pixel in {"u1", "u2", "u4"}:
        return SemanticInference(SEMANTIC_BINARY, "auto: 1- to 4-bit raster", True)
    is_float = pixel.startswith("f")
    if is_float and whole is False:
        return SemanticInference(
            SEMANTIC_CONTINUOUS, "auto: floating-point values with decimals", True
        )
    if not is_float and table == "athematic":
        return SemanticInference(SEMANTIC_CONTINUOUS, "auto: athematic attribute table", True)
    if unique is None:
        return None
    if is_float:
        if unique <= 256:
            return SemanticInference(
                SEMANTIC_CATEGORICAL,
                "auto: whole-number floating-point values, few distinct (NEAREST keeps values)",
                False,
            )
        return SemanticInference(
            SEMANTIC_CONTINUOUS, "auto: whole-number floating-point values, many distinct", False
        )
    if unique <= 256:
        return SemanticInference(
            SEMANTIC_CATEGORICAL,
            "auto: integer values with few distinct values (NEAREST keeps values)",
            False,
        )
    return SemanticInference(
        SEMANTIC_CATEGORICAL,
        "auto: integer values with many distinct values (NEAREST keeps values intact; set "
        "CONTINUOUS in ccm_crs_raster_classes.csv if this is measured data)",
        False,
    )


def apply_raster_semantics(
    records: Sequence[DatasetRecord],
    classification: Optional[RasterClassification],
    primary_dem_path: str,
    auto_classify: bool = True,
) -> List[str]:
    """Attach approved raster semantics and resampling; never guess from names.

    A raster that must be resampled (``PROJECT_RASTER``) and has no entry in the
    classification becomes a plan blocker. The primary DEM is always treated as
    CONTINUOUS. Returns non-blocking warnings.
    """

    warnings: List[str] = []
    dem_key = canonical_catalog_path(primary_dem_path).casefold()
    rasters = [item for item in records if item.family == FAMILY_RASTER]
    name_counts = Counter(item.dataset_name.casefold() for item in rasters)
    matched_paths = set()
    matched_names = set()

    for record in rasters:
        path_key = record.canonical_path.casefold()
        name_key = record.dataset_name.casefold()
        entry: Optional[Tuple[str, str, str]] = None
        ambiguous = False
        if classification is not None:
            if path_key in classification.by_path:
                entry = classification.by_path[path_key]
                matched_paths.add(path_key)
            elif name_key in classification.by_name:
                matched_names.add(name_key)
                if name_counts[name_key] > 1:
                    ambiguous = True
                    record.blockers.append(
                        f"Classification name '{record.dataset_name}' matches several "
                        f"rasters. Use the full dataset path: {record.source_path}"
                    )
                else:
                    entry = classification.by_name[name_key]

        if path_key == dem_key:
            if entry is not None and entry[0] != SEMANTIC_CONTINUOUS:
                record.blockers.append(
                    f"The primary DEM must be classified CONTINUOUS: {record.source_path}"
                )
                continue
            record.raster_semantic = SEMANTIC_CONTINUOUS
            record.resampling = entry[1] if entry is not None else "BILINEAR"
            record.classification_basis = "operator" if entry is not None else "primary DEM"
            continue

        if entry is not None:
            record.raster_semantic = entry[0]
            record.resampling = entry[1]
            record.classification_basis = "operator"
        elif record.operation == "PROJECT_RASTER" and not ambiguous:
            inference = infer_raster_semantic(record.raster_grid) if auto_classify else None
            if inference is not None:
                record.raster_semantic = inference.semantic
                record.resampling = RESAMPLING_BY_SEMANTIC[inference.semantic]
                record.classification_basis = inference.basis
                if not inference.confident:
                    warnings.append(
                        f"Raster class chosen automatically as {inference.semantic} "
                        f"({inference.basis}): {record.source_path}"
                    )
            else:
                record.blockers.append(
                    "Raster classification is required before resampling (CONTINUOUS, "
                    f"CATEGORICAL, or BINARY): {record.source_path}"
                )

    if classification is not None:
        for key, entry in sorted(classification.by_path.items()):
            if key not in matched_paths:
                warnings.append(
                    f"Raster classification row matched no discovered raster: {entry[2]}"
                )
        for key, entry in sorted(classification.by_name.items()):
            if key not in matched_names:
                warnings.append(
                    f"Raster classification row matched no discovered raster: {entry[2]}"
                )
    return warnings


def choose_resampling(record: DatasetRecord) -> str:
    """Return the approved resampling method; refuse to guess one.

    v0.1.0 inferred the method from file-name fragments, which mis-handled
    names such as ``slope_class`` or ``demand_zones``. The method now comes only
    from the reviewed raster classification stored in the approved plan.
    """

    method = (record.resampling or "").strip().upper()
    if method not in _ALLOWED_RESAMPLING:
        raise ValueError(
            "No approved resampling method is recorded for "
            f"{record.source_path}. Classify the raster as CONTINUOUS, CATEGORICAL, "
            "or BINARY and create a new plan."
        )
    return method


def _pixel_text(value: Any) -> str:
    return str(value or "").strip().casefold()


def _nodata_text(value: Any) -> str:
    text = "" if value is None else str(value).strip().casefold()
    return "" if text in {"none", "null"} else text


def _nodata_equal(left: Any, right: Any) -> bool:
    a = _nodata_text(left)
    b = _nodata_text(right)
    if a == b:
        return True
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    except ValueError:
        return False


def raster_contract_findings(
    source: Optional[RasterGrid],
    output: Optional[RasterGrid],
    semantic: str = "",
) -> Tuple[List[str], List[str]]:
    """Compare a processed raster with its source; return (failures, warnings).

    Failures: missing properties, empty dimensions, band-count change, and any
    pixel-type change except integer-to-float widening of a CONTINUOUS raster
    (which is a warning). NoData changes are warnings that must be reviewed.
    Source-versus-output value-range checks are deliberately not performed here:
    computing source statistics can write sidecar files next to the source data.
    """

    failures: List[str] = []
    warnings: List[str] = []
    if source is None or output is None:
        failures.append("Raster properties are unavailable for the output contract check.")
        return failures, warnings
    if output.width <= 0 or output.height <= 0:
        failures.append("Output raster has no cells.")
    if source.band_count != output.band_count:
        failures.append(
            f"Band count changed from {source.band_count} to {output.band_count}."
        )
    source_type = _pixel_text(source.pixel_type)
    output_type = _pixel_text(output.pixel_type)
    if source_type and output_type and source_type != output_type:
        widened = (
            semantic == SEMANTIC_CONTINUOUS
            and output_type.startswith("f")
            and not source_type.startswith("f")
        )
        text = f"Pixel type changed from {source.pixel_type} to {output.pixel_type}."
        if widened:
            warnings.append(text + " Integer values were widened to floating point.")
        else:
            failures.append(text)
    both_defined = bool(_nodata_text(source.no_data_value)) and bool(
        _nodata_text(output.no_data_value)
    )
    if both_defined and not _nodata_equal(source.no_data_value, output.no_data_value):
        warnings.append(
            "NoData value changed from "
            f"{source.no_data_value or 'none'} to {output.no_data_value or 'none'}; "
            "confirm the NoData mapping is intended."
        )
    return failures, warnings


def _close(left: float, right: float, tolerance: float) -> bool:
    return math.isclose(left, right, rel_tol=tolerance, abs_tol=tolerance)


def _aligned_offset(offset: float, cell_size: float, tolerance: float) -> bool:
    if cell_size <= 0:
        return False
    quotient = offset / cell_size
    return math.isclose(quotient, round(quotient), rel_tol=tolerance, abs_tol=tolerance)


def grid_aligned(
    candidate: Optional[RasterGrid],
    reference: Optional[RasterGrid],
    tolerance: float = 1e-8,
) -> bool:
    """Check cell size and grid-origin alignment against the reference DEM."""

    if candidate is None or reference is None:
        return False
    if not _close(abs(candidate.cell_width), abs(reference.cell_width), tolerance):
        return False
    if not _close(abs(candidate.cell_height), abs(reference.cell_height), tolerance):
        return False
    if not _aligned_offset(
        candidate.x_min - reference.x_min, abs(reference.cell_width), tolerance
    ):
        return False
    if not _aligned_offset(
        candidate.y_min - reference.y_min, abs(reference.cell_height), tolerance
    ):
        return False
    return True


def spatial_reference_equal(
    left: Optional[SpatialReferenceInfo], right: Optional[SpatialReferenceInfo]
) -> bool:
    if left is None or right is None:
        return False
    if left.is_unknown or right.is_unknown:
        return False
    return bool(left.fingerprint) and left.fingerprint == right.fingerprint


def classify_dataset(
    record: DatasetRecord,
    target: SpatialReferenceInfo,
    dem_record: DatasetRecord,
    primary_dem_path: str,
    aoi_path: str,
) -> DatasetRecord:
    """Assign one deterministic disposition and operation to a dataset."""

    source_key = canonical_catalog_path(record.source_path).casefold()
    dem_key = canonical_catalog_path(primary_dem_path).casefold()
    aoi_key = canonical_catalog_path(aoi_path).casefold()

    if record.family == FAMILY_NONSPATIAL:
        record.disposition = DISPOSITION_NONSPATIAL
        record.operation = "NONE"
        record.operation_reason = "Nonspatial data has no coordinate reference system."
        return record

    if record.family == FAMILY_SPECIAL and _data_type_key(record.data_type) in AUXILIARY_DATA_TYPES:
        record.disposition = DISPOSITION_NONSPATIAL
        record.operation = "NONE"
        record.operation_reason = "Auxiliary item that holds no spatial data of its own."
        if _data_type_key(record.data_type) == "relationshipclass":
            record.warnings.append(
                "Relationship classes are not recreated in the flat output geodatabase: "
                f"{record.source_path}"
            )
        else:
            record.warnings.append(
                f"Auxiliary item is not processed or copied: {record.source_path}"
            )
        return record
    if record.family == FAMILY_SPECIAL:
        record.disposition = DISPOSITION_UNSUPPORTED_HOLD
        record.operation = "TYPE_SPECIFIC_ADAPTER_REQUIRED"
        record.operation_reason = (
            "This spatial type requires a tested type-specific adapter."
        )
        record.blockers.append(
            f"Required special dataset has no enabled adapter: {record.source_path}"
        )
        return record

    if record.spatial_reference is None or record.spatial_reference.is_unknown:
        record.disposition = DISPOSITION_QUARANTINE
        record.operation = "NONE"
        record.operation_reason = "Source CRS is missing or unknown."
        record.blockers.append(
            "Source CRS must be established from authoritative evidence "
            "(list it in ccm_crs_source_crs.csv in the project root): "
            f"{record.source_path}. {extent_hint(record)}"
        )
        return record

    same_crs = spatial_reference_equal(record.spatial_reference, target)

    if record.family == FAMILY_RASTER:
        if source_key == dem_key:
            record.disposition = DISPOSITION_REFERENCE_DEM
            if same_crs:
                record.operation = "COPY_RASTER"
                record.operation_reason = (
                    "The primary DEM already uses the approved target CRS and establishes "
                    "the authoritative output grid."
                )
            else:
                record.operation = "PROJECT_RASTER"
                record.operation_reason = (
                    "The primary DEM must be projected first to establish the target grid."
                )
            return record

        if same_crs and grid_aligned(record.raster_grid, dem_record.raster_grid):
            record.disposition = DISPOSITION_COPY_COMPLIANT
            record.operation = "COPY_RASTER"
            record.operation_reason = (
                "Raster already matches the approved CRS and source DEM grid."
            )
        else:
            record.disposition = DISPOSITION_REPROJECT_RASTER
            record.operation = "PROJECT_RASTER"
            record.operation_reason = (
                "Raster CRS or grid differs from the approved target/DEM contract."
            )
        return record

    if record.family == FAMILY_VECTOR:
        if source_key == aoi_key:
            record.disposition = DISPOSITION_REFERENCE_AOI
        elif same_crs:
            record.disposition = DISPOSITION_COPY_COMPLIANT
        else:
            record.disposition = DISPOSITION_REPROJECT_VECTOR

        if same_crs:
            record.operation = "COPY_FEATURES"
            record.operation_reason = "Feature class already uses the approved target CRS."
        else:
            record.operation = "PROJECT"
            record.operation_reason = (
                "Feature class coordinates must be transformed to the approved target CRS."
            )
        return record

    record.disposition = DISPOSITION_UNSUPPORTED_HOLD
    record.operation = "NONE"
    record.operation_reason = "No safe processing route exists for this dataset family."
    record.blockers.append(f"Unsupported dataset family: {record.source_path}")
    return record


def inventory_identity(records: Sequence[DatasetRecord]) -> List[Tuple[str, str]]:
    return sorted((record.dataset_id, record.signature) for record in records)


def validate_accounting(records: Iterable[DatasetRecord]) -> List[str]:
    errors: List[str] = []
    seen_ids = set()
    seen_paths = set()
    for record in records:
        if record.dataset_id in seen_ids:
            errors.append(f"Duplicate dataset ID: {record.dataset_id}")
        seen_ids.add(record.dataset_id)
        path_key = record.canonical_path.casefold()
        if path_key in seen_paths:
            errors.append(f"Duplicate canonical dataset path: {record.canonical_path}")
        seen_paths.add(path_key)
        if record.disposition == "UNCLASSIFIED":
            errors.append(f"Dataset has no disposition: {record.source_path}")
        if not record.operation:
            errors.append(f"Dataset has no operation: {record.source_path}")
    return errors


def distinct_crs_fingerprints(records: Iterable[SpatialReferenceInfo]) -> List[str]:
    return sorted({record.fingerprint for record in records if record.fingerprint})


def safe_relative_to(path: str, root: str) -> bool:
    """Return True when a filesystem path is contained by a root."""

    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (OSError, ValueError):
        return False



# --------------------------------------------------------------------------- automation (Step 0)
TOOL_ARTIFACT_PREFIX = "ccm_crs_"
DEM_NAME_TOKENS = ("dem", "dtm", "dsm", "elevation", "terrain")
AOI_NAME_TIERS = (
    ("aoi",),
    ("boundary", "study", "studyarea", "extent", "site", "project"),
)


def is_tool_artifact(name: Any) -> bool:
    """Files the tool writes into the project root (plan, report, templates).

    They are never treated as project data, so writing them into the project
    root does not change the source inventory.
    """

    return Path(str(name)).name.casefold().startswith(TOOL_ARTIFACT_PREFIX)


@dataclass
class InputSuggestion:
    dem: str = ""
    aoi: str = ""
    notes: List[str] = field(default_factory=list)
    problems: List[str] = field(default_factory=list)
    dem_candidates: List[str] = field(default_factory=list)
    aoi_candidates: List[str] = field(default_factory=list)


def _name_parts(name: Any) -> List[str]:
    return [part for part in re.split(r"[^a-z]+", str(name).casefold()) if part]


def suggest_inputs(records: Sequence[DatasetRecord]) -> InputSuggestion:
    records = [r for r in records if not (r.family == FAMILY_VECTOR and r.feature_count == 0)]
    """Propose the primary DEM and the AOI from discovered records.

    The proposal is recorded as a plan warning for human review. When the choice
    is not unique the function reports a problem instead of guessing.
    """

    result = InputSuggestion()

    rasters = [r for r in records if r.family == FAMILY_RASTER]
    hits = [r for r in rasters if set(_name_parts(r.dataset_name)) & set(DEM_NAME_TOKENS)]
    result.dem_candidates = [r.source_path for r in (hits or rasters)]
    chosen = None
    if len(hits) == 1:
        chosen = hits[0]
        result.notes.append(
            f"Primary DEM auto-selected by name ('{chosen.dataset_name}'): {chosen.source_path}"
        )
    elif len(hits) > 1:

        def score(record: DatasetRecord) -> Tuple[bool, bool]:
            projected = bool(
                record.spatial_reference is not None and is_projected_metre(record.spatial_reference)
            )
            floating = bool(
                record.raster_grid is not None
                and str(record.raster_grid.pixel_type).casefold().startswith("f")
            )
            return projected, floating

        best = max(score(r) for r in hits)
        top = [r for r in hits if score(r) == best]
        if len(top) == 1:
            chosen = top[0]
            result.notes.append(
                "Primary DEM auto-selected among several DEM-like rasters (projected metre CRS and "
                f"floating-point values preferred): {chosen.source_path}"
            )
        else:
            result.problems.append(
                f"{len(hits)} rasters look like a DEM; choose one and set Primary DEM."
            )
    elif len(rasters) == 1:
        chosen = rasters[0]
        result.notes.append(f"Primary DEM auto-selected (the only raster): {chosen.source_path}")
    else:
        result.problems.append(
            "No raster has a DEM-like name (dem, dtm, dsm, elevation, terrain) and there is not "
            "exactly one raster; set Primary DEM."
        )
    if chosen is not None:
        result.dem = chosen.source_path

    polygons = [
        r
        for r in records
        if r.family == FAMILY_VECTOR and str(r.shape_type).casefold() == "polygon"
    ]
    aoi_hits: List[DatasetRecord] = []
    for tier in AOI_NAME_TIERS:
        aoi_hits = [r for r in polygons if set(_name_parts(r.dataset_name)) & set(tier)]
        if aoi_hits:
            break
    result.aoi_candidates = [r.source_path for r in (aoi_hits or polygons)]
    if len(aoi_hits) == 1:
        result.aoi = aoi_hits[0].source_path
        result.notes.append(
            f"AOI auto-selected by name ('{aoi_hits[0].dataset_name}'): {result.aoi}"
        )
    elif len(aoi_hits) > 1:
        result.problems.append(
            f"{len(aoi_hits)} polygon layers look like an AOI; choose one and set AOI."
        )
    elif len(polygons) == 1:
        result.aoi = polygons[0].source_path
        result.notes.append(f"AOI auto-selected (the only polygon layer): {result.aoi}")
    else:
        result.problems.append(
            "No polygon layer has an AOI-like name (aoi, boundary, study, extent, site) and "
            "there is not exactly one polygon layer; set AOI."
        )
    return result


# --------------------------------------------------------------------------- datasets without a CRS
def extent_hint(record: DatasetRecord) -> str:
    """Describe raw coordinates so a person can tell degrees from metres."""

    extent = record.extent or {}
    try:
        x_min, x_max = float(extent["x_min"]), float(extent["x_max"])
        y_min, y_max = float(extent["y_min"]), float(extent["y_max"])
    except (KeyError, TypeError, ValueError):
        return "Coordinates could not be read."
    if max(abs(x_min), abs(x_max)) <= 180.0 and max(abs(y_min), abs(y_max)) <= 90.0:
        kind = "look like decimal degrees (a geographic CRS such as NAD83 or WGS84)"
    else:
        kind = "look like projected coordinates (for example UTM or MTM metres)"
    return f"Raw coordinates {kind}: x {x_min:.4f} to {x_max:.4f}, y {y_min:.4f} to {y_max:.4f}."


@dataclass
class SourceCrsOverrides:
    """Operator statement of the CRS of datasets that carry none (``dataset,crs`` CSV)."""

    by_path: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    by_name: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    sha256: str = ""
    source_path: str = ""


def load_source_crs_overrides(path: str) -> SourceCrsOverrides:
    result = SourceCrsOverrides(source_path=str(path))
    raw = Path(path).read_bytes()
    result.sha256 = hashlib.sha256(raw).hexdigest()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    columns = {(name or "").strip().casefold(): name for name in (reader.fieldnames or [])}
    if "dataset" not in columns or "crs" not in columns:
        result.problems.append("Source CRS file must have 'dataset' and 'crs' columns.")
        return result
    for line_number, row in enumerate(reader, start=2):
        dataset_text = (row.get(columns["dataset"]) or "").strip()
        crs_text = (row.get(columns["crs"]) or "").strip()
        if dataset_text.startswith("#") or not dataset_text or not crs_text:
            continue
        is_path = any(character in dataset_text for character in ("\\", "/", ":"))
        key = canonical_catalog_path(dataset_text).casefold() if is_path else dataset_text.casefold()
        table = result.by_path if is_path else result.by_name
        if key in table:
            result.problems.append(f"Source CRS line {line_number}: duplicate entry for {dataset_text}.")
            continue
        table[key] = (crs_text, dataset_text)
    return result


def apply_source_crs_overrides(
    records: Sequence[DatasetRecord],
    overrides: SourceCrsOverrides,
    resolver: Any,
) -> Tuple[List[str], List[str]]:
    """Give datasets that have no CRS the CRS the operator states. Returns (warnings, blockers).

    A dataset that already has a CRS is never changed. The CRS is not written to the
    source data; it is used as the input CRS when the dataset is reprojected.
    """

    warnings: List[str] = []
    blockers: List[str] = []
    spatial = [r for r in records if r.family in (FAMILY_RASTER, FAMILY_VECTOR)]
    name_counts = Counter(r.dataset_name.casefold() for r in spatial)
    matched_paths = set()
    matched_names = set()
    for record in spatial:
        path_key = record.canonical_path.casefold()
        name_key = record.dataset_name.casefold()
        entry = None
        if path_key in overrides.by_path:
            entry = overrides.by_path[path_key]
            matched_paths.add(path_key)
        elif name_key in overrides.by_name:
            matched_names.add(name_key)
            if name_counts[name_key] > 1:
                blockers.append(
                    f"Source CRS name '{record.dataset_name}' matches several datasets. "
                    f"Use the full dataset path: {record.source_path}"
                )
                continue
            entry = overrides.by_name[name_key]
        if entry is None:
            continue
        has_crs = record.spatial_reference is not None and not record.spatial_reference.is_unknown
        if has_crs:
            warnings.append(
                f"Source CRS row ignored because the dataset already has a CRS: {record.source_path}"
            )
            continue
        try:
            info = resolver(entry[0])
        except Exception as exc:
            blockers.append(f"Cannot interpret CRS '{entry[0]}' for {record.source_path}: {exc}")
            continue
        record.spatial_reference = info
        record.source_crs_assumed = entry[0]
        record.warnings.append(
            f"Source CRS taken from the operator file, not from the data: {entry[0]} -> "
            f"{record.source_path}"
        )
    for key, entry in sorted(overrides.by_path.items()):
        if key not in matched_paths:
            warnings.append(f"Source CRS row matched no discovered dataset: {entry[1]}")
    for key, entry in sorted(overrides.by_name.items()):
        if key not in matched_names:
            warnings.append(f"Source CRS row matched no discovered dataset: {entry[1]}")
    return warnings, blockers


# --------------------------------------------------------------------------- skipped datasets
DISPOSITION_EXCLUDED = "EXCLUDED_BY_OPERATOR"
DISPOSITION_EMPTY = "SKIPPED_EMPTY"
SKIPPED_DISPOSITIONS = (DISPOSITION_EXCLUDED, DISPOSITION_EMPTY)


@dataclass
class Exclusions:
    """Datasets the operator wants left out (``ccm_crs_exclude.csv``: dataset[,reason])."""

    by_path: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    by_name: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    sha256: str = ""
    source_path: str = ""


def load_exclusions(path: str) -> Exclusions:
    result = Exclusions(source_path=str(path))
    raw = Path(path).read_bytes()
    result.sha256 = hashlib.sha256(raw).hexdigest()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    columns = {(name or "").strip().casefold(): name for name in (reader.fieldnames or [])}
    if "dataset" not in columns:
        result.problems.append("Exclusion file must have a 'dataset' column.")
        return result
    for row in reader:
        dataset_text = (row.get(columns["dataset"]) or "").strip()
        reason = (row.get(columns["reason"]) or "").strip() if "reason" in columns else ""
        if not dataset_text or dataset_text.startswith("#"):
            continue
        is_path = any(character in dataset_text for character in ("\\", "/", ":"))
        key = canonical_catalog_path(dataset_text).casefold() if is_path else dataset_text.casefold()
        (result.by_path if is_path else result.by_name)[key] = (dataset_text, reason)
    return result


def skip_decision(
    record: DatasetRecord,
    exclusions: Optional[Exclusions],
    protected_paths: Sequence[str] = (),
) -> Optional[Tuple[str, str]]:
    """Return (disposition, explanation) when a dataset must be left out, else None.

    The primary DEM and the AOI are never skipped. A vector with zero features is
    skipped (there is nothing to reproject); the plan lists it with a warning.
    """

    if record.family not in (FAMILY_RASTER, FAMILY_VECTOR):
        return None
    path_key = record.canonical_path.casefold()
    if path_key in {canonical_catalog_path(p).casefold() for p in protected_paths if p}:
        return None
    if exclusions is not None:
        entry = exclusions.by_path.get(path_key) or exclusions.by_name.get(record.dataset_name.casefold())
        if entry is not None:
            reason = f" ({entry[1]})" if entry[1] else ""
            return DISPOSITION_EXCLUDED, f"Excluded by the operator{reason}: {record.source_path}"
    if record.family == FAMILY_VECTOR and record.feature_count == 0:
        return DISPOSITION_EMPTY, f"Dataset has no features and was skipped: {record.source_path}"
    return None


# --------------------------------------------------------------------------- extent / clip policy
# Rasters and vectors can be far larger than the project area (for example a
# global soil dataset). Reprojecting the entire source wastes hours of runtime
# and disk space for no benefit, so every record that is actually processed is
# clipped to the AOI extent plus a buffer before the real work happens. The
# primary DEM is never clipped (it is the authoritative reference), and the AOI
# itself is never clipped against its own extent.

CLIP_INELIGIBLE_DISPOSITIONS = (
    DISPOSITION_REFERENCE_DEM,
    DISPOSITION_NONSPATIAL,
    DISPOSITION_QUARANTINE,
    DISPOSITION_UNSUPPORTED_HOLD,
) + SKIPPED_DISPOSITIONS
CLIP_ELIGIBLE_OPERATIONS = ("PROJECT_RASTER", "COPY_RASTER", "PROJECT", "COPY_FEATURES")


def should_clip_to_aoi(
    record: DatasetRecord,
    dem_dataset_id: str,
    aoi_dataset_id: str,
    clip_enabled: bool,
) -> bool:
    """Decide whether a record is clipped to the AOI extent before processing."""

    if not clip_enabled:
        return False
    if record.family != FAMILY_RASTER:
        return False
    if record.dataset_id in (dem_dataset_id, aoi_dataset_id):
        return False
    if record.disposition in CLIP_INELIGIBLE_DISPOSITIONS:
        return False
    return record.operation in CLIP_ELIGIBLE_OPERATIONS


def buffered_extent(extent: Dict[str, float], buffer_distance: float) -> Dict[str, float]:
    """Expand an extent dict outward by ``buffer_distance`` on every side."""

    buffer_distance = max(float(buffer_distance), 0.0)
    return {
        "x_min": float(extent["x_min"]) - buffer_distance,
        "y_min": float(extent["y_min"]) - buffer_distance,
        "x_max": float(extent["x_max"]) + buffer_distance,
        "y_max": float(extent["y_max"]) + buffer_distance,
    }


def extent_corners(extent: Dict[str, float]) -> List[Tuple[float, float]]:
    """The four corners of an extent, plus edge midpoints, for robust reprojection.

    A straight 4-corner bounding box can under-cover the true extent after a
    curved (datum-changing) reprojection. Including midpoints is cheap insurance.
    """

    x_min, y_min = float(extent["x_min"]), float(extent["y_min"])
    x_max, y_max = float(extent["x_max"]), float(extent["y_max"])
    x_mid, y_mid = (x_min + x_max) / 2.0, (y_min + y_max) / 2.0
    return [
        (x_min, y_min),
        (x_mid, y_min),
        (x_max, y_min),
        (x_max, y_mid),
        (x_max, y_max),
        (x_mid, y_max),
        (x_min, y_max),
        (x_min, y_mid),
    ]


def bounding_box(points: Sequence[Tuple[float, float]]) -> Dict[str, float]:
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return {"x_min": min(xs), "y_min": min(ys), "x_max": max(xs), "y_max": max(ys)}
