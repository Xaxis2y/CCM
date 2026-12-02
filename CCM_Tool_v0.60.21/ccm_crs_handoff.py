"""Fail-closed mapping from a reviewed CRS Manager run to CCM Step 1."""
import json
import os


def _key(path):
    return os.path.normcase(os.path.abspath(os.path.normpath(str(path))))


def _read(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def load_handoff(run_root, project_root, arcpy_module):
    from ccm_crs_manager.engine import load_plan, create_plan, _action_identity
    from ccm_crs_manager.core import inventory_identity
    from ccm_crs_manager.arcpy_adapter import ArcPyAdapter

    run_root = os.path.abspath(run_root)
    status = _read(os.path.join(run_root, "run_status.json"))
    results = _read(os.path.join(run_root, "04_validation", "validation_results.json"))
    plan = load_plan(os.path.join(run_root, "00_manifest", "approved_plan.json"))
    if _key(plan.project_root) != _key(project_root):
        raise ValueError("The selected CRS run belongs to a different project root.")
    if status.get("downstream_use_allowed") is not True or status.get("status") not in ("PASS", "PASS_WITH_WARNINGS"):
        raise ValueError("The CRS run is not approved for downstream use.")
    if plan.plan_hash != status.get("plan_hash"):
        raise ValueError("The approved plan hash does not match the CRS run.")
    if results.get("status") != status.get("status") or results.get("plan_hash") != status.get("plan_hash") or results.get("run_id") != status.get("run_id"):
        raise ValueError("The CRS run status and validation report do not match.")
    gdb = os.path.join(run_root, "02_harmonized", "harmonized.gdb")
    if _key(status.get("promoted_geodatabase", "")) != _key(gdb) or not arcpy_module.Exists(gdb):
        raise ValueError("The promoted harmonized geodatabase is missing or inconsistent.")
    adapter = ArcPyAdapter()
    current = create_plan(project_root=plan.project_root, primary_dem=plan.primary_dem,
        aoi=plan.aoi, target_mode=plan.target_mode, custom_crs_input=plan.custom_crs_input,
        output_root=plan.output_root, adapter=adapter,
        raster_classification_path=plan.raster_classification_path, auto_classify=plan.auto_classify,
        source_crs_path=plan.source_crs_path, exclusions_path=plan.exclusions_path,
        created_by=plan.created_by, clip_enabled=plan.clip_enabled,
        clip_buffer_meters=plan.clip_buffer_meters)
    if (inventory_identity(current.datasets) != inventory_identity(plan.datasets)
        or _action_identity(current.datasets) != _action_identity(plan.datasets)
        or current.target_crs.fingerprint != plan.target_crs.fingerprint
        or current.exclusions_sha256 != plan.exclusions_sha256
        or current.source_crs_sha256 != plan.source_crs_sha256
        or current.raster_classification_sha256 != plan.raster_classification_sha256):
        raise ValueError("Source inventory or settings changed since the CRS run. Scan and execute a new plan.")
    if status.get("status") == "PASS_WITH_WARNINGS":
        arcpy_module.AddWarning("[CRS] This run has warnings. Review: " +
            os.path.join(run_root, "06_reports", "CCM_CRS_Manager_Report.md"))
    mapping = {}
    records = {_key(item.source_path): item for item in plan.datasets}
    for item in results.get("validations", []):
        src, dst = item.get("source_path"), item.get("output_path")
        if not src or not dst or item.get("passed") is not True or item.get("crs_match") is not True:
            continue
        if os.path.dirname(_key(dst)) != _key(gdb) or not arcpy_module.Exists(dst):
            raise ValueError("A validated output is missing or outside the promoted geodatabase: " + str(dst))
        key = _key(src)
        record = records.get(key)
        if (record is None or item.get("dataset_id") != record.dataset_id
                or _key(dst) != _key(os.path.join(gdb, record.output_name))):
            raise ValueError("Validation mapping does not match the approved plan: " + str(src))
        if key in mapping:
            raise ValueError("Ambiguous source mapping: " + str(src))
        mapping[key] = dst
    dem_key = _key(plan.primary_dem)
    if dem_key not in mapping:
        raise ValueError("The validated primary DEM is missing from the CRS run.")
    checked = set()
    def resolve(path):
        if not path:
            return path
        key = _key(path)
        if key not in mapping:
            key = next((source for source, value in mapping.items() if _key(value) == key), None)
        if key is None:
            raise ValueError("Input was not validated in this CRS run: " + str(path))
        if key not in checked:
            validation = adapter.validate_output(records[key], mapping[key], plan.target_crs, mapping[dem_key])
            if not validation.passed:
                raise ValueError("Validated output no longer passes CRS checks: %s (%s)" %
                                 (mapping[key], "; ".join(validation.messages)))
            for warning in validation.warnings:
                arcpy_module.AddWarning("[CRS] " + warning)
            checked.add(key)
        arcpy_module.AddMessage("[CRS] %s -> %s" % (path, mapping[key]))
        return mapping[key]
    return resolve


# <<< END OF FILE >>>
