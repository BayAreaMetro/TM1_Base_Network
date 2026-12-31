"""End-to-end QA/QC for transit rerouting: generate before/after shapefiles and compare.

Creates a QAQC output folder (default: ./QAQC in the current working directory)
containing:
  - shapefiles_before/  (when generated from --before-net + --before-lin)
  - shapefiles_after/   (when generated from --after-net + --after-lin)
  - transit_reroute_qaqc.gpkg with ArcGIS-ready layers:
      * lines_diff   - changed lines from network_trn_lines.shp with LINE_STATUS
                       ('rerouted', 'removed', 'added')
      * links_before - Before directed links filtered to changed lines
      * links_after  - After directed links filtered to changed lines
      * stops_diff   - transit stops (IS_STOP == 1) for changed lines with
                       STOP_STATUS ('unchanged', 'removed', 'added')

Supports three workflows:
  1. Full end-to-end from Cube .net + .lin files (runs cube_to_shapefile.py).
  2. Compare two existing shapefile folders (--before-shp, --after-shp).
  3. Mixed (e.g., reuse --before-shp and generate shapefiles_after from --after-lin).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

import geopandas as gpd
import pandas as pd


DEFAULT_CUBE_TO_SHP = Path(
    r"E:\GitHub\travel-model-one\utilities\cube-to-shapefile\cube_to_shapefile.py"
)
DEFAULT_GPKG_NAME = "transit_reroute_qaqc.gpkg"

TRN_LINES_NAME = "network_trn_lines.shp"
TRN_LINKS_NAME = "network_trn_links.shp"
TRN_STOPS_NAME = "network_trn_stops.shp"


def run_cube_to_shapefile(
    net_file: Path,
    lin_file: Path,
    out_dir: Path,
    cube_to_shapefile_script: Path = DEFAULT_CUBE_TO_SHP,
    extra_args: list[str] | None = None,
) -> Path:
    """Run cube_to_shapefile.py inside *out_dir* to export roadway + transit shapefiles."""
    net_abs = net_file.resolve()
    lin_abs = lin_file.resolve()
    script_abs = cube_to_shapefile_script.resolve()
    if not script_abs.exists():
        raise FileNotFoundError(f"cube_to_shapefile.py not found: {script_abs}")
    if not net_abs.exists():
        raise FileNotFoundError(f"Cube network file not found: {net_abs}")
    if not lin_abs.exists():
        raise FileNotFoundError(f"Transit line file not found: {lin_abs}")

    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(script_abs),
        "--linefile",
        str(lin_abs),
        *(extra_args or []),
        str(net_abs),
    ]
    print(f"Running cube_to_shapefile in {out_dir} ...")
    subprocess.run(cmd, cwd=out_dir, check=True)
    return out_dir


def _link_sequence_by_line(links_gdf: gpd.GeoDataFrame) -> dict[str, list[tuple[int, int]]]:
    """Return ordered directed (A, B) link sequence per transit line NAME."""
    if links_gdf.empty:
        return {}
    ordered = links_gdf.sort_values(["NAME", "SEQ"], kind="mergesort")
    sequences: dict[str, list[tuple[int, int]]] = {}
    for name, group in ordered.groupby("NAME", sort=False):
        sequences[str(name)] = list(
            zip(group["A"].astype(int), group["B"].astype(int))
        )
    return sequences


def classify_changed_lines(
    before_links: gpd.GeoDataFrame,
    after_links: gpd.GeoDataFrame,
) -> dict[str, str]:
    """Return {NAME: LINE_STATUS} for every line that differs between Before and After."""
    before_seq = _link_sequence_by_line(before_links)
    after_seq = _link_sequence_by_line(after_links)

    changed: dict[str, str] = {}
    for name in sorted(set(before_seq) | set(after_seq)):
        in_before = name in before_seq
        in_after = name in after_seq
        if in_before and not in_after:
            changed[name] = "removed"
        elif in_after and not in_before:
            changed[name] = "added"
        elif before_seq[name] != after_seq[name]:
            changed[name] = "rerouted"
    return changed


def build_lines_diff(
    before_lines: gpd.GeoDataFrame,
    after_lines: gpd.GeoDataFrame,
    changed_lines: dict[str, str],
) -> gpd.GeoDataFrame:
    """Build line-level lines_diff tagged with LINE_STATUS ('rerouted', 'removed', 'added').

    Uses After geometry for 'rerouted' and 'added' lines, and Before geometry
    for 'removed' lines.
    """
    crs = after_lines.crs or before_lines.crs
    removed_names = {n for n, s in changed_lines.items() if s == "removed"}
    after_names = {n for n, s in changed_lines.items() if s in {"rerouted", "added"}}

    b_rem = before_lines[before_lines["NAME"].isin(removed_names)].copy()
    b_rem["LINE_STATUS"] = b_rem["NAME"].map(changed_lines)

    a_chg = after_lines[after_lines["NAME"].isin(after_names)].copy()
    a_chg["LINE_STATUS"] = a_chg["NAME"].map(changed_lines)

    parts = [df for df in (a_chg, b_rem) if not df.empty]
    if parts:
        return gpd.GeoDataFrame(
            pd.concat(parts, ignore_index=True), geometry="geometry", crs=crs
        )
    cols = list(after_lines.columns) + ["LINE_STATUS"]
    return gpd.GeoDataFrame(columns=cols, geometry="geometry", crs=crs)


def filter_changed_links(
    before_links: gpd.GeoDataFrame,
    after_links: gpd.GeoDataFrame,
    changed_lines: dict[str, str],
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Filter Before and After link layers to changed lines and attach LINE_STATUS."""
    changed_names = set(changed_lines)
    b_filt = before_links[before_links["NAME"].isin(changed_names)].copy()
    a_filt = after_links[after_links["NAME"].isin(changed_names)].copy()
    b_filt["LINE_STATUS"] = b_filt["NAME"].map(changed_lines)
    a_filt["LINE_STATUS"] = a_filt["NAME"].map(changed_lines)
    return b_filt, a_filt


def build_stops_diff(
    before_stops: gpd.GeoDataFrame,
    after_stops: gpd.GeoDataFrame,
    changed_lines: dict[str, str],
) -> gpd.GeoDataFrame:
    """Build STATUS-tagged stops_diff (IS_STOP == 1) for changed lines."""
    crs = after_stops.crs or before_stops.crs
    changed_names = set(changed_lines)

    b_st = before_stops[
        before_stops["LINE_NAME"].isin(changed_names) & (before_stops["IS_STOP"] == 1)
    ].copy()
    a_st = after_stops[
        after_stops["LINE_NAME"].isin(changed_names) & (after_stops["IS_STOP"] == 1)
    ].copy()

    b_st["LINE_STATUS"] = b_st["LINE_NAME"].map(changed_lines)
    a_st["LINE_STATUS"] = a_st["LINE_NAME"].map(changed_lines)

    before_keys = set(zip(b_st["LINE_NAME"].astype(str), b_st["N"].astype(int)))
    after_keys = set(zip(a_st["LINE_NAME"].astype(str), a_st["N"].astype(int)))

    removed_mask = [
        (str(ln), int(n)) not in after_keys
        for ln, n in zip(b_st["LINE_NAME"], b_st["N"])
    ]
    removed_gdf = b_st.loc[removed_mask].copy()
    removed_gdf["STOP_STATUS"] = "removed"

    after_tagged = a_st.copy()
    after_tagged["STOP_STATUS"] = [
        "added" if (str(ln), int(n)) not in before_keys else "unchanged"
        for ln, n in zip(a_st["LINE_NAME"], a_st["N"])
    ]

    parts = [df for df in (after_tagged, removed_gdf) if not df.empty]
    if parts:
        return gpd.GeoDataFrame(
            pd.concat(parts, ignore_index=True), geometry="geometry", crs=crs
        )
    cols = list(a_st.columns) + ["STOP_STATUS"]
    return gpd.GeoDataFrame(columns=cols, geometry="geometry", crs=crs)


def compare_shapefiles(
    before_dir: Path,
    after_dir: Path,
    output_gpkg: Path,
    qaqc_csv: Path | None = None,
) -> dict[str, int]:
    """Compare before/after transit shapefiles and write a multi-layer GeoPackage."""
    before_links = gpd.read_file(before_dir / TRN_LINKS_NAME)
    after_links = gpd.read_file(after_dir / TRN_LINKS_NAME)

    changed_lines = classify_changed_lines(before_links, after_links)
    links_before, links_after = filter_changed_links(
        before_links, after_links, changed_lines
    )

    lines_diff = None
    before_lines_path = before_dir / TRN_LINES_NAME
    after_lines_path = after_dir / TRN_LINES_NAME
    if before_lines_path.exists() and after_lines_path.exists():
        lines_diff = build_lines_diff(
            gpd.read_file(before_lines_path),
            gpd.read_file(after_lines_path),
            changed_lines,
        )

    if qaqc_csv is not None and qaqc_csv.exists():
        qaqc = pd.read_csv(qaqc_csv)
        if {"new_reverse_line", "detour_ratio"}.issubset(qaqc.columns):
            qaqc["detour_ratio"] = pd.to_numeric(qaqc["detour_ratio"], errors="coerce")
            line_col = qaqc["new_reverse_line"].fillna("").astype(str)
            mask = line_col != ""
            agg = (
                qaqc.loc[mask]
                .assign(NAME=line_col[mask])
                .groupby("NAME", as_index=False)
                .agg(
                    rerouted_segments=("detour_ratio", "size"),
                    max_detour_ratio=("detour_ratio", "max"),
                )
            )
            if lines_diff is not None:
                lines_diff = lines_diff.merge(agg, on="NAME", how="left")
            links_after = links_after.merge(agg, on="NAME", how="left")

    output_gpkg.parent.mkdir(parents=True, exist_ok=True)
    if output_gpkg.exists():
        output_gpkg.unlink()

    if lines_diff is not None:
        lines_diff.to_file(output_gpkg, layer="lines_diff", driver="GPKG")
    links_before.to_file(output_gpkg, layer="links_before", driver="GPKG")
    links_after.to_file(output_gpkg, layer="links_after", driver="GPKG")

    stops_count = 0
    before_stops_path = before_dir / TRN_STOPS_NAME
    after_stops_path = after_dir / TRN_STOPS_NAME
    if before_stops_path.exists() and after_stops_path.exists():
        stops_diff = build_stops_diff(
            gpd.read_file(before_stops_path),
            gpd.read_file(after_stops_path),
            changed_lines,
        )
        stops_diff.to_file(output_gpkg, layer="stops_diff", driver="GPKG")
        stops_count = len(stops_diff)

    status_counts = pd.Series(list(changed_lines.values()), dtype="object").value_counts().to_dict()
    return {
        "changed_lines": len(changed_lines),
        "lines_rerouted": int(status_counts.get("rerouted", 0)),
        "lines_removed": int(status_counts.get("removed", 0)),
        "lines_added": int(status_counts.get("added", 0)),
        "links_before_rows": len(links_before),
        "links_after_rows": len(links_after),
        "stops_diff_rows": stops_count,
    }


def run_qaqc(
    qaqc_dir: Path,
    before_shp: Path | None = None,
    after_shp: Path | None = None,
    before_net: Path | None = None,
    before_lin: Path | None = None,
    after_net: Path | None = None,
    after_lin: Path | None = None,
    cube_to_shapefile_script: Path = DEFAULT_CUBE_TO_SHP,
    qaqc_csv: Path | None = None,
    gpkg_name: str = DEFAULT_GPKG_NAME,
) -> tuple[Path, dict[str, int]]:
    """Create *qaqc_dir*, optionally generate before/after shapefiles, and build the QAQC .gpkg."""
    qaqc_dir.mkdir(parents=True, exist_ok=True)

    if before_shp is None:
        if before_net is None or before_lin is None:
            raise ValueError(
                "Provide either --before-shp OR both --before-net and --before-lin"
            )
        before_shp = run_cube_to_shapefile(
            before_net,
            before_lin,
            qaqc_dir / "shapefiles_before",
            cube_to_shapefile_script=cube_to_shapefile_script,
        )

    if after_shp is None:
        effective_after_net = after_net or before_net
        if effective_after_net is None or after_lin is None:
            raise ValueError(
                "Provide either --after-shp OR --after-lin (with --after-net or --before-net)"
            )
        after_shp = run_cube_to_shapefile(
            effective_after_net,
            after_lin,
            qaqc_dir / "shapefiles_after",
            cube_to_shapefile_script=cube_to_shapefile_script,
        )

    output_gpkg = qaqc_dir / gpkg_name
    summary = compare_shapefiles(before_shp, after_shp, output_gpkg, qaqc_csv=qaqc_csv)
    return output_gpkg, summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--qaqc-dir",
        type=Path,
        default=Path.cwd() / "QAQC",
        help="Output QAQC directory (default: ./QAQC in current working directory)",
    )
    parser.add_argument("--before-shp", type=Path, default=None, help="Existing Before shapefile directory")
    parser.add_argument("--after-shp", type=Path, default=None, help="Existing After shapefile directory")
    parser.add_argument("--before-net", type=Path, default=None, help="Before Cube .net file")
    parser.add_argument("--before-lin", type=Path, default=None, help="Before Cube .lin file")
    parser.add_argument("--after-net", type=Path, default=None, help="After Cube .net file (defaults to --before-net)")
    parser.add_argument("--after-lin", type=Path, default=None, help="After Cube .lin file")
    parser.add_argument(
        "--cube-to-shapefile",
        type=Path,
        default=DEFAULT_CUBE_TO_SHP,
        help="Path to cube_to_shapefile.py",
    )
    parser.add_argument(
        "--qaqc-csv",
        type=Path,
        default=None,
        help="Optional reroute QA/QC CSV to join rerouted_segments and max_detour_ratio",
    )
    parser.add_argument(
        "--gpkg-name",
        default=DEFAULT_GPKG_NAME,
        help=f"Output GeoPackage filename inside --qaqc-dir (default: {DEFAULT_GPKG_NAME})",
    )
    args = parser.parse_args()

    output_gpkg, summary = run_qaqc(
        qaqc_dir=args.qaqc_dir,
        before_shp=args.before_shp,
        after_shp=args.after_shp,
        before_net=args.before_net,
        before_lin=args.before_lin,
        after_net=args.after_net,
        after_lin=args.after_lin,
        cube_to_shapefile_script=args.cube_to_shapefile,
        qaqc_csv=args.qaqc_csv,
        gpkg_name=args.gpkg_name,
    )
    print(f"Wrote {output_gpkg}")
    for key, value in summary.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
