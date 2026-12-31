import tempfile
from pathlib import Path
import unittest

import networkx as nx

from fix_missing_transit_links import (
    audit_support_files,
    fix_transit_text,
)
from parse_transit_lines import parse_transit_text
from reroute_transit_lines import (
    load_excluded_links,
    reroute_node_sequence,
    reroute_transit_text,
)


class FixMissingTransitLinksTests(unittest.TestCase):
    def _build_sample_graph(self) -> tuple[set[tuple[int, int]], nx.DiGraph]:
        # Forward path: 1 -> 2 -> 3 -> 4 -> 5 -> 6
        # Reverse path: 6 -> 5 -> 4 -> 3 exists, 3 -> 2 is MISSING, 2 -> 1 exists
        # Alternate path from stop 4 to stop 1: 4 -> 10 -> 11 -> 1
        edges = [
            (1, 2, 1.0),
            (2, 3, 1.0),
            (3, 4, 1.0),
            (4, 5, 1.0),
            (5, 6, 1.0),
            (6, 5, 1.0),
            (5, 4, 1.0),
            (4, 3, 1.0),
            (2, 1, 1.0),
            (4, 10, 0.5),
            (10, 11, 0.5),
            (11, 1, 0.5),
        ]
        graph = nx.DiGraph()
        valid = set()
        for a, b, dist in edges:
            graph.add_edge(a, b, distance=dist, ft=4)
            valid.add((a, b))
        return valid, graph

    def test_split_and_reroute_replaces_entire_stop_to_stop_segment(self):
        valid, graph = self._build_sample_graph()
        # A(1,stop) - B(-2) - C(-3) - D(4,stop) - E(-5) - F(6,stop)
        lin_text = (
            'LINE NAME="30_TEST",\n'
            '    MODE=30,\n'
            '    ONEWAY=F,\n'
            ' N= 1,\n'
            '   -2,\n'
            '   -3,\n'
            '    4,\n'
            '   -5,\n'
            '    6\n'
        )
        updated, qaqc = fix_transit_text(lin_text, valid, graph)
        df = parse_transit_text(updated)

        self.assertEqual(set(df["LINE NAME"]), {"30_TEST", "30_TEST-"})
        self.assertTrue((df["ONEWAY"] == "T").all())

        fwd_links = list(zip(df[df["LINE NAME"] == "30_TEST"].A, df[df["LINE NAME"] == "30_TEST"].B))
        rev_links = list(zip(df[df["LINE NAME"] == "30_TEST-"].A, df[df["LINE NAME"] == "30_TEST-"].B))
        self.assertEqual(fwd_links, [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6)])
        # Reverse replaces entire stop-to-stop segment 4 -> 1 with 4 -> 10 -> 11 -> 1
        self.assertEqual(rev_links, [(6, 5), (5, 4), (4, 10), (10, 11), (11, 1)])
        # Interior rerouted nodes are coded as negative non-stops
        self.assertIn("   -10,", updated)
        self.assertIn("   -11,", updated)
        self.assertEqual(len(qaqc), 1)
        self.assertEqual(qaqc[0]["action"], "split_and_reroute")
        self.assertEqual((qaqc[0]["from_stop"], qaqc[0]["to_stop"]), (4, 1))

    def test_directional_line_sets_oneway_t_without_splitting(self):
        valid, graph = self._build_sample_graph()
        lin_text = (
            'LINE NAME="21_5OUTA",\n'
            '    MODE=21,\n'
            '    OWNER="4",\n'
            ' N= 1,\n'
            '   -2,\n'
            '   -3,\n'
            '    4\n'
        )
        updated, qaqc = fix_transit_text(lin_text, valid, graph)
        df = parse_transit_text(updated)
        self.assertEqual(set(df["LINE NAME"]), {"21_5OUTA"})
        self.assertTrue((df["ONEWAY"] == "T").all())
        self.assertEqual(len(qaqc), 1)
        self.assertEqual(qaqc[0]["action"], "set_oneway_T")

    def test_adjacent_rerouted_segments_do_not_duplicate_shared_stop(self):
        # Forward 1 -> 2 -> 3 (all stops), both reverse links missing
        edges = [
            (1, 2, 1.0),
            (2, 3, 1.0),
            (3, 30, 1.0),
            (30, 2, 1.0),
            (2, 20, 1.0),
            (20, 1, 1.0),
        ]
        graph = nx.DiGraph()
        valid = set()
        for a, b, d in edges:
            graph.add_edge(a, b, distance=d, ft=4)
            valid.add((a, b))

        rev_nodes, reports = reroute_node_sequence([3, 2, 1], valid, graph)
        self.assertEqual(rev_nodes, [3, -30, 2, -20, 1])
        self.assertEqual(len(reports), 2)

    def test_standalone_reroute_handles_slr_flooded_oneway_line(self):
        # One-way bus 1 -> -2 -> -3 -> 4 where link (2, 3) is flooded/removed;
        # detour 1 -> 10 -> 11 -> 4 is available.
        edges = [
            (1, 2, 1.0),
            (3, 4, 1.0),
            (1, 10, 0.5),
            (10, 11, 0.5),
            (11, 4, 0.5),
        ]
        graph = nx.DiGraph()
        valid = set()
        for a, b, dist in edges:
            graph.add_edge(a, b, distance=dist, ft=4)
            valid.add((a, b))

        lin_text = (
            'LINE NAME="30_SLR",\n'
            '    MODE=30,\n'
            '    ONEWAY=T,\n'
            ' N= 1,\n'
            '   -2,\n'
            '   -3,\n'
            '    4\n'
        )
        updated, qaqc = reroute_transit_text(lin_text, valid, graph)
        df = parse_transit_text(updated)
        self.assertEqual(set(df["LINE NAME"]), {"30_SLR"})
        self.assertEqual(
            list(zip(df.A, df.B)), [(1, 10), (10, 11), (11, 4)]
        )
        self.assertEqual(len(qaqc), 1)
        self.assertEqual(qaqc[0]["action"], "reroute_oneway")

    def test_load_excluded_links_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "flooded.csv"
            csv_path.write_text("A,B\n10,20\n20,30\n")
            self.assertEqual(load_excluded_links(csv_path), {(10, 20), (20, 30)})

    def test_reverse_name_exceeding_12_chars_raises(self):
        valid, graph = self._build_sample_graph()
        lin_text = (
            'LINE NAME="TWELVE_CHARS",\n'
            '    MODE=30,\n'
            '    ONEWAY=F,\n'
            ' N= 1,\n'
            '   -2,\n'
            '   -3,\n'
            '    4\n'
        )
        with self.assertRaisesRegex(ValueError, "12-char"):
            fix_transit_text(lin_text, valid, graph)

    def test_support_file_audit_detects_no_removed_stops(self):
        valid, graph = self._build_sample_graph()
        lin_text = (
            'LINE NAME="30_TEST",\n'
            '    MODE=30,\n'
            '    ONEWAY=F,\n'
            ' N= 1,\n'
            '   -2,\n'
            '   -3,\n'
            '    4\n'
        )
        updated, _ = fix_transit_text(lin_text, valid, graph)
        with tempfile.TemporaryDirectory() as tmp:
            trn_dir = Path(tmp)
            (trn_dir / "transitLines.access").write_text("1 100\n4 200\n")
            audit = audit_support_files(trn_dir, {"30_TEST"}, set(), lin_text, updated)
            self.assertEqual(audit["removed_stops"], [])
            self.assertEqual(audit["support_file_line_name_hits"], {})


if __name__ == "__main__":
    unittest.main()
