# config_converter — Cisco running-configs → Network Sketcher Command Converter

Convert a directory of Cisco device running-configuration text files
(`show running-config` output — one device per file, multiple devices
concatenated in one file, or a mix of both) into a ready-to-run
[Network Sketcher](https://github.com/cisco-open/network-sketcher) command
script — entirely from local files, with no live device connection needed at
conversion time.

> Validated end-to-end against the bundled `sample1/` corpus (IOS / IOS-XE /
> NX-OS / IOS-XR / ASA) and a live Network Sketcher instance. Treat the
> output as a starting reference — links come from CDP/LLDP neighbor tables
> when those tables are in the input, and from IPv4 subnets (and IPv6 subnets
> on ports with no IPv4 address) otherwise. For parsing rules, topology
> inference, layout, and known edge cases, see [`DESIGN.md`](DESIGN.md).

<img alt="Topology reconstructed from running-config text files — L1 view" src="https://github.com/user-attachments/assets/9af782bf-2cb0-47d4-95c6-31329ca27492" />

<img alt="Topology reconstructed from running-config text files — L2/L3 view" src="https://github.com/user-attachments/assets/524ef563-0790-4a78-9063-3820a7af0872" />

---

## Overview

| Item | Detail |
|------|--------|
| **Input** | Any readable running-config text file(s) under a directory — one device per file, multiple devices per file, or a mix; optional per-site subdirectories. CDP/LLDP (`show cdp neighbors`, `show lldp neighbors`, including abbreviations) may be in the same directory: inside show-tech, in a separate file, or appended to a config |
| **Output** | `<stem>_config.txt` (Network Sketcher CLI commands, Phase 1–6) plus debug/audit artefacts. `--mode underlay` is the default and writes only that script. `--mode overlay` and `--mode both` also write `<stem>_config_overlay.txt`, `ns_model_overlay.json`, and `overlay_report.md` |
| **Dependencies** | Python 3.10+, **networkx** (required) — config parsing itself is stdlib-only |
| **Platform connectivity** | None — purely local file I/O |
| **Release** | Ver 0.5.1b |

### Supported platforms

| OS family | Notes |
|-----------|--------|
| IOS / IOS-XE | IOS-XE "Denali" and later (16.x/17.x). **Legacy IOS-XE 3.x is out of scope** (EoL); such configs may be misclassified as classic IOS. |
| NX-OS | **Detection:** Nexus `show running-config` exports are recognised by the `!Command: show running-config` header and Nexus-only keywords (`vdc`, `feature nv overlay`, or other `feature` lines). **Extracted for topology:** SVIs, physical Ethernet ports, `mgmt0`, nested `hsrp <group>` virtual IPs (not IOS-style single-line `standby`), sequence-numbered `ip access-list` rules, `policy-map type qos` bandwidth-limit signals, external BGP peers, and `vpc domain` / `vpc peer-link` (vPC peer-links between two Nexus switches present in the same input batch). **Not in scope:** DCNM/FMC-managed objects, ACI fabric policy, or a full NX-OS QoS/policy model — only plain running-config text is read. |
| IOS-XR | **Detection:** the `!! IOS XR Configuration` banner (or `rp/0/...`-style prompts near the file head) classifies the file as IOS-XR. **Extracted for topology:** `Bundle-Ether<n>` LAG interfaces (kept as **`Bundle-Ether N`** on the Network Sketcher side — not rewritten to `Port-channel N`), `MgmtEth0/RP0/CPU0/0`-style management ports (normalised for Network Sketcher), `ipv4 address` / `ipv4 access-group`, sequence-numbered `ipv4 access-list`, per-interface `vrf`, `bundle id` member ports, and nested `neighbor <ip>` / `remote-as <asn>` BGP blocks (including neighbours under a `vrf`; the ` !` that closes each address-family or neighbor does not end the `router bgp` block). Candidate (uncommitted) config is not supported — only finalised `show running-config` text. An `interface` line nested inside `router isis` / `router ospf` (or any deeper block) is not an interface definition and no longer replaces the interface's addresses. |
| ASA(FTD/FDM) | ASA, FMC-managed FTD, and FDM-managed FTD share one ASA/LINA parsing path, displayed as **"ASA(FTD/FDM)"** |

#### Out of scope (by design)

The converter rebuilds a **starting L1/L2/L3 reference diagram** from static
running-config text. The following are intentionally **not** supported in the
current release (see `DESIGN.md` §4.2–§4.8 and the Phase 6 roadmap):

- **No live device or API connection** — input is running-config text files only
  (no SSH, SNMP, APIC, FMC/FDM REST, or DCNM API at conversion time).
- **No explicit cabling in the running-config itself** — a config has no
  port-to-port wiring. Ports that do not appear in a CDP/LLDP table are
  still guessed from shared subnets (plus degree-similarity / Blossom
  matching for ambiguous cases).
- **Partial config bundles** — if a peer device is missing from the input set,
  the converter invents gray `Dummy_<TYPE>_<n>` placeholder peers rather than
  leaving the link empty.
- **Advanced firewall / policy GUI objects** — Zone-Based Firewall (ZBFW),
  `zone-pair`, `class-map type inspect`, FMC/FDM threat-defense policies, and
  similar policy-layer features are not parsed (high misclassification risk).
- **Routing adjacencies** — BGP and OSPF neighbor relationships are not drawn.
  Only light signals (for example an external BGP neighbour, or a WAN
  interface hint) feed stencil and WAN scoring. VXLAN EVPN, SD-WAN, and
  L3VPN are drawn as the configured `NET:` and `VRF-GW:` devices when
  `--mode` is `overlay` or `both`.
- **NAT object resolution, full ACL simulation, strict reachability proof** —
  ACL bodies are used only for conservative "closed environment" hints when the
  full ACL is present in the same file; object-groups, cross-device ACL
  templates, and path-aware reachability are not evaluated.
- **IPv6 beyond interface addresses** — IPv6 ACLs (`ipv6 traffic-filter`),
  HSRP/VRRP IPv6 virtual addresses, IPv6 BGP peers and general-prefix
  (`ipv6 address PREFIX ::1/64`) forms are not read. The bundled samples are
  IPv4 only.

#### IPv6

`ipv6 address <addr>/<len>` (IOS / IOS-XE / NX-OS / IOS-XR / ASA) is drawn next
to the IPv4 address of the same interface. Link-local, EUI-64, `autoconfig` and
`dhcp` lines carry no address to draw and are skipped. An IPv6 subnet forms a
link only on interfaces that have no IPv4 address to match on, so a dual-stack
link is matched once on IPv4. `/128` addresses never form a link; an IPv6
subnet with a prefix of `large_subnet_prefix_threshold_v6` (default 64) or
shorter is treated as a shared LAN segment, and `/127` stays a direct link.
IPv6 that Network Sketcher does not accept is left out and listed in
`config_report.md`.

When the input includes CDP or LLDP neighbor output, those rows are drawn
as L1 first. The same port is not also given a subnet-inferred cable.
Ports with no neighbor row stay on same-subnet matching. Treat the output
as a starting reference and still check it against DCIM or a physical
inspection where the tables are missing or disagree.

#### CDP / LLDP neighbor tables

Put `show cdp neighbors` and `show lldp neighbors` in the same input folder
as the running-configs. A table is recognised inside show-tech output, in
its own file, or appended to a config. The command may be abbreviated
(`sh cdp neig`, `sho cdp nei det`, `sh lld neig`). The prompt hostname
(`SW1#`, `RP/0/RP0/CPU0:R0#`) selects the local device. A show file whose
prompt matches no loaded device is listed in `config_report.md` and does
not create a device.

A command line is read when its words match the table below. Matching is
case-insensitive. A word written in short form must be a prefix of the full
word, with at least the number of letters shown.

| Word | Accepted | Not accepted |
|---|---|---|
| 1st | `show`, `sh`, `sho`, each optionally after `do` (config-mode `do show ...`) | any other first word |
| 2nd | `cdp` (full word only), `lld`, `lldp` | `cd` (too short for CDP) |
| 3rd | `neighbors`, `neighbor`, `neig`, `nei` (3 letters or more) | `neighbours` (British spelling), `entry` |
| 4th on | `detail`, `det` and longer, as detail mode | `dtl` (read as the summary table, not detail). Other words, such as an interface name or `| include ...`, are ignored |

Rules that follow from the table:

- `show cdp` and `show lldp` alone (fewer than three words) are ignored.
- A line that starts with `show`, `sh`, or `sho` (or `do show ...`) without a
  prompt is still read, so a table pasted without a prompt works.
- `show cdp neighbors Gi0/1` is read as the summary table. The parser does
  not use the interface argument; it reads the rows of the output as they are.
- A prompt hostname may start with a digit (`1stfloor-sw#`). It must contain
  at least one letter, so `10.0.0.1#` is not a prompt.
- Port names in the table may be full (`TenGigabitEthernet1/0/1`,
  `FiftyGigE1/0/35`, `TwoHundredGigE0/0/0/1`, `EightHundredGigE0/0/0/13`,
  `Serial0/0/0`), short (`Te1/0/1`, `Eth1/1`, IOS-XE `Tw1/0/1`, `Twe1/1/1`,
  `Fif1/0/35`, `Fou1/0/27`, `Ap1/0/1`, IOS-XR `TF0/0/0/1`, `TH0/0/0/1`,
  `FH0/0/0/1`, `EH0/0/0/1`), or the three-letter form of the IOS summary
  table (`Fas 0/1`, `Gig 1/1`, `Ten 1/0/9`, `Two 1/0/1`, `Fiv 1/0/2`,
  `App 1/0/1`, `Twe 1/0/1`, `For 1/1/1`, `Fif 1/0/1`, `Hun 1/0/49`,
  `Fou 0/0/0/1`, `Eig 0/0/0/1`, `Ser 0/0/0`). `Tw` is TwoGigabitEthernet
  (IOS-XE writes 25G as `Twe`), and `Ap` is AppGigabitEthernet.
- Three short names mean different types on different platforms. `Fi` is
  FiveGigabitEthernet on IOS-XE and FiftyGigE on IOS-XR. `Two` in an IOS CDP
  summary is TwoGigabitEthernet, but TwoHundredGigE when the port belongs to
  an IOS-XR device. Early IOS-XR 7 releases write FourHundredGigE as `F`.
  These are resolved from the device that owns the port: first the one
  interface of its running-config with a matching type and the same number,
  then the device's OS. When neither decides (two matching interfaces, or an
  OS that does not use the name), the row is not drawn and `config_report.md`
  says why. When the neighbor is not in the input, its port only labels the
  gray placeholder, so the row is still drawn: a number with four or more
  parts (`0/0/0/1`) is read as IOS-XR naming, and the reading is listed as a
  `note` row in `config_report.md`.
- IOS-XR `Mg0/RP0/CPU0/0` is the `MgmtEth` management port, so the row is
  reported as a management row.
- In `show cdp neighbors detail` and `show lldp neighbors detail`, an entry
  ends at its dashed line, the next `Device ID:` or `Chassis id:`, or the end
  of the output. The neighbor name is read from `System Name:` (or
  `Device ID:`) anywhere in the entry, so the IOS-XE and IOS-XR layout, where
  `System Name:` comes after `Port id:`, is credited to the right port. The
  local port is read from `Interface:` (CDP), `Local Intf:` (IOS / IOS-XE),
  `Local Interface:` (IOS-XR) or `Local Port id:` (NX-OS, which prints it
  after `Port id:`).
- The first column of a row is the device ID, even when it looks like a port
  (`App01`, `TF1`). A row whose ports cannot be read is listed in
  `config_report.md` as ignored, and the rows after it keep their own device.

Known gap: the British spelling `show lldp neighbours` is not read. Cisco CLI
does not accept it, so it does not appear in a captured session. Change it to
`neighbors` (or `neighbor` / `nei`) if you typed it by hand.

**Captured session logs.** Input files may be UTF-8, or UTF-16 / UTF-32 (the
file PowerShell 5 `>` and `Out-File` write), with or without a BOM. Pager
prompts left in a terminal capture (`--More--`, ASA `<--- More --->`), the
backspace or carriage-return sequence that erases them, and ANSI colour
escapes are removed before parsing. Text without them is not changed. A file
that is skipped (binary type, empty, or not text) is listed as a `[WARN]` on
the console and in the `config_report.md` notes, with the reason.

- IOS, IOS-XE, and NX-OS: CDP and LLDP.
- IOS-XR: LLDP only. `show cdp neighbors` on IOS-XR, including `sh cdp neig`,
  is ignored.
- ASA: neighbor tables are ignored. ASA has no CDP/LLDP neighbor command
  in its command reference.
- FTD: LLDP only (7.1+). FTD is classified as ASA, and a `show lldp
  neighbors` table is what opts it in.
- `mgmt0` and `MgmtEth` rows are reported and not drawn as data-plane links.
- A port ID that is only a MAC address is reported and not drawn.
- Two or more different neighbors on the same local port insert one gray
  `Dummy_L2_<n>` and star-connect them. The same neighbor on two local
  ports is two cables, with no dummy switch.
- When CDP and LLDP disagree, CDP is drawn and the LLDP row is reported.
- A neighbor hostname that is not in the input becomes a gray placeholder
  named after that hostname, with the port the neighbor table reports
  (`EXT-RTR` `GigabitEthernet 1/1`). When the name is not a valid device name,
  or the port cannot be read or is already used by another cable, it falls
  back to `Dummy_RT_<n>` / `Dummy <n>`.
- A Port-channel whose members are all cabled by CDP/LLDP gets no
  `Dummy_L2_<n>`. A shutdown member that no neighbor table names is not drawn,
  and it is left out of `add portchannel_bulk`; a Port-channel with no drawn
  member is not registered. `config_report.md` lists these members.
- When both ends of a cable have a neighbor table, the cable is drawn once.
- A device that a neighbor table describes (its own table, or named in
  another device's table) keeps its SVIs as virtual ports with their IPs.
  They are not matched by subnet as L1 endpoints, so no `Dummy_L2_<n>` or
  SVI-to-SVI "cable" appears. SVIs of a device with no neighbor data still
  use same-subnet matching.

`config_report.md` has a Neighbor links table with the source of each row
(CDP, LLDP, CDP+LLDP, management, MAC, ignored, or unmatched). The bundled
`Input_data/sample1/` mixes same-file CDP, same-file LLDP, and separate
show-only files.

---

## Quick Start

```bash
# 1. Install dependencies (networkx is required)
pip install -r config_converter/requirements.txt

# 2. Convert the bundled reference sample (sample1: campus lab plus CDP/LLDP and EVPN)
python -m config_converter.src.convert \
    -i config_converter/Input_data/sample1/ \
    -o config_converter/Output_data/ns_commands.txt

# 3. Optional: pass the documented config JSON explicitly
python -m config_converter.src.convert \
    -i config_converter/Input_data/sample1/ \
    -o config_converter/Output_data/ns_commands.txt \
    -c config_converter/config_converter_to_ns_config.json

# 4. Convert your own config directory
python -m config_converter.src.convert \
    -i /path/to/your/configs/ \
    -o config_converter/Output_data/ns_commands.txt

# 5. Also write the overlay (VXLAN EVPN / SD-WAN / L3VPN) when the configs have one.
#    --mode underlay is the default and writes only the script above.
#    --mode overlay writes only <stem>_config_overlay.txt.
python -m config_converter.src.convert \
    -i /path/to/your/configs/ \
    -o config_converter/Output_data/ns_commands.txt \
    --mode both
```

`-c/--config` is optional. Omit it to run with built-in defaults (equivalent to
the `value` fields in `config_converter_to_ns_config.json`). If you **do**
pass `-c`, use a **complete** copy of that file with only the keys you want
to change — partial configs fall back to Python module defaults for missing
keys (not the JSON defaults), which can silently diverge for compound keys
like `wan_signal_weights`.

**Multi-site layouts:** when the input directory has config files in two or
more immediate subdirectories (e.g. `site_a/` + `site_b/` under your input
root), `site_scoping` is **auto-enabled** unless you pass `-c` with an
explicit `site_scoping` entry. No separate scenario config file is needed.

`--mode overlay` and `--mode both` read the same files. The overlay follows
the underlay's L1 links and areas, including a link that came from a subnet
or from CDP/LLDP. It does not invent a second cabling rule. A directory
with no EVPN, SD-WAN, or L3VPN stanza still produces a script, and that
script is the underlay drawing. `--overlay evpn` (or `sdwan`, `l3vpn`) draws
only that type. `Input_data/sample1/` contains that EVPN leaf pair
(`LEAF01`, `LEAF02`, `HOST-WEB`): VLAN 10 is an L2VNI and VLAN 20 is not.

Then load the resulting `*_config.txt` (and `*_config_overlay.txt` when you
asked for one) into Network Sketcher (app or MCP `run_commands`) to render
the diagram.

---

## Output files

Written to the same directory as `--out`:

| File | Description |
|------|-------------|
| `<stem>_config.txt` | Network Sketcher CLI commands (Phase 1–6) — main deliverable |
| `ns_model_config.json` | Intermediate topology model (debug) |
| `config_inventory.csv` | Device → stencil mapping with `confidence` and `reason` (audit) |
| `config_report.md` | Counts, inferred links/devices, WAN/closed verdicts, skip notes |
| `config_excluded_links.csv` | Cross-site RFC1918 collisions excluded from the diagram (`site_scoping`) |
| `<stem>_config_overlay.txt` | Overlay CLI commands. Written only for `--mode overlay` and `--mode both` |
| `ns_model_overlay.json` | Overlay topology model (debug). Same modes |
| `overlay_report.md` | Overlay types found, and how they follow the underlay. Same modes |

Every inferred device uses the naming convention `Dummy_<TC>_<n>` (e.g.
`Dummy_L2_1`, `Dummy_RT_2`; `Dummy_CL_1` only with `wan_cloud_waypoint: true`) with inferred ports `Dummy 0`,
`Dummy 1`, … — see `DESIGN.md` section 4.5.1. The exception is a CDP/LLDP
neighbor that is not in the input: it keeps the hostname and port names
its neighbor table reports.

### Area grouping (L1 diagram)

- **Connected components** each become their own area. No waypoint joins
  areas: a WAN-classified interface with no peer in the input gets its own
  gray `Dummy_RT_<n>`. Single component → `default`; multiple → `segment_NN`.
- **Linkless devices** (no L1 wiring) and **fully-closed** devices (requirement
  G) share one dedicated area (`isolated_area_name`, default **`"Closed"`**),
  placed last.
- **Areas are laid out on several rows** so the whole drawing is about as
  wide as it is tall (`area_packing: "square"`). Largest areas come first; a
  very wide area gets a row of its own and the others pack below it.
  `"single_row"` keeps every area on one row.
- **Crowded areas get more rows.** When one row of an area holds more than
  `crowded_row_threshold` devices (default 12), real devices are split
  further by hop count from the core, each inferred device (gray `Dummy_*`
  or CDP/LLDP-named outside peer) gets a row of its own right above or below
  its neighbours, and the rows are re-ordered to keep linked devices close.
  Rows of inferred devices are then folded to the length of the longest
  row with a real device (`inferred_row_wrap: "auto"`), so the area is less
  wide; folding draws more links over the folded devices, `0` turns it off.
  Set `crowded_row_threshold` to `0` for the plain tier layout.
- **`wan_cloud_waypoint: true`** brings back the former shared WAN/Internet
  cloud `Dummy_CL_1` in a top-row `wan_wp_` area, and with it
  `assume_fully_connected`, which links every isolated component to it.

See `DESIGN.md` sections 4.4.1, 4.4.2, 4.4.3, 4.6.1 and 4.7.2.

---

## Bundled sample data

The repository ships one reference input set under **`Input_data/sample1/`** —
the original seven running-configs plus CDP/LLDP show text and one VXLAN EVPN
leaf pair (RFC 5737 / RFC 1918 documentation addresses). See
`Input_data/sample1/README.md` for the per-file breakdown. Default underlay
conversion of that folder reports `devices=19 l1_links=16`.

`Input_data/` is the root folder for your own exports: add additional sample
subdirectories (e.g. `Input_data/site_a/`, `Input_data/production/`) or point
`--input` at any directory on disk. Outputs are written beside `--out`
(default: `Output_data/`).

---

## Device color conventions

The generated `rename attribute_bulk` command colour-codes the **Default**
column in the Network Sketcher Device Table. The first four colours are the
shared palette across this repo. Light purple is this converter's overlay
colour.

| Colour | RGB | Meaning |
|--------|-----|---------|
| 🟩 Light green | `[235, 241, 222]` | **Observed network gear** — device found in an input running-config |
| 🟥 Light red | `[255, 204, 204]` | **Server-role endpoint** |
| 🟨 Light yellow | `[255, 255, 204]` | **Client endpoint** — PC / phone |
| ⬜ Light gray | `[200, 200, 200]` | **Inferred / synthesised** — placeholder peer, WAN cloud, or connectivity invented by the converter |
| 🟪 Light purple | `[221, 204, 255]` | **Overlay logical object** — `NET:` and `VRF-GW:` drawn by `--mode overlay` or `both` |

Always read `config_report.md` before trusting a diagram — every gray element
and ambiguous match is listed with reasoning.

---

## Configuration

All tunables live in **`config_converter_to_ns_config.json`** (single config
file; schema version **0.5.1**; the former `phase5_scenarios_config.json` was
removed and its `site_scoping` scenario is now auto-detected for
multi-subdirectory inputs).

| Key area | Examples |
|----------|----------|
| Subnet matching | `matching_algorithm`, `shared_subnet_strategy`, `l2_inference_enabled` |
| Cross-site | `site_scoping` (auto-detected for multi-subdir layouts) |
| WAN scoring | `wan_signal_weights`, `wan_confidence_threshold`, `wan_interface_overrides` |
| Isolation | `closed_environment_detection`, `isolated_area_name` (default `"Closed"`) |
| Connectivity policy | `wan_cloud_waypoint` (default `false`), `assume_fully_connected` (used only with the cloud) |
| Overrides | `stencil_overrides`, `color_overrides`, `role_keyword_overrides` |
| Layout | `crowded_row_threshold` (default `12`), `inferred_row_wrap` (default `"auto"`), `area_packing` (default `"square"`) |

Each key documents its default, effect, and a `sample` value. See `DESIGN.md`
section 7 for the full schema rationale.

---

## Running the output in Network Sketcher

`*_config.txt` is a plain-text script (one command per line; `#` lines are
phase comments) ordered Phase 1→6. Create an empty master, run the non-comment
lines in order, then export the diagram. See the
[top-level README "Running the output in Network Sketcher"](../README.md#running-the-output-in-network-sketcher)
for step-by-step instructions and MCP workflow (`create_empty_master` →
`run_commands` → `build_default_outputs`).

---

## Directory structure

```
config_converter/
├── README.md                          (this file)
├── DESIGN.md                          (full design + risk register)
├── requirements.txt
├── config_converter_to_ns_config.json (sole configuration file)
├── Input_data/                        (input root; bundled sample in sample1/)
│   └── sample1/                       (reference lab, neighbor show files, EVPN leaves)
├── Output_data/                       (default output; gitignored)
└── src/                               (entry point: convert.py)
```

---

## Known live-engine constraints

Documented in `DESIGN.md` sections 5–6; the converter works around all of
these automatically:

- Ports only register with the engine after a successful `add l1_link_bulk`.
- Devices with zero L1 links skip deferred L2/L3 sync.
- An SVI already used as an L1 endpoint cannot also be a `virtual_port_bulk`.

---

## Changelog

### CDP / LLDP neighbors and selectable overlay

- **CDP/LLDP neighbor tables are drawn as L1** when they are in the input
  (same file, a separate show file, or show-tech). A port with no neighbor
  row stays on subnet inference. IOS-XR CDP and ASA neighbor tables are not
  read.
- **`--mode underlay|overlay|both`**. `underlay` is the default and writes
  only `<stem>_config.txt`. `overlay` and `both` also write the VXLAN EVPN /
  SD-WAN / L3VPN script when those stanzas are present. The overlay follows
  the underlay L1, including links that came from CDP/LLDP.
- **`Input_data/sample1/`** holds the campus configs, mixed CDP/LLDP show
  text, and one EVPN leaf pair. Default underlay conversion of that folder
  reported `devices=20 l1_links=22` at the time (`devices=19 l1_links=16`
  since the WAN cloud waypoint was removed, see below).
- **Fix: CDP detail interface names** no longer keep the trailing comma of
  `Interface: TenGigabitEthernet1/0/1,`, and a cable that both ends list is
  drawn once (Issue #6).
- **Fix: SVIs of CDP/LLDP-covered devices** stay virtual ports with their IPs
  instead of becoming L1 endpoints with `Dummy_L2_<n>` switches (Issue #7).
- **Captured logs are read more widely.** `--More--` / `<--- More --->` and
  their erase sequences are removed, UTF-16 / UTF-32 files are decoded (they
  used to be skipped without a message), `do show cdp neighbors` is read, and
  a prompt hostname may start with a digit. A skipped input file is now
  reported with its reason.
- **Fix: three-letter port names in the IOS CDP summary table** (`Ten 1/0/9`,
  `For 1/1/1`, `Hun 1/0/49`, `Fou 0/0/0/1`, `Fas 0/1`) are read. A row with
  such a local port used to be dropped, so 10G uplinks of IOS switches were
  missing from the drawing. `Two`, `Fiv`, `App` and IOS-XR `TF` are read too.
- **Fix: 25G-800G, Serial and IOS-XR management port names in neighbor
  tables.** Rows with `Ser 0/0/0`, `Fif1/0/35`, `TH0/0/0/1`, `EH0/0/0/13`,
  `Eig`, `F0/0/0/1`, or a full `FiftyGigE` / `TwoHundredGigE` /
  `EightHundredGigE` / `Serial` name (for example in the NX-OS CDP Port ID
  column) used to be dropped as unreadable. `Tw` is now always
  TwoGigabitEthernet and `Ap` AppGigabitEthernet. `Fi`, `Two` and `F` are
  resolved from the running-config, then the OS, then the number shape, so
  `Fi` on IOS-XR is FiftyGigE and `Two 0/0/0/1` on an IOS-XR neighbor is
  TwoHundredGigE (before, `Two` was always TwoGigabitEthernet). An IOS-XR
  `Mg0/RP0/CPU0/0` row is reported as management instead of unreadable.
  `FiftyGigE`, `TwoHundredGigE` and `EightHundredGigE` interfaces are physical
  ports in the config (VLANs and port-channel or bundle membership apply).
- **Fix: LLDP detail output is credited to the right neighbor.** In IOS-XE
  `show lldp neighbors detail`, `System Name:` comes after `Port id:`, and
  each port used to be given the previous entry's neighbor name (the first
  entry was dropped). IOS-XR `Local Interface:` and NX-OS `Local Port id:`
  entries were dropped. An entry is now read as a whole block. CDP detail is
  read as before.
- **Fix: mGig ports no longer stop every L1 link.** `TwoGigabitEthernet`,
  `FiveGigabitEthernet` and `AppGigabitEthernet` were written without the
  space (`TwoGigabitEthernet1/0/1`), and Network Sketcher rejects the whole
  `add l1_link_bulk` batch for one such name. They are now spaced and treated
  as physical ports (VLANs and port-channel membership apply), and so is
  `FourHundredGigE`. Any other interface type that is not listed keeps its
  spelling and gets the space (`Cellular 0/1/0`).
- **Neighbor rows that cannot be read are reported.** They are listed in
  `config_report.md`. Before, such a row was dropped without a message, and a
  wrapped row after it could be credited to the wrong device.
- **Fix: no unconnected `Dummy_L2_<n>` for a CDP-cabled Port-channel.** A
  Port-channel with no IPv4 address got a dummy switch even when every member
  was already cabled by CDP/LLDP, so the dummy had no link and was placed in
  the `Closed` area. It is now made only for members that still need a peer.
- **Shutdown Port-channel members are not drawn.** They used to be cabled to
  a `Dummy_L2_<n>`. They are now listed in `config_report.md` and left out of
  `add portchannel_bulk`.
- **CDP/LLDP neighbors that are not in the input keep their names.** The
  gray placeholder is named after the neighbor hostname and uses the port the
  table reports, instead of `Dummy_RT_<n>` / `Dummy <n>`. In
  `Input_data/sample1/` the IOS-XR peer is now `LAB-XR-PEER`
  `GigabitEthernet 0/0/0/1`; its name contains `peer`, so it is placed on the
  WAN tier.
- **Crowded areas get more rows (`crowded_row_threshold`, default 12).** In
  a large CDP-cabled campus every switch used to share one row, so links ran
  over the wide boxes in between. Such an area now splits real devices by
  depth from the core, gives inferred devices rows of their own beside their
  neighbours, and orders rows by block-aware median sweeps. Areas below the
  threshold, including all of `Input_data/sample1/`, keep their rows; `0`
  restores the old layout everywhere.
- **Long rows of inferred devices are folded (`inferred_row_wrap`, default
  `"auto"`).** In a re-layered area, a row of inferred devices longer than
  the longest row with a real device is folded into several rows in its
  place, keeping the order of the devices they attach to.
- **No shared WAN cloud waypoint (`wan_cloud_waypoint`, default `false`).**
  `Dummy_CL_1` and the `wan_wp_` area are gone: a WAN-classified interface
  with no peer gets its own gray `Dummy_RT_<n>`, and components that were
  only joined through the cloud by `assume_fully_connected` stay separate
  areas. In `Input_data/sample1/` this removes the cloud and its six links
  (`devices=20 l1_links=22` → `devices=19 l1_links=16`) and the "INFERRED:
  assumed connectivity" note in Attribute-D. `true` restores the cloud.
- **Areas are laid out on several rows (`area_packing`, default
  `"square"`).** The row width is chosen so the whole drawing is about as
  wide as it is tall. `Input_data/sample1/` goes from one row of six areas
  to `[['segment_01','segment_02'],['segment_03','segment_04','segment_05'],['segment_06']]`;
  `"single_row"` keeps the former single row.
- **Measured on a large CDP-cabled campus** (offline-engine L1 pptx, whole
  drawing): links drawn over another device 142 → 169, crossings
  30 915 → 7 869, width/height 38.5 → 4.7. Without folding
  (`inferred_row_wrap: 0`) the same campus gives 76 links over a device,
  8 310 crossings and 9.6.

### Untagged (native) VLAN notation

- **Native VLANs are written with `_UNTAG_`** (Network Sketcher RULE 9.5): a
  trunk's native VLAN (`switchport trunk native vlan N`, or VLAN 1 by default
  when the trunk carries it) is `VlanN_UNTAG_`, and a sub-interface with
  `encapsulation dot1Q N native` is bound to `VlanN_UNTAG_`. A port facing
  another port's `_UNTAG_` VLAN with the same tagged name (an access port, a
  Dummy peer, a sub-interface) becomes `_UNTAG_` too, so existing links keep
  their broadcast domain. **Requires Network Sketcher ver 3.1.2v or later**
  (the first version that reads `_UNTAG_`; an older one leaves native VLANs
  unconnected).
- **Fixed: `encapsulation dot1Q N`** (upper-case `Q`, the usual spelling) was
  not read, so the sub-interface lost its VLAN binding.
- **Fixed: a sub-interface VLAN binding is written `'Vlan<id>'`**, quoted. The
  lower-case `vlan<id>` never joined the switch's `Vlan<id>` segment, and the
  unquoted form is rejected by the Network Sketcher MCP command validator.

### Ver 0.5.1b (2026-09-03)

- **Bug fix (IOS-XR LAG names)**: `add portchannel_bulk` now uses the logical
  interface's normalised name (`Bundle-Ether N` on IOS-XR, `Port-channel N`
  on IOS/NX-OS) so it matches `add ip_address_bulk`. Previously the bulk
  command always created `Port-channel N`, which left `EDGE-XR01`'s
  `Bundle-Ether 1` IP assignment failing on the live engine (`L3 interface
  not found`). Dummy-side mirrors stay `Port-channel N`. See `DESIGN.md`
  risk #32.

### Earlier

- **Config consolidation**: removed `phase5_scenarios_config.json` (duplicate of
  the main config with only `site_scoping: true`). Cross-site behaviour is now
  handled by **auto-detecting** multi-subdirectory layouts in `convert.py`.
  Documentation-only `_scenarios` / `_`-prefixed keys in
  `config_converter_to_ns_config.json` are ignored by the loader.
- **Repository layout**: bundled reference configs live under
  `Input_data/sample1/` (formerly at `Input_data/` root). Additional scenario
  folders can be added as siblings under `Input_data/`.
- **Feature (area grouping)**: non-waypoint connected components → separate
  `segment_NN` areas; linkless + closed devices → shared `"Closed"` area. See
  `DESIGN.md` §4.4.1.
- **Enhancement (Phase A layout)**: `stencil_tiers` consistency, bidirectional
  column sweep, wire-length tiebreak for cross-row neighbours. See `DESIGN.md`
  risk #31.
- **Enhancement (waypoint layout)**: `*_wp_` areas on a top row; multiple
  waypoint devices horizontal in one area. See `DESIGN.md` §4.7.2.
- **Bug fixes**: Port-channel L2 VLAN symmetry, trunk-all-VLAN fallback, vPC
  peer-link pairing, Dummy-side Port-channel mirroring, and others — see
  `DESIGN.md` section 5 for the full risk register (#17–#32).

---

## Author

Yusuke Ogawa - Architect, Cisco | CCIE#17583

## License

This project is licensed under the [Apache License 2.0](../LICENSE). See the
[NOTICE](../NOTICE) file for copyright and third-party attributions.
