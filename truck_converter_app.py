#!/usr/bin/env python3
"""The window for truck_converter.py: pick a SnowRunner truck, read the verdict, convert it.

With arguments it behaves like truck_converter.py, so the packed .exe can be tested without the window.
Build the .exe with:  pyinstaller --onefile --windowed --name "SnowRunner Truck Converter" truck_converter_app.py
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import traceback
import webbrowser

import game_paths as gp
import truck_converter as tc

GUIDE = "https://pr1m4lc0d3.github.io/expeditions-map-guide/65-vehicles/convert-a-snowrunner-truck.html"
BG, PANEL, INK, SOFT, GO = "#1d2124", "#282e32", "#f0ede6", "#a9b0b3", "#d9822b"
COLORS = {"good": "#7fc97f", "partly": "#f0b84a", "no": "#ee7766"}


def settings_file() -> str:
    return os.path.join(gp.user_dir(), "truck_converter_settings.json")


def load_folders() -> None:
    try:
        for k, v in json.load(open(settings_file(), encoding="utf-8")).items():
            if k in ("EXPEDITIONS_DIR", "SNOWRUNNER_DIR") and os.path.isdir(v):
                os.environ.setdefault(k, v)
    except (OSError, ValueError, AttributeError):
        pass


def run_window() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    load_folders()
    root = tk.Tk()
    root.title("SnowRunner Truck Converter for Expeditions")
    root.configure(bg=BG)
    root.geometry("980x680")
    root.minsize(820, 560)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=INK, rowheight=26, borderwidth=0,
                    font=("Segoe UI", 10))
    style.map("Treeview", background=[("selected", "#4a5359")], foreground=[("selected", INK)])
    style.configure("TProgressbar", background=GO, troughcolor=PANEL, borderwidth=0)
    style.configure("Vertical.TScrollbar", background="#4a5359", troughcolor=PANEL, borderwidth=0, arrowcolor=INK)

    def label(parent, words, size=10, color=INK, bold=False):
        return tk.Label(parent, text=words, bg=BG, fg=color, anchor="w", justify="left",
                        font=("Segoe UI", size, "bold" if bold else "normal"))

    def button(parent, words, cmd, main=False):
        return tk.Button(parent, text=words, command=cmd, relief="flat", bd=0, padx=14, pady=7, cursor="hand2",
                         bg=GO if main else "#3a4247", fg="#1a1208" if main else INK, disabledforeground="#7b8285",
                         activebackground="#eb9a49" if main else "#4a5359", activeforeground="#1a1208" if main else INK,
                         font=("Segoe UI", 10, "bold" if main else "normal"))

    left = tk.Frame(root, bg=BG)
    left.pack(side="left", fill="y", padx=(18, 9), pady=16)
    right = tk.Frame(root, bg=BG)
    right.pack(side="left", fill="both", expand=True, padx=(9, 18), pady=16)

    label(left, "1. Pick a SnowRunner truck", 13, bold=True).pack(fill="x")
    label(left, "Trucks you're subscribed to in SnowRunner:", color=SOFT).pack(fill="x", pady=(2, 6))
    row = tk.Frame(left, bg=BG)
    row.pack(fill="both", expand=True)
    mods = ttk.Treeview(row, show="tree", selectmode="browse")
    mods.column("#0", width=330)
    bar = ttk.Scrollbar(row, command=mods.yview)
    mods.configure(yscrollcommand=bar.set)
    mods.pack(side="left", fill="both", expand=True)
    bar.pack(side="left", fill="y")
    label(left, "Or a mod you downloaded:", color=SOFT).pack(fill="x", pady=(10, 4))
    pick = button(left, "Choose a .zip or .pak file", lambda: choose())
    pick.pack(fill="x")
    label(left, "Trucks you've converted", 11, bold=True).pack(fill="x", pady=(18, 4))
    done = ttk.Treeview(left, show="tree", selectmode="browse", height=4)
    done.column("#0", width=330)
    done.pack(fill="x")
    drop = button(left, "Remove the selected truck", lambda: remove())
    drop.pack(fill="x", pady=(6, 0))

    label(right, "2. Read this before you convert", 13, bold=True).pack(fill="x")
    box = tk.Text(right, wrap="word", bg=PANEL, fg=INK, relief="flat", padx=16, pady=14, font=("Segoe UI", 10),
                  spacing1=2, spacing3=3, cursor="arrow", state="disabled", height=10)
    box.pack(fill="both", expand=True, pady=(8, 12))
    box.tag_configure("name", font=("Segoe UI", 15, "bold"), spacing3=4)
    box.tag_configure("head", font=("Segoe UI", 11, "bold"), spacing1=12)
    box.tag_configure("row", lmargin1=6, lmargin2=20)
    for k, c in COLORS.items():
        box.tag_configure(k, foreground=c, font=("Segoe UI", 11, "bold"))
    label(right, "3. Convert it", 13, bold=True).pack(fill="x")
    line = tk.Frame(right, bg=BG)
    line.pack(fill="x", pady=(8, 6))
    label(line, "Name in the game's mod list:", color=SOFT).pack(side="left")
    name = tk.Entry(line, bg=PANEL, fg=INK, insertbackground=INK, relief="flat", font=("Segoe UI", 10))
    name.pack(side="left", fill="x", expand=True, padx=(8, 0), ipady=5)
    foot = tk.Frame(right, bg=BG)
    foot.pack(fill="x", pady=(6, 0))
    go = button(foot, "Convert and install", lambda: convert(), main=True)
    go.pack(side="left")
    button(foot, "Open the guide", lambda: webbrowser.open(GUIDE)).pack(side="left", padx=10)
    status = label(foot, "", color=SOFT)
    status.pack(side="left", fill="x", expand=True)
    prog = ttk.Progressbar(right, mode="indeterminate")

    jobs: queue.Queue = queue.Queue()
    now: dict = {"mod": None, "result": None, "busy": False}

    def show(rows) -> None:
        box.configure(state="normal")
        box.delete("1.0", "end")
        for words, tag in rows:
            box.insert("end", words + "\n", tag)
        box.configure(state="disabled")

    def report(rep: tc.Report) -> None:
        rows = [(rep.name, "name"), (rep.headline, rep.verdict)]
        for title, items in (("Why" if rep.verdict == "no" else "Know this first", rep.reasons),
                             ("What you lose", rep.lost), ("What gets changed", rep.fixed)):
            if items:
                rows += [(title, "head")] + [("\u2022  " + i, "row") for i in items]
        if rep.verdict != "no":
            rows += [("Worth knowing", "head"),
                     ("\u2022  Keep converted trucks for yourself. Ask the author before you share one.", "row")]
        show(rows)

    def busy(on: bool, words: str = "") -> None:
        now["busy"] = on
        status.configure(text=words)
        for b in (pick, drop):
            b.configure(state="disabled" if on else "normal")
        ready = not on and now["result"] is not None and now["result"][0].verdict != "no"
        go.configure(state="normal" if ready else "disabled", bg=GO if ready else "#3a4247")
        if on:
            prog.pack(fill="x", pady=(10, 0))
            prog.start(12)
        else:
            prog.stop()
            prog.pack_forget()

    def work(task, after) -> None:
        def run():
            try:
                jobs.put(("ok", after, task()))
            except tc.Problem as e:
                jobs.put(("problem", None, str(e)))
            except Exception:                                    # noqa: BLE001
                jobs.put(("crash", None, traceback.format_exc()))
        threading.Thread(target=run, daemon=True).start()

    def poll() -> None:
        while True:
            try:
                kind, after, value = jobs.get_nowait()
            except queue.Empty:
                break
            if kind == "say":
                status.configure(text=value)
            elif kind == "ok":
                after(value)
            else:
                busy(False)
                if kind == "problem" and "wasn't found on this PC" in value:
                    ask_folder(value)
                elif kind == "problem":
                    show([("It stopped", "name"), (value, "no")])
                else:
                    show([("Something went wrong in the converter", "name"),
                          ("Nothing was installed. If you report this, send the text below.", "no"), (value, "row")])
        root.after(80, poll)

    def ask_folder(words: str) -> None:
        messagebox.showinfo("Where is Expeditions?", words + "\n\nPick the game's folder: the one that has "
                            "'preload' and 'Sources' in it.")
        d = filedialog.askdirectory(title="The Expeditions game folder")
        if not d:
            return
        os.environ["EXPEDITIONS_DIR"] = os.path.normpath(d)
        tc._games.clear()
        try:
            json.dump({"EXPEDITIONS_DIR": os.path.normpath(d)}, open(settings_file(), "w", encoding="utf-8"))
        except OSError:
            pass
        if now["mod"]:
            check(now["mod"])

    def check(path: str) -> None:
        now.update(mod=path, result=None)
        show([("Checking the truck...", "name"), ("Nothing changes in your game until you press Convert.", "row")])
        busy(True, "Reading the mod")

        def task():
            m = tc.load_mod(path)
            return (*tc.convert(m, lambda s: jobs.put(("say", None, s))), m)

        def after(v):
            now["result"] = v
            report(v[0])
            name.delete(0, "end")
            name.insert(0, v[0].name)
            busy(False)
        work(task, after)

    def choose() -> None:
        p = filedialog.askopenfilename(title="A SnowRunner mod", filetypes=[("SnowRunner mods", "*.zip *.pak")])
        if p:
            mods.selection_set(())
            check(p)

    def convert() -> None:
        rep, main_m, pc, m = now["result"]
        title = name.get().strip() or rep.name
        busy(True, "Writing the truck into Expeditions")

        def after(_dest):
            busy(False)
            refresh()
            show([(f"{title} is in Expeditions", "name"), ("Finished.", "good"), ("What to do now", "head"),
                  ("\u2022  Start Expeditions and open your save.", "row"),
                  ("\u2022  Look for the truck in the store, with the other " + "scouts and trucks.", "row"),
                  ("\u2022  If it isn't there, open Mods on the main menu and turn it on.", "row"),
                  ("\u2022  Drive it somewhere easy first, before you take it on an expedition.", "row")])
        work(lambda: tc.install(m, title, main_m, pc), after)

    def remove() -> None:
        sel = done.selection()
        if sel and messagebox.askyesno("Remove this truck?", f"Remove {done.item(sel[0], 'text')} from Expeditions?\n\n"
                                       "If you bought it, it leaves your garage too."):
            try:
                tc.remove(int(sel[0]))
            except (tc.Problem, OSError) as e:
                messagebox.showwarning("Not removed", str(e))
            refresh()

    def refresh() -> None:
        done.delete(*done.get_children())
        for m in tc.converted():
            done.insert("", "end", iid=str(m["id"]), text=m["name"])

    def fill(found) -> None:
        for title, folder in found:
            mods.insert("", "end", iid=folder, text=title)
        if not found:
            mods.insert("", "end", iid="none", text="None found. Use the button below.")
        busy(False)

    def picked(_e) -> None:
        sel = mods.selection()
        if sel and sel[0] != "none" and not now["busy"]:
            check(sel[0])

    mods.bind("<<TreeviewSelect>>", picked)
    show([("Pick a truck on the left", "name"),
          ("The converter checks it first and tells you what will work, what won't, and what gets left behind. "
           "Nothing changes in your game until you press Convert.", "row"),
          ("Not every truck is worth converting", "head"),
          ("\u2022  Good picks: scouts and small off-road trucks that come with their own model.", "row"),
          ("\u2022  Poor picks: cranes, trailer and log haulers, big highway trucks, anything on tracks.", "row"),
          ("\u2022  Can't be done: reworked versions of SnowRunner's own trucks, trailers and maps.", "row")])
    refresh()
    busy(True, "Looking for your SnowRunner trucks")
    work(tc.snowrunner_mods, fill)
    poll()
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if sys.stdout is None:
            sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
        sys.exit(tc.main())
    run_window()
