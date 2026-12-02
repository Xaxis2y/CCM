# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
# -*- coding: utf-8 -*-
"""Regression tests for the v0.60.12 canonical project workflow."""

import json
import shutil


def test_initialize_project_creates_normalized_data_root(tmp_path):
    import ccm_project_init
    import ccm_project_config

    result = ccm_project_init.initialize_project(str(tmp_path), log=lambda _msg: None)

    normalized = tmp_path / "04_Normalized_Data"
    assert normalized.is_dir()
    assert result["normalized_data_root"] == str(normalized)

    config = ccm_project_config.load_config(str(tmp_path))
    assert config["project_root"] == str(tmp_path)
    assert config["data_root"] == str(tmp_path / "01_Input_Data")
    assert config["scan_index_dir"] == str(tmp_path / "02_Scan_Index")
    assert config["normalized_data_root"] == str(normalized)
    assert config["path_trace"]["input_root"] == str(tmp_path / "01_Input_Data")


def test_step0b_prefers_existing_input_root_even_when_legacy_04_has_data(tmp_path):
    import ccm_step0b_intelligence

    input_root = tmp_path / "01_Input_Data"
    legacy_root = tmp_path / "04_Reprojected_EPSG2959"
    input_root.mkdir()
    legacy_root.mkdir()
    (legacy_root / "Hydro").mkdir()
    (legacy_root / "Hydro" / "waterbody.shp").write_text("legacy", encoding="utf-8")

    assert ccm_step0b_intelligence._resolve_data_root(str(tmp_path)) == str(input_root)


def test_selecting_legacy_normalized_folder_resolves_to_project_root(tmp_path):
    import ccm_project_manifest

    (tmp_path / "ccm_project.json").write_text("{}", encoding="utf-8")
    legacy = tmp_path / "04_Reprojected_EPSG2959"
    legacy.mkdir()

    assert ccm_project_manifest.canonical_project_root(str(legacy)) == str(tmp_path)


def test_moved_project_repairs_managed_report_paths(tmp_path):
    import ccm_project_manifest

    original = tmp_path / "original"
    moved = tmp_path / "moved"
    report = original / "02_Scan_Index" / "ccm_data_catalog.json"
    report.parent.mkdir(parents=True)
    report.write_text("{}", encoding="utf-8")
    config = {
        "project_root": str(original),
        "project_folder": str(original),
        "data_root": str(original / "01_Input_Data"),
        "scan_index_dir": str(original / "02_Scan_Index"),
        "project_gdb": str(original / "03_Project.gdb"),
        "data_catalog_json": str(report),
    }
    original.mkdir(exist_ok=True)
    (original / "ccm_project.json").write_text(
        json.dumps(config), encoding="utf-8")
    shutil.copytree(str(original), str(moved))

    loaded = ccm_project_manifest.load_and_repair(str(moved), config)

    assert loaded["project_root"] == str(moved)
    assert loaded["data_catalog_json"] == str(
        moved / "02_Scan_Index" / "ccm_data_catalog.json")
    assert loaded["relative_paths"]["data_catalog_json"] == \
        "02_Scan_Index/ccm_data_catalog.json"

# <<< END OF FILE >>>
