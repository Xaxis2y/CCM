# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""Regression tests for the v0.60.13 review fixes (pure Python, no ArcPy).

Each test pins one defect seen in the real ArcGIS Pro smoke-test logs of
2026-12-01 or reproduced on the bundled fake data:

  * unclassified files used to fall into the "Vehicle" role and show up as
    alternatives to the vehicle CSV;
  * the Next Steps list skipped a number (1, 3, 4);
  * the scan log and the recommendations showed two different "Model
    confidence" values for the same run.
"""

import json
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for _p in (TESTS_DIR, ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from make_fake_data import build  # noqa: E402
from ccm_data_selector import DataSelector  # noqa: E402
from ccm_step0b_intelligence import run_integrated_scan  # noqa: E402


@pytest.fixture
def selector():
    return DataSelector()


@pytest.mark.parametrize(
    "record, expected",
    [
        ({"name": "worldcover_2024.tif", "role": "Vegetation"}, "Vegetation"),
        ({"name": "Lakes.shp", "role": "Hydrology"}, "Hydrology"),
        ({"name": "anything.bin", "ccm_role": "dem"}, "DEM"),
        ({"name": "Vehicles_Can.csv", "ccm_role": "vehicle"}, "Vehicle"),
        # no catalog role -> name heuristics, now including these keywords
        ({"name": "worldcover_2024.tif"}, "Vegetation"),
        ({"name": "Lakes.shp"}, "Hydrology"),
        ({"name": "AOI_Lebanon.shp"}, "Extent"),
        ({"name": "fleet.csv"}, "Vehicle"),
    ],
)
def test_detect_role_trusts_catalog_then_name(selector, record, expected):
    assert selector._detect_role(record) == expected


def test_unknown_dataset_is_not_dumped_into_vehicle(selector):
    unknown = {"name": "mystery_layer.tif", "role": "Unclassified"}
    assert selector._detect_role(unknown) is None

    grouped = selector._group_by_role([unknown])
    assert all(not members for members in grouped.values())


def test_next_steps_are_numbered_without_gaps(selector):
    selections = {
        "Vegetation": {"role": "Vegetation", "recommended": "MANUAL_SELECTION_REQUIRED"},
        "DEM": {"role": "DEM", "recommended": "dem.tif"},
    }
    readiness = {"readiness_status": "Not Yet Run", "missing_items": []}

    steps = selector._compute_next_steps(selections, [], readiness)
    numbered = [s for s in steps if s[:1].isdigit()]
    assert [s.split(".")[0] for s in numbered] == [str(i) for i in range(1, len(numbered) + 1)]
    assert numbered[-1].endswith("Proceed to Step 2 (Generate Mobility Map)")

    steps = selector._compute_next_steps(
        selections, ["⚠ DEM: Low confidence; recommend manual validation"], readiness
    )
    numbered = [s for s in steps if s[:1].isdigit()]
    assert [s.split(".")[0] for s in numbered] == [str(i) for i in range(1, len(numbered) + 1)]
    assert any(s.lstrip().startswith("•") for s in steps)  # warning detail kept


def test_integrated_scan_is_internally_consistent(tmp_path):
    data_root = tmp_path / "data"
    project = tmp_path / "project"
    build(str(data_root))

    result = run_integrated_scan(
        data_root,
        aoi_path=data_root / "Extent" / "AOI_Lebanon.shp",
        project_folder=project,
    )
    assert result["status"] == "success", result

    scan_index = project / "02_Scan_Index"
    with (scan_index / "ccm_recommendations.json").open(encoding="utf-8") as fh:
        rec = json.load(fh)
    with (scan_index / "ccm_confidence_scores.json").open(encoding="utf-8") as fh:
        conf = json.load(fh)

    # one model-confidence verdict everywhere
    assert rec["model_confidence"] == conf["model_confidence"]

    # land cover and lakes are no longer vehicle "alternatives"
    vehicle_alts = {a["name"] for a in rec["selections"]["Vehicle"]["alternatives"]}
    assert not vehicle_alts & {"worldcover_2024.tif", "Lakes.shp"}
    assert rec["selections"]["Vegetation"]["recommended"] == "worldcover_2024.tif" or \
        rec["selections"]["Vegetation"]["recommended"] == "MANUAL_SELECTION_REQUIRED"
    hydro = rec["selections"]["Hydrology"]
    hydro_names = {hydro["recommended"]} | {a["name"] for a in hydro["alternatives"]}
    assert "Lakes.shp" in hydro_names

    # gap-free numbering in the saved report
    numbered = [s for s in rec["next_steps"] if s[:1].isdigit()]
    assert [s.split(".")[0] for s in numbered] == [str(i) for i in range(1, len(numbered) + 1)]


def test_vehicle_table_is_not_capped_at_low_for_missing_coverage():
    from ccm_data_confidence import ConfidenceScorer

    scorer = ConfidenceScorer()
    # a non-spatial table has no AOI footprint: judged on quality/fitness only
    table = scorer.score_role_confidence(
        "Vehicle", 10.0, 8.0, None, coverage_applicable=False
    )
    assert table["confidence_level"] == "High"
    assert "not-applicable" in table["reasoning"]

    # a spatial layer whose coverage was never measured is still capped
    raster = scorer.score_role_confidence("DEM", 10.0, 8.0, None)
    assert raster["confidence_level"] == "Low"
    assert "not-measured" in raster["reasoning"]


def test_model_confidence_explains_itself(tmp_path):
    data_root = tmp_path / "data"
    project = tmp_path / "project"
    build(str(data_root))
    run_integrated_scan(
        data_root,
        aoi_path=data_root / "Extent" / "AOI_Lebanon.shp",
        project_folder=project,
    )
    scan_index = project / "02_Scan_Index"
    with (scan_index / "ccm_recommendations.json").open(encoding="utf-8") as fh:
        rec = json.load(fh)
    with (scan_index / "ccm_confidence_scores.json").open(encoding="utf-8") as fh:
        conf = json.load(fh)

    # the Vehicle CSV no longer drags every project down to "At-Risk"
    assert conf["role_summary"]["Vehicle"]["confidence"] != "Low"
    assert "Vehicle" not in " ".join(conf["critical_issues"])

    # whatever the verdict, the report carries the reasons for it
    assert rec["model_confidence_issues"] == conf["critical_issues"] + conf["warnings"]


def test_display_recommendations_prints_why(tmp_path, capsys):
    from ccm_step1_recommendations_ui import display_recommendations

    project = tmp_path / "project"
    scan_index = project / "02_Scan_Index"
    scan_index.mkdir(parents=True)
    (scan_index / "ccm_recommendations.json").write_text(
        json.dumps(
            {
                "model_confidence": "At-Risk",
                "model_confidence_issues": ["Critical roles below Moderate: DEM"],
                "readiness": "Not Yet Run",
                "selections": {},
                "warnings": [],
                "next_steps": ["1. Proceed to Step 2 (Generate Mobility Map)"],
            }
        ),
        encoding="utf-8",
    )
    display_recommendations(project, arcpy_module=None, verbose=True)
    out = capsys.readouterr().out
    assert "Model Confidence: At-Risk" in out
    assert "Why: Critical roles below Moderate: DEM" in out



# ---------------------------------------------------------------------------
# v0.60.14 -- isochrone band-raster fallback (fake ArcPy, no ArcGIS needed)
# ---------------------------------------------------------------------------

class _FakeRaster:
    saved = []

    def __init__(self, label="raster"):
        self.label = label

    def __le__(self, other):
        return _FakeRaster("cond<=%s" % other)

    def save(self, path):
        _FakeRaster.saved.append(path)


def _install_fake_arcpy(monkeypatch, reclassify_error, con_error=None, float_con_error=None):
    import types

    class ExecuteError(Exception):
        pass

    arcpy = types.ModuleType("arcpy")
    arcpy.ExecuteError = ExecuteError
    arcpy.env = types.SimpleNamespace(scratchFolder="C:/scratch")
    arcpy.Exists = lambda path: False
    arcpy.management = types.SimpleNamespace(
        Delete=lambda path: None, CalculateStatistics=lambda path: None,
        GetRasterProperties=lambda path, prop: types.SimpleNamespace(
            getOutput=lambda i: "0"
        ),
    )
    arcpy.AddMessage = arcpy.AddWarning = lambda msg: None
    arcpy.GetMessages = lambda severity=0: "ERROR 010240: fake detail"
    arcpy.EnvManager = lambda **kw: __import__("contextlib").nullcontext()

    sa = types.ModuleType("arcpy.sa")
    calls = {"reclassify": 0, "con": 0}

    def reclassify(*a, **k):
        calls["reclassify"] += 1
        if reclassify_error:
            raise ExecuteError(reclassify_error)
        return _FakeRaster("reclass")

    def con(cond, true_val, false_val):
        calls["con"] += 1
        is_float = isinstance(true_val, float)
        if is_float and float_con_error:
            raise ExecuteError(float_con_error)
        if not is_float and con_error:
            raise ExecuteError(con_error)
        return _FakeRaster("con")

    sa.Reclassify = reclassify
    sa.Con = con
    sa.Float = lambda r: r
    arcpy.sa = sa
    monkeypatch.setitem(sys.modules, "arcpy", arcpy)
    monkeypatch.setitem(sys.modules, "arcpy.sa", sa)
    monkeypatch.delitem(sys.modules, "ccm_isochrone", raising=False)
    _FakeRaster.saved.clear()
    return calls


def test_isochrone_uses_float_con_when_reclassify_fails(monkeypatch):
    calls = _install_fake_arcpy(monkeypatch, "ERROR 160333: The table was not found.")
    import ccm_isochrone

    path = ccm_isochrone._reclassify_with_retry(
        _FakeRaster("cost"), "C:/scratch.gdb/cost", object(),
        "C:/scratch.gdb/ccm_iso_reclass", band_limits_sec=[900, 1800, 3600],
    )
    assert path == "C:/scratch.gdb/ccm_iso_reclass_f"   # float raster, no value table
    assert calls["con"] == 3                            # one nested Con per band
    assert _FakeRaster.saved == [path]


def test_isochrone_falls_back_to_geotiff_when_float_con_fails(monkeypatch):
    _install_fake_arcpy(
        monkeypatch, "ERROR 160333: The table was not found.",
        float_con_error="ERROR 010240: could not save",
    )
    import ccm_isochrone

    path = ccm_isochrone._reclassify_with_retry(
        _FakeRaster("cost"), "C:/scratch.gdb/cost", object(),
        "C:/scratch.gdb/ccm_iso_reclass", band_limits_sec=[900, 1800, 3600],
    )
    assert path.replace("\\", "/") == "C:/scratch/ccm_iso_bands.tif"
    assert _FakeRaster.saved == [path]


def test_isochrone_keeps_geodatabase_path_when_reclassify_works(monkeypatch):
    calls = _install_fake_arcpy(monkeypatch, None)
    import ccm_isochrone

    path = ccm_isochrone._reclassify_with_retry(
        _FakeRaster("cost"), "C:/scratch.gdb/cost", object(),
        "C:/scratch.gdb/ccm_iso_reclass", band_limits_sec=[900, 1800],
    )
    assert path == "C:/scratch.gdb/ccm_iso_reclass"
    assert calls["con"] == 0


def test_isochrone_does_not_swallow_unrelated_errors(monkeypatch):
    _install_fake_arcpy(monkeypatch, "ERROR 999999: something else")
    import ccm_isochrone

    with pytest.raises(sys.modules["arcpy"].ExecuteError):
        ccm_isochrone._reclassify_with_retry(
            _FakeRaster("cost"), "C:/scratch.gdb/cost", object(),
            "C:/scratch.gdb/ccm_iso_reclass", band_limits_sec=[900],
        )


# <<< END OF FILE >>>
