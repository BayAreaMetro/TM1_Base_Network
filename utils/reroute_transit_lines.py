"""Reusable stop-to-stop shortest-path rerouting for Cube transit LINE records.

Supports both:
  - Rerouting lines around missing roadway links (e.g., two-way bus lines on
    one-way streets).
  - Rerouting lines around removed roadway links (e.g., sea-level-rise flooding
    passed via an optional CSV of excluded (A, B) links).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
from typing import Iterable

import geopandas as gpd
import networkx as nx
import pandas as pd

from parse_transit_lines import DEFAULT_INPUT, parse_line_records


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_TLINK = BASE_DIR / "trn" / "transitLines.link"
DEFAULT_ROAD = BASE_DIR / "shapefiles" / "network_links.shp"
MAX_CUBE_LINE_NAME_LEN = 12


def is_bus_mode(mode: int) -> bool:
    """Return True for TM1 local bus (<= 78) and express bus (80..99) modes."""
    return mode <= 78 or (80 <= mode < 100)


def load_excluded_links(csv_path: Path | None) -> set[tuple[int, int]]:
    """Load directed (A, B) links to exclude (e.g., flooded links) from a CSV."""
    if csv_path is None:
        return set()
    df = pd.read_csv(csv_path)
    if not {"A", "B"}.issubset(df.columns):
        raise ValueError(f"Excluded links CSV must contain 'A' and 'B' columns: {csv_path}")
    return set(zip(df["A"].astype(int), df["B"].astype(int)))


def load_roadway_graph(
    road_shp: Path,
    excluded_ft: Iterable[int] = (6,),
    excluded_links: set[tuple[int, int]] | None = None,
) -> tuple[set[tuple[int, int]], nx.DiGraph]:
    """Load available directed roadway links and a routing graph.

    Links in *excluded_links* are removed from both the valid link set and the
    routing graph (useful for sea-level-rise / link-deletion scenarios). Links
    with FT in *excluded_ft* (default: centroid connectors FT=6) are omitted
    from the routing graph.
    """
    gdf = gpd.read_file(road_shp)
    excluded_ft_set = set(excluded_ft)
    excluded_link_set = excluded_links or set()

    all_links: set[tuple[int, int]] = set()
    graph = nx.DiGraph()
    for row in gdf.itertuples(index=False):
        a = int(row.A)
        b = int(row.B)
        if (a, b) in excluded_link_set:
            continue
        ft = int(row.FT)
        dist = float(row.DISTANCE)
        all_links.add((a, b))
        if ft not in excluded_ft_set:
            graph.add_edge(a, b, distance=dist, ft=ft)
    return all_links, graph


def load_transit_only_links(tlink_path: Path | None) -> set[tuple[int, int]]:
    """Parse directed transit-only links from transitLines.link."""
    links: set[tuple[int, int]] = set()
    if tlink_path is None or not tlink_path.exists():
        return links
    text = tlink_path.read_text(encoding="utf-8-sig")
    for line in text.splitlines():
        code = line.split(";", 1)[0].strip()
        if not code:
            continue
        match = re.search(r"nodes\s*=\s*(\d+)\s*,\s*(\d+)", code, re.IGNORECASE)
        if not match:
            continue
        a, b = int(match.group(1)), int(match.group(2))
        links.add((a, b))
        if re.search(r"ONEWAY\s*=\s*(NO|F|N)\b", code, re.IGNORECASE):
            links.add((b, a))
    return links


def find_missing_links(
    nodes: list[int],
    valid_links: set[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return directed links in *nodes* that are absent from *valid_links*."""
    abs_nodes = [abs(n) for n in nodes]
    return [
        (abs_nodes[i], abs_nodes[i + 1])
        for i in range(len(abs_nodes) - 1)
        if (abs_nodes[i], abs_nodes[i + 1]) not in valid_links
    ]


def set_oneway_true(raw_block: str) -> str:
    """Set ONEWAY=T in a raw Cube LINE block (replacing or inserting after MODE)."""
    if re.search(r"(?im)\bONEWAY\s*=\s*[TFYN]\b", raw_block):
        return re.sub(
            r"(?im)(\bONEWAY\s*=\s*)[TFYN]\b",
            r"\1T",
            raw_block,
            count=1,
        )
    mode_match = re.search(r"(?im)^([ \t]*)(MODE\s*=\s*\d+[ \t]*,?)", raw_block)
    if not mode_match:
        raise ValueError("Cannot insert ONEWAY=T: MODE attribute not found")
    indent = mode_match.group(1)
    mode_line = mode_match.group(2)
    if not mode_line.endswith(","):
        mode_line += ","
    replacement = f"{indent}{mode_line}\n{indent}ONEWAY=T,"
    return raw_block[: mode_match.start()] + replacement + raw_block[mode_match.end() :]


def format_node_list(nodes: list[int]) -> str:
    """Format a Cube N= node sequence matching transitLines.lin indentation."""
    lines: list[str] = []
    for idx, node in enumerate(nodes):
        suffix = "," if idx < len(nodes) - 1 else ""
        if idx == 0:
            prefix = " N=" if node < 0 else " N= "
        else:
            prefix = "   " if node < 0 else "    "
        lines.append(f"{prefix}{node}{suffix}")
    return "\n".join(lines)


def replace_node_list(raw_block: str, nodes: list[int]) -> str:
    """Replace the N= node list of a Cube LINE block while preserving its header."""
    n_match = re.search(r"(?im)^[ \t]*N\s*=", raw_block)
    if not n_match:
        raise ValueError("Cannot locate N= section in LINE block")
    return raw_block[: n_match.start()] + format_node_list(nodes)


def build_reverse_block(raw_block: str, new_name: str, rev_nodes: list[int]) -> str:
    """Create a Cube LINE block for a split reverse line with ONEWAY=T."""
    updated = re.sub(
        r'(?im)^([ \t]*LINE\s+NAME\s*=\s*)"?[^",\s]+"?',
        rf'\1"{new_name}"',
        raw_block,
        count=1,
    )
    updated = set_oneway_true(updated)
    return replace_node_list(updated, rev_nodes)


def reroute_node_sequence(
    nodes: list[int],
    valid_links: set[tuple[int, int]],
    graph: nx.DiGraph,
    weight: str = "distance",
    reference_graph: nx.DiGraph | None = None,
) -> tuple[list[int], list[dict]]:
    """Reroute every stop-to-stop segment in *nodes* that contains missing links.

    Positive node IDs are stops; negative node IDs are non-stop pass-through
    nodes. Each affected stop-to-stop segment is replaced by the shortest path
    in *graph*, preserving endpoint stops as positive and coding all interior
    path nodes as negative non-stops.

    *reference_graph* (optional) is used only for computing the original segment
    distance when original links were removed from *graph* (e.g., SLR flooding);
    if omitted, *graph* is checked in the forward then reverse direction.
    """
    abs_nodes = [abs(n) for n in nodes]
    missing_indices = [
        i
        for i in range(len(abs_nodes) - 1)
        if (abs_nodes[i], abs_nodes[i + 1]) not in valid_links
    ]
    if not missing_indices:
        return list(nodes), []

    stop_positions = [i for i, n in enumerate(nodes) if n > 0]
    if 0 not in stop_positions:
        stop_positions.insert(0, 0)
    if (len(nodes) - 1) not in stop_positions:
        stop_positions.append(len(nodes) - 1)

    segments: set[tuple[int, int]] = set()
    for mi in missing_indices:
        seg_start = max(p for p in stop_positions if p <= mi)
        seg_end = min(p for p in stop_positions if p >= mi + 1)
        segments.add((seg_start, seg_end))

    sorted_segments = sorted(segments)
    dist_graph = reference_graph if reference_graph is not None else graph
    new_nodes: list[int] = []
    segment_reports: list[dict] = []
    cursor = 0

    for seg_start, seg_end in sorted_segments:
        new_nodes.extend(nodes[cursor : seg_start + 1])
        u = abs_nodes[seg_start]
        v = abs_nodes[seg_end]
        path = nx.shortest_path(graph, u, v, weight=weight)
        new_dist = float(nx.shortest_path_length(graph, u, v, weight=weight))

        old_seg = abs_nodes[seg_start : seg_end + 1]
        old_dist = 0.0
        for k in range(seg_start, seg_end):
            a, b = abs_nodes[k], abs_nodes[k + 1]
            if dist_graph.has_edge(a, b):
                old_dist += float(dist_graph[a][b][weight])
            elif dist_graph.has_edge(b, a):
                old_dist += float(dist_graph[b][a][weight])

        missing_in_seg = [
            f"{abs_nodes[k]}-{abs_nodes[k + 1]}"
            for k in range(seg_start, seg_end)
            if (abs_nodes[k], abs_nodes[k + 1]) not in valid_links
        ]
        detour_ratio = round(new_dist / old_dist, 3) if old_dist > 0 else None

        new_nodes.extend(-node for node in path[1:-1])
        cursor = seg_end

        segment_reports.append(
            {
                "from_stop": u,
                "to_stop": v,
                "missing_links_count": len(missing_in_seg),
                "missing_links": "; ".join(missing_in_seg),
                "old_segment_links": seg_end - seg_start,
                "new_segment_links": len(path) - 1,
                "original_distance_mi": round(old_dist, 4),
                "rerouted_distance_mi": round(new_dist, 4),
                "detour_ratio": detour_ratio,
                "old_nodes": " ".join(str(x) for x in old_seg),
                "new_nodes": " ".join(str(x) for x in path),
            }
        )

    new_nodes.extend(nodes[cursor:])
    return new_nodes, segment_reports


def reroute_transit_text(
    lin_text: str,
    valid_links: set[tuple[int, int]],
    graph: nx.DiGraph,
    modes_filter=is_bus_mode,
    reverse_suffix: str = "-",
    reference_graph: nx.DiGraph | None = None,
) -> tuple[str, list[dict]]:
    """Reroute all matching transit lines that traverse links missing from *valid_links*.

    - One-way lines with missing links are rerouted in place.
    - Two-way lines with missing links in either direction are split into
      forward (ONEWAY=T, original NAME) and reverse (ONEWAY=T, <NAME><suffix>)
      lines, rerouting whichever direction(s) have missing links.
    """
    records = parse_line_records(lin_text, warn_missing_oneway=False)
    existing_upper = {rec.name.upper() for rec in records}

    edits: list[tuple[int, int, str]] = []
    qaqc_rows: list[dict] = []

    for rec in records:
        if modes_filter is not None and not modes_filter(rec.mode):
            continue

        fwd_missing = find_missing_links(rec.nodes, valid_links)
        is_twoway = rec.oneway in {"F", "N"}
        rev_nodes_orig = list(reversed(rec.nodes)) if is_twoway else []
        rev_missing = find_missing_links(rev_nodes_orig, valid_links) if is_twoway else []

        if not fwd_missing and not rev_missing:
            continue

        if not is_twoway:
            new_fwd, seg_reports = reroute_node_sequence(
                rec.nodes, valid_links, graph, reference_graph=reference_graph
            )
            edits.append((rec.start, rec.end, replace_node_list(rec.raw_text, new_fwd)))
            for seg in seg_reports:
                qaqc_rows.append(
                    {
                        "line_name": rec.name,
                        "new_reverse_line": "",
                        "mode": rec.mode,
                        "action": "reroute_oneway",
                        **seg,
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

        new_fwd, fwd_reports = (
            reroute_node_sequence(
                rec.nodes, valid_links, graph, reference_graph=reference_graph
            )
            if fwd_missing
            else (rec.nodes, [])
        )
        new_rev, rev_reports = (
            reroute_node_sequence(
                rev_nodes_orig, valid_links, graph, reference_graph=reference_graph
            )
            if rev_missing
            else (rev_nodes_orig, [])
        )

        fwd_block = set_oneway_true(rec.raw_text)
        if fwd_missing:
            fwd_block = replace_node_list(fwd_block, new_fwd)
        rev_block = build_reverse_block(rec.raw_text, rev_name, new_rev)
        edits.append((rec.start, rec.end, f"{fwd_block}\n\n\n{rev_block}"))

        for seg in fwd_reports:
            qaqc_rows.append(
                {
                    "line_name": rec.name,
                    "new_reverse_line": rev_name,
                    "mode": rec.mode,
                    "action": "split_and_reroute_forward",
                    **seg,
                }
            )
        for seg in rev_reports:
            qaqc_rows.append(
                {
                    "line_name": rec.name,
                    "new_reverse_line": rev_name,
                    "mode": rec.mode,
                    "action": "split_and_reroute_reverse",
                    **seg,
                }
            )

    result = lin_text
    for start, end, replacement in reversed(edits):
        result = result[:start] + replacement + result[end:]
    return result, qaqc_rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lin", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--road", type=Path, default=DEFAULT_ROAD)
    parser.add_argument("--tlink", type=Path, default=DEFAULT_TLINK)
    parser.add_argument(
        "--exclude-links",
        type=Path,
        default=None,
        help="Optional CSV with A,B columns of removed/flooded roadway links",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--qaqc", type=Path, default=None)
    parser.add_argument("--reverse-suffix", default="-")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    excluded = load_excluded_links(args.exclude_links)
    _, ref_graph = load_roadway_graph(args.road) if excluded else (None, None)
    road_links, graph = load_roadway_graph(args.road, excluded_links=excluded)
    valid_links = road_links | load_transit_only_links(args.tlink)

    lin_text = args.lin.read_text(encoding="utf-8-sig")
    updated_text, qaqc_rows = reroute_transit_text(
        lin_text,
        valid_links,
        graph,
        reverse_suffix=args.reverse_suffix,
        reference_graph=ref_graph,
    )

    print(f"Rerouted {len(qaqc_rows)} segment(s)")
    if not args.dry_run:
        args.output.write_text(updated_text, encoding="utf-8")
        print(f"Wrote {args.output}")
        if args.qaqc:
            pd.DataFrame(qaqc_rows).to_csv(args.qaqc, index=False)
            print(f"Wrote {args.qaqc}")


if __name__ == "__main__":
    main()
