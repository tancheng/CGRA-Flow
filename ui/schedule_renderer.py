"""Mapping schedule application and Tkinter canvas rendering."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ui.theme import DARK_PALETTE, ThemePalette


def apply_schedule_to_cgra(cgra_param: Any, schedule: Mapping[str, Any]) -> tuple[int, int]:
    """Clears stale mappings and populates `tile.mapping` and `link.mapping` from `schedule`.

    Returns:
        `(mapped_tile_slots, mapped_link_slots)` counts for verification/telemetry.
    """
    for tile in getattr(cgra_param, "tiles", []):
        tile.mapping = {}
    for link in getattr(cgra_param, "updatedLinks", []):
        link.mapping = set()

    tile_slots = 0
    for str_tile_id, cycle_map in (schedule.get("tiles") or {}).items():
        tile = cgra_param.getTileOfID(int(str_tile_id))
        if tile is None:
            continue
        for str_cycle, ops in (cycle_map or {}).items():
            if ops:
                tile.mapping[int(str_cycle)] = ops[0]
                tile_slots += 1

    link_slots = 0
    for str_src_id, dst_map in (schedule.get("links") or {}).items():
        src_tile = cgra_param.getTileOfID(int(str_src_id))
        if src_tile is None:
            continue
        for str_dst_id, cycles in (dst_map or {}).items():
            dst_tile = cgra_param.getTileOfID(int(str_dst_id))
            if dst_tile is None:
                continue
            link = cgra_param.getUpdatedLink(src_tile, dst_tile)
            if link is None:
                continue
            for cycle in cycles or ():
                link.mapping.add(int(cycle))
                link_slots += 1

    return tile_slots, link_slots


def render_schedule_on_canvas(
    canvas: Any,
    cgra_param: Any,
    mapping_ii: int,
    *,
    palette: ThemePalette = DARK_PALETTE,
    tile_width: int = 70,
    tile_height: int = 70,
    link_length: int = 40,
    mem_width: int = 50,
    border: int = 4,
    interval: int = 10,
    frame_label_font_size: int = 15,
) -> None:
    """Draws the modulo-scheduled CGRA mapping across `0 .. mapping_ii - 1` cycles."""
    import tkinter
    import customtkinter

    if not getattr(cgra_param, "tiles", None) or mapping_ii <= 0:
        return

    actual_tile_w = cgra_param.tiles[0].width
    actual_tile_h = cgra_param.tiles[0].height
    grid_width = (tile_width + link_length) * cgra_param.columns - link_length
    grid_height = (tile_height + link_length) * cgra_param.rows - link_length
    cgra_width = grid_width + mem_width + link_length + 20

    canvas.delete("all")
    canvas.configure(scrollregion=(0, 0, mapping_ii * cgra_width, grid_height + 40 + border))

    colors: Sequence[str] = palette.mapped_tile_colors
    base_x = 0
    for cycle in range(mapping_ii):
        spm_label = customtkinter.CTkButton(
            canvas, text="Data\nSPM", state="disabled", text_color_disabled="white"
        )
        canvas.create_window(
            base_x + border, border, window=spm_label, height=grid_height, width=mem_width, anchor="nw"
        )

        cycle_color = colors[cycle % len(colors)]

        for tile in cgra_param.tiles:
            if tile.disabled:
                continue
            if cycle in tile.mapping:
                button = customtkinter.CTkButton(
                    canvas,
                    text=str(tile.mapping[cycle]),
                    state="disabled",
                    border_width=2,
                    font=customtkinter.CTkFont(size=10, weight="bold"),
                    text_color_disabled="black",
                    fg_color=cycle_color,
                    border_color=cycle_color,
                )
            else:
                button = customtkinter.CTkButton(
                    canvas,
                    text=f"Tile {tile.ID}",
                    state="disabled",
                    text_color_disabled="white",
                )
            pos_x, pos_y = tile.getPosXY(base_x + border, border)
            canvas.create_window(
                pos_x, pos_y, window=button, height=actual_tile_h, width=actual_tile_w, anchor="nw"
            )

        for link in cgra_param.updatedLinks:
            if link.disabled:
                continue
            src_x, src_y = link.getSrcXY(base_x + border, border)
            dst_x, dst_y = link.getDstXY(base_x + border, border)
            if cycle in link.mapping:
                canvas.create_line(
                    src_x, src_y, dst_x, dst_y, arrow=tkinter.LAST, width=3, fill=cycle_color
                )
            else:
                canvas.create_line(
                    src_x, src_y, dst_x, dst_y, arrow=tkinter.LAST, fill=palette.canvas_line
                )

        cycle_label = customtkinter.CTkLabel(
            canvas,
            text=f"Cycle {cycle} ",
            font=customtkinter.CTkFont(size=frame_label_font_size, weight="bold"),
        )
        canvas.create_window(
            base_x + cgra_width / 2, grid_height + 30 + border, window=cycle_label, height=20, width=80
        )

        base_x += cgra_width
        canvas.create_line(base_x - 5, interval, base_x - 5, grid_height, width=2, dash=(10, 2), fill="grey")
