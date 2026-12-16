# Copyright 2026 Cisco Systems, Inc. and its affiliates
# SPDX-License-Identifier: Apache-2.0

"""config_converter-local port of ``3rd_party/netbox_converter/src/netbox_layout.py``
(DESIGN.md section 4.4, requirement D — "netbox_converter流レイアウト適用").

DESIGN.md 4.4 explicitly endorses porting this file "ほぼそのまま"
(near-verbatim): the hostname-keyword dictionaries and the
clusters/tiers/connected-components algorithm are copied here with only the
adaptations needed to plug into config_converter's own ``NSL1Link`` dataclass
(``ns_model.py``, which already has identical ``a_device``/``a_port``/
``b_device``/``b_port`` field names, so ``build_graph()`` below needs no
translation layer) and to fold in ``cfg['role_keyword_overrides']``
(config-driven keyword additions, DESIGN.md 4.4 item 3 / section 7).

Deliberately NOT ported from ``netbox_layout.py`` (unused by
``netbox_mapper.py``'s own integration, and not needed by DESIGN.md 4.4):
``calculate_tier_by_centrality`` (an alternative, centrality-only tiering
strategy that ``netbox_mapper.py`` itself never calls) and
``extract_device_number`` (only used by netbox_converter's own PPTX
coordinate logic, irrelevant to a NS ``device_location`` grid).

Per AGENTS.md ("Keep each tool self-contained (own README.md +
requirements.txt)") this is a local COPY, not a cross-tool import — the two
files are allowed to drift over time; see ``ns_model.py``'s module docstring
for the analogous, already-established precedent of documented divergence
between per-converter copies of a shared-origin file.
"""
from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

import networkx as nx

from .ns_model import NSDevice, NSL1Link, _order_row


# --- name helpers (verbatim from netbox_layout.py) --------------------------

def extract_device_base_name(device_name: str) -> str:
    """Base name without a trailing number, for clustering detection."""
    return re.sub(r"[-_]?\d+$", "", device_name).lower()


def get_redundant_keywords() -> Set[str]:
    return {
        "mpls", "wan", "internet", "isp", "carrier", "provider",
        "transit", "peering", "upstream", "backbone", "metro",
        "edge", "border", "bdr", "dmz", "perimeter",
        "core", "spine", "dcn",
        "dist", "distribution", "agg", "aggregation", "distrib",
        "acc", "access", "leaf", "tor", "floor", "closet", "idf",
        "sw", "switch", "rtr", "router", "rt", "gw", "gateway",
        "fw", "firewall", "fwall", "lb", "loadbalancer", "balancer",
        "vpn", "wlc", "wireless", "ctl", "ctrl", "controller",
        "ap", "accesspoint", "srv", "server", "host",
        "sec", "security", "ids", "ips", "asa", "ngfw", "utm",
        "pri", "primary", "secondary", "std", "standby",
        "actv", "active", "prim", "back", "backup", "ha", "red", "redundant",
        "main", "spare", "hot", "cold", "warm",
        "top", "bot", "bottom", "left", "right", "rght",
        "east", "west", "north", "south", "nth", "sth",
        "a", "b", "c", "d", "side",
        "abr", "asbr", "pe", "ce", "p", "rr", "reflector", "bgp",
        "dc", "datacenter", "pod", "rack", "row", "zone",
        "bldg", "building", "campus", "site", "branch", "remote",
        "stack", "cluster", "vss", "vpc", "mlag", "lag",
        "mgmt", "management", "oob", "console", "admin",
        "prod", "production", "dev", "test", "staging", "lab",
    }


def get_wan_keywords() -> Set[str]:
    return {
        "mpls", "wan", "internet", "isp", "carrier", "provider",
        "transit", "peering", "upstream", "backbone", "metro",
        "l3vpn", "vpls", "evpn", "sdwan", "overlay",
    }


# --- clustering + tiering (verbatim logic, parameterised by graph) ----------

def detect_device_clusters(G: "nx.Graph") -> Dict[str, Set[str]]:
    """Detect redundant-pair clusters (same base name + shared role keyword)."""
    if G.number_of_nodes() == 0:
        return {}
    base_name_groups: Dict[str, Set[str]] = defaultdict(set)
    for node in G.nodes():
        base_name_groups[extract_device_base_name(node)].add(node)

    clusters: Dict[str, Set[str]] = {}
    cluster_id = 0
    redundant_keywords = get_redundant_keywords()
    wan_keywords = get_wan_keywords()

    for base_name, devices in base_name_groups.items():
        if len(devices) < 2:
            continue
        devices_list = list(devices)
        if any(wan_kw in base_name.lower() for wan_kw in wan_keywords):
            continue
        matching_keyword = None
        for keyword in redundant_keywords:
            if all(keyword in d.lower() for d in devices_list):
                matching_keyword = keyword
                break
        if not matching_keyword:
            continue
        degrees = [G.degree(d) for d in devices_list]
        avg_degree = sum(degrees) / len(degrees) if degrees else 0
        similar_devices = set()
        for device in devices_list:
            if avg_degree == 0 or abs(G.degree(device) - avg_degree) <= max(avg_degree * 0.5, 2):
                similar_devices.add(device)
        if len(similar_devices) >= 2:
            clusters[f"cluster_{cluster_id}"] = similar_devices
            cluster_id += 1
    return clusters


# Bucket-name aliases accepted in cfg['role_keyword_overrides'] (DESIGN.md 4.4
# item 3 / section 7's "sample": {"core": ["core", "backbone"]}). Any override
# key not in this set is ignored (documented in compute_tiers_and_areas()).
_ROLE_BUCKET_NAMES = (
    "wan", "edge_router", "core", "distribution", "aggregation_sw",
    "security", "access", "endpoint",
)


def calculate_tier_by_device_role(
    G: "nx.Graph",
    node: str,
    role_keyword_overrides: Optional[Dict[str, List[str]]] = None,
) -> int:
    """Tier from device-role keywords in the name + connectivity (verbatim
    from netbox_layout.py, plus ``role_keyword_overrides`` keyword merging --
    DESIGN.md 4.4 item 3)."""
    degree = G.degree(node)
    name_lower = node.lower()
    overrides = role_keyword_overrides or {}

    def _merged(bucket: str, base: Set[str]) -> Set[str]:
        extra = overrides.get(bucket)
        return base | {str(k).lower() for k in extra} if extra else base

    wan_keywords = _merged("wan", {
        "mpls", "wan", "inet", "isp", "carr", "prov",
        "trans", "peer", "upstr", "bckbn",
        "extnet", "pubcld", "cldgw", "egress", "brdwan",
    })
    edge_router_base_keywords = _merged("edge_router", {
        "rtr", "router", "rt",
        "brdrtr", "bdrrtr", "perimr", "branch", "siter",
        "cer", "vpnedg", "inetedg", "dmzrtr", "ingres",
        "egres", "mplsed",
    })
    core_keywords = _merged("core", {
        "core", "spine", "fabric", "bckbn", "centr", "dccore",
        "mainc", "hspeed", "routco", "superc", "netwco",
        "enterc", "distco", "nxos", "iosxe",
    })
    distribution_keywords = _merged("distribution", {
        "dist", "agg", "distrib",
        "agglay", "campdi", "bldist", "flrdst", "accagg",
        "l3dist", "l3d", "routdi", "ivlr", "policy",
        "catalyst", "nexus",
    })
    aggregation_sw_base_keywords = _merged("aggregation_sw", {
        "sw", "switch",
        "aggsw", "stkmst", "stkmem", "clstagg", "idfagg",
        "mdfagg", "uplink", "intsw", "bldsw", "flrsw",
        "dataagg", "netagg", "mlagg",
    })
    security_keywords = _merged("security", {
        "fw", "firewall", "lb", "vpn", "gw", "gateway",
        "secapp", "utm", "ids", "ips", "proxy",
        "wlc", "asa", "webgw", "emailgw",
    })
    access_keywords = _merged("access", {
        "edge", "acc", "access",
        "accsw", "client", "user", "wkstat", "poe",
        "desksw", "flracc", "clstac", "portac", "endpt",
        "datapt", "cubicl",
    })
    endpoint_keywords = _merged("endpoint", {
        "host", "server", "pc", "wkstat", "print",
        "ipphon", "camera", "iot", "ap", "client",
        "term", "vm", "vmhost", "sensor", "hmi",
    })

    if any(k in name_lower for k in wan_keywords):
        return 0
    if any(k in name_lower for k in edge_router_base_keywords):
        neighbors = list(G.neighbors(node))
        has_external = any(
            any(wan_kw in str(G[node][n].get("links", [{}])[0].get("connection", "")).lower()
                for wan_kw in wan_keywords)
            for n in neighbors if G.has_edge(node, n)
        )
        return 1 if has_external else 3
    if any(k in name_lower for k in core_keywords):
        return 2
    if any(k in name_lower for k in distribution_keywords):
        return 4
    if any(k in name_lower for k in aggregation_sw_base_keywords):
        if any(k in name_lower for k in access_keywords):
            return 6
        if degree <= 3:
            return 6
        return 5
    if any(k in name_lower for k in security_keywords):
        return 2
    if degree == 1 or any(k in name_lower for k in endpoint_keywords):
        return 7
    if degree >= 8:
        return 3
    if degree >= 4:
        return 4
    return 6


def calculate_integrated_tier(
    G: "nx.Graph",
    clusters: Dict[str, Set[str]],
    stencil_tiers: Optional[Dict[str, int]] = None,
    role_keyword_overrides: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, int]:
    """Tier per node = min(name-keyword role tier, Stencil-derived tier).

    Verbatim logic from netbox_layout.py: config_converter has only the
    device NAME (+ graph degree) to infer a role via keywords, so this blends
    that with ``stencil_tiers`` (this converter's own ``_TIER`` dict, keyed
    by Stencil type — Cloud=0 .. Server/PC/Phone=5, see topology_mapper.py).
    Taking the min() keeps the MORE SPECIFIC of the two signals (e.g. name
    'core' -> tier 2 beats stencil L3Switch -> 3, so 'core' still sits above
    'distribution'); this deliberately mixes two non-identical tier SCALES
    (0-7 name/degree-based vs. 0-5 Stencil-based) as a heuristic blend, which
    is the same pattern already shipped by
    ``3rd_party/netbox_converter/src/netbox_mapper.py`` (its own ``_TIER``
    dict is 0-5, fed into this same ``min()``). Redundant pairs are pulled to
    a common tier (cluster constraint), as in the offline tool.
    """
    if G.number_of_nodes() == 0:
        return {}
    stencil_tiers = stencil_tiers or {}
    node_tiers: Dict[str, int] = {}
    for node in G.nodes():
        role_tier = calculate_tier_by_device_role(G, node, role_keyword_overrides)
        st = stencil_tiers.get(node)
        node_tiers[node] = min(role_tier, st) if st is not None else role_tier
    for _cid, cluster_devices in clusters.items():
        cluster_tiers = [node_tiers[n] for n in cluster_devices if n in node_tiers]
        if cluster_tiers:
            ct = min(cluster_tiers)
            for n in cluster_devices:
                node_tiers[n] = ct
    return node_tiers


# --- top-level: graph -> (network groups, tiers) ----------------------------

def build_graph(links: List[NSL1Link]) -> "nx.Graph":
    """Build the undirected device graph from ``NSL1Link`` objects, tagging
    each edge with a 'connection' string (peer names/ports) so the
    edge-router external-WAN check in ``calculate_tier_by_device_role`` works
    the same as in netbox_layout.py."""
    G = nx.Graph()
    for lk in links:
        if lk.a_device == lk.b_device:
            continue
        conn = f"{lk.a_device} {lk.a_port} {lk.b_device} {lk.b_port}"
        G.add_edge(lk.a_device, lk.b_device, links=[{"connection": conn}])
    return G


def compute_network_groups_and_tiers(
    links: List[NSL1Link],
    stencil_tiers: Optional[Dict[str, int]] = None,
    role_keyword_overrides: Optional[Dict[str, List[str]]] = None,
) -> Tuple[List[Set[str]], Dict[str, int]]:
    """Return (connected components sorted large->small, {device: tier}).

    For each connected component, detect redundant-pair clusters (offline
    logic), then compute the integrated tier blending the name-keyword tier
    with the Stencil-role tier (``stencil_tiers``). Devices with NO link at
    all are NOT in the graph (as in the offline tool) and therefore absent
    from both the returned components and the tiers dict — the caller
    (``topology_mapper.compute_tiers_and_areas`` / ``ensure_full_connectivity``)
    is responsible for handling such zero-degree devices as their own
    size-1 pseudo-component (DESIGN.md 4.6 item 5,
    ``min_component_size_for_inference``).
    """
    G = build_graph(links)
    if G.number_of_nodes() == 0:
        return [], {}
    components = sorted(
        nx.connected_components(G), key=lambda c: (-len(c), min(c))
    )
    tiers: Dict[str, int] = {}
    for comp in components:
        sub = G.subgraph(comp).copy()
        clusters = detect_device_clusters(sub)
        tiers.update(
            calculate_integrated_tier(sub, clusters, stencil_tiers, role_keyword_overrides)
        )
    return components, tiers


def _root_depths(G: "nx.Graph") -> Dict[str, int]:
    """Hop count from the most central redundant cluster of each component.

    The root is the cluster (``detect_device_clusters``) or single device
    with the highest mean closeness, ties broken by summed betweenness;
    every member of a cluster takes the smallest depth found among them, so
    redundant pairs share a row.
    """
    clusters = detect_device_clusters(G)
    cluster_of = {n: cid for cid, members in clusters.items() for n in members}
    betweenness = nx.betweenness_centrality(G)
    depth: Dict[str, int] = {}
    for comp in sorted(nx.connected_components(G), key=lambda c: (-len(c), min(c))):
        sub = G.subgraph(comp)
        closeness = nx.closeness_centrality(sub)
        members_of: Dict[str, List[str]] = defaultdict(list)
        for n in comp:
            members_of[cluster_of.get(n, n)].append(n)
        score = {
            key: (
                round(sum(closeness[n] for n in members) / len(members), 9),
                round(sum(betweenness[n] for n in members), 9),
                key,
            )
            for key, members in members_of.items()
        }
        root = max(score, key=lambda key: score[key])
        dist = nx.multi_source_dijkstra_path_length(sub, set(members_of[root]))
        for members in members_of.values():
            low = min(dist[n] for n in members)
            for n in members:
                depth[n] = low
    return depth


def refine_crowded_rows(
    devices: Dict[str, NSDevice],
    links: List[NSL1Link],
    crowd: int = 12,
    skip_areas: Optional[Set[str]] = None,
    min_real: int = 6,
) -> Set[str]:
    """Spread the rows of areas whose busiest row holds more than ``crowd``
    devices, in place, and return the names of the areas changed.

    Name keywords and stencil types often give every device of a large site
    the same tier, so one row holds dozens of wide devices and links run
    over them. In such an area:

    * a real device keeps its current row as the primary key and is split
      further by its hop count from the most central cluster
      (``_root_depths``), so core, distribution and access land on
      separate rows;
    * an inferred device (stencil tag ``inferred``) gets a row of its own
      right next to its neighbours: between them when they sit on
      different rows, otherwise above or below the row they share,
      whichever is narrower.

    Real rows use even numbers and inferred rows odd numbers, so a link
    never passes over a row of real devices it does not end on unless its
    endpoints were already more than one level apart.
    """
    skip = skip_areas or set()
    adjacency: Dict[str, Set[str]] = defaultdict(set)
    for lk in links:
        if lk.a_device != lk.b_device:
            adjacency[lk.a_device].add(lk.b_device)
            adjacency[lk.b_device].add(lk.a_device)

    by_area: Dict[str, List[str]] = defaultdict(list)
    for name, dev in devices.items():
        if dev.area not in skip:
            by_area[dev.area].append(name)

    def inferred(name: str) -> bool:
        return "inferred" in (devices[name].stencil.tags or [])

    changed: Set[str] = set()
    for area, names in sorted(by_area.items()):
        per_row: Dict[int, int] = defaultdict(int)
        for name in names:
            per_row[devices[name].row] += 1
        real = [n for n in names if not inferred(n)]
        if max(per_row.values()) <= crowd or len(real) < min_real:
            continue
        G = nx.Graph()
        G.add_nodes_from(real)
        for n in real:
            for peer in adjacency[n]:
                if peer in G:
                    G.add_edge(n, peer)
        depth = _root_depths(G)
        keys = sorted({(devices[n].row, depth[n]) for n in real})
        rank = {key: idx + 1 for idx, key in enumerate(keys)}
        row: Dict[str, int] = {n: 2 * rank[(devices[n].row, depth[n])] for n in real}
        width: Dict[int, int] = defaultdict(int)
        for n in real:
            width[row[n]] += 1

        pending = sorted((n for n in names if n not in row), key=lambda n: (-len(adjacency[n]), n))
        while pending:
            left = []
            for n in pending:
                rows = {row[p] for p in adjacency[n] if p in row}
                if not rows:
                    left.append(n)
                    continue
                low, high = min(rows), max(rows)
                if low != high:
                    target = high - 1
                elif low % 2:
                    target = low
                else:
                    target = low - 1 if width[low - 1] < width[low + 1] else low + 1
                row[n] = target
                width[target] += 1
            if len(left) == len(pending):
                bottom = max(row.values(), default=0) + 1
                for n in left:
                    row[n] = bottom
                break
            pending = left
        for n in names:
            devices[n].row = row[n]
        changed.add(area)
    return changed


_BLOCK_SWEEPS = 8
_MIN_AUTO_WRAP = 12


def _row_pair_crossings(upper: List[str], lower: List[str], adj: Dict[str, Set[str]]) -> int:
    """Link crossings between two adjacent rows (inversions, Fenwick tree)."""
    pos_lower = {n: i for i, n in enumerate(lower)}
    ends = sorted(
        (i, pos_lower[x]) for i, n in enumerate(upper) for x in adj.get(n, ()) if x in pos_lower
    )
    tree = [0] * (len(lower) + 1)
    crossings = 0
    for seen, (_i, j) in enumerate(ends):
        k, below = j + 1, 0
        while k > 0:
            below += tree[k]
            k -= k & -k
        crossings += seen - below
        k = j + 1
        while k <= len(lower):
            tree[k] += 1
            k += k & -k
    return crossings


def order_rows_by_blocks(
    tier_rows: List[List[str]],
    adjacency: Dict[str, Set[str]],
    wrap: int = 0,
    wrappable: Optional[Set[str]] = None,
) -> List[List[str]]:
    """Order each row by median sweeps (as netbox_converter does) while
    keeping devices joined by a same-row link next to each other.

    Devices linked inside a row form a block that moves as one unit, keyed
    by the median relative position of its members' neighbours in the row
    above (down sweep) or below (up sweep); inside a block the order comes
    from ``ns_model._order_row`` so same-row links stay short. The sweep
    result with the fewest crossings between adjacent rows is kept.

    With ``wrap`` > 0, a row made only of ``wrappable`` devices that is
    longer than ``wrap`` is folded into ``ceil(len / wrap)`` consecutive
    rows in its place: device ``i`` of the ordered row goes to fold
    ``i % folds``, so every fold keeps the order of the devices it attaches
    to and stays between the same two neighbouring rows. ``wrap`` < 0 means
    "as long as the longest row holding a non-wrappable device, at least
    ``_MIN_AUTO_WRAP``", so folded rows are no wider than the real rows.
    """
    ordered = _order_rows_by_blocks(tier_rows, adjacency)
    if wrap == 0 or not wrappable:
        return ordered
    if wrap < 0:
        wrap = max([_MIN_AUTO_WRAP] + [len(r) for r in ordered if any(n not in wrappable for n in r)])
    folded: List[List[str]] = []
    for row in ordered:
        if len(row) > wrap and all(n in wrappable for n in row):
            folds = -(-len(row) // wrap)
            folded.extend(row[k::folds] for k in range(folds))
        else:
            folded.append(row)
    return folded


def _order_rows_by_blocks(
    tier_rows: List[List[str]],
    adjacency: Dict[str, Set[str]],
) -> List[List[str]]:
    """Block-aware median sweeps; see ``order_rows_by_blocks``."""
    rows = [list(r) for r in tier_rows if r]
    if not rows:
        return []
    names = {n for r in rows for n in r}
    adj = {n: {x for x in adjacency.get(n, ()) if x in names} for n in names}
    row_of = {n: ri for ri, r in enumerate(rows) for n in r}

    def blocks_in(ri: int) -> List[List[str]]:
        seen: Set[str] = set()
        out: List[List[str]] = []
        for start in sorted(rows[ri]):
            if start in seen:
                continue
            seen.add(start)
            stack, block = [start], []
            while stack:
                n = stack.pop()
                block.append(n)
                for x in adj[n]:
                    if row_of[x] == ri and x not in seen:
                        seen.add(x)
                        stack.append(x)
            out.append(sorted(block))
        return out

    def flatten(blocks: List[List[str]]) -> List[str]:
        out: List[str] = []
        for block in blocks:
            if len(block) == 1:
                out.extend(block)
                continue
            inside = {tuple(sorted((a, b))) for a in block for b in adj[a] if b in block}
            out.extend(_order_row(block, inside, {n: float(i) for i, n in enumerate(block)}))
        return out

    blocks = [blocks_in(ri) for ri in range(len(rows))]
    rows = [flatten(b) for b in blocks]

    def relative(row: List[str]) -> Dict[str, float]:
        span = max(1, len(row) - 1)
        return {n: i / span for i, n in enumerate(row)}

    def sweep(ri: int, fixed: int) -> None:
        anchor, current = relative(rows[fixed]), relative(rows[ri])
        keyed = []
        for block in blocks[ri]:
            near = [anchor[x] for n in block for x in adj[n] if x in anchor]
            key = statistics.median(near) if near else sum(current[n] for n in block) / len(block)
            keyed.append((key, min(current[n] for n in block), block))
        keyed.sort(key=lambda item: (item[0], item[1]))
        blocks[ri] = [block for _k, _c, block in keyed]
        rows[ri] = flatten(blocks[ri])

    def total() -> int:
        return sum(_row_pair_crossings(rows[i], rows[i + 1], adj) for i in range(len(rows) - 1))

    best, best_crossings = [list(r) for r in rows], total()
    for _ in range(_BLOCK_SWEEPS):
        for ri in range(1, len(rows)):
            sweep(ri, ri - 1)
        for ri in range(len(rows) - 2, -1, -1):
            sweep(ri, ri + 1)
        crossings = total()
        if crossings < best_crossings:
            best, best_crossings = [list(r) for r in rows], crossings
        if best_crossings == 0:
            break
    return best


# Network Sketcher L1 drawing, measured on the offline engine's pptx (EMU):
# a box is as wide as its label or its busier top/bottom port edge and as
# tall as its busier left/right edge; rows are packed with a gap and centred
# in their area; area rows are packed and centred in the drawing.
_EMU_CHAR = 60_000
_EMU_PORT_X = 183_000
_EMU_PORT_Y = 230_000
_EMU_BOX_MIN = (417_000, 183_000)
_EMU_GAP_X = 2_000_000
_EMU_GAP_Y = 1_300_000
_EMU_AREA_MARGIN = 1_700_000
_EMU_AREA_GAP = 2_000_000


def estimate_area_size(
    grid: List[List[str]],
    adjacency: Dict[str, Set[str]],
) -> Tuple[float, float]:
    """Approximate (width, height) in EMU of one area as the engine draws it."""
    where = {n: (ri, ci) for ri, row in enumerate(grid) for ci, n in enumerate(row) if n != "_AIR_"}
    width = height = 0.0
    for ri, row in enumerate(grid):
        row_w, row_h = 0.0, float(_EMU_BOX_MIN[1])
        for n in row:
            up = down = left = right = 0
            for peer in adjacency.get(n, ()):
                if peer not in where or n not in where:
                    continue
                pr, pc = where[peer]
                if pr < ri:
                    up += 1
                elif pr > ri:
                    down += 1
                elif pc < where[n][1]:
                    left += 1
                else:
                    right += 1
            label = 0 if n == "_AIR_" else _EMU_CHAR * len(n) + 30_000
            row_w += max(_EMU_BOX_MIN[0], label, _EMU_PORT_X * max(up, down))
            row_h = max(row_h, _EMU_PORT_Y * max(left, right))
        row_w += _EMU_GAP_X * max(0, len(row) - 1)
        width = max(width, row_w)
        height += row_h + (_EMU_GAP_Y if ri else 0)
    return width + 2 * _EMU_AREA_MARGIN, height + 2 * _EMU_AREA_MARGIN


def pack_area_rows(
    area_layout: List[List[str]],
    area_to_devices: Dict[str, List[List[str]]],
    links: List[NSL1Link],
) -> List[List[str]]:
    """Re-flow the non-waypoint areas into rows so the drawing is about as
    wide as it is tall.

    Areas keep their order (largest first, ``Closed`` last) and fill rows
    left to right; the row width limit is chosen from the widest area up to
    the whole single row by whichever packing gives a width/height ratio
    closest to 1. The engine centres each area row, so an area that is much
    wider than the rest gets a row of its own and the others pack below it.
    Waypoint rows (``*_wp_``) stay on top unchanged.
    """
    adjacency: Dict[str, Set[str]] = defaultdict(set)
    for lk in links:
        if lk.a_device != lk.b_device:
            adjacency[lk.a_device].add(lk.b_device)
            adjacency[lk.b_device].add(lk.a_device)
    wp_rows = [row for row in area_layout if row and all(a.endswith("_wp_") for a in row)]
    areas = [a for row in area_layout for a in row if not a.endswith("_wp_")]
    if len(areas) <= 1:
        return area_layout
    size = {a: estimate_area_size(area_to_devices.get(a, []), adjacency) for a in areas}

    def flow(limit: float) -> List[List[str]]:
        rows: List[List[str]] = [[]]
        used = 0.0
        for a in areas:
            w = size[a][0]
            if rows[-1] and used + _EMU_AREA_GAP + w > limit:
                rows.append([])
                used = 0.0
            used += (_EMU_AREA_GAP if rows[-1] else 0) + w
            rows[-1].append(a)
        return rows

    def ratio(rows: List[List[str]]) -> float:
        w = max(sum(size[a][0] for a in r) + _EMU_AREA_GAP * (len(r) - 1) for r in rows)
        h = sum(max(size[a][1] for a in r) for r in rows) + _EMU_AREA_GAP * (len(rows) - 1)
        return abs(math.log(w / max(h, 1.0)))

    widest = max(size[a][0] for a in areas)
    single = sum(size[a][0] for a in areas) + _EMU_AREA_GAP * (len(areas) - 1)
    limits = sorted({widest, single} | {widest + (single - widest) * k / 20 for k in range(1, 20)})
    best = min((flow(limit) for limit in limits), key=lambda rows: (round(ratio(rows), 6), len(rows)))
    return [list(r) for r in wp_rows] + best


def compute_area_components(
    links: List[NSL1Link],
    waypoint_devices: Optional[Set[str]] = None,
) -> List[Set[str]]:
    """Return the connected components of the NON-WAYPOINT subgraph, sorted
    large->small (then by ``min(name)`` for determinism), for AREA grouping.

    Contrast with ``compute_network_groups_and_tiers()`` above, which builds a
    single graph that INCLUDES waypoint/cloud edges (used for TIER assignment,
    where a device's WAN/cloud adjacency legitimately matters). This helper
    instead DROPS every link that touches a ``waypoint_devices`` node before
    computing components, so a shared cloud waypoint (e.g. ``Dummy_CL_1``,
    ``stencil_type == NS_CLOUD``) does NOT bridge otherwise-separate
    real-device groups into a single area (DESIGN.md 4.4.1 "waypoint-excluded
    connected-component area grouping"). This is what makes each set of
    contiguously-wired NON-waypoint devices become its own side-by-side area.

    Devices with NO non-waypoint link at all (linkless, or wired only to a
    waypoint) are absent from the returned components -- the caller
    (``topology_mapper.build_model``) is responsible for routing them (a
    truly linkless device to the shared "Closed" area; a waypoint-only device
    to its own singleton area).
    """
    wp = waypoint_devices or set()
    non_wp_links = [
        lk for lk in links
        if lk.a_device not in wp and lk.b_device not in wp
    ]
    G = build_graph(non_wp_links)
    if G.number_of_nodes() == 0:
        return []
    return sorted(
        nx.connected_components(G), key=lambda c: (-len(c), min(c))
    )
