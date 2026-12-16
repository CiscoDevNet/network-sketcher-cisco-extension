# Copyright 2026 Cisco Systems, Inc. and its affiliates
# SPDX-License-Identifier: Apache-2.0

"""CDP / LLDP neighbor tables become L1 links in config_converter."""
from __future__ import annotations

import pathlib
import tempfile
import unittest

from config_converter.src.config_parser import parse_all
from config_converter.src.convert import (
    _load_config_directory,
    _split_multi_device_blob,
    _strip_terminal_artifacts,
    main as convert_main,
)
from config_converter.src.neighbor_parser import (
    _split_prompt,
    canonical_port_name,
    classify_neighbor_command,
    extract_neighbor_entries,
    extract_neighbor_entries_from_map,
    split_show_only_texts,
)
from config_converter.src.ns_command_builder import build_command_script
from config_converter.src.ns_model import normalise_port_name
from config_converter.src.topology_mapper import build_model

_CFG = {"assume_fully_connected": False, "closed_environment_detection": False}
_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SAMPLE1 = _ROOT / "config_converter" / "Input_data" / "sample1"


def _build(texts):
    devices, shows = split_show_only_texts(texts)
    parsed = parse_all(devices)
    entries, notes = extract_neighbor_entries_from_map({**devices, **shows})
    model, _mappings, report = build_model(parsed, _CFG, entries, notes)
    return model, report, parsed


def _endpoints(model):
    found = set()
    for link in model.l1_links:
        found.add((link.a_device, link.a_port, link.b_device, link.b_port))
        found.add((link.b_device, link.b_port, link.a_device, link.a_port))
    return found


class CommandRecognitionTests(unittest.TestCase):
    def test_abbreviations_and_non_neighbor_commands(self):
        self.assertEqual(classify_neighbor_command("sh cdp neig"), ("cdp", False))
        self.assertEqual(classify_neighbor_command("sho cdp nei det"), ("cdp", True))
        self.assertEqual(classify_neighbor_command("sh lld neig"), ("lldp", False))
        self.assertEqual(
            classify_neighbor_command("show lldp neighbors detail"), ("lldp", True)
        )
        self.assertIsNone(classify_neighbor_command("sh ver"))
        self.assertIsNone(classify_neighbor_command("sh clock"))
        self.assertIsNone(classify_neighbor_command("show version"))
        self.assertIsNone(classify_neighbor_command("sh cd neig"))

    def test_four_hundred_gig_port_spelling(self):
        self.assertEqual(
            normalise_port_name("FourHundredGigE0/0/0/1"),
            "FourHundredGigE 0/0/0/1",
        )


class ParserTests(unittest.TestCase):
    def test_wrapped_nxos_row_strips_serial_and_spaced_capability(self):
        text = """
SW1#sh cdp neig
Device-ID          Local Intrfce     Hldtme Capability  Platform      Port ID
LAB-ASW(LABSERIAL)
                   mgmt0             120    R S I s     N9K-LAB        Eth1/40
SW2(LABSERIAL2)
                   Eth1/1            142    R S I s     N5K-LAB        Eth1/1
"""
        entries, notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual(notes, [])
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].remote_name, "LAB-ASW")
        self.assertIn("LABSERIAL", entries[0].raw_device_id)
        self.assertTrue(entries[0].management)
        self.assertEqual(entries[1].remote_name, "SW2")
        self.assertEqual(entries[1].local_port.strip(), "Eth1/1")
        self.assertEqual(entries[1].local_prompt, "SW1")

    def test_ios_xr_lldp_full_names_and_cdp_ignored(self):
        text = """
!! IOS XR Configuration 7.3.2
hostname R0
interface FourHundredGigE0/0/0/1
 ipv4 address 192.0.2.1 255.255.255.252
!
RP/0/RP0/CPU0:R0#show lldp neighbors
Device ID       Local Intf               Hold-time  Capability      Port ID
R1              FourHundredGigE0/0/0/1   120        R               FourHundredGigE0/0/0/1
R1              HundredGigE0/0/0/24      120        R               HundredGigE0/0/0/24
RP/0/RP0/CPU0:R0#sh cdp neig
Device ID       Local Intrfce     Holdtme    Capability  Platform  Port ID
R9              Gi0/0/0/1         120        R           IOSXRv    Gi0/0/0/1
"""
        entries, notes = extract_neighbor_entries(text, "r0")
        self.assertTrue(any("IOS-XR CDP" in note for note in notes))
        self.assertEqual({item.remote_name for item in entries}, {"R1"})
        self.assertTrue(all(item.protocol == "lldp" for item in entries))
        ports = {item.local_port.replace(" ", "") for item in entries}
        self.assertIn("FourHundredGigE0/0/0/1", ports)
        self.assertIn("HundredGigE0/0/0/24", ports)
        self.assertNotIn("R9", {item.remote_name for item in entries})

    def test_detail_block_and_mac_port(self):
        text = """
RTA#sho cdp nei det
Device ID: RTB(LABSERIAL)
Interface: GigabitEthernet0/1,  Port ID (outgoing port): GigabitEthernet0/2

RTA#sh lld neig
Device ID Local Intf Hold-time Capability Port ID
PHONE1    Gi0/2      120        B          0011.2233.4455
"""
        entries, _notes = extract_neighbor_entries(text, "rta")
        self.assertEqual(entries[0].protocol, "cdp")
        self.assertEqual(entries[0].remote_name, "RTB")
        self.assertEqual(entries[0].remote_port, "GigabitEthernet0/2")
        self.assertTrue(entries[1].mac_port)

    def test_show_version_is_not_a_neighbor_table(self):
        text = "RTA#sh ver\nCisco IOS Software, Version 15.2\n"
        entries, notes = extract_neighbor_entries(text, "rta")
        self.assertEqual(entries, [])
        self.assertEqual(notes, [])

    def test_spaced_ios_port_names(self):
        text = """
RTA#show cdp neighbors
Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID
RTB.example.com  Gig 0/1           120        R S I       ISR4451   Gig 0/2
"""
        entries, _notes = extract_neighbor_entries(text, "rta")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].remote_name, "RTB")
        self.assertEqual(entries[0].local_port, "Gig 0/1")


class LinkMergeTests(unittest.TestCase):
    def test_same_peer_on_two_ports_is_two_cables(self):
        texts = {
            "sw1": """
hostname SW1
interface Ethernet1/1
interface Ethernet1/2
interface mgmt0
SW1#sh cdp neig
Device-ID          Local Intrfce     Hldtme Capability  Platform      Port ID
LAB-ASW(LABSERIAL)
                   mgmt0             120    R S I s     N9K-LAB        Eth1/40
SW2(LABSERIAL2)
                   Eth1/1            142    R S I s     N5K-LAB        Eth1/1
SW2(LABSERIAL2)
                   Eth1/2            141    R S I s     N5K-LAB        Eth1/2
""",
            "sw2": """
hostname SW2
interface Ethernet1/1
interface Ethernet1/2
""",
            "show_sw1": """
SW1#sh lld neig
Device ID          Local Intf        Hold-time  Capability  Port ID
SW2                Eth1/1            120        B           Eth1/1
SW2                Eth1/2            120        B           Eth1/2
""",
        }
        model, report, parsed = _build(texts)
        self.assertEqual(set(parsed), {"SW1", "SW2"})
        self.assertNotIn("show_sw1", model.devices)
        self.assertNotIn("LAB-ASW", model.devices)
        self.assertFalse(any(name.startswith("Dummy_L2_") for name in model.devices))
        ends = _endpoints(model)
        self.assertIn(("SW1", "Ethernet 1/1", "SW2", "Ethernet 1/1"), ends)
        self.assertIn(("SW1", "Ethernet 1/2", "SW2", "Ethernet 1/2"), ends)
        self.assertTrue(any("not drawn" in detail and "mgmt" in detail for _src, detail in report.neighbor_rows))
        self.assertEqual(report.neighbor_l1_links, 2)

    def test_two_neighbors_on_one_port_insert_a_dummy_switch(self):
        texts = {
            "rta": "hostname RTA\ninterface GigabitEthernet0/1\n",
            "rtb": "hostname RTB\ninterface GigabitEthernet0/1\n",
            "rtc": "hostname RTC\ninterface GigabitEthernet0/1\n",
        }
        texts["rta"] += """
RTA#sh cdp neig
Device ID Local Intrfce Holdtme Capability Platform Port ID
RTB       Gi0/1         120    R S I      ISR       Gi0/1
RTC       Gi0/1         120    R S I      ISR       Gi0/1
"""
        model, report, _parsed = _build(texts)
        dummies = [name for name in model.devices if name.startswith("Dummy_L2_")]
        self.assertEqual(dummies, ["Dummy_L2_1"])
        self.assertEqual(report.neighbor_l1_links, 3)
        self.assertFalse(any(lk.a_port == "GigabitEthernet 0/1" and lk.b_port == "GigabitEthernet 0/1"
                             for lk in model.l1_links))

    def test_cdp_wins_when_lldp_disagrees_and_subnet_is_not_duplicated(self):
        texts = {
            "rta": """hostname RTA
interface GigabitEthernet0/1
 ip address 192.0.2.1 255.255.255.0
!
RTA#show cdp neighbors
Device ID Local Intrfce Holdtme Capability Platform Port ID
RTB       Gi0/1         120    R          ISR       Gi0/1
RTA#show lldp neighbors
Device ID Local Intf Hold-time Capability Port ID
RTC       Gi0/1      120        R          Gi0/1
""",
            "rtb": """hostname RTB
interface GigabitEthernet0/1
 ip address 192.0.2.2 255.255.255.0
""",
            "rtc": "hostname RTC\ninterface GigabitEthernet0/1\n",
        }
        model, report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("RTA", "GigabitEthernet 0/1", "RTB", "GigabitEthernet 0/1"), ends)
        self.assertNotIn(("RTA", "GigabitEthernet 0/1", "RTC", "GigabitEthernet 0/1"), ends)
        self.assertEqual(sum(1 for lk in model.l1_links if {lk.a_device, lk.b_device} == {"RTA", "RTB"}), 1)
        self.assertTrue(any(src == "note" and "CDP preferred" in detail for src, detail in report.neighbor_rows))

    def test_unknown_peer_becomes_a_router_placeholder(self):
        texts = {
            "rta": """hostname RTA
interface GigabitEthernet0/1
RTA#show cdp neighbors
Device ID Local Intrfce Holdtme Capability Platform Port ID
GONE      Gi0/1         120    R          ISR       Gi0/2
""",
        }
        model, _report, parsed = _build(texts)
        self.assertEqual(set(parsed), {"RTA"})
        self.assertIn("inferred", model.devices["GONE"].stencil.tags)
        self.assertEqual(model.devices["GONE"].stencil.stencil_type, "Router")
        self.assertFalse(any(name.startswith("Dummy_RT_") for name in model.devices))
        self.assertIn(
            ("RTA", "GigabitEthernet 0/1", "GONE", "GigabitEthernet 0/2"), _endpoints(model)
        )

    def test_unmatched_show_file_does_not_create_a_device(self):
        texts = {
            "rta": "hostname RTA\ninterface GigabitEthernet0/1\n",
            "orphan": """NOPE#sh cdp neig
Device ID Local Intrfce Holdtme Capability Platform Port ID
RTA       Gi0/1         120    R          ISR       Gi0/1
""",
        }
        model, report, parsed = _build(texts)
        self.assertEqual(set(parsed), {"RTA"})
        self.assertNotIn("NOPE", model.devices)
        self.assertEqual(model.l1_links, [])
        self.assertTrue(any(src == "unmatched" for src, _detail in report.neighbor_rows))

    def test_asa_cdp_ignored_and_ftd_lldp_kept(self):
        texts = {
            "fw1": """ASA Version 9.16
hostname FW1
interface GigabitEthernet0/1
 nameif inside
!
FW1#show cdp neighbors
Device ID Local Intrfce Holdtme Capability Platform Port ID
FW2       Gi0/1         120    R          ASA       Gi0/1
FW1#show lldp neighbors
Device ID Local Intf Hold-time Capability Port ID
FW2       Gi0/1      120        R          Gi0/1
""",
            "fw2": """ASA Version 9.16
hostname FW2
interface GigabitEthernet0/1
 nameif outside
!
""",
        }
        model, report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("FW1", "GigabitEthernet 0/1", "FW2", "GigabitEthernet 0/1"), ends)
        self.assertTrue(any("ASA/FTD CDP" in detail for _src, detail in report.neighbor_rows))

    def test_ios_xr_sample_draws_lldp_only(self):
        texts = {
            "r0": """
!! IOS XR Configuration 7.3.2
hostname R0
interface FourHundredGigE0/0/0/1
 ipv4 address 192.0.2.1 255.255.255.252
!
interface HundredGigE0/0/0/24
 ipv4 address 198.51.100.1 255.255.255.252
!
RP/0/RP0/CPU0:R0#show lldp neighbors
Device ID       Local Intf               Hold-time  Capability      Port ID
R1              FourHundredGigE0/0/0/1   120        R               FourHundredGigE0/0/0/1
R1              HundredGigE0/0/0/24      120        R               HundredGigE0/0/0/24
RP/0/RP0/CPU0:R0#sh cdp neig
Device ID       Local Intrfce     Holdtme    Capability  Platform  Port ID
R9              Gi0/0/0/1         120        R           IOSXRv    Gi0/0/0/1
""",
            "r1": """
!! IOS XR Configuration 7.3.2
hostname R1
interface FourHundredGigE0/0/0/1
 ipv4 address 203.0.113.1 255.255.255.252
!
interface HundredGigE0/0/0/24
 ipv4 address 203.0.113.5 255.255.255.252
""",
        }
        model, report, _parsed = _build(texts)
        self.assertNotIn("R9", model.devices)
        ends = _endpoints(model)
        self.assertIn(
            ("R0", "FourHundredGigE 0/0/0/1", "R1", "FourHundredGigE 0/0/0/1"),
            ends,
        )
        self.assertIn(("R0", "HundredGigE 0/0/0/24", "R1", "HundredGigE 0/0/0/24"), ends)
        self.assertFalse(any(name.startswith("Dummy_L2_") for name in model.devices))
        self.assertTrue(any("IOS-XR CDP" in detail for _src, detail in report.neighbor_rows))

    def test_show_tech_keeps_the_neighbor_table_with_its_device(self):
        tech = """
Building configuration...
Current configuration : 120 bytes
hostname CORE1
!
interface GigabitEthernet0/1
!
CORE1#show cdp neighbors
Device ID Local Intrfce Holdtme Capability Platform Port ID
CORE2     Gi0/1         120    R          ISR       Gi0/2
"""
        chunks = _split_multi_device_blob(tech)
        self.assertEqual(len(chunks), 1)
        model, _report, parsed = _build({
            "tech": chunks[0],
            "core2": "hostname CORE2\ninterface GigabitEthernet0/2\n",
        })
        self.assertEqual(set(parsed), {"CORE1", "CORE2"})
        self.assertIn(
            ("CORE1", "GigabitEthernet 0/1", "CORE2", "GigabitEthernet 0/2"),
            _endpoints(model),
        )

    def test_sample1_mixes_same_file_and_separate_neighbor_tables(self):
        raw = {
            path.stem: path.read_text(encoding="utf-8")
            for path in _SAMPLE1.iterdir()
            if path.suffix == ".txt"
        }
        model, report, parsed = _build(raw)
        self.assertIn("CORE-RTR01", parsed)
        self.assertIn("EDGE-RTR04", parsed)
        self.assertNotIn("show_nxos_core01", parsed)
        self.assertNotIn("show_edge_xr01", parsed)
        self.assertNotIn("show_leaf01", parsed)
        self.assertNotIn("LAB-MGMT", model.devices)
        self.assertNotIn("LAB-XR-CDP", model.devices)
        ends = _endpoints(model)
        self.assertIn(
            ("CORE-RTR01", "GigabitEthernet 0/1", "DIST-SW01", "GigabitEthernet 0/1"),
            ends,
        )
        self.assertIn(
            ("ACCESS-SW01", "GigabitEthernet 0/1", "DIST-SW01", "GigabitEthernet 0/2"),
            ends,
        )
        self.assertIn(
            ("NXOS-CORE01", "Ethernet 1/1", "EDGE-RTR04", "GigabitEthernet 0/0"),
            ends,
        )
        self.assertIn(
            ("EDGE-XR01", "GigabitEthernet 0/0/0/0", "LAB-XR-PEER", "GigabitEthernet 0/0/0/1"),
            ends,
        )
        self.assertTrue(any("not drawn" in detail and "mgmt" in detail for _src, detail in report.neighbor_rows))
        self.assertTrue(any("IOS-XR CDP" in detail for _src, detail in report.neighbor_rows))
        # Issue 7: the EVPN leaf SVIs stay virtual ports, not L1 endpoints.
        svi_ports = {(vp.device, vp.port) for vp in model.virtual_ports}
        for leaf in ("LEAF01", "LEAF02"):
            for port in ("Vlan 10", "Vlan 20"):
                self.assertIn((leaf, port), svi_ports)
        self.assertFalse(any(
            link.a_device.startswith("LEAF") and link.a_port.startswith("Vlan")
            or link.b_device.startswith("LEAF") and link.b_port.startswith("Vlan")
            for link in model.l1_links
        ))

    def test_converter_writes_neighbor_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "ns_commands.txt"
            code = convert_main(["-i", str(_SAMPLE1), "-o", str(out)])
            self.assertEqual(code, 0)
            report = (out.parent / "config_report.md").read_text(encoding="utf-8")
        self.assertIn("## Neighbor links (CDP / LLDP)", report)
        self.assertIn("Ethernet 1/1", report)
        self.assertIn("IOS-XR CDP", report)
        self.assertNotIn("bgl18", report)


_DETAIL = """
{host}#show cdp neighbors detail
-------------------------
Device ID: {peer}
Entry address(es):
Platform: cisco WS-C3850-24T,  Capabilities: Switch IGMP
Interface: {local},  Port ID (outgoing port): {remote}
Holdtime : 150 sec
-------------------------
Device ID: {peer}
Entry address(es):
Platform: cisco WS-C3850-24T,  Capabilities: Switch IGMP
Interface: {local2},  Port ID (outgoing port): {remote2}
Holdtime : 150 sec
"""


class DetailCommaTests(unittest.TestCase):
    """Issue 6: ``Interface: Te1/0/1,`` keeps no comma and links are not doubled."""

    def test_trailing_comma_is_not_part_of_the_interface(self):
        text = _DETAIL.format(
            host="SW1", peer="SW2",
            local="TenGigabitEthernet1/0/1", remote="TenGigabitEthernet1/0/1",
            local2="TenGigabitEthernet1/0/2", remote2="TenGigabitEthernet1/0/2",
        )
        entries, _notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual(len(entries), 2)
        for entry in entries:
            self.assertFalse(entry.local_port.endswith(","))
            self.assertFalse(entry.remote_port.endswith(","))

    def test_both_directions_give_one_link_per_cable(self):
        def config(host: str, peer: str) -> str:
            return (
                f"hostname {host}\n"
                "interface TenGigabitEthernet1/0/1\n"
                "interface TenGigabitEthernet1/0/2\n"
                + _DETAIL.format(
                    host=host, peer=peer,
                    local="TenGigabitEthernet1/0/1", remote="TenGigabitEthernet1/0/1",
                    local2="TenGigabitEthernet1/0/2", remote2="TenGigabitEthernet1/0/2",
                )
            )

        model, report, _parsed = _build({"sw1": config("SW1", "SW2"), "sw2": config("SW2", "SW1")})
        self.assertEqual(len(model.l1_links), 2)
        for link in model.l1_links:
            self.assertFalse(link.a_port.endswith(","))
            self.assertFalse(link.b_port.endswith(","))
        self.assertEqual(report.neighbor_l1_links, 2)


def _svi_lab(with_cdp: bool) -> dict:
    """Three switches whose Vlan10 SVIs share one subnet (Issue 7)."""
    layout = {
        "CORE1": ("198.51.100.1", [("CORE2", "GigabitEthernet0/1", "GigabitEthernet0/1"),
                                   ("ACC1", "GigabitEthernet0/2", "GigabitEthernet0/1")]),
        "CORE2": ("198.51.100.2", [("CORE1", "GigabitEthernet0/1", "GigabitEthernet0/1"),
                                   ("ACC1", "GigabitEthernet0/2", "GigabitEthernet0/2")]),
        "ACC1": ("198.51.100.3", [("CORE1", "GigabitEthernet0/1", "GigabitEthernet0/2"),
                                  ("CORE2", "GigabitEthernet0/2", "GigabitEthernet0/2")]),
    }
    texts = {}
    for host, (ip, rows) in layout.items():
        text = (
            f"hostname {host}\nvlan 10\n"
            f"interface Vlan10\n ip address {ip} 255.255.255.0\n"
            "interface GigabitEthernet0/1\n switchport mode trunk\n"
            "interface GigabitEthernet0/2\n switchport mode trunk\n"
        )
        if with_cdp:
            text += (
                f"{host}#show cdp neighbors\n"
                "Device-ID        Local Intrfce  Holdtme  Capability  Platform   Port ID\n"
            )
            for peer, local, remote in rows:
                text += f"{peer}  {local}  150  R S I  WS-C3850  {remote}\n"
        texts[host.lower()] = text
    return texts


class CoveredSviTests(unittest.TestCase):
    """Issue 7: SVIs of CDP/LLDP-covered devices stay virtual ports."""

    def test_svis_are_virtual_ports_when_neighbor_data_covers_the_devices(self):
        model, report, _parsed = _build(_svi_lab(True))
        self.assertFalse(any(
            "Vlan" in port for link in model.l1_links for port in (link.a_port, link.b_port)
        ))
        self.assertFalse(any(name.startswith("Dummy_") for name in model.devices))
        self.assertEqual(
            {(vp.device, vp.port) for vp in model.virtual_ports},
            {("CORE1", "Vlan 10"), ("CORE2", "Vlan 10"), ("ACC1", "Vlan 10")},
        )
        self.assertEqual(
            {(ip.device, ip.port) for ip in model.ip_assignments if ip.port == "Vlan 10"},
            {("CORE1", "Vlan 10"), ("CORE2", "Vlan 10"), ("ACC1", "Vlan 10")},
        )
        self.assertTrue(any(src == "SVI" for src, _detail in report.neighbor_rows))
        self.assertTrue(any("kept as a virtual port" in detail for _src, detail in report.neighbor_rows))

    def test_without_neighbor_data_svis_still_match_by_subnet(self):
        model, report, _parsed = _build(_svi_lab(False))
        self.assertTrue(any(
            "Vlan" in port for link in model.l1_links for port in (link.a_port, link.b_port)
        ))
        self.assertEqual(report.neighbor_l1_links, 0)
        self.assertFalse(any(src == "SVI" for src, _detail in report.neighbor_rows))


_ROW1 = "SW2                GigabitEthernet0/1   150  R S I  WS-C3850  GigabitEthernet0/1"
_ROW2 = "SW2                GigabitEthernet0/2   150  R S I  WS-C3850  GigabitEthernet0/2"
_HEADER = "Device-ID          Local Intrfce     Holdtme    Capability  Platform  Port ID"
_SW1_CONFIG = "hostname SW1\ninterface GigabitEthernet0/1\ninterface GigabitEthernet0/2\n"
_SW2_CONFIG = "hostname SW2\ninterface GigabitEthernet0/1\ninterface GigabitEthernet0/2\n"


def _sw1_log(between: str) -> str:
    """SW1 config with a CDP table; ``between`` separates the two rows."""
    return f"{_SW1_CONFIG}SW1#show cdp neighbors\n{_HEADER}\n{_ROW1}\n{between}{_ROW2}\n"


def _load_texts(files: dict) -> dict:
    """Write ``{name: bytes}`` to a temp directory and load it as the converter does."""
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files.items():
            (pathlib.Path(tmp) / name).write_bytes(data)
        return _load_config_directory(pathlib.Path(tmp), {})


class PagerArtifactTests(unittest.TestCase):
    """A captured session keeps ``--More--`` and its erase sequence."""

    _EXPECTED = {
        ("SW1", "GigabitEthernet 0/1", "SW2", "GigabitEthernet 0/1"),
        ("SW1", "GigabitEthernet 0/2", "SW2", "GigabitEthernet 0/2"),
    }

    def _links(self, sw1_text: str) -> set:
        raw = _load_texts({
            "sw1.txt": sw1_text.encode("utf-8"),
            "sw2.txt": _SW2_CONFIG.encode("utf-8"),
        })
        model, _report, _parsed = _build(raw)
        return {e for e in _endpoints(model) if e[0] == "SW1"}

    def test_clean_text_is_unchanged(self):
        text = "interface Gi0/1\n ip address 192.0.2.1 255.255.255.0\n"
        self.assertEqual(_strip_terminal_artifacts(text), text)

    def test_backspace_erase_keeps_the_next_row(self):
        erase = "\x08" * 10 + " " * 10 + "\x08" * 10
        self.assertEqual(self._links(_sw1_log(f" --More-- {erase}")), self._EXPECTED)

    def test_carriage_return_erase_keeps_the_next_row(self):
        self.assertEqual(self._links(_sw1_log(" --More-- \r" + " " * 10 + "\r")), self._EXPECTED)

    def test_asa_style_prompt_on_its_own_line(self):
        self.assertEqual(self._links(_sw1_log("<--- More --->\n")), self._EXPECTED)

    def test_ansi_escapes_are_removed_and_indentation_is_kept(self):
        erase = "\x08" * 3 + " " * 3 + "\x08" * 3
        text = f"\x1b[0m --More-- {erase} ip address 192.0.2.1 255.255.255.0\n"
        self.assertEqual(_strip_terminal_artifacts(text), " ip address 192.0.2.1 255.255.255.0\n")


class FileEncodingTests(unittest.TestCase):
    """UTF-16 captures (PowerShell 5 ``>``) are read, and a skip is reported."""

    def test_utf16_variants_are_read(self):
        text = _SW1_CONFIG
        files = {
            "le_bom.txt": text.encode("utf-16"),
            "be_bom.txt": b"\xfe\xff" + text.replace("SW1", "SW3").encode("utf-16-be"),
            "no_bom.txt": text.replace("SW1", "SW4").encode("utf-16-le"),
        }
        raw = _load_texts(files)
        self.assertEqual(set(raw), {"le_bom", "be_bom", "no_bom"})
        self.assertEqual(raw["le_bom"], text)
        self.assertIn("hostname SW3", raw["be_bom"])
        self.assertIn("hostname SW4", raw["no_bom"])

    def test_skipped_files_are_listed_with_a_reason(self):
        skipped = []
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            (base / "ok.txt").write_text(_SW1_CONFIG, encoding="utf-8")
            (base / "empty.txt").write_text("  \n", encoding="utf-8")
            (base / "blob.dat").write_bytes(b"\x00\x01\x02\xff" * 64)
            (base / "pic.png").write_bytes(b"\x89PNG")
            raw = _load_config_directory(base, {}, skipped)
        self.assertEqual(set(raw), {"ok"})
        joined = "\n".join(skipped)
        self.assertIn("empty.txt: skipped, is empty", joined)
        self.assertIn("blob.dat: skipped", joined)
        self.assertIn("pic.png: skipped, a binary file type", joined)


class CommandAndPromptTests(unittest.TestCase):
    def test_do_prefix_is_ignored(self):
        self.assertEqual(classify_neighbor_command("do show cdp neighbors"), ("cdp", False))
        self.assertEqual(classify_neighbor_command("do sh lldp neighbors detail"), ("lldp", True))
        self.assertIsNone(classify_neighbor_command("do show lldp neighbours"))
        self.assertIsNone(classify_neighbor_command("do show version"))

    def test_do_show_with_and_without_a_prompt(self):
        table = f"{_HEADER}\n{_ROW1}\n"
        for first in ("SW1(config)#do show cdp neighbors", "do show cdp neighbors"):
            entries, _notes = extract_neighbor_entries(f"{first}\n{table}", "sw1")
            self.assertEqual(len(entries), 1, first)

    def test_hostname_may_start_with_a_digit(self):
        self.assertEqual(_split_prompt("1stfloor-sw#show cdp neighbors")[0], "1stfloor-sw")
        self.assertIsNone(_split_prompt("10.0.0.1#show cdp neighbors"))
        self.assertIsNone(_split_prompt("12#"))

    def test_digit_hostname_selects_the_local_device(self):
        texts = {
            "a": (
                "hostname 1stfloor-sw\ninterface GigabitEthernet0/1\n"
                "1stfloor-sw#show cdp neighbors\n"
                f"{_HEADER}\n"
                "2ndfloor-sw        GigabitEthernet0/1   150  R S I  WS-C3850  GigabitEthernet0/1\n"
            ),
            "b": "hostname 2ndfloor-sw\ninterface GigabitEthernet0/1\n",
        }
        model, _report, _parsed = _build(texts)
        self.assertIn(
            ("1stfloor-sw", "GigabitEthernet 0/1", "2ndfloor-sw", "GigabitEthernet 0/1"),
            _endpoints(model),
        )


_IOS_SUMMARY = """show cdp neighbors
Capability Codes: R - Router, T - Trans Bridge, B - Source Route Bridge
                  S - Switch, H - Host, I - IGMP, r - Repeater, P - Phone,
                  D - Remote, C - CVTA, M - Two-port Mac Relay

Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID
DIST-B.example.com
                 Ten 1/0/9         156              S I   WS-C3850  Ten 1/1/2
EDGE-C(LABSERIAL)
                 Fas 0/1           171             R S I  ISR4451   Eth 1/7
CORE-D.example.com
                 For 1/1/1         143             R S I  C9500-24Q For 1/1/2
SPINE-E
                 Hun 1/0/49        137             R S I  C9500-32C Hun 1/0/50

Total entries displayed: 4
"""


class ThreeLetterAbbreviationTests(unittest.TestCase):
    """IOS summary tables abbreviate ports to three letters (``Ten 1/0/9``)."""

    def test_three_letter_ports_are_normalised(self):
        self.assertEqual(normalise_port_name("Ten1/0/9"), "TenGigabitEthernet 1/0/9")
        self.assertEqual(normalise_port_name("For1/1/1"), "FortyGigabitEthernet 1/1/1")
        self.assertEqual(normalise_port_name("Hun1/0/49"), "HundredGigE 1/0/49")
        self.assertEqual(normalise_port_name("Fou0/0/0/1"), "FourHundredGigE 0/0/0/1")
        self.assertEqual(canonical_port_name("Ten 2/3"), "TenGigabitEthernet 2/3")
        self.assertEqual(canonical_port_name("Fas 0/1"), "FastEthernet 0/1")

    def test_summary_rows_with_three_letter_ports_are_read(self):
        entries, notes = extract_neighbor_entries(_IOS_SUMMARY, "dist-a")
        self.assertEqual(notes, [])
        found = {
            (e.remote_name, canonical_port_name(e.local_port), canonical_port_name(e.remote_port))
            for e in entries
        }
        self.assertEqual(found, {
            ("DIST-B", "TenGigabitEthernet 1/0/9", "TenGigabitEthernet 1/1/2"),
            ("EDGE-C", "FastEthernet 0/1", "Ethernet 1/7"),
            ("CORE-D", "FortyGigabitEthernet 1/1/1", "FortyGigabitEthernet 1/1/2"),
            ("SPINE-E", "HundredGigE 1/0/49", "HundredGigE 1/0/50"),
        })

    def test_ten_gig_link_between_input_devices(self):
        table = (
            "show cdp neighbors\n"
            "Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID\n"
            "{peer}.example.com\n"
            "                 Ten 1/0/9         156              S I   WS-C3850  Ten 1/0/9\n"
        )
        texts = {
            "dist-a": "hostname DIST-A\ninterface TenGigabitEthernet1/0/9\n" + table.format(peer="DIST-B"),
            "dist-b": "hostname DIST-B\ninterface TenGigabitEthernet1/0/9\n" + table.format(peer="DIST-A"),
        }
        model, report, _parsed = _build(texts)
        self.assertEqual(
            [(lk.a_device, lk.a_port, lk.b_device, lk.b_port) for lk in model.l1_links
             if {lk.a_device, lk.b_device} == {"DIST-A", "DIST-B"}],
            [("DIST-A", "TenGigabitEthernet 1/0/9", "DIST-B", "TenGigabitEthernet 1/0/9")],
        )
        self.assertFalse(any(name.startswith("Dummy_") for name in model.devices))
        self.assertEqual(report.neighbor_l1_links, 1)


_SUMMARY_HEADER = "Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID"


class MultiGigPortTests(unittest.TestCase):
    """mGig and unlisted port types keep a space between type and number."""

    def test_mgig_and_unlisted_types_are_spaced(self):
        cases = {
            "TwoGigabitEthernet1/0/1": "TwoGigabitEthernet 1/0/1",
            "FiveGigabitEthernet1/0/2": "FiveGigabitEthernet 1/0/2",
            "AppGigabitEthernet1/0/1": "AppGigabitEthernet 1/0/1",
            "Two1/0/1": "TwoGigabitEthernet 1/0/1",
            "Fiv1/0/2": "FiveGigabitEthernet 1/0/2",
            "App1/0/1": "AppGigabitEthernet 1/0/1",
            "TF0/0/0/1": "TwentyFiveGigE 0/0/0/1",
            "Cellular0/1/0": "Cellular 0/1/0",
            "Cellular 0/1/0": "Cellular 0/1/0",
            "Null0": "Null 0",
        }
        for raw, expected in cases.items():
            self.assertEqual(normalise_port_name(raw), expected, raw)

    def test_mgig_interfaces_are_physical(self):
        parsed = parse_all({"a": (
            "hostname SW-A\ninterface TwoGigabitEthernet1/0/1\n"
            "interface FiveGigabitEthernet1/0/2\ninterface FourHundredGigE0/0/0/1\n"
        )})
        kinds = {name: iface.kind for name, iface in parsed["SW-A"].interfaces.items()}
        self.assertEqual(set(kinds.values()), {"physical"})

    def test_mgig_subnet_link_has_spaced_port_names(self):
        texts = {
            "a": ("hostname SW-A\ninterface TwoGigabitEthernet1/0/1\n no switchport\n"
                  " ip address 10.0.0.1 255.255.255.252\n"),
            "b": ("hostname SW-B\ninterface FiveGigabitEthernet1/0/1\n no switchport\n"
                  " ip address 10.0.0.2 255.255.255.252\n"),
        }
        model, _report, _parsed = _build(texts)
        self.assertIn(
            ("SW-A", "TwoGigabitEthernet 1/0/1", "SW-B", "FiveGigabitEthernet 1/0/1"),
            _endpoints(model),
        )
        script = build_command_script(model).text()
        self.assertNotIn("TwoGigabitEthernet1/0/1", script)
        self.assertNotIn("FiveGigabitEthernet1/0/1", script)


class UnreadRowTests(unittest.TestCase):
    """A row whose ports cannot be read is reported and does not shift the table."""

    def test_unread_row_is_reported_and_next_row_keeps_its_device(self):
        text = (
            "SW1#show cdp neighbors\n"
            f"{_SUMMARY_HEADER}\n"
            "SW3              Cel 0/1/0         120        R S I       ISR4451   Cel 0/1/0\n"
            "DEV4\n"
            "                 Gig 1/0/4         120        R S I       ISR4451   Gig 0/1\n"
        )
        entries, notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual([(e.remote_name, e.local_port) for e in entries], [("DEV4", "Gig 1/0/4")])
        self.assertEqual(len(notes), 1)
        self.assertIn("ports could not be read", notes[0])
        self.assertIn("SW3", notes[0])

    def test_row_with_one_readable_port_is_reported(self):
        text = (
            "SW1#show cdp neighbors\n"
            f"{_SUMMARY_HEADER}\n"
            "AP9              Wl 0/1/0          120        T B I       AIR-AP    Gig 0\n"
        )
        entries, notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual(entries, [])
        self.assertEqual(len(notes), 1)

    def test_detail_entry_without_port_id_is_reported(self):
        text = (
            "SW1#show cdp neighbors detail\n"
            "Device ID: SW2\n"
            "Interface: GigabitEthernet0/1\n"
        )
        entries, notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual(entries, [])
        self.assertTrue(any("Port ID ?" in note for note in notes))

    def test_unread_rows_reach_the_report(self):
        texts = {
            "sw1": (
                "hostname SW1\ninterface GigabitEthernet1/0/4\n"
                "SW1#show cdp neighbors\n"
                f"{_SUMMARY_HEADER}\n"
                "SW3              Cel 0/1/0         120        R S I       ISR4451   Cel 0/1/0\n"
            ),
        }
        _model, report, _parsed = _build(texts)
        self.assertTrue(any(
            src == "ignored" and "could not be read" in detail for src, detail in report.neighbor_rows
        ))


class DeviceIdColumnTests(unittest.TestCase):
    """A device ID that looks like a port name is not read as the local port."""

    def test_port_like_device_ids(self):
        text = (
            "SW1#show cdp neighbors\n"
            f"{_SUMMARY_HEADER}\n"
            "App01            Gig 1/0/1         120        R S I       ISR4451   Gig 0/1\n"
            "TF1              Gig 1/0/2         120        R S I       ISR4451   Gig 0/2\n"
            "core-Te1.lab     Gig 1/0/3         120        R S I       ISR4451   Gig 0/3\n"
        )
        entries, notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual(notes, [])
        self.assertEqual(
            [(e.remote_name, e.local_port, e.remote_port) for e in entries],
            [("App01", "Gig 1/0/1", "Gig 0/1"),
             ("TF1", "Gig 1/0/2", "Gig 0/2"),
             ("core-Te1", "Gig 1/0/3", "Gig 0/3")],
        )


class MoreAbbreviationTests(unittest.TestCase):
    """``Two`` / ``Fiv`` / ``App`` in CDP, ``TF`` in IOS-XR LLDP."""

    def test_cdp_and_xr_abbreviations(self):
        text = (
            "SW1#show cdp neighbors\n"
            f"{_SUMMARY_HEADER}\n"
            "AP1              Two 1/0/1         120        T B I       C9130AXI- Gig 0\n"
            "SW2              Fiv 1/0/2         120        S I         C9300-48U Fiv 1/0/2\n"
            "RP/0/RP0/CPU0:R0#show lldp neighbors\n"
            "Device ID       Local Intf               Hold-time  Capability      Port ID\n"
            "R1              TF0/0/0/1                120        R               TF0/0/0/2\n"
        )
        entries, notes = extract_neighbor_entries(text, "sw1")
        self.assertEqual(notes, [])
        found = {
            (e.remote_name, canonical_port_name(e.local_port), canonical_port_name(e.remote_port))
            for e in entries
        }
        self.assertEqual(found, {
            ("AP1", "TwoGigabitEthernet 1/0/1", "GigabitEthernet 0"),
            ("SW2", "FiveGigabitEthernet 1/0/2", "FiveGigabitEthernet 1/0/2"),
            ("R1", "TwentyFiveGigE 0/0/0/1", "TwentyFiveGigE 0/0/0/2"),
        })


def _lldp_pair(sw1_extra: str = "") -> dict:
    """SW1 lists SW2 on ``Tw1/0/3`` and an unknown AP on ``Fi1/0/4`` in LLDP."""
    return {
        "sw1": (
            "hostname SW1\ninterface TwoGigabitEthernet1/0/3\n"
            "interface FiveGigabitEthernet1/0/4\n" + sw1_extra +
            "SW1#show lldp neighbors\n"
            "Device ID           Local Intf     Hold-time  Capability      Port ID\n"
            "SW2                 Tw1/0/3        120        B,R             Tw1/0/3\n"
            "AP7                 Fi1/0/4        120        B               Gi0\n"
        ),
        "sw2": "hostname SW2\ninterface TwoGigabitEthernet1/0/3\n",
    }


class ConfigMatchedAbbreviationTests(unittest.TestCase):
    """``Tw`` is TwoGigabitEthernet; ``Fi`` and ``F`` are resolved per device."""

    def test_unique_match_is_drawn_with_the_config_name(self):
        model, _report, _parsed = _build(_lldp_pair())
        ends = _endpoints(model)
        self.assertIn(("SW1", "TwoGigabitEthernet 1/0/3", "SW2", "TwoGigabitEthernet 1/0/3"), ends)
        self.assertIn(("SW1", "FiveGigabitEthernet 1/0/4", "AP7", "GigabitEthernet 0"), ends)

    def test_tw_is_two_gig_next_to_a_twenty_five_gig_port(self):
        model, _report, _parsed = _build(_lldp_pair("interface TwentyFiveGigE1/0/3\n"))
        self.assertIn(
            ("SW1", "TwoGigabitEthernet 1/0/3", "SW2", "TwoGigabitEthernet 1/0/3"),
            _endpoints(model),
        )

    def test_fi_with_two_candidates_is_reported_not_drawn(self):
        model, report, _parsed = _build(_lldp_pair("interface FiftyGigE1/0/4\n"))
        self.assertFalse(any(
            e[0] == "SW1" and e[2].startswith("Dummy_RT_") for e in _endpoints(model)
        ))
        self.assertTrue(any(
            "Fi1/0/4 matches no single interface on SW1" in detail
            for _src, detail in report.neighbor_rows
        ))

    def test_peer_os_without_the_token_is_reported_not_drawn(self):
        texts = _lldp_pair()
        texts["sw1"] += "SW2                 Gi1/0/5        120        B,R             F0/0/0/3\n"
        texts["sw2"] = "hostname SW2\ninterface GigabitEthernet1/0/3\n"
        model, report, _parsed = _build(texts)
        self.assertFalse(any(
            "GigabitEthernet 1/0/5" in (link.a_port, link.b_port) for link in model.l1_links
        ))
        self.assertTrue(any(
            "port F0/0/0/3 matches no single interface on SW2" in detail
            for _src, detail in report.neighbor_rows
        ))


class HighSpeedPortNameTests(unittest.TestCase):
    """25G-800G, Serial and IOS-XR ``Mg`` names in configs and neighbor tables."""

    def test_names_and_abbreviations_are_normalised(self):
        cases = {
            "Twe1/1/1": "TwentyFiveGigE 1/1/1",
            "TF0/0/0/24": "TwentyFiveGigE 0/0/0/24",
            "TwentyFiveGigabitEthernet1/0/1": "TwentyFiveGigE 1/0/1",
            "Tw1/0/1": "TwoGigabitEthernet 1/0/1",
            "Two1/0/1": "TwoGigabitEthernet 1/0/1",
            "Fif1/0/35": "FiftyGigE 1/0/35",
            "FiftyGigE1/0/35": "FiftyGigE 1/0/35",
            "FiftyGigabitEthernet1/0/35": "FiftyGigE 1/0/35",
            "TH0/0/0/1": "TwoHundredGigE 0/0/0/1",
            "TwoHundredGigE0/0/0/1": "TwoHundredGigE 0/0/0/1",
            "Fou1/0/27": "FourHundredGigE 1/0/27",
            "FH0/0/0/0": "FourHundredGigE 0/0/0/0",
            "FourHundredGig1/0/31": "FourHundredGigE 1/0/31",
            "EH0/0/0/13": "EightHundredGigE 0/0/0/13",
            "Eig0/0/0/13": "EightHundredGigE 0/0/0/13",
            "EightHundredGigE0/0/0/13": "EightHundredGigE 0/0/0/13",
            "HundredGigabitEthernet1/0/1": "HundredGigE 1/0/1",
            "Ap1/0/1": "AppGigabitEthernet 1/0/1",
            "Ser0/0/0": "Serial 0/0/0",
            "Mg0/RP0/CPU0/0": "MgmtEth 0/0/0/0",
            "Fi1/0/4": "Fi 1/0/4",
            "F0/0/0/1": "F 0/0/0/1",
            "Te1/1": "TenGigabitEthernet 1/1",
            "mgmt0": "mgmt 0",
            "Po10": "Port-channel 10",
            "BE100": "Bundle-Ether 100",
        }
        for raw, expected in cases.items():
            self.assertEqual(normalise_port_name(raw), expected, raw)
        self.assertEqual(canonical_port_name("Fif 1/0/35"), "FiftyGigE 1/0/35")
        self.assertEqual(canonical_port_name("Eig 0/0/0/13"), "EightHundredGigE 0/0/0/13")

    def test_high_speed_interfaces_are_physical(self):
        parsed = parse_all({"a": (
            "hostname R-A\ninterface FiftyGigE1/0/35\ninterface TwoHundredGigE0/0/0/1\n"
            "interface EightHundredGigE0/0/0/13\ninterface FourHundredGigE1/0/27\n"
        )})
        kinds = {name: iface.kind for name, iface in parsed["R-A"].interfaces.items()}
        self.assertEqual(set(kinds.values()), {"physical"})

    def _found(self, text: str) -> set:
        entries, notes = extract_neighbor_entries(text, "dev")
        self.assertEqual(notes, [])
        return {
            (e.remote_name, canonical_port_name(e.local_port),
             canonical_port_name(e.remote_port), e.management)
            for e in entries
        }

    def test_ios_serial_and_ios_xe_fifty_gig_rows(self):
        self.assertEqual(self._found(
            "R2#show cdp neighbors\n"
            f"{_SUMMARY_HEADER}\n"
            "R1               Ser 0/0/0         152             R S I  CISCO1941 Ser 0/0/1\n"
        ), {("R1", "Serial 0/0/0", "Serial 0/0/1", False)})
        self.assertEqual(self._found(
            "C9500X-A#show lldp neighbors\n"
            "Device ID           Local Intf     Hold-time  Capability      Port ID\n"
            "CORE-B              Fif1/0/35      120        B,R             Fif1/0/36\n"
        ), {("CORE-B", "FiftyGigE 1/0/35", "FiftyGigE 1/0/36", False)})

    def test_ios_xr_short_names_and_management_row(self):
        self.assertEqual(self._found(
            "RP/0/RP0/CPU0:PE1#show lldp neighbors\n"
            "Device ID       Local Intf               Hold-time  Capability      Port ID\n"
            "PE2             TH0/0/0/1                120        R               TH0/0/0/2\n"
            "PE3             EH0/0/0/13               120        R               EH0/0/0/14\n"
            "PE4             FH0/0/0/5                120        R               F0/0/0/6\n"
            "OOB-SW          Mg0/RP0/CPU0/0           120        N/A             Gi1/0/48\n"
        ), {
            ("PE2", "TwoHundredGigE 0/0/0/1", "TwoHundredGigE 0/0/0/2", False),
            ("PE3", "EightHundredGigE 0/0/0/13", "EightHundredGigE 0/0/0/14", False),
            ("PE4", "FourHundredGigE 0/0/0/5", "F 0/0/0/6", False),
            ("OOB-SW", "MgmtEth 0/0/0/0", "GigabitEthernet 1/0/48", True),
        })

    def test_nxos_cdp_with_full_peer_port_names(self):
        self.assertEqual(self._found(
            "N9K-A#show cdp neighbors\n"
            "Device-ID              Local Intrfce  Hldtme Capability  Platform      Port ID\n"
            "C9500X-A(LABSERIAL)    Eth1/1         170    R S I s     C9500X-28C8D  FiftyGigE1/0/35\n"
            "XR-PE(LABSERIAL2)      Eth1/2         170    R           8201          TwoHundredGigE0/0/0/1\n"
            "XR-PE8(LABSERIAL3)     Eth1/3         170    R           8122          EightHundredGigE0/0/0/13\n"
        ), {
            ("C9500X-A", "Ethernet 1/1", "FiftyGigE 1/0/35", False),
            ("XR-PE", "Ethernet 1/2", "TwoHundredGigE 0/0/0/1", False),
            ("XR-PE8", "Ethernet 1/3", "EightHundredGigE 0/0/0/13", False),
        })

    def test_ios_xr_management_row_is_reported_as_management(self):
        texts = {
            "pe1": (
                "!! IOS XR Configuration 7.11.1\nhostname PE1\n"
                "interface MgmtEth0/RP0/CPU0/0\n ipv4 address 192.0.2.10 255.255.255.0\n!\n"
                "RP/0/RP0/CPU0:PE1#show lldp neighbors\n"
                "Device ID       Local Intf               Hold-time  Capability      Port ID\n"
                "OOB-SW          Mg0/RP0/CPU0/0           120        N/A             Gi1/0/48\n"
            ),
        }
        model, report, _parsed = _build(texts)
        self.assertEqual(report.neighbor_l1_links, 0)
        self.assertTrue(any(
            detail.startswith("management, not drawn: PE1 MgmtEth 0/0/0/0")
            for _src, detail in report.neighbor_rows
        ))
        self.assertFalse(any("could not be read" in detail for _src, detail in report.neighbor_rows))


_IOS_XE = "version 17.9\nhostname {host}\n"
_IOS_XR = "!! IOS XR Configuration 7.11.1\nhostname {host}\n"


class AmbiguousPortTests(unittest.TestCase):
    """``Two`` / ``Fi`` / ``F`` follow the config, then the OS, then the number."""

    def test_two_is_two_gig_locally_and_two_hundred_gig_on_an_ios_xr_peer(self):
        texts = {
            "sw1": (
                _IOS_XE.format(host="SW1")
                + "interface TwoGigabitEthernet1/0/4\ninterface FourHundredGigE1/0/27\n"
                "SW1#show cdp neighbors\n"
                f"{_SUMMARY_HEADER}\n"
                "AP1              Two 1/0/4         120        R T         CW9164I-E Gig 0\n"
                "PE1.example.com  Fou 1/0/27        120        R           8201      Two 0/0/0/1\n"
                "PE2.example.com  Two 1/0/5         120        R           8201      Two 0/0/0/2\n"
            ),
            "pe1": _IOS_XR.format(host="PE1") + "interface TwoHundredGigE0/0/0/1\n!\n",
            "pe2": _IOS_XR.format(host="PE2") + "interface HundredGigE0/0/0/9\n!\n",
        }
        model, _report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("SW1", "TwoGigabitEthernet 1/0/4", "AP1", "GigabitEthernet 0"), ends)
        self.assertIn(("SW1", "FourHundredGigE 1/0/27", "PE1", "TwoHundredGigE 0/0/0/1"), ends)
        self.assertIn(("SW1", "TwoGigabitEthernet 1/0/5", "PE2", "TwoHundredGigE 0/0/0/2"), ends)

    def test_fi_is_five_gig_on_ios_xe_and_fifty_gig_on_ios_xr(self):
        lldp = "Device ID           Local Intf     Hold-time  Capability      Port ID\n"
        texts = {
            "sw1": (
                _IOS_XE.format(host="SW1") + "interface FiveGigabitEthernet1/0/4\n"
                f"SW1#show lldp neighbors\n{lldp}"
                "SW2                 Fi1/0/4        120        B,R             Fi1/0/6\n"
            ),
            "sw2": _IOS_XE.format(host="SW2") + "interface FiveGigabitEthernet1/0/6\n",
            "r1": (
                _IOS_XR.format(host="R1") + "interface FiftyGigE0/0/0/2\n!\n"
                f"RP/0/RP0/CPU0:R1#show lldp neighbors\n{lldp}"
                "R2                  Fi0/0/0/2      120        R               Fi0/0/0/3\n"
            ),
            "r2": _IOS_XR.format(host="R2") + "interface Loopback0\n!\n",
        }
        model, _report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("SW1", "FiveGigabitEthernet 1/0/4", "SW2", "FiveGigabitEthernet 1/0/6"), ends)
        self.assertIn(("R1", "FiftyGigE 0/0/0/2", "R2", "FiftyGigE 0/0/0/3"), ends)

    def test_f_is_four_hundred_gig_on_ios_xr(self):
        texts = {
            "r1": (
                _IOS_XR.format(host="R1") + "interface FourHundredGigE0/0/0/5\n!\n"
                "RP/0/RP0/CPU0:R1#show lldp neighbors\n"
                "Device ID       Local Intf               Hold-time  Capability      Port ID\n"
                "R2              F0/0/0/5                 120        R               F0/0/0/6\n"
            ),
            "r2": _IOS_XR.format(host="R2") + "interface FourHundredGigE0/0/0/6\n!\n",
        }
        model, _report, _parsed = _build(texts)
        self.assertIn(
            ("R1", "FourHundredGigE 0/0/0/5", "R2", "FourHundredGigE 0/0/0/6"), _endpoints(model)
        )

    def test_remote_only_ambiguity_with_an_unknown_peer_is_drawn_and_noted(self):
        texts = {
            "sw1": (
                _IOS_XE.format(host="SW1")
                + "interface TenGigabitEthernet1/1/1\ninterface TenGigabitEthernet1/1/2\n"
                "interface TenGigabitEthernet1/1/3\n"
                "SW1#show lldp neighbors\n"
                "Device ID           Local Intf     Hold-time  Capability      Port ID\n"
                "XR-EDGE             Te1/1/1        120        R               Fi0/0/0/7\n"
                "ACC-9               Te1/1/2        120        B,R             Fi1/0/9\n"
                "SW1#show cdp neighbors\n"
                f"{_SUMMARY_HEADER}\n"
                "PE9              Ten 1/1/3         120        R           8201      Two 0/0/0/4\n"
            ),
        }
        model, report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("SW1", "TenGigabitEthernet 1/1/1", "XR-EDGE", "FiftyGigE 0/0/0/7"), ends)
        self.assertIn(("SW1", "TenGigabitEthernet 1/1/2", "ACC-9", "FiveGigabitEthernet 1/0/9"), ends)
        self.assertIn(("SW1", "TenGigabitEthernet 1/1/3", "PE9", "TwoHundredGigE 0/0/0/4"), ends)
        notes = [detail for src, detail in report.neighbor_rows if src == "note"]
        joined = "\n".join(notes)
        self.assertIn("Fi 0/0/0/7 read as FiftyGigE 0/0/0/7 (IOS-XR numbering)", joined)
        self.assertIn("Fi 1/0/9 read as FiveGigabitEthernet 1/0/9 (IOS/IOS-XE numbering)", joined)
        self.assertIn("Two 0/0/0/4 read as TwoHundredGigE 0/0/0/4 (IOS-XR numbering)", joined)
        self.assertIn("XR-EDGE is not in the input", joined)


_IOS_XE_LLDP_DETAIL = """SW1#show lldp neighbors detail
Capability codes:
    (R) Router, (B) Bridge, (T) Telephone, (C) DOCSIS Cable Device
    (W) WLAN Access Point, (P) Repeater, (S) Station, (O) Other

------------------------------------------------
Local Intf: Te1/1/1
Chassis id: 00a3.d14f.2c80
Port id: Te1/0/49
Port Description: uplink to sw1
System Name: dist-sw01.example.com

System Description:
Cisco IOS Software [Cupertino], Catalyst L3 Switch Software (CAT9K_IOSXE), Version 17.9.4a

Time remaining: 101 seconds
System Capabilities: B,R
Enabled Capabilities: B,R
Management Addresses:
    IP: 192.0.2.21
Auto Negotiation - not supported

------------------------------------------------
Local Intf: Te1/1/2
Chassis id: 00a3.d14f.2c81
Port id: Te1/0/50
Port Description: uplink to sw1
System Name: dist-sw02.example.com

Time remaining: 99 seconds
Management Addresses:
    IP: 192.0.2.22

Total entries displayed: 2
"""

_IOS_XR_LLDP_DETAIL = """RP/0/RP0/CPU0:PE1#show lldp neighbors detail
Capability codes:
        (R) Router, (B) Bridge, (T) Telephone, (C) DOCSIS Cable Device
        (W) WLAN Access Point, (P) Repeater, (S) Station, (O) Other

------------------------------------------------
Local Interface: HundredGigE0/0/0/8
Chassis id: 0026.9815.c3e6
Port id: Hu0/0/0/9
Port Description: HundredGigE0/0/0/9
System Name: PE2

System Description:
Cisco IOS XR Software, Version 7.11.1

Time remaining: 102 seconds
Hold Time: 120 seconds
Management Addresses:
  IPv4 address: 192.0.2.2

------------------------------------------------
Local Interface: FourHundredGigE0/0/0/1
Chassis id: 0026.9815.c3e7
Port id: FH0/0/0/2
Port Description: FourHundredGigE0/0/0/2
System Name: PE3

Total entries displayed: 2
"""

_NXOS_LLDP_DETAIL = """N9K-A# show lldp neighbors detail
Capability codes:
  (R) Router, (B) Bridge, (T) Telephone, (C) DOCSIS Cable Device
  (W) WLAN Access Point, (P) Repeater, (S) Station, (O) Other
Device ID            Local Intf      Hold-time  Capability  Port ID

Chassis id: 5254.0007.b7e4
Port id: Ethernet1/1
Local Port id: Eth1/1
Port Description: peer link
System Name: N9K-B.example.com
System Description: Cisco Nexus Operating System (NX-OS) Software 10.3(3)
Time remaining: 112 seconds
Management Address: 192.0.2.31
Vlan ID: 1

Chassis id: 001e.7a2a.3900
Port id: Gi4
Local Port id: Eth1/3
Port Description: L3 link to n9k-a
System Name: rtr01.example.com
System Description: Cisco IOS Software [Gibraltar], Virtual XE Software, Version 16.11.1b
Time remaining: 109 seconds
Management Address: 192.0.2.32
Vlan ID: not advertised

Chassis id: 0000.0c00.0001
Port id: Gi1/0/37
Local Port id: mgmt0
Port Description: oob
System Name: oob-sw.example.com
Management Address: 192.0.2.33

Total entries displayed: 3
"""

_NXOS_CDP_DETAIL = """N9K-A# show cdp neighbors detail
----------------------------------------
Device ID:N9K-B(LABSERIAL)
System Name: N9K-B

Interface address(es):
    IPv4 Address: 192.0.2.31
Platform: N9K-C93180YC-EX, Capabilities: Router Switch IGMP Filtering Supports-STP-Dispute
Interface: Ethernet1/49, Port ID (outgoing port): Ethernet1/50
Holdtime: 128 sec
----------------------------------------
Device ID:N9K-C(LABSERIAL2)
System Name: N9K-C

Platform: N9K-C93180YC-EX, Capabilities: Router Switch IGMP Filtering Supports-STP-Dispute
Interface: Ethernet1/51, Port ID (outgoing port): Ethernet1/52
Holdtime: 140 sec
"""


class LldpDetailTests(unittest.TestCase):
    """A detail entry is finished at the end of its block, so names follow their ports."""

    def _found(self, text: str) -> list:
        entries, notes = extract_neighbor_entries(text, "dev")
        self.assertEqual(notes, [])
        return [(e.local_port, e.remote_name, e.remote_port, e.management) for e in entries]

    def test_ios_xe_system_name_after_port_id(self):
        self.assertEqual(self._found(_IOS_XE_LLDP_DETAIL), [
            ("Te1/1/1", "dist-sw01", "Te1/0/49", False),
            ("Te1/1/2", "dist-sw02", "Te1/0/50", False),
        ])

    def test_ios_xr_local_interface_label(self):
        entries, _notes = extract_neighbor_entries(_IOS_XR_LLDP_DETAIL, "pe1")
        self.assertTrue(all(e.local_prompt == "PE1" for e in entries))
        self.assertEqual(self._found(_IOS_XR_LLDP_DETAIL), [
            ("HundredGigE0/0/0/8", "PE2", "Hu0/0/0/9", False),
            ("FourHundredGigE0/0/0/1", "PE3", "FH0/0/0/2", False),
        ])

    def test_nxos_port_id_before_local_port_id(self):
        self.assertEqual(self._found(_NXOS_LLDP_DETAIL), [
            ("Eth1/1", "N9K-B", "Ethernet1/1", False),
            ("Eth1/3", "rtr01", "Gi4", False),
            ("mgmt0", "oob-sw", "Gi1/0/37", True),
        ])

    def test_nxos_cdp_detail_with_system_name(self):
        self.assertEqual(self._found(_NXOS_CDP_DETAIL), [
            ("Ethernet1/49", "N9K-B", "Ethernet1/50", False),
            ("Ethernet1/51", "N9K-C", "Ethernet1/52", False),
        ])

    def test_ios_xe_detail_links_each_port_to_its_own_neighbor(self):
        texts = {
            "sw1": (
                "hostname SW1\ninterface TenGigabitEthernet1/1/1\ninterface TenGigabitEthernet1/1/2\n"
                + _IOS_XE_LLDP_DETAIL
            ),
            "dist-sw01": "hostname dist-sw01\ninterface TenGigabitEthernet1/0/49\n",
            "dist-sw02": "hostname dist-sw02\ninterface TenGigabitEthernet1/0/50\n",
        }
        model, report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("SW1", "TenGigabitEthernet 1/1/1", "dist-sw01", "TenGigabitEthernet 1/0/49"), ends)
        self.assertIn(("SW1", "TenGigabitEthernet 1/1/2", "dist-sw02", "TenGigabitEthernet 1/0/50"), ends)
        self.assertEqual(report.neighbor_l1_links, 2)


_PC_LAB = {
    "sw1": """hostname SW1
interface Port-channel1
 switchport mode trunk
interface Port-channel2
 switchport mode trunk
 shutdown
interface Port-channel3
 switchport mode trunk
interface Port-channel4
 switchport mode trunk
interface GigabitEthernet0/1
 switchport mode trunk
 channel-group 1 mode active
interface GigabitEthernet0/2
 switchport mode trunk
 channel-group 1 mode active
interface GigabitEthernet0/3
 channel-group 2 mode active
 shutdown
interface GigabitEthernet0/4
 channel-group 2 mode active
 shutdown
interface GigabitEthernet0/5
 channel-group 3 mode active
interface GigabitEthernet0/6
 channel-group 3 mode active
 shutdown
interface GigabitEthernet0/7
 channel-group 4 mode active
interface GigabitEthernet0/8
 channel-group 4 mode active
SW1#show cdp neighbors
Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID
SW2              Gig 0/1           120        S I         WS-C3850  Gig 0/1
SW2              Gig 0/2           120        S I         WS-C3850  Gig 0/2
EXT-RTR.lab      Gig 0/7           120        R           ISR4451   Gig 1/1
EXT-RTR.lab      Gig 0/8           120        R           ISR4451   Gig 1/2
""",
    "sw2": """hostname SW2
interface Port-channel1
 switchport mode trunk
interface GigabitEthernet0/1
 channel-group 1 mode active
interface GigabitEthernet0/2
 channel-group 1 mode active
""",
}


class PortChannelPeerTests(unittest.TestCase):
    """Port-channel peers: no empty Dummy_L2, no shutdown cables, named outside peers."""

    def setUp(self):
        self.model, self.report, _parsed = _build(_PC_LAB)
        self.ends = _endpoints(self.model)

    def test_members_cabled_by_cdp_get_no_dummy_switch(self):
        self.assertIn(("SW1", "GigabitEthernet 0/1", "SW2", "GigabitEthernet 0/1"), self.ends)
        self.assertIn(("SW1", "GigabitEthernet 0/2", "SW2", "GigabitEthernet 0/2"), self.ends)
        switches = [name for name in self.model.devices if name.startswith("Dummy_L2_")]
        self.assertEqual(len(switches), 1, switches)
        linked = {lk.a_device for lk in self.model.l1_links} | {lk.b_device for lk in self.model.l1_links}
        self.assertTrue(all(name in linked for name in self.model.devices))

    def test_shutdown_members_are_not_drawn_or_bundled(self):
        ports = {(lk.a_device, lk.a_port) for lk in self.model.l1_links}
        ports |= {(lk.b_device, lk.b_port) for lk in self.model.l1_links}
        for port in ("GigabitEthernet 0/3", "GigabitEthernet 0/4", "GigabitEthernet 0/6"):
            self.assertNotIn(("SW1", port), ports)
        bundles = {(pc.device, pc.portchannel_name): pc.physical_ports for pc in self.model.port_channels}
        self.assertNotIn(("SW1", "Port-channel 2"), bundles)
        self.assertEqual(bundles[("SW1", "Port-channel 3")], ["GigabitEthernet 0/5"])
        self.assertTrue(any("shutdown member" in note for note in self.report.notes))
        script = build_command_script(self.model).text()
        self.assertNotIn("GigabitEthernet 0/3", script)

    def test_outside_peer_uses_its_hostname_and_ports(self):
        self.assertIn(("SW1", "GigabitEthernet 0/7", "EXT-RTR", "GigabitEthernet 1/1"), self.ends)
        self.assertIn(("SW1", "GigabitEthernet 0/8", "EXT-RTR", "GigabitEthernet 1/2"), self.ends)
        self.assertIn("inferred", self.model.devices["EXT-RTR"].stencil.tags)
        bundles = {(pc.device, pc.portchannel_name): pc.physical_ports for pc in self.model.port_channels}
        self.assertEqual(
            bundles[("EXT-RTR", "Port-channel 1")], ["GigabitEthernet 1/1", "GigabitEthernet 1/2"]
        )

    def test_taken_or_unreadable_outside_port_falls_back_to_dummy(self):
        texts = {
            "sw1": """hostname SW1
interface GigabitEthernet0/1
interface GigabitEthernet0/2
SW1#show cdp neighbors
Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID
EXT              Gig 0/1           120        R           ISR4451   Gig 0/9
""",
            "sw2": """hostname SW2
interface GigabitEthernet0/1
SW2#show cdp neighbors
Device ID        Local Intrfce     Holdtme    Capability  Platform  Port ID
EXT              Gig 0/1           120        R           ISR4451   Gig 0/9
""",
        }
        model, _report, _parsed = _build(texts)
        ends = _endpoints(model)
        self.assertIn(("SW1", "GigabitEthernet 0/1", "EXT", "GigabitEthernet 0/9"), ends)
        self.assertIn(("SW2", "GigabitEthernet 0/1", "EXT", "Dummy 0"), ends)


if __name__ == "__main__":
    unittest.main()
