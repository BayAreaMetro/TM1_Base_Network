"""Fix missing roadway links in Cube base-year bus transit lines.

Base-network workflow built on parse_transit_lines.py and
reroute_transit_lines.py:
  - Sets ONEWAY=T on 5 directional-named lines that already have an
    opposite-direction partner (21_5OUTA, 86_98XNB, 86_98XSB, 42_28EB, 42_28WB).
  - Splits and stop-to-stop reroutes the remaining true two-way (ONEWAY=F) bus
    lines that traverse missing reverse links.
  - Audits transit support files (*.far, *.pnr, *.access, *.link, *.xfer,
    *.zac, transitLineToVehicle.csv) and writes a QA/QC summary CSV.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
from typing import Iterable

import networkx as nx
import pandas as pd

from parse_transit_lines import DEFAULT_INPUT, parse_line_records
from reroute_transit_lines import (
    DEFAULT_ROAD,
    DEFAULT_TLINK,
    MAX_CUBE_LINE_NAME_LEN,
    build_reverse_block,
    find_missing_links,
    is_bus_mode,
    load_roadway_graph,
    load_transit_only_links,
    reroute_node_sequence,
    set_oneway_true,
)


DEFAULT_LIN = DEFAULT_INPUT
DEFAULT_QAQC = (
    Path(__file__).resolve().parent.parent
    / "logs"
    / "fix_missing_transit_links"
    / "reroute_missing_links_qaqc.csv"
)

DEFAULT_ONEWAY_FIX_ONLY = frozenset({
    "21_5OUTA",
    "86_98XNB",
    "86_98XSB",
    "42_28EB",
    "42_28WB",
})


def fix_transit_text(
    lin_text: str,
    valid_links: set[tuple[int, int]],
    graph: nx.DiGraph,
    oneway_fix_only: Iterable[str] = DEFAULT_ONEWAY_FIX_ONLY,
    reverse_suffix: str = "-",
) -> tuple[str, list[dict]]:
    """Apply ONEWAY=T fixes and split/reroute two-way bus lines with missing links."""
    records = parse_line_records(lin_text, warn_missing_oneway=False)
    existing_upper = {rec.name.upper() for rec in records}
    oneway_only_upper = {name.upper() for name in oneway_fix_only}

    edits: list[tuple[int, int, str]] = []
    qaqc_rows: list[dict] = []

    for rec in records:
        if not is_bus_mode(rec.mode):
            continue

        fwd_missing = find_missing_links(rec.nodes, valid_links)
        if fwd_missing:
            raise ValueError(
                f"Line {rec.name} has {len(fwd_missing)} missing forward link(s): "
                f"{fwd_missing[:5]}"
            )

        if rec.oneway not in {"F", "N"}:
            continue

        rev_nodes_orig = list(reversed(rec.nodes))
        rev_missing = find_missing_links(rev_nodes_orig, valid_links)
        if not rev_missing:
            continue

        if rec.name.upper() in oneway_only_upper:
            edits.append((rec.start, rec.end, set_oneway_true(rec.raw_text)))
            qaqc_rows.append(
                {
                    "line_name": rec.name,
                    "new_reverse_line": "",
                    "mode": rec.mode,
                    "action": "set_oneway_T",
                    "from_stop": "",
                    "to_stop": "",
                    "missing_links_count": len(rev_missing),
                    "missing_links": "; ".join(f"{a}-{b}" for a, b in rev_missing),
                    "old_segment_links": "",
                    "new_segment_links": "",
                    "original_distance_mi": "",
                    "rerouted_distance_mi": "",
                    "detour_ratio": "",
                    "old_nodes": "",
                    "new_nodes": "",
                }
            )
            continue

        rev_name = f"{rec.name}{reverse_suffix}"
        if len(rev_name) > MAX_CUBE_LINE_NAME_LEN:
            raise ValueError(
                f"Reverse line name {rev_name!r} exceeds Cube 12-char limit"
            )
        if rev_name.upper() in existing_upper:
            raise ValueError(f"Reverse line name {rev_name!r} collides with existing line")
        existing_upper.add(rev_name.upper())

        rev_nodes, seg_reports = reroute_node_sequence(
            rev_nodes_orig, valid_links, graph
        )

        remaining = find_missing_links(rev_nodes, valid_links)
        if remaining:
            raise RuntimeError(
                f"Rerouted line {rev_name} still has missing links: {remaining}"
            )

        fwd_block = set_oneway_true(rec.raw_text)
        rev_block = build_reverse_block(rec.raw_text, rev_name, rev_nodes)
        edits.append((rec.start, rec.end, f"{fwd_block}\n\n\n{rev_block}"))

        for seg in seg_reports:
            qaqc_rows.append(
                {
                    "line_name": rec.name,
                    "new_reverse_line": rev_name,
                    "mode": rec.mode,
                    "action": "split_and_reroute",
                    **seg,
                }
            )

    result = lin_text
    for start, end, replacement in reversed(edits):
        result = result[:start] + replacement + result[end:]

    return result, qaqc_rows


def audit_support_files(
    trn_dir: Path,
    split_line_names: set[str],
    oneway_only_names: set[str],
    original_lin_text: str,
    updated_lin_text: str,
) -> dict[str, object]:
    """Check whether any transit support files or vehicle tables need updates."""
    orig_records = parse_line_records(original_lin_text, warn_missing_oneway=False)
    upd_records = parse_line_records(updated_lin_text, warn_missing_oneway=False)

    orig_stops = {n for r in orig_records for n in r.nodes if n > 0}
    upd_stops = {n for r in upd_records for n in r.nodes if n > 0}
    removed_stops = sorted(orig_stops - upd_stops)

    affected_names = split_line_names | oneway_only_names
    file_line_hits: dict[str, list[str]] = {}
    for pattern in ("*.far", "*.pnr", "*.access", "*.link", "*.xfer", "*.zac"):
        for path in sorted(trn_dir.glob(pattern)):
            content = path.read_text(encoding="utf-8-sig", errors="ignore")
            hits = sorted(
                name
                for name in affected_names
                if re.search(rf"\b{re.escape(name)}\b", content)
            )
            if hits:
                file_line_hits[path.name] = hits

    l2v_path = trn_dir / "transitLineToVehicle.csv"
    split_in_l2v: list[str] = []
    oneway_in_l2v: list[str] = []
    if l2v_path.exists():
        l2v = pd.read_csv(l2v_path)
        l2v_names = set(l2v["Name"].astype(str))
        split_in_l2v = sorted(split_line_names & l2v_names)
        oneway_in_l2v = sorted(oneway_only_names & l2v_names)

    return {
        "removed_stops": removed_stops,
        "support_file_line_name_hits": file_line_hits,
        "split_lines_in_transitLineToVehicle": split_in_l2v,
        "oneway_fix_lines_in_transitLineToVehicle": oneway_in_l2v,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lin", type=Path, default=DEFAULT_LIN)
    parser.add_argument("--tlink", type=Path, default=DEFAULT_TLINK)
    parser.add_argument("--road", type=Path, default=DEFAULT_ROAD)
    parser.add_argument("--output", type=Path, default=DEFAULT_LIN)
    parser.add_argument("--qaqc", type=Path, default=DEFAULT_QAQC)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    road_links, graph = load_roadway_graph(args.road)
    tlinks = load_transit_only_links(args.tlink)
    valid_links = road_links | tlinks

    lin_text = args.lin.read_text(encoding="utf-8-sig")
    updated_text, qaqc_rows = fix_transit_text(lin_text, valid_links, graph)

    qaqc_df = pd.DataFrame(qaqc_rows)
    split_names = set(
        qaqc_df.loc[qaqc_df["action"] == "split_and_reroute", "line_name"]
    )
    oneway_names = set(
        qaqc_df.loc[qaqc_df["action"] == "set_oneway_T", "line_name"]
    )

    audit = audit_support_files(
        args.lin.parent, split_names, oneway_names, lin_text, updated_text
    )

    print(f"ONEWAY=T fixes: {len(oneway_names)} lines -> {sorted(oneway_names)}")
    print(f"Split & rerouted: {len(split_names)} lines ({len(qaqc_df[qaqc_df['action'] == 'split_and_reroute'])} segments)")
    print("Support file audit:", audit)

    if not args.dry_run:
        args.output.write_text(updated_text, encoding="utf-8")
        args.qaqc.parent.mkdir(parents=True, exist_ok=True)
        qaqc_df.to_csv(args.qaqc, index=False)
        print(f"Wrote updated transit lines to {args.output}")
        print(f"Wrote QA/QC report to {args.qaqc}")


if __name__ == "__main__":
    main()
