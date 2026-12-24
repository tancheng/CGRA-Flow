"""Per-tile port limit shared by the Web UI backend.

The limit is a property of the target hardware. It comes from the architecture
(`maxPortsPerTile` in the UI JSON, exported as `max_ports_per_tile` in both
the Neura and the VectorCGRA yaml) and defaults to 8, the most VectorCGRA
tiles have.

A tile has that many data ports. It uses one port per neighbor offset it links to (in
either direction), and the cardinal ports facing the CGRA edge are reserved for
the data memory and inter-CGRA connections. Links between non-adjacent tiles
("multi-hop links") can only take the remaining ports. Neura (`Architecture::
verifyTilePorts`) and VectorCGRA (`ParamCGRA.finalizeLinks`) apply the same rule,
so a design is rejected the same way when it is exported, mapped, or simulated.

The check follows the hardware VectorCGRA builds, so Neura can be laxer:
- A ring counts as a mesh. VectorCGRA has no ring inside a CGRA and builds a
  mesh for it; Neura's ring has fewer links.
- Links to a disabled tile still count. VectorCGRA keeps a disabled tile in the
  fabric with its links, so their ports stay taken on the neighbors; Neura
  drops those links.
Anything this check accepts, Neura accepts too.
"""

from __future__ import annotations

from typing import Iterable

# Default limit, and the most VectorCGRA tiles support.
MAX_TILE_PORTS = 8

_COMPASS = {
    (1, 0): "EAST", (-1, 0): "WEST", (0, 1): "NORTH", (0, -1): "SOUTH",
    (1, 1): "NORTHEAST", (-1, 1): "NORTHWEST", (1, -1): "SOUTHEAST", (-1, -1): "SOUTHWEST",
}


def port_name(dx: int, dy: int) -> str:
    """Neura's name for the port facing offset (dx, dy)."""
    return _COMPASS.get((dx, dy), f"X{dx}Y{dy}")


def base_links(rows: int, cols: int, topology: str) -> set[tuple[tuple[int, int], tuple[int, int]]]:
    """Directed links of the base topology of one CGRA.

    A mesh links cardinal neighbors and a king mesh adds diagonals. A ring
    counts as a mesh, the hardware VectorCGRA builds for it.
    """
    steps = [(1, 0), (-1, 0), (0, 1), (0, -1)]
    if topology == "king_mesh":
        steps += [(1, 1), (-1, 1), (1, -1), (-1, -1)]
    links = set()
    for y in range(rows):
        for x in range(cols):
            for dx, dy in steps:
                if 0 <= x + dx < cols and 0 <= y + dy < rows:
                    links.add(((x, y), (x + dx, y + dy)))
    return links


def tile_port_errors(
    rows: int,
    cols: int,
    links: Iterable[tuple[tuple[int, int], tuple[int, int]]],
    max_ports: int = MAX_TILE_PORTS,
) -> list[str]:
    """Returns one message per tile that needs more than `max_ports` ports."""
    offsets: dict[tuple[int, int], set[tuple[int, int]]] = {
        (x, y): set() for y in range(rows) for x in range(cols)
    }
    for (sx, sy), (dx_, dy_) in links:
        if (sx, sy) in offsets:
            offsets[(sx, sy)].add((dx_ - sx, dy_ - sy))
        if (dx_, dy_) in offsets:
            offsets[(dx_, dy_)].add((sx - dx_, sy - dy_))
    errors = []
    for (x, y), used in sorted(offsets.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        used = set(used)
        if x == 0:
            used.add((-1, 0))
        if x == cols - 1:
            used.add((1, 0))
        if y == 0:
            used.add((0, -1))
        if y == rows - 1:
            used.add((0, 1))
        if len(used) > max_ports:
            names = " ".join(port_name(dx, dy) for dx, dy in sorted(used))
            errors.append(
                f"Tile ({x}, {y}) needs {len(used)} ports, but a tile has {max_ports} "
                f"(edge-facing cardinal ports are reserved): {names}"
            )
    return errors
