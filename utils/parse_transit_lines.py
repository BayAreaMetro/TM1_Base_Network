"""Parse Cube transit LINE records into structured records or directed link DataFrames."""

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import shlex
import warnings

import pandas as pd


DEFAULT_INPUT = Path(__file__).resolve().parent.parent / "trn" / "transitLines.lin"
COLUMNS = ["LINE NAME", "MODE", "ONEWAY", "A", "B", "source"]
_SOURCE_HEADER_RE = re.compile(r"^[ \t]*;#+[ \t]*From:[ \t]*([^\r\n]*)", re.MULTILINE)
_LINE_START_RE = re.compile(r"(?im)^[ \t]*LINE\b")


@dataclass
class LineRecord:
    """Single Cube LINE record with signed node IDs and exact source text span."""

    name: str
    mode: int
    oneway: str
    has_oneway_attr: bool
    nodes: list[int]
    source: str
    start: int
    end: int
    raw_text: str


def parse_line_records(
    text: str,
    default_oneway: str = "F",
    warn_missing_oneway: bool = True,
) -> list[LineRecord]:
    """Parse every LINE record in Cube .lin text, preserving signed nodes and spans.

    Negative node IDs represent non-stop pass-through nodes. Missing ONEWAY uses
    default_oneway (optionally emitting a UserWarning); Y/N also mean T/F.
    Source paths come from preceding `;### From:` headers (empty string if none).
    """
    default_oneway = default_oneway.upper()
    if default_oneway not in {"T", "F", "Y", "N"}:
        raise ValueError(f"Invalid default ONEWAY: {default_oneway!r}")

    source_headers = [
        (m.start(), m.group(1).strip()) for m in _SOURCE_HEADER_RE.finditer(text)
    ]
    line_matches = list(_LINE_START_RE.finditer(text))
    records: list[LineRecord] = []
    header_idx = 0
    current_source = ""

    for idx, match in enumerate(line_matches):
        start = match.start()
        while header_idx < len(source_headers) and source_headers[header_idx][0] < start:
            current_source = source_headers[header_idx][1]
            header_idx += 1

        end = line_matches[idx + 1].start() if idx + 1 < len(line_matches) else len(text)
        chunk = text[start:end]
        next_header = _SOURCE_HEADER_RE.search(chunk)
        if next_header:
            end = start + next_header.start()
            chunk = text[start:end]
        raw_trimmed = chunk.rstrip()
        end = start + len(raw_trimmed)

        lexer = shlex.shlex(raw_trimmed, posix=True, punctuation_chars="=")
        lexer.whitespace += ","
        lexer.whitespace_split = True
        lexer.commenters = ";"
        tokens = list(lexer)

        attributes: dict[str, str] = {}
        nodes: list[int] = []
        in_nodes = False
        position = 1  # skip leading LINE token
        while position < len(tokens):
            token = tokens[position]
            if position + 1 < len(tokens) and tokens[position + 1] == "=":
                if position + 2 >= len(tokens):
                    raise ValueError(f"Unexpected or incomplete assignment: {token!r}")
                key = token.upper()
                value = tokens[position + 2]
                if key == "N":
                    nodes.append(int(value))
                    in_nodes = True
                else:
                    attributes[key] = value
                position += 3
            elif in_nodes and re.fullmatch(r"[+-]?\d+", token):
                nodes.append(int(token))
                position += 1
            else:
                raise ValueError(f"Unexpected token in transit file: {token!r}")

        missing = {"NAME", "MODE"} - attributes.keys()
        if missing:
            raise ValueError(f"LINE is missing attributes: {sorted(missing)}")
        name = attributes["NAME"]
        mode = int(attributes["MODE"])
        has_oneway = "ONEWAY" in attributes
        if not has_oneway and warn_missing_oneway:
            warnings.warn(
                f"LINE {name!r}: missing ONEWAY; using {default_oneway}",
                stacklevel=2,
            )
        oneway = attributes.get("ONEWAY", default_oneway).upper()
        if oneway not in {"T", "F", "Y", "N"}:
            raise ValueError(f"LINE {name!r}: invalid ONEWAY {oneway!r}")
        if not nodes:
            raise ValueError(f"LINE {name!r}: missing N node list")

        records.append(
            LineRecord(
                name=name,
                mode=mode,
                oneway=oneway,
                has_oneway_attr=has_oneway,
                nodes=nodes,
                source=current_source,
                start=start,
                end=end,
                raw_text=raw_trimmed,
            )
        )
    return records


def parse_transit_text(text: str, default_oneway: str = "F") -> pd.DataFrame:
    """Parse LINE records into a DataFrame of directed (A, B) transit links.

    Endpoints use absolute node IDs. Repeated traversals are retained; reverse
    traversals for two-way lines follow all forward traversals in route order.
    Missing ONEWAY uses default_oneway with a warning; Y/N also mean T/F.
    Source paths come from From headers; records before any header use empty text.
    """
    records = parse_line_records(
        text, default_oneway=default_oneway, warn_missing_oneway=True
    )
    rows = []
    for rec in records:
        abs_nodes = [abs(n) for n in rec.nodes]
        links = list(zip(abs_nodes, abs_nodes[1:]))
        if rec.oneway in {"F", "N"}:
            links += [(end, start) for start, end in reversed(links)]
        rows.extend(
            (rec.name, rec.mode, rec.oneway, start, end, rec.source)
            for start, end in links
        )
    return pd.DataFrame(rows, columns=COLUMNS).astype(
        {"MODE": "int64", "A": "int64", "B": "int64", "source": "string"}
    )


def parse_transit_lines(
    path: str | Path = DEFAULT_INPUT, default_oneway: str = "F"
) -> pd.DataFrame:
    """Read a .lin file and return LINE NAME, MODE, ONEWAY, A, B, source columns."""
    return parse_transit_text(
        Path(path).read_text(encoding="utf-8-sig"), default_oneway=default_oneway
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("-o", "--output", type=Path, help="Optional output CSV path")
    parser.add_argument(
        "--default-oneway", choices=["T", "F"], default="F",
        help="Directionality for records missing ONEWAY (default: F)",
    )
    args = parser.parse_args()
    dataframe = parse_transit_lines(args.input, default_oneway=args.default_oneway)
    print(dataframe.head(10).to_string(index=False))
    print(f"\n{len(dataframe):,} links from {dataframe['LINE NAME'].nunique():,} lines")
    if args.output:
        dataframe.to_csv(args.output, index=False)
        print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()