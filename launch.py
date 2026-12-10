"""Startup theme selector launcher for CGRA-Flow."""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter
from pathlib import Path

import customtkinter
from PIL import Image


THEME_CONFIGS = {
    0: {
        "name": "dark",
        "appearance": "dark",
        "frame_color": "#292929",
        "button_color": "#1F538D",
        "image_file": "dark_theme.png",
        "args": [],
    },
    1: {
        "name": "light",
        "appearance": "light",
        "frame_color": "#D9D9D9",
        "button_color": "#3A7EBF",
        "image_file": "light_theme.png",
        "args": ["--theme", "light"],
    },
    2: {
        "name": "classic",
        "appearance": "light",
        "frame_color": "#F0F0F0",
        "button_color": "#808080",
        "image_file": "classic_theme.png",
        "args": [],
    },
}


def build_launch_command(theme_value: int, repo_root: Path) -> tuple[list[str], Path]:
    """Returns `(command, working_dir)` for the selected theme mode."""
    build_dir = repo_root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    if theme_value == 2:
        script = repo_root / "mode_classic.py"
        return [sys.executable, str(script)], build_dir
    script = repo_root / "mode_dark_light.py"
    extra_args = list(THEME_CONFIGS.get(theme_value, THEME_CONFIGS[0])["args"])
    return [sys.executable, str(script), *extra_args], build_dir


def main() -> None:
    customtkinter.set_appearance_mode("Dark")
    customtkinter.set_default_color_theme("dark-blue")

    repo_root = Path(__file__).resolve().parent
    image_dir = repo_root / "doc" / "theme"

    master = customtkinter.CTk()
    master.title("Startup theme selector")
    master.geometry("500x500")
    master.resizable(False, False)

    preview_images = {
        key: customtkinter.CTkImage(Image.open(image_dir / cfg["image_file"]), size=(500, 410))
        for key, cfg in THEME_CONFIGS.items()
    }

    main_frame = customtkinter.CTkFrame(master)
    main_frame.grid(row=0, column=0, sticky="nsew")
    main_frame.grid_rowconfigure(0, weight=1)
    main_frame.grid_rowconfigure(1, weight=3)
    main_frame.grid_columnconfigure(0, weight=1)

    radiobutton_frame = customtkinter.CTkFrame(main_frame)
    radiobutton_frame.grid(row=0, column=0, sticky="nsew")
    radiobutton_frame.grid_rowconfigure(0, weight=1)
    radiobutton_frame.grid_rowconfigure(1, weight=2)
    for col in range(3):
        radiobutton_frame.grid_columnconfigure(col, weight=1)

    theme_radio_var = tkinter.IntVar(value=0)

    preview_label = customtkinter.CTkLabel(
        main_frame, text="", image=preview_images[0], compound="bottom", anchor="center"
    )
    preview_label.grid(row=1, column=0)

    def launch_ui() -> None:
        cmd, cwd = build_launch_command(theme_radio_var.get(), repo_root)
        env = dict(os.environ)
        existing_py = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{repo_root}{os.pathsep}{existing_py}" if existing_py else str(repo_root)
        )
        subprocess.Popen(cmd, cwd=str(cwd), env=env)
        master.destroy()

    def switch_ui() -> None:
        selected = theme_radio_var.get()
        cfg = THEME_CONFIGS.get(selected, THEME_CONFIGS[0])
        customtkinter.set_appearance_mode(cfg["appearance"])
        if selected != 2:
            customtkinter.set_default_color_theme("dark-blue")
        radiobutton_frame.configure(fg_color=cfg["frame_color"])
        launch_button.configure(fg_color=cfg["button_color"])
        preview_label.configure(image=preview_images[selected])

    header_label = customtkinter.CTkLabel(
        radiobutton_frame,
        text="Please choose the theme mode: ",
        font=customtkinter.CTkFont(size=15, weight="bold"),
    )
    header_label.grid(row=0, column=0, columnspan=2, padx=(10, 5), pady=(10, 10), sticky="w")

    launch_button = customtkinter.CTkButton(
        master=radiobutton_frame, text="LaunchUI", command=launch_ui
    )
    launch_button.grid(row=0, column=2, pady=(10, 10), sticky="w")

    for col, (label, val) in enumerate((("Light", 1), ("Dark", 0), ("Classic", 2))):
        btn = customtkinter.CTkRadioButton(
            master=radiobutton_frame,
            text=label,
            variable=theme_radio_var,
            value=val,
            command=switch_ui,
        )
        btn.grid(row=1, column=col, pady=(10, 10), padx=(10, 0), sticky="w")

    master.mainloop()


if __name__ == "__main__":
    main()
