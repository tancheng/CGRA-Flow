"""Reusable UI widgets and thread-safe Tkinter helpers."""

from __future__ import annotations

from typing import Any, Callable


class ToolTip:
    """Lightweight hover tooltip for Tkinter / CustomTkinter widgets."""

    def __init__(self, widget: Any):
        self.widget = widget
        self.tipwindow: Any = None
        self.text: str = ""

    def showtip(self, text: str) -> None:
        import customtkinter

        self.text = text
        if self.tipwindow or not self.text:
            return
        bbox = self.widget.bbox("insert") or (0, 0, 0, 0)
        x = bbox[0] + self.widget.winfo_rootx() + 57
        y = bbox[1] + bbox[3] + self.widget.winfo_rooty() + 27
        self.tipwindow = tw = customtkinter.CTkToplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        label = customtkinter.CTkLabel(tw, text=self.text)
        label.pack(ipadx=4, ipady=2)

    def hidetip(self) -> None:
        tw = self.tipwindow
        self.tipwindow = None
        if tw is not None:
            tw.destroy()


def create_tooltip(widget: Any, text: str) -> ToolTip:
    """Attaches a hover tooltip displaying `text` to `widget`."""
    tooltip = ToolTip(widget)
    widget.bind("<Enter>", lambda _event: tooltip.showtip(text))
    widget.bind("<Leave>", lambda _event: tooltip.hidetip())
    return tooltip


def set_entry_value(entry: Any, value: Any) -> None:
    """Replaces the content of a Tkinter / CTkEntry widget with `value`."""
    entry.delete(0, "end")
    entry.insert(0, str(value))


def schedule_ui_call(master: Any, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Safely marshals a UI mutation onto the Tkinter main thread."""
    if master is None:
        callback(*args, **kwargs)
        return
    master.after(0, lambda: callback(*args, **kwargs))
