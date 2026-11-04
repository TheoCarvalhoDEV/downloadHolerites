"""Robô de Holerites SEPLAG MT — ponto de entrada. Rode: python main.py"""

import customtkinter as ctk

from ui import HoleriteApp

if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    root = ctk.CTk()
    HoleriteApp(root)
    root.mainloop()
