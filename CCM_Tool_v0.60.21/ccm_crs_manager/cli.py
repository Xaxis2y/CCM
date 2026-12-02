# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Eui Soo SON
"""Command-line interface for CCM CRS Manager v0.2.2."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

from .arcpy_adapter import ArcPyAdapter, ArcPyUnavailableError
from .engine import (
    CRSManagerError,
    create_plan,
    default_plan_path,
    execute_plan,
    raster_template_path,
    step0_scan,
    write_plan_evidence,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ccm-crs-manager",
        description=(
            "Automatically scan ArcGIS-readable spatial data, prepare an approval plan, "
            "reproject to one target CRS, and validate output uniformity."
        ),
    )
    parser.add_argument("--version", action="version", version="CCM CRS Manager 0.2.2")
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan = subparsers.add_parser(
        "scan",
        help="Advanced: plan with explicit paths; project settings files are NOT applied.",
    )
    scan.add_argument("--root", required=True, help="Project root folder.")
    scan.add_argument("--dem", required=True, help="Primary DEM dataset.")
    scan.add_argument("--aoi", required=True, help="AOI polygon feature class.")
    scan.add_argument(
        "--mode",
        required=True,
        choices=("auto", "custom"),
        help="Target selection mode.",
    )
    scan.add_argument(
        "--custom-crs",
        default="",
        help="EPSG code or WKT; required when --mode custom.",
    )
    scan.add_argument(
        "--raster-classes",
        default="",
        help=(
            "CSV with dataset,class[,resampling] rows (CONTINUOUS, CATEGORICAL, or "
            "BINARY). Required for every raster that must be resampled."
        ),
    )
    scan.add_argument("--output-root", required=True, help="Managed output root.")
    scan.add_argument("--plan", required=True, help="Destination .json plan file.")

    step0 = subparsers.add_parser(
        "step0",
        help="Automated scan: only --root is required; writes ccm_crs_plan.json into it.",
    )
    step0.add_argument("--root", required=True, help="Project root folder.")
    step0.add_argument("--dem", default="", help="Primary DEM (auto-detected if omitted).")
    step0.add_argument("--aoi", default="", help="AOI polygon (auto-detected if omitted).")
    step0.add_argument("--output-root", default="", help="Default: <root>_CCM_Output beside the root.")
    step0.add_argument("--mode", default="auto", choices=("auto", "custom"))
    step0.add_argument("--custom-crs", default="")
    step0.add_argument("--raster-classes", default="", help="Default: ccm_crs_raster_classes.csv in the root.")
    step0.add_argument("--source-crs", default="", help="Default: ccm_crs_source_crs.csv in the root.")
    step0.add_argument(
        "--no-clip",
        action="store_true",
        help="Do not clip datasets to the AOI extent before processing.",
    )
    step0.add_argument(
        "--clip-buffer",
        type=float,
        default=500.0,
        help="Buffer in metres added around the AOI before clipping (default 500).",
    )
    step0.add_argument("--exclude", default="", help="Default: ccm_crs_exclude.csv in the root.")
    step0.add_argument("--no-auto-classify", action="store_true", help="Do not classify rasters from their data; require the classes file.")

    execute = subparsers.add_parser(
        "execute", help="Execute one reviewed plan and validate all outputs."
    )
    execute.add_argument("--root", default="", help="Project root (uses ccm_crs_plan.json inside it).")
    execute.add_argument("--plan", default="", help="Reviewed plan JSON (overrides --root).")
    execute.add_argument("--approver", default="", help="Default: the current Windows user.")
    execute.add_argument(
        "--reason",
        default="Reviewed ccm_crs_plan.md and approved",
        help="Approval justification of at least 10 characters.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        adapter = ArcPyAdapter(messenger=print)
        if args.command == "step0":
            outcome = step0_scan(
                project_root=args.root,
                adapter=adapter,
                primary_dem=args.dem,
                aoi=args.aoi,
                output_root=args.output_root,
                target_mode=args.mode,
                custom_crs_input=args.custom_crs,
                raster_classification_path=args.raster_classes,
                auto_classify=not args.no_auto_classify,
                source_crs_path=args.source_crs,
                exclusions_path=args.exclude,
                clip_enabled=not args.no_clip,
                clip_buffer_meters=args.clip_buffer,
            )
            print(f"Plan JSON: {outcome.plan_json}")
            print(f"Review report: {outcome.report_md}")
            print(f"DEM: {outcome.dem}\nAOI: {outcome.aoi}\nOutput root: {outcome.output_root}")
            if outcome.template_csv:
                print(f"Fill in the class column of {outcome.template_csv}, save it as")
                print("ccm_crs_raster_classes.csv in the project root, and run step0 again.")
            if outcome.source_crs_template:
                print(f"Some datasets have no CRS. Fill in the crs column of {outcome.source_crs_template},")
                print("save it as ccm_crs_source_crs.csv in the project root, and run step0 again.")
            for blocker in outcome.blockers:
                print(f"BLOCKER: {blocker}")
            print(f"Status: {outcome.status}")
            return 0 if outcome.status == "READY" else 2

        if args.command == "scan":
            plan = create_plan(
                project_root=args.root,
                primary_dem=args.dem,
                aoi=args.aoi,
                target_mode=args.mode,
                custom_crs_input=args.custom_crs,
                output_root=args.output_root,
                adapter=adapter,
                raster_classification_path=args.raster_classes,
            )
            json_path, markdown_path = write_plan_evidence(plan, args.plan)
            print(f"Plan JSON: {json_path}")
            print(f"Review report: {markdown_path}")
            print(f"Plan hash: {plan.plan_hash}")
            template = raster_template_path(json_path)
            if Path(template).is_file():
                print(f"Raster classification template: {template}")
            if plan.blockers:
                print("Status: HOLD")
                for blocker in plan.blockers:
                    print(f"BLOCKER: {blocker}")
                return 2
            print("Status: REVIEW REQUIRED")
            return 0

        plan_path = args.plan or (default_plan_path(args.root) if args.root else "")
        if not plan_path:
            raise CRSManagerError("Give --root (project root) or --plan.")
        result = execute_plan(
            plan_path=plan_path,
            approver=args.approver or getpass.getuser(),
            approval_reason=args.reason,
            adapter=adapter,
        )
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0 if result.status in {"PASS", "PASS_WITH_WARNINGS"} else 3
    except (ArcPyUnavailableError, CRSManagerError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

