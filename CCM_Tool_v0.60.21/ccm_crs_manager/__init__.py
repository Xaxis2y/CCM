# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""CCM CRS Manager v0.2.2.

Automatic ArcGIS Pro spatial-data discovery, reprojection, and validation.
"""

__version__ = "0.2.2"

from .core import (  # noqa: F401
    build_output_name,
    canonical_json,
    choose_resampling,
    crs_definition_text,
    crs_fingerprint,
    grid_aligned,
    infer_raster_semantic,
    load_raster_classification,
    plan_hash,
    raster_contract_findings,
    semantic_crs_key,
    suggest_inputs,
)

