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
    classify_neighbor_command,
    extract_neighbor_entries,
    extract_neighbor_entries_from_map,
    split_show_only_texts,
)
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
        self.assertNotIn("GONE", model.devices)
        self.assertIn("Dummy_RT_1", model.devices)
        self.assertTrue(any(lk.b_device == "Dummy_RT_1" or lk.a_device == "Dummy_RT_1" for lk in model.l1_links))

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
            ("EDGE-XR01", "GigabitEthernet 0/0/0/0", "Dummy_RT_1", "Dummy 0"),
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


if __name__ == "__main__":
    unittest.main()
