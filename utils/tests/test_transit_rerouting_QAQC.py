from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import geopandas as gpd
from shapely.geometry import LineString, Point

from transit_rerouting_QAQC import (
    classify_changed_lines,
    compare_shapefiles,
    run_qaqc,
)


def _make_lines(names: list[str]) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        [
            {"NAME": name, "MODE": 30, "geometry": LineString([(0, 0), (1, 1)])}
            for name in names
        ],
        crs="EPSG:4326",
    )


def _make_links(rows: list[tuple[str, int, int, int]]) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        [
            {
                "NAME": name,
                "A": a,
                "B": b,
                "SEQ": seq,
                "MODE": 30,
                "geometry": LineString([(a, 0), (b, 0)]),
            }
            for name, a, b, seq in rows
        ],
        crs="EPSG:4326",
    )


def _make_stops(rows: list[tuple[str, int, int, int]]) -> gpd.GeoDataFrame:
    return gpd.GeoDataFrame(
        [
            {
                "LINE_NAME": name,
                "N": node,
                "SEQ": seq,
                "IS_STOP": is_stop,
                "geometry": Point(node, 0),
            }
            for name, node, seq, is_stop in rows
        ],
        crs="EPSG:4326",
    )


class TransitReroutingQAQCTests(unittest.TestCase):
    def test_classify_changed_lines_detects_rerouted_removed_added_and_ignores_unchanged(self):
        before = _make_links([
            ("30_SAME", 1, 2, 1),
            ("30_REROUTE-", 3, 2, 1),
            ("30_REROUTE-", 2, 1, 2),
            ("21_5OUTA-", 5, 4, 1),
        ])
        after = _make_links([
            ("30_SAME", 1, 2, 1),
            ("30_REROUTE-", 3, 10, 1),
            ("30_REROUTE-", 10, 1, 2),
            ("30_NEW", 7, 8, 1),
        ])
        self.assertEqual(
            classify_changed_lines(before, after),
            {
                "21_5OUTA-": "removed",
                "30_NEW": "added",
                "30_REROUTE-": "rerouted",
            },
        )

    def test_compare_shapefiles_writes_gpkg_layers_and_statuses(self):
        before_links = _make_links([
            ("30_SAME", 1, 2, 1),
            ("30_BUS-", 4, 3, 1),
            ("30_BUS-", 3, 2, 2),
            ("30_BUS-", 2, 1, 3),
            ("21_OLD-", 8, 9, 1),
        ])
        after_links = _make_links([
            ("30_SAME", 1, 2, 1),
            ("30_BUS-", 4, 3, 1),
            ("30_BUS-", 3, 10, 2),
            ("30_BUS-", 10, 1, 3),
        ])
        before_stops = _make_stops([
            ("30_BUS-", 4, 1, 1),
            ("30_BUS-", 3, 2, 1),
            ("30_BUS-", 2, 3, 0),
            ("30_BUS-", 1, 4, 1),
            ("21_OLD-", 8, 1, 1),
        ])
        after_stops = _make_stops([
            ("30_BUS-", 4, 1, 1),
            ("30_BUS-", 3, 2, 1),
            ("30_BUS-", 10, 3, 0),
            ("30_BUS-", 1, 4, 1),
        ])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b_dir = root / "before"
            a_dir = root / "after"
            b_dir.mkdir()
            a_dir.mkdir()
            _make_lines(["30_SAME", "30_BUS-", "21_OLD-"]).to_file(
                b_dir / "network_trn_lines.shp"
            )
            _make_lines(["30_SAME", "30_BUS-"]).to_file(
                a_dir / "network_trn_lines.shp"
            )
            before_links.to_file(b_dir / "network_trn_links.shp")
            after_links.to_file(a_dir / "network_trn_links.shp")
            before_stops.to_file(b_dir / "network_trn_stops.shp")
            after_stops.to_file(a_dir / "network_trn_stops.shp")

            out_gpkg = root / "qaqc.gpkg"
            summary = compare_shapefiles(b_dir, a_dir, out_gpkg)

            self.assertEqual(summary["changed_lines"], 2)
            self.assertEqual(summary["lines_rerouted"], 1)
            self.assertEqual(summary["lines_removed"], 1)
            self.assertEqual(summary["links_before_rows"], 4)
            self.assertEqual(summary["links_after_rows"], 3)

            lines_diff = gpd.read_file(out_gpkg, layer="lines_diff")
            self.assertNotIn("30_SAME", set(lines_diff["NAME"]))
            self.assertEqual(
                dict(zip(lines_diff["NAME"], lines_diff["LINE_STATUS"])),
                {"30_BUS-": "rerouted", "21_OLD-": "removed"},
            )

            links_before = gpd.read_file(out_gpkg, layer="links_before")
            links_after = gpd.read_file(out_gpkg, layer="links_after")
            self.assertNotIn("30_SAME", set(links_before["NAME"]))
            self.assertNotIn("30_SAME", set(links_after["NAME"]))

            diff_stops = gpd.read_file(out_gpkg, layer="stops_diff")
            bus_stops = diff_stops[diff_stops["LINE_NAME"] == "30_BUS-"]
            self.assertTrue((bus_stops["STOP_STATUS"] == "unchanged").all())
            old_stops = diff_stops[diff_stops["LINE_NAME"] == "21_OLD-"]
            self.assertEqual(list(old_stops["STOP_STATUS"]), ["removed"])

    def test_run_qaqc_generates_before_and_after_shapefile_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qaqc_dir = root / "QAQC"
            calls = []

            def fake_cube(net_file, lin_file, out_dir, cube_to_shapefile_script=None):
                calls.append((net_file.name, lin_file.name, out_dir.name))
                out_dir.mkdir(parents=True, exist_ok=True)
                is_before = out_dir.name == "shapefiles_before"
                _make_lines(["30_BUS-"]).to_file(out_dir / "network_trn_lines.shp")
                links = (
                    _make_links([("30_BUS-", 3, 2, 1), ("30_BUS-", 2, 1, 2)])
                    if is_before
                    else _make_links([("30_BUS-", 3, 10, 1), ("30_BUS-", 10, 1, 2)])
                )
                links.to_file(out_dir / "network_trn_links.shp")
                return out_dir

            with patch("transit_rerouting_QAQC.run_cube_to_shapefile", side_effect=fake_cube):
                out_gpkg, summary = run_qaqc(
                    qaqc_dir=qaqc_dir,
                    before_net=root / "freeflow.net",
                    before_lin=root / "before.lin",
                    after_lin=root / "after.lin",
                )

            self.assertEqual(
                calls,
                [
                    ("freeflow.net", "before.lin", "shapefiles_before"),
                    ("freeflow.net", "after.lin", "shapefiles_after"),
                ],
            )
            self.assertEqual(out_gpkg, qaqc_dir / "transit_reroute_qaqc.gpkg")
            self.assertTrue(out_gpkg.exists())
            self.assertEqual(summary["lines_rerouted"], 1)


if __name__ == "__main__":
    unittest.main()
