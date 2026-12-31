# Transit Network Utilities

Utilities for parsing, diagnosing, and rerouting Cube transit line files (`trn/transitLines.lin`) against the roadway network (`shapefiles/network_links.shp`) and transit-only links (`trn/transitLines.link`).

## Files

- [`parse_transit_lines.py`](./parse_transit_lines.py) — Cube `.lin` parser.
  - `parse_line_records()` parses `LINE` blocks into structured `LineRecord` objects while preserving signed node IDs (`+` stop, `-` non-stop), `;### From:` source headers, and exact text spans.
  - `parse_transit_text()` / `parse_transit_lines()` expand records into a directed `(A, B)` link DataFrame.
- [`reroute_transit_lines.py`](./reroute_transit_lines.py) — Standalone stop-to-stop shortest-path rerouting module and CLI.
  - Builds a directed routing graph from `network_links.shp` (excluding centroid connectors `FT == 6`, weighted by `DISTANCE`).
  - Supports both missing-link rerouting and link-removal scenarios such as Sea Level Rise (SLR) flooding via `--exclude-links` (CSV with `A,B` columns).
  - Reroutes one-way lines in place and splits/reroutes two-way (`ONEWAY=F`) lines into forward (`ONEWAY=T`) and reverse (`ONEWAY=T`, `<NAME>-`) lines.
- [`fix_missing_transit_links.py`](./fix_missing_transit_links.py) — Base-network cleanup workflow built on `parse_transit_lines.py` and `reroute_transit_lines.py`.
  - Sets `ONEWAY=T` on known directional-named lines accidentally coded as two-way (`DEFAULT_ONEWAY_FIX_ONLY`).
  - Splits and reroutes true two-way bus lines with missing reverse links.
  - Audits transit support files (`*.far`, `*.pnr`, `*.access`, `*.link`, `*.xfer`, `*.zac`, `transitLineToVehicle.csv`) and exports a QA/QC CSV.
- [`find_missing_links_for_transit.ipynb`](./find_missing_links_for_transit.ipynb) — Diagnostic notebook comparing transit links against roadway links.
- [`transit_rerouting_QAQC.py`](./transit_rerouting_QAQC.py) — End-to-end before/after QA/QC script. Creates a `QAQC/` folder (default: `./QAQC`), optionally generates `shapefiles_before/` and `shapefiles_after/` via `cube_to_shapefile.py`, and writes `transit_reroute_qaqc.gpkg` (`lines_diff`, `links_before`, `links_after`, `stops_diff`).
- [`../logs/fix_missing_transit_links/`](../logs/fix_missing_transit_links) — Base-network fix record (`fix_missing_transit_links.log`, `reroute_missing_links_qaqc.csv`, `transit_reroute_qaqc.gpkg`).
- [`tests/`](./tests) — Unit tests ([`test_parse_transit_lines.py`](./tests/test_parse_transit_lines.py), [`test_fix_missing_transit_links.py`](./tests/test_fix_missing_transit_links.py), [`test_transit_rerouting_QAQC.py`](./tests/test_transit_rerouting_QAQC.py)).

## Usage

### Parse transit lines to CSV
```bash
python parse_transit_lines.py ../trn/transitLines.lin -o transit_links.csv
```

### Fix missing reverse links on the base network
```bash
# Preview changes and support-file audit without modifying files
python fix_missing_transit_links.py --dry-run

# Apply updates and write QA/QC report
python fix_missing_transit_links.py
```

### Standalone rerouting (e.g., SLR flooded links)
```bash
python reroute_transit_lines.py \
  --lin ../trn/transitLines.lin \
  --road ../shapefiles/network_links.shp \
  --tlink ../trn/transitLines.link \
  --exclude-links flooded_links.csv \
  --output transitLines_slr.lin \
  --qaqc slr_reroute_qaqc.csv
```

### Before/after QA/QC (generate shapefiles + GeoPackage in `./QAQC`)
```bash
# End-to-end from Cube .net + .lin files (creates ./QAQC/shapefiles_before, ./QAQC/shapefiles_after, and ./QAQC/transit_reroute_qaqc.gpkg)
python transit_rerouting_QAQC.py \
  --before-net ../hwy/freeflow.net \
  --before-lin before_transitLines.lin \
  --after-lin ../trn/transitLines.lin \
  --qaqc-csv ../logs/fix_missing_transit_links/reroute_missing_links_qaqc.csv

# Or compare two existing shapefile directories (writes ./QAQC/transit_reroute_qaqc.gpkg)
python transit_rerouting_QAQC.py \
  --before-shp ../shapefiles \
  --after-shp ../shapefiles_test \
  --qaqc-csv ../logs/fix_missing_transit_links/reroute_missing_links_qaqc.csv
```

## Workflow for a New Set of Networks

Do a **quick diagnosis first** (and a `--dry-run`) rather than running `fix_missing_transit_links.py` directly on a new roadway/transit network.

### Why diagnose first
`fix_missing_transit_links.py` carries assumptions specific to the TM1 base network:
1. **Hardcoded `ONEWAY=T` list (`DEFAULT_ONEWAY_FIX_ONLY`)**: Only lists `21_5OUTA`, `86_98XNB`, `86_98XSB`, `42_28EB`, and `42_28WB`. Another network may have different directional pairs (`EB`/`WB`/`NB`/`SB`/`IN`/`OUT`) accidentally coded as `ONEWAY=F` — splitting them instead of setting `ONEWAY=T` would double their service.
2. **Forward-direction check**: `fix_transit_text()` raises `ValueError` if any bus line has a missing *forward* link (e.g., on a `ONEWAY=T` line or after roadway link deletions/SLR). Use `reroute_transit_lines.py` when forward links are also missing.
3. **12-character Cube name limit & collisions**: Appending `-` to a 12-character line name (or colliding with an existing name) raises `ValueError` and requires a shorter reverse name.
4. **Support-file updates**: On another network, split lines may appear in `transitLineToVehicle.csv`. Check the printed support-file audit (`split_lines_in_transitLineToVehicle`) and add `<NAME>-` rows if needed.

### Recommended steps
1. **Diagnose** (using `find_missing_links_for_transit.ipynb` or `parse_transit_lines.py`, excluding valid transit-only links in `transitLines.link`): check whether missing links are reverse-only or also forward, and identify any mis-coded directional pairs.
2. **Dry-run** with `--dry-run` and `--lin`, `--road`, `--tlink` pointed at the new network:
   - Use `fix_missing_transit_links.py` for base-network `ONEWAY=F` cleanup (updating `DEFAULT_ONEWAY_FIX_ONLY` if new directional pairs exist).
   - Use `reroute_transit_lines.py` for scenarios like SLR where forward links are also removed (`--exclude-links`).
3. **Run and review QA/QC**: Inspect the generated QA/QC CSV (especially segments with high `detour_ratio`) and the printed support-file audit (`removed_stops`, `support_file_line_name_hits`, `split_lines_in_transitLineToVehicle`) before finalizing.

## Running Tests

```bash
python -m unittest discover -s tests -t . -v
```
