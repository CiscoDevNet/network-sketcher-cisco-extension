# Copyright 2026 Cisco Systems, Inc. and its affiliates
# SPDX-License-Identifier: Apache-2.0

"""config_converter overlay mode follows the underlay it already built."""
from __future__ import annotations

import pathlib
import tempfile
import unittest

from config_converter.src.config_parser import parse_all
from config_converter.src.convert import main as convert_main
from config_converter.src.neighbor_parser import (
    extract_neighbor_entries_from_map,
    split_show_only_texts,
)
from config_converter.src.overlay_stitch import build_overlay_model
from config_converter.src.topology_mapper import build_model

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SAMPLE1 = _ROOT / "config_converter" / "Input_data" / "sample1"
_CFG = {"assume_fully_connected": False, "closed_environment_detection": False}


def _underlay(directory: pathlib.Path):
    from config_converter.src.convert import _load_config_directory

    raw = _load_config_directory(directory, _CFG)
    devices, shows = split_show_only_texts(raw)
    parsed = parse_all(devices)
    entries, notes = extract_neighbor_entries_from_map({**devices, **shows})
    model, _mappings, _report = build_model(parsed, _CFG, entries, notes)
    texts = {}
    for name, cfg in parsed.items():
        if cfg.source_filename in devices:
            texts[name] = devices[cfg.source_filename]
    return model, texts, parsed


class OverlayModeTests(unittest.TestCase):
    def test_default_underlay_does_not_write_an_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "ns_commands.txt"
            code = convert_main(["-i", str(_SAMPLE1), "-o", str(out)])
            self.assertEqual(code, 0)
            script = (out.parent / "ns_commands_config.txt").read_text(encoding="utf-8")
            self.assertIn("CORE-RTR01", script)
            self.assertNotIn("VRF-GW:", script)
            self.assertFalse((out.parent / "ns_commands_config_overlay.txt").exists())

    def test_overlay_mode_draws_vlan10_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "ns_commands.txt"
            code = convert_main(["-i", str(_SAMPLE1), "-o", str(out), "--mode", "overlay"])
            self.assertEqual(code, 0)
            script = (out.parent / "ns_commands_config_overlay.txt").read_text(encoding="utf-8")
            self.assertIn("NET:", script)
            self.assertIn("WEB", script)
            self.assertNotIn("DATA", script)
            self.assertIn("VRF-GW:", script)
            self.assertFalse((out.parent / "ns_commands_config.txt").exists())

    def test_evpn_net_follows_underlay_l1_and_skips_a_vlan_without_vni(self):
        model, texts, parsed = _underlay(_SAMPLE1)
        ends = {
            (lk.a_device, lk.a_port, lk.b_device, lk.b_port)
            for lk in model.l1_links
        }
        self.assertIn(("LEAF01", "Ethernet 1/49", "LEAF02", "Ethernet 1/49"), ends)
        self.assertIn(("LEAF01", "Ethernet 1/1", "HOST-WEB", "Ethernet 0"), ends)

        stencils = {name: dev.stencil for name, dev in model.devices.items()}
        result = build_overlay_model(model, stencils, texts, parsed, wanted=["evpn"])
        names = set(result.model.devices)
        nets = [name for name in names if name.startswith("NET:")]
        gateways = [name for name in names if name.startswith("VRF-GW:")]
        self.assertEqual(len(nets), 1)
        self.assertIn("WEB", nets[0])
        self.assertNotIn("DATA", nets[0])
        self.assertTrue(any(name.endswith("TENANT") for name in gateways))

        overlay_ends = {
            (lk.a_device, lk.a_port, lk.b_device, lk.b_port)
            for lk in result.model.l1_links
        }
        overlay_ends |= {(b, bp, a, ap) for a, ap, b, bp in overlay_ends}
        self.assertIn(("LEAF01", "Ethernet 1/49", "LEAF02", "Ethernet 1/49"), overlay_ends)
        host_peers = {
            peer for a, _ap, peer, _bp in overlay_ends if a == "HOST-WEB"
        }
        self.assertTrue(any(peer.startswith("NET:") for peer in host_peers))
        leaf_access = [
            lk for lk in result.model.l1_links
            if (lk.a_device, lk.a_port) == ("LEAF01", "Ethernet 1/1")
            or (lk.b_device, lk.b_port) == ("LEAF01", "Ethernet 1/1")
        ]
        self.assertEqual(leaf_access, [])


if __name__ == "__main__":
    unittest.main()
