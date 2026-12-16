# Copyright 2026 Cisco Systems, Inc. and its affiliates
# SPDX-License-Identifier: Apache-2.0

"""Crowded areas get more rows and block-aware ordering in config_converter."""
from __future__ import annotations

import unittest
from unittest import mock

from config_converter.src import layout
from config_converter.src.convert import _load_config_directory
from config_converter.src.config_parser import parse_all
from config_converter.src.neighbor_parser import (
    extract_neighbor_entries_from_map,
    split_show_only_texts,
)
from config_converter.src.ns_model import NSDevice, NSL1Link
from config_converter.src.stencil_mapper import map_device, map_inferred_peer
from config_converter.src.topology_mapper import SubnetCandidate, build_model, synthesize_inferred_peers

from tests.test_config_neighbors import _SAMPLE1


def _real(name, row=3):
    return NSDevice(name=name, area="segment_01", row=row, stencil=map_device(name), is_endpoint=False)


def _inferred(name, row=1):
    mapping = map_inferred_peer(name, "peer", reason="synthetic outside peer")
    return NSDevice(name=name, area="segment_01", row=row, stencil=mapping, is_endpoint=False)


def _campus():
    """Two cores, four distribution and eight access switches all on one
    row, plus 20 outside peers on two distribution switches and one dummy
    under each access switch."""
    devices, links = {}, []

    def link(a, b, n=0):
        links.append(NSL1Link(a_device=a, a_port=f"Ethernet 1/{n}", b_device=b, b_port=f"Ethernet 2/{n}"))

    for name in ("nodeq01", "nodeq02"):
        devices[name] = _real(name)
    link("nodeq01", "nodeq02", 1)
    for i in range(1, 5):
        dist = f"nodem{i:02d}"
        devices[dist] = _real(dist)
        link("nodeq01", dist, 10 + i)
        link("nodeq02", dist, 20 + i)
        for j in (1, 2):
            acc = f"nodex{i}{j}"
            devices[acc] = _real(acc)
            link(dist, acc, 30 + j)
            dummy = f"Dummy_L2_{i}{j}"
            devices[dummy] = _inferred(dummy)
            link(acc, dummy, 40)
    for k in range(1, 21):
        peer = f"OUTSIDE-{k:02d}"
        devices[peer] = _inferred(peer)
        link("nodem01", peer, 100 + k)
        link("nodem02", peer, 200 + k)
    return devices, links


class RefineCrowdedRowsTests(unittest.TestCase):
    def test_tiers_follow_depth_and_inferred_rows_sit_next_to_neighbours(self):
        devices, links = _campus()
        changed = layout.refine_crowded_rows(devices, links, crowd=12)
        self.assertEqual(changed, {"segment_01"})
        row = {n: d.row for n, d in devices.items()}
        self.assertLess(row["nodeq01"], row["nodem01"])
        self.assertLess(row["nodem01"], row["nodex11"])
        self.assertEqual(row["nodeq01"], row["nodeq02"])
        neighbours = {}
        for lk in links:
            neighbours.setdefault(lk.a_device, set()).add(lk.b_device)
            neighbours.setdefault(lk.b_device, set()).add(lk.a_device)
        for name in devices:
            if name.startswith(("Dummy_", "OUTSIDE-")):
                self.assertEqual(row[name] % 2, 1, name)
                for peer in neighbours[name]:
                    self.assertEqual(abs(row[name] - row[peer]), 1, (name, peer))
            else:
                self.assertEqual(row[name] % 2, 0, name)

    def test_outside_peers_split_above_and_below_their_row(self):
        devices, links = _campus()
        layout.refine_crowded_rows(devices, links, crowd=12)
        dist_row = devices["nodem01"].row
        rows = {devices[f"OUTSIDE-{k:02d}"].row for k in range(1, 21)}
        self.assertEqual(rows, {dist_row - 1, dist_row + 1})

    def test_area_below_threshold_is_left_alone(self):
        devices, links = _campus()
        before = {n: d.row for n, d in devices.items()}
        self.assertEqual(layout.refine_crowded_rows(devices, links, crowd=100), set())
        self.assertEqual({n: d.row for n, d in devices.items()}, before)

    def test_skipped_area_is_left_alone(self):
        devices, links = _campus()
        before = {n: d.row for n, d in devices.items()}
        self.assertEqual(layout.refine_crowded_rows(devices, links, crowd=12, skip_areas={"segment_01"}), set())
        self.assertEqual({n: d.row for n, d in devices.items()}, before)


class OrderRowsByBlocksTests(unittest.TestCase):
    def test_crossing_count(self):
        adj = {"a": {"y"}, "b": {"x"}, "x": {"b"}, "y": {"a"}}
        self.assertEqual(layout._row_pair_crossings(["a", "b"], ["x", "y"], adj), 1)
        self.assertEqual(layout._row_pair_crossings(["a", "b"], ["y", "x"], adj), 0)

    def test_same_row_pair_stays_adjacent_and_crossings_drop(self):
        upper = ["u1", "u2", "u3", "u4"]
        lower = ["l4", "l2", "l3", "l1"]
        adj = {
            "u1": {"l1", "u4"}, "u2": {"l2"}, "u3": {"l3"}, "u4": {"l4", "u1"},
            "l1": {"u1"}, "l2": {"u2"}, "l3": {"u3"}, "l4": {"u4"},
        }
        before = layout._row_pair_crossings(upper, lower, adj)
        top, bottom = layout.order_rows_by_blocks([upper, lower], adj)
        self.assertEqual(abs(top.index("u1") - top.index("u4")), 1)
        self.assertLess(layout._row_pair_crossings(top, bottom, adj), before)
        self.assertEqual(sorted(top), sorted(upper))
        self.assertEqual(sorted(bottom), sorted(lower))


class FoldInferredRowsTests(unittest.TestCase):
    def _rows(self, wrap):
        real = ["r1", "r2", "r3"]
        leaves = [f"Dummy_RT_{i}" for i in range(1, 11)]
        adj = {n: set() for n in real + leaves}
        for i, leaf in enumerate(leaves):
            parent = real[i * len(real) // len(leaves)]
            adj[leaf].add(parent)
            adj[parent].add(leaf)
        return layout.order_rows_by_blocks([real, leaves], adj, wrap=wrap, wrappable=set(leaves)), leaves

    def test_long_inferred_row_is_folded_in_parent_order(self):
        unfolded, leaves = self._rows(0)
        folded, _ = self._rows(4)
        self.assertEqual(len(folded), 1 + 3)
        self.assertEqual(folded[0], unfolded[0])
        self.assertTrue(all(len(r) <= 4 for r in folded[1:]))
        order = unfolded[1]
        for k, fold in enumerate(folded[1:]):
            self.assertEqual(fold, order[k::3])

    def test_auto_fold_matches_longest_real_row(self):
        folded, _ = self._rows(-1)
        self.assertEqual(len(folded), 2, "10 leaves stay on one row: auto width is at least 12")

    def test_rows_with_real_devices_are_never_folded(self):
        folded, _ = self._rows(2)
        self.assertEqual(folded[0], self._rows(0)[0][0])


class PackAreaRowsTests(unittest.TestCase):
    def test_wide_area_gets_its_own_row_and_the_rest_pack_below(self):
        wide = [[f"w{i:02d}" for i in range(40)]]
        small = {f"segment_{k:02d}": [[f"s{k}a"], [f"s{k}b"]] for k in range(2, 6)}
        grids = {"segment_01": wide, **small}
        rows = layout.pack_area_rows([["segment_01", *small]], grids, [])
        self.assertEqual(rows[0][0], "segment_01")
        self.assertGreater(len(rows), 1)
        self.assertLess(len(rows[0]), 1 + len(small))
        self.assertEqual(sorted(a for r in rows for a in r), sorted(grids))

    def test_equal_areas_form_a_square_block(self):
        grids = {f"segment_{k:02d}": [["a" + str(k), "b" + str(k)], ["c" + str(k)]] for k in range(1, 10)}
        rows = layout.pack_area_rows([sorted(grids)], grids, [])
        self.assertGreater(len(rows), 1)
        self.assertEqual([a for r in rows for a in r], sorted(grids))

    def test_waypoint_row_stays_on_top(self):
        grids = {"wan_wp_": [["Dummy_CL_1"]], "segment_01": [["a"]], "segment_02": [["b"]]}
        rows = layout.pack_area_rows([["wan_wp_"], ["segment_01", "segment_02"]], grids, [])
        self.assertEqual(rows[0], ["wan_wp_"])


class WanCloudTests(unittest.TestCase):
    def _wan_candidate(self):
        return [SubnetCandidate(device="EDGE-RTR01", interface="GigabitEthernet0/0")]

    def test_wan_interface_gets_its_own_peer_by_default(self):
        devices, links = synthesize_inferred_peers(
            self._wan_candidate(), {("EDGE-RTR01", "GigabitEthernet0/0"): 0.9}, {}, {},
        )
        self.assertEqual([d.name for d in devices], ["Dummy_RT_1"])
        self.assertEqual(links[0].b_device, "Dummy_RT_1")

    def test_wan_cloud_waypoint_setting_restores_the_cloud(self):
        devices, links = synthesize_inferred_peers(
            self._wan_candidate(), {("EDGE-RTR01", "GigabitEthernet0/0"): 0.9},
            {"wan_cloud_waypoint": True}, {},
        )
        self.assertEqual([d.name for d in devices], ["Dummy_CL_1"])
        self.assertEqual(devices[0].area, "wan")


class BuildModelLayoutTests(unittest.TestCase):
    def _sample1(self, cfg):
        raw = _load_config_directory(_SAMPLE1, cfg, [])
        devices, shows = split_show_only_texts(raw)
        entries, notes = extract_neighbor_entries_from_map({**devices, **shows})
        model, _maps, report = build_model(parse_all(devices), cfg, entries, notes)
        return model, report

    def test_sample1_is_not_crowded_and_keeps_its_grid(self):
        default, report = self._sample1({})
        disabled, _ = self._sample1({"crowded_row_threshold": 0})
        self.assertEqual(default.area_to_devices, disabled.area_to_devices)
        self.assertFalse(any("crowded_row_threshold" in note for note in report.notes))

    def test_no_waypoint_by_default_and_areas_on_several_rows(self):
        model, _ = self._sample1({})
        self.assertNotIn("Dummy_CL_1", model.devices)
        self.assertFalse(any(a.endswith("_wp_") for row in model.areas for a in row))
        self.assertGreater(len(model.areas), 1)
        single, _ = self._sample1({"area_packing": "single_row"})
        self.assertEqual(len(single.areas), 1)
        self.assertEqual(sorted(single.areas[0]), sorted(a for r in model.areas for a in r))

    def test_cloud_setting_brings_back_the_waypoint_row(self):
        model, _ = self._sample1({"wan_cloud_waypoint": True})
        self.assertIn("Dummy_CL_1", model.devices)
        self.assertEqual(model.areas[0], ["wan_wp_"])

    def test_low_threshold_relayers_and_reports(self):
        refine = layout.refine_crowded_rows

        def small_areas_too(*args, **kwargs):
            return refine(*args, min_real=1, **kwargs)

        with mock.patch.object(layout, "refine_crowded_rows", small_areas_too):
            model, report = self._sample1({"crowded_row_threshold": 1})
        self.assertTrue(any("crowded_row_threshold" in note for note in report.notes))
        placed = [n for grid in model.area_to_devices.values() for row in grid for n in row if n != "_AIR_"]
        self.assertEqual(sorted(placed), sorted(model.devices))


if __name__ == "__main__":
    unittest.main()
