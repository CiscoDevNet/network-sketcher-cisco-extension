# Copyright 2026 Cisco Systems, Inc. and its affiliates
# SPDX-License-Identifier: Apache-2.0

"""Parse Cisco CDP and LLDP neighbor tables into structured rows.

The tables come from ``show cdp neighbors`` / ``show lldp neighbors`` (and
their CLI abbreviations), either inside a show-tech capture, appended to a
running-config, or stored as their own file. This module only reads text.
It does not open sockets or invent devices.

IOS-XR CDP is out of scope: a CDP command on an ``RP/...`` prompt is
ignored. LLDP on that prompt is kept. ``show version`` is not a neighbor
table.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .ns_model import normalise_port_name


@dataclass
class NeighborEntry:
    """One neighbor row, before it is matched to a parsed device."""

    protocol: str
    local_prompt: Optional[str]
    local_port: str
    remote_name: str
    remote_port: str
    raw_device_id: str
    management: bool
    mac_port: bool
    source_label: str


_PROMPT = re.compile(
    r"^(?:(?P<xr>RP/\d[\w./]*):)?"
    r"(?P<host>(?=[\w.-]*[A-Za-z])[A-Za-z0-9][\w.-]*)"
    r"(?:\([^)]*\))?[>#]\s*(?P<cmd>.*)$"
)
_BARE_SHOW = re.compile(r"(?i)^(?:do\s+)?(?:sh|sho|show)\s+\S")
_HOSTNAME_LINE = re.compile(r"(?im)^hostname\s+\S+")
_INTERFACE_LINE = re.compile(r"(?im)^interface\s+\S+")
_CONFIG_BANNER = re.compile(
    r"(?im)^(Building configuration|Current configuration\s*:|"
    r"!! IOS XR Configuration|ASA Version|!Command:\s*show running-config)"
)
_HEADER = re.compile(r"(?i)device[-\s]id\b.*port\s+id")
_TOTAL = re.compile(r"(?i)total entries")
_DEVICE_ID_LABEL = re.compile(r"(?i)^Device[-\s]ID:\s*(.+?)\s*$")
_SYSTEM_NAME = re.compile(r"(?i)^System Name:\s*(.+?)\s*$")
_INTERFACE_LABEL = re.compile(
    r"(?i)^Interface:\s*(?P<local>[^\s,]+).*?"
    r"Port ID(?:\s*\([^)]*\))?\s*:\s*(?P<remote>[^\s,]+)"
)
_LOCAL_LABEL = re.compile(
    r"(?i)^(?:Interface|Local Intf|Local Interface|Local Port id):\s*([^\s,]+)"
)
_PORT_ID_LABEL = re.compile(r"(?i)^Port id(?:\s*\([^)]*\))?\s*:\s*([^\s,]+)")
_CHASSIS_LABEL = re.compile(r"(?i)^Chassis id:")
_DETAIL_SEPARATOR = re.compile(r"^-{3,}$")
_IFACE = re.compile(
    r"(?i)(?<!\S)(?:("
    r"EightHundredGig(?:abitEthernet|E)|FourHundredGig(?:abitEthernet|E)?|"
    r"TwoHundredGig(?:abitEthernet|E)|HundredGig(?:abitEthernet|E)|"
    r"TwentyFiveGig(?:abitEthernet|E)|FiftyGig(?:abitEthernet|E)|"
    r"FortyGigabitEthernet|FortyGigE|TenGigabitEthernet|TenGigE|TwoGigabitEthernet|"
    r"FiveGigabitEthernet|AppGigabitEthernet|GigabitEthernet|FastEthernet|"
    r"Ethernet|Serial|MgmtEth|Port-channel|Bundle-Ether|Management|"
    r"mgmt|Twe|Ten|Two|Fiv|Fif|App|Fas|For|Hun|Fou|Gig|Eig|Ser|Mgm|"
    r"Gi|Te|Tw|Fi|Ap|Fa|Fo|Hu|Eth|Et|Po|Se|BE|FH|TF|TH|EH|Mg"
    r")\s*(\d[\w./]*)|F\d+(?:/\d+){3}[\w./]*)"
)
_PORT_NUMBER = re.compile(r"\d+/\d+")
_MAC = re.compile(
    r"(?i)(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}|(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}"
)
_LEGEND = re.compile(r"^\s*[A-Za-z]\s+-")


def hostname_from_device_id(raw: str) -> str:
    """Drop a trailing ``(serial)`` and keep the first DNS label."""
    text = (raw or "").strip().strip("*")
    text = re.sub(r"\([^)]*\)\s*$", "", text).strip()
    if not text:
        return ""
    text = text.split()[0]
    return text.split(".")[0]


def _is_prefix(token: str, full: str, min_len: int) -> bool:
    word = token.lower()
    return len(word) >= min_len and full.startswith(word)


def classify_neighbor_command(command: str) -> Optional[Tuple[str, bool]]:
    """Return ``(protocol, detail)`` when ``command`` is a neighbor show.

    Abbreviations must be a prefix of the full keyword: ``sh``/``sho``/
    ``show``, ``cdp`` (not ``cd``), ``lld``/``lldp``, ``nei`` or longer,
    and ``det`` or longer. A leading ``do`` (config-mode ``do show ...``) is
    ignored. ``show version`` and ``sh clock`` are not neighbor commands.
    """
    tokens = (command or "").split()
    if tokens and tokens[0].lower() == "do":
        tokens = tokens[1:]
    if len(tokens) < 3:
        return None
    if not _is_prefix(tokens[0], "show", 2):
        return None
    if tokens[1].lower() == "cdp":
        protocol = "cdp"
    elif _is_prefix(tokens[1], "lldp", 3):
        protocol = "lldp"
    else:
        return None
    if not _is_prefix(tokens[2], "neighbors", 3):
        return None
    detail = any(_is_prefix(token, "detail", 3) for token in tokens[3:])
    return protocol, detail


def _split_prompt(line: str) -> Optional[Tuple[str, str, bool]]:
    match = _PROMPT.match(line.strip())
    if not match:
        return None
    return match.group("host"), (match.group("cmd") or "").strip(), bool(match.group("xr"))


def _command_on_line(line: str) -> Tuple[Optional[str], Optional[str], bool]:
    """Return ``(prompt_host, command, ios_xr_prompt)`` for one line."""
    prompt = _split_prompt(line)
    if prompt is not None:
        host, command, ios_xr = prompt
        return host, command or None, ios_xr
    stripped = line.strip()
    if _BARE_SHOW.match(stripped):
        return None, stripped, False
    return None, None, False


def is_show_only_neighbor_text(text: str) -> bool:
    """True when the file is a neighbor show and not a running-config.

    Show-tech and a config with a table appended both contain ``hostname``
    or ``interface`` and are not show-only. A show-only file must not become
    a new device.
    """
    if not text or not text.strip():
        return False
    if _HOSTNAME_LINE.search(text) or _INTERFACE_LINE.search(text) or _CONFIG_BANNER.search(text):
        return False
    for line in text.splitlines():
        _host, command, _ios_xr = _command_on_line(line)
        if command and classify_neighbor_command(command):
            return True
    return False


def split_show_only_texts(raw_configs: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Split a load result into device configs and show-only neighbor files."""
    devices: Dict[str, str] = {}
    shows: Dict[str, str] = {}
    for label, text in raw_configs.items():
        if is_show_only_neighbor_text(text):
            shows[label] = text
        else:
            devices[label] = text
    return devices, shows


def canonical_port_name(raw: str) -> str:
    """Collapse ``Gig 0/1`` and then apply Network Sketcher port spelling."""
    text = (raw or "").strip()
    text = re.sub(r"^([A-Za-z-]+)\s+(?=\d)", r"\1", text)
    return normalise_port_name(text)


def _is_management(port: str) -> bool:
    kind = canonical_port_name(port).partition(" ")[0]
    return kind in ("mgmt", "Management", "MgmtEth")


def _iface_spans(line: str) -> List[re.Match]:
    """Port names on a table row. Column 0 is the device ID, never a port."""
    return [match for match in _IFACE.finditer(line) if match.start() > 0]


def _remote_is_mac(port: str) -> bool:
    return bool(_MAC.fullmatch((port or "").strip()))


def _make_entry(
    protocol: str,
    prompt: Optional[str],
    local_port: str,
    raw_device_id: str,
    remote_port: str,
    source_label: str,
) -> Optional[NeighborEntry]:
    remote_name = hostname_from_device_id(raw_device_id)
    if not remote_name or not local_port or not remote_port:
        return None
    return NeighborEntry(
        protocol=protocol,
        local_prompt=prompt,
        local_port=local_port.strip(),
        remote_name=remote_name,
        remote_port=remote_port.strip(),
        raw_device_id=raw_device_id.strip(),
        management=_is_management(local_port),
        mac_port=_remote_is_mac(remote_port),
        source_label=source_label,
    )


def _parse_summary(
    block: List[str],
    protocol: str,
    prompt: Optional[str],
    source_label: str,
) -> Tuple[List[NeighborEntry], bool, List[str]]:
    """Parse a summary table.

    Returns ``(entries, header_seen, dropped)``. ``dropped`` holds table rows
    that look like neighbor rows but whose ports could not be read.
    """
    entries: List[NeighborEntry] = []
    dropped: List[str] = []
    header_seen = False
    pending = ""
    for raw_line in block:
        line = raw_line.rstrip()
        if not line.strip() or _LEGEND.match(line) or _TOTAL.search(line):
            pending = ""
            continue
        if set(line.strip()) <= {"-", " "}:
            continue
        if _HEADER.search(line):
            header_seen = True
            pending = ""
            continue
        if not header_seen:
            continue
        spans = _iface_spans(line)
        if not spans:
            if len(line.split()) >= 3 and _PORT_NUMBER.search(line):
                dropped.append(f"{pending} {line.strip()}".strip())
                pending = ""
            else:
                pending = f"{pending}{line.strip()}"
            continue
        local = spans[0]
        before = line[: local.start()].strip()
        device_id = before or pending
        pending = ""
        remote_port = ""
        if len(spans) >= 2 and re.search(r"\d", line[local.end() : spans[-1].start()]):
            remote_port = spans[-1].group(0)
        else:
            mac = _MAC.search(line[local.end() :])
            if mac:
                remote_port = mac.group(0)
        entry = _make_entry(protocol, prompt, local.group(0), device_id, remote_port, source_label)
        if entry:
            entries.append(entry)
        else:
            dropped.append(f"{'' if before else device_id} {line.strip()}".strip())
    return entries, header_seen, dropped


def _parse_detail(
    block: List[str],
    protocol: str,
    prompt: Optional[str],
    source_label: str,
) -> Tuple[List[NeighborEntry], List[str]]:
    """Parse a detail listing. Returns ``(entries, dropped)``.

    An entry ends with its block: a dashed line, the next ``Device ID:``, a
    second ``Chassis id:``, local port or remote port line, or the end of the
    output. IOS-XE and IOS-XR print ``System Name`` after ``Port id``, and
    NX-OS prints ``Port id`` before ``Local Port id``, so the neighbor name
    is only known when the block is complete.
    """
    entries: List[NeighborEntry] = []
    dropped: List[str] = []
    current = {"device_id": "", "system_name": "", "local": "", "remote": "", "chassis": ""}

    def finish() -> None:
        local_port, remote_port = current["local"], current["remote"]
        if local_port or remote_port:
            raw_id = current["system_name"] or current["device_id"]
            entry = _make_entry(protocol, prompt, local_port, raw_id, remote_port, source_label)
            if entry:
                entries.append(entry)
            else:
                dropped.append(
                    f"Device ID {raw_id or '?'}, Interface {local_port or '?'}, "
                    f"Port ID {remote_port or '?'}"
                )
        current.update(device_id="", system_name="", local="", remote="", chassis="")

    for raw_line in block:
        line = raw_line.strip()
        if not line or _TOTAL.search(line):
            continue
        if _DETAIL_SEPARATOR.match(line):
            finish()
            continue
        labeled = _DEVICE_ID_LABEL.match(line)
        if labeled:
            finish()
            current["device_id"] = labeled.group(1).strip()
            continue
        if _CHASSIS_LABEL.match(line):
            if current["chassis"]:
                finish()
            current["chassis"] = line
            continue
        named = _SYSTEM_NAME.match(line)
        if named:
            current["system_name"] = named.group(1).strip()
            continue
        both = _INTERFACE_LABEL.search(line)
        if both:
            if current["local"] or current["remote"]:
                finish()
            current["local"] = both.group("local")
            current["remote"] = both.group("remote")
            continue
        local_only = _LOCAL_LABEL.match(line)
        if local_only:
            if current["local"]:
                finish()
            current["local"] = local_only.group(1)
            continue
        port_only = _PORT_ID_LABEL.match(line)
        if port_only:
            if current["remote"]:
                finish()
            current["remote"] = port_only.group(1)
    finish()
    return entries, dropped


def extract_neighbor_entries(text: str, source_label: str = "") -> Tuple[List[NeighborEntry], List[str]]:
    """Extract neighbor rows and human-readable skip notes from one blob."""
    entries: List[NeighborEntry] = []
    notes: List[str] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        prompt, command, ios_xr = _command_on_line(lines[index])
        kind = classify_neighbor_command(command or "")
        if not kind:
            index += 1
            continue
        protocol, detail = kind
        block: List[str] = []
        nxt = index + 1
        while nxt < len(lines):
            if _split_prompt(lines[nxt]) is not None or _BARE_SHOW.match(lines[nxt].strip()):
                break
            block.append(lines[nxt])
            nxt += 1
        if protocol == "cdp" and ios_xr:
            notes.append(
                f"{source_label or 'input'}: ignored IOS-XR CDP "
                f"({(command or '').strip()}); LLDP is the neighbor source on IOS-XR."
            )
            index = nxt
            continue
        parsed: List[NeighborEntry] = []
        dropped: List[str] = []
        header_seen = False
        if detail:
            parsed, dropped = _parse_detail(block, protocol, prompt, source_label)
        if not parsed:
            parsed, header_seen, dropped = _parse_summary(block, protocol, prompt, source_label)
        if not parsed and not header_seen:
            parsed, dropped = _parse_detail(block, protocol, prompt, source_label)
        entries.extend(parsed)
        for row in dropped:
            notes.append(
                f"{source_label or 'input'}: ignored a {protocol.upper()} row whose "
                f"ports could not be read: {row[:160]}"
            )
        index = nxt
    return entries, notes


def extract_neighbor_entries_from_map(
    texts: Dict[str, str],
) -> Tuple[List[NeighborEntry], List[str]]:
    """Extract rows from every loaded blob, device configs and show files."""
    entries: List[NeighborEntry] = []
    notes: List[str] = []
    for label, text in texts.items():
        found, found_notes = extract_neighbor_entries(text, label)
        entries.extend(found)
        notes.extend(found_notes)
    return entries, notes
