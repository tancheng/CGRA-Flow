"""Centralized theme color palettes for CGRA-Flow's GUI."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ThemePalette:
    appearance_mode: str
    color_theme: str
    canvas_bg: str
    canvas_line: str
    multi_cgra_frame: str
    multi_cgra_tile: str
    multi_cgra_txt: str
    multi_cgra_selected: str
    mapped_tile_colors: tuple[str, ...] = (
        "#FFF113",
        "#75D561",
        "#F2CB67",
        "#FFAC73",
        "#F3993A",
        "#B3FF04",
        "#C2FFFF",
    )


DARK_PALETTE = ThemePalette(
    appearance_mode="dark",
    color_theme="dark-blue",
    canvas_bg="#212121",
    canvas_line="white",
    multi_cgra_frame="#14375E",
    multi_cgra_tile="#1F538D",
    multi_cgra_txt="white",
    multi_cgra_selected="lightblue",
)

LIGHT_PALETTE = ThemePalette(
    appearance_mode="light",
    color_theme="dark-blue",
    canvas_bg="#E5E5E5",
    canvas_line="black",
    multi_cgra_frame="#325882",
    multi_cgra_tile="#3A7EBF",
    multi_cgra_txt="black",
    multi_cgra_selected="lightblue",
)


def get_theme_palette(theme_name: str | None) -> ThemePalette:
    """Returns the ThemePalette matching `theme_name` (defaults to dark)."""
    if (theme_name or "").strip().lower() == "light":
        return LIGHT_PALETTE
    return DARK_PALETTE
