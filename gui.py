#!/usr/bin/env python3
"""Mini printer GUI: compose text + images, preview, print over Bluetooth."""
from __future__ import annotations

import asyncio
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageGrab, ImageTk

import printer
from layout import DOTS_PER_MM, Document, ImageBlock, TextBlock, render, to_rows

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "miniprinter.json"
CLIP_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "miniprinter"
DEFAULTS = {"address": "", "intensity": 93, "rotate180": False, "feed": 80, "spacing": 12, "zoom": "Fit"}
IMAGE_TYPES = [("Images", "*.png *.jpg *.jpeg *.gif *.bmp *.webp *.tif *.tiff"), ("All files", "*")]


def load_config() -> dict:
    try:
        return {**DEFAULTS, **json.loads(CONFIG.read_text())}
    except Exception:
        return dict(DEFAULTS)


class App:
    def __init__(self, root: tk.Tk, files: list[str]):
        self.root = root
        self.cfg = load_config()
        self.doc = Document(blocks=[TextBlock("Hello from the mini printer!", 32, bold=True, align="center")])
        self.current = None       # selected block
        self._loading = False     # suppress var traces while filling the editor
        self._preview_job = None
        self._photo = None
        self.busy = False

        # background asyncio loop for Bluetooth
        self.ui_q: queue.Queue = queue.Queue()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

        root.title("Mini Printer")
        root.geometry("1020x760")
        root.minsize(860, 560)
        self._build()
        for f in files:
            self._add_path(f)
        self._refresh_list(select=0)
        root.after(100, self._poll_ui)
        root.protocol("WM_DELETE_WINDOW", self._quit)

    # ---------------------------------------------------------------- layout
    def _build(self):
        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill="both", expand=True)
        left = ttk.Frame(outer)
        right = ttk.Frame(outer)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        right.grid(row=0, column=1, sticky="nsew")
        outer.columnconfigure(0, weight=1, uniform="half", minsize=300)
        outer.columnconfigure(1, weight=1, uniform="half", minsize=300)
        outer.rowconfigure(0, weight=1)

        # printer settings
        pf = ttk.LabelFrame(left, text="Printer", padding=6)
        pf.pack(fill="x")
        self.v_addr = tk.StringVar(value=self.cfg["address"])
        ttk.Label(pf, text="Address").grid(row=0, column=0, sticky="w")
        ttk.Entry(pf, textvariable=self.v_addr, width=10).grid(row=0, column=1, sticky="we", padx=4)
        self.b_scan = ttk.Button(pf, text="Scan…", command=self._scan)
        self.b_scan.grid(row=0, column=2)
        self.b_status = ttk.Button(pf, text="Status", command=self._query_status)
        self.b_status.grid(row=0, column=3, padx=(4, 0))

        self.v_int = tk.IntVar(value=self.cfg["intensity"])
        ttk.Label(pf, text="Darkness").grid(row=1, column=0, sticky="w")
        ttk.Scale(pf, from_=0, to=255, variable=self.v_int, command=lambda _: self.v_int.set(round(self.v_int.get()))).grid(row=1, column=1, columnspan=2, sticky="we", padx=4)
        ttk.Label(pf, textvariable=self.v_int, width=4).grid(row=1, column=3)

        row2 = ttk.Frame(pf)
        row2.grid(row=2, column=0, columnspan=4, sticky="we", pady=(4, 0))
        self.v_rot = tk.BooleanVar(value=self.cfg["rotate180"])
        ttk.Checkbutton(row2, text="Rotate 180°", variable=self.v_rot, command=self._schedule_preview).pack(side="left")
        row3 = ttk.Frame(pf)
        row3.grid(row=3, column=0, columnspan=4, sticky="we", pady=(4, 0))
        ttk.Label(row3, text="Spacing").pack(side="left")
        self.v_spacing = tk.IntVar(value=self.cfg["spacing"])
        ttk.Spinbox(row3, from_=0, to=200, width=4, textvariable=self.v_spacing, command=self._schedule_preview).pack(side="left", padx=2)
        ttk.Label(row3, text="  Feed after").pack(side="left")
        self.v_feed = tk.IntVar(value=self.cfg["feed"])
        ttk.Spinbox(row3, from_=0, to=800, width=4, textvariable=self.v_feed, command=self._schedule_preview).pack(side="left", padx=2)
        ttk.Label(row3, text="dots").pack(side="left")
        for v in (self.v_spacing, self.v_feed):
            v.trace_add("write", lambda *_: self._schedule_preview())
        pf.columnconfigure(1, weight=1)

        # block list
        cf = ttk.LabelFrame(left, text="Content (printed top to bottom)", padding=6)
        cf.pack(fill="x", pady=(8, 0))
        self.lst = tk.Listbox(cf, height=6, width=20, exportselection=False, activestyle="none")
        self.lst.grid(row=0, column=0, rowspan=6, sticky="nsew")
        self.lst.bind("<<ListboxSelect>>", lambda e: self._on_select())
        btns = [("+ Text", self._add_text), ("+ Image…", self._add_image), ("Paste image", self._paste_image),
                ("Move up", lambda: self._move(-1)), ("Move down", lambda: self._move(1)), ("Remove", self._remove)]
        for i, (t, cmd) in enumerate(btns):
            ttk.Button(cf, text=t, command=cmd, width=12).grid(row=i, column=1, sticky="we", padx=(6, 0), pady=1)
        cf.columnconfigure(0, weight=1)

        # editor
        self.ef = ttk.LabelFrame(left, text="Edit", padding=6)
        self.ef.pack(fill="both", expand=True, pady=(8, 0))
        self._build_text_editor()
        self._build_image_editor()

        # preview
        top = ttk.Frame(right)
        top.pack(fill="x")
        ttk.Label(top, text="Print preview", font=("TkDefaultFont", 10, "bold")).pack(side="left")
        self.v_zoom = tk.StringVar(value=self.cfg["zoom"])
        z = ttk.Combobox(top, textvariable=self.v_zoom, values=["Fit", "1×", "1.5×", "2×"], width=5, state="readonly")
        z.pack(side="right")
        z.bind("<<ComboboxSelected>>", lambda e: self._schedule_preview())
        ttk.Label(top, text="Zoom").pack(side="right", padx=4)
        self.v_info = tk.StringVar()
        ttk.Label(right, textvariable=self.v_info, foreground="#666").pack(anchor="w")

        cw = ttk.Frame(right)
        cw.pack(fill="both", expand=True, pady=4)
        self.canvas = tk.Canvas(cw, background="#5a5d63", highlightthickness=0)
        sb = ttk.Scrollbar(cw, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.canvas.bind("<Configure>", lambda e: self._draw_preview())
        for seq in ("<Button-4>", "<Button-5>", "<MouseWheel>"):
            self.canvas.bind(seq, self._wheel)

        bottom = ttk.Frame(right)
        bottom.pack(fill="x", side="bottom", before=cw)
        self.b_print = ttk.Button(bottom, text="Print  (Ctrl+P)", command=self._print)
        self.b_print.pack(side="right")
        ttk.Button(bottom, text="Save PNG…", command=self._save_png).pack(side="right", padx=4)
        self.pb = ttk.Progressbar(bottom, maximum=1.0, length=100)
        self.pb.pack(side="left")
        self.v_status = tk.StringVar(value="Ready")
        ttk.Label(right, textvariable=self.v_status, foreground="#333").pack(fill="x", side="bottom", before=cw, pady=(2, 0))
        self.root.bind("<Control-p>", lambda e: self._print())

    def _build_text_editor(self):
        f = self.text_ed = ttk.Frame(self.ef)
        self.txt = tk.Text(f, height=8, width=20, wrap="word", undo=True, font=("TkDefaultFont", 11))
        self.txt.pack(fill="both", expand=True)
        self.txt.bind("<<Modified>>", self._on_text_modified)
        opts = ttk.Frame(f)
        opts.pack(fill="x", pady=(6, 0))
        self.v_size = tk.IntVar(value=28)
        self.v_bold = tk.BooleanVar()
        self.v_mono = tk.BooleanVar()
        self.v_align = tk.StringVar(value="left")
        ttk.Label(opts, text="Size").pack(side="left")
        ttk.Spinbox(opts, from_=8, to=200, width=4, textvariable=self.v_size).pack(side="left", padx=(2, 8))
        ttk.Checkbutton(opts, text="Bold", variable=self.v_bold).pack(side="left")
        ttk.Checkbutton(opts, text="Monospace", variable=self.v_mono).pack(side="left", padx=(4, 8))
        opts2 = ttk.Frame(f)
        opts2.pack(fill="x", pady=(4, 0))
        ttk.Label(opts2, text="Align").pack(side="left", padx=(0, 4))
        for a in ("left", "center", "right"):
            ttk.Radiobutton(opts2, text=a.title(), value=a, variable=self.v_align).pack(side="left")
        for v in (self.v_size, self.v_bold, self.v_mono, self.v_align):
            v.trace_add("write", lambda *_: self._editor_changed())

    def _build_image_editor(self):
        f = self.img_ed = ttk.Frame(self.ef)
        r = ttk.Frame(f)
        r.pack(fill="x")
        self.v_path = tk.StringVar()
        ttk.Label(r, textvariable=self.v_path, foreground="#444", width=10).pack(side="left", fill="x", expand=True)
        ttk.Button(r, text="Change…", command=self._change_image).pack(side="right")
        g = ttk.Frame(f)
        g.pack(fill="x", pady=(8, 0))
        self.v_width = tk.IntVar(value=100)
        self.v_bright = tk.DoubleVar(value=1.0)
        self.v_contrast = tk.DoubleVar(value=1.0)
        for i, (lab, var, lo, hi, fmt) in enumerate([
            ("Width %", self.v_width, 10, 100, "{:.0f}"),
            ("Brightness", self.v_bright, 0.2, 2.5, "{:.2f}"),
            ("Contrast", self.v_contrast, 0.2, 3.0, "{:.2f}"),
        ]):
            ttk.Label(g, text=lab).grid(row=i, column=0, sticky="w")
            ttk.Scale(g, from_=lo, to=hi, variable=var).grid(row=i, column=1, sticky="we", padx=4)
            val = ttk.Label(g, width=5)
            val.grid(row=i, column=2)
            var.trace_add("write", lambda *_, v=var, l=val, fm=fmt: l.config(text=fm.format(v.get())))
            var.trace_add("write", lambda *_: self._editor_changed())
        g.columnconfigure(1, weight=1)
        c = ttk.Frame(f)
        c.pack(fill="x", pady=(8, 0))
        self.v_dither = tk.BooleanVar(value=True)
        self.v_r90 = tk.BooleanVar()
        self.v_inv = tk.BooleanVar()
        ttk.Checkbutton(c, text="Dither (photos)", variable=self.v_dither).pack(side="left")
        ttk.Checkbutton(c, text="Rotate 90°", variable=self.v_r90).pack(side="left", padx=8)
        ttk.Checkbutton(c, text="Invert", variable=self.v_inv).pack(side="left")
        ttk.Button(c, text="Reset", command=self._reset_image).pack(side="right")
        for v in (self.v_dither, self.v_r90, self.v_inv):
            v.trace_add("write", lambda *_: self._editor_changed())

    # ---------------------------------------------------------------- blocks
    def _refresh_list(self, select=None):
        self.lst.delete(0, "end")
        for b in self.doc.blocks:
            self.lst.insert("end", b.label())
        if select is not None and self.doc.blocks:
            select = max(0, min(select, len(self.doc.blocks) - 1))
            self.lst.selection_clear(0, "end")
            self.lst.selection_set(select)
            self.lst.see(select)
        self._on_select()

    def _sel_index(self):
        s = self.lst.curselection()
        return s[0] if s else None

    def _on_select(self):
        i = self._sel_index()
        self.current = self.doc.blocks[i] if i is not None else None
        self.text_ed.pack_forget()
        self.img_ed.pack_forget()
        self._loading = True
        try:
            b = self.current
            if isinstance(b, TextBlock):
                self.txt.delete("1.0", "end")
                self.txt.insert("1.0", b.text)
                self.txt.edit_modified(False)
                self.txt.edit_reset()
                self.v_size.set(b.size); self.v_bold.set(b.bold); self.v_mono.set(b.mono); self.v_align.set(b.align)
                self.text_ed.pack(fill="both", expand=True)
            elif isinstance(b, ImageBlock):
                self.v_path.set(b.path)
                self.v_width.set(b.width_pct); self.v_bright.set(b.brightness); self.v_contrast.set(b.contrast)
                self.v_dither.set(b.dither); self.v_r90.set(b.rotate90); self.v_inv.set(b.invert)
                self.img_ed.pack(fill="both", expand=True)
        finally:
            self._loading = False
        self._schedule_preview()

    def _on_text_modified(self, _e=None):
        if self.txt.edit_modified():
            self.txt.edit_modified(False)
            self._editor_changed()

    def _editor_changed(self):
        if self._loading or self.current is None:
            return
        b = self.current
        try:
            if isinstance(b, TextBlock):
                b.text = self.txt.get("1.0", "end-1c")
                b.size = max(6, int(self.v_size.get()))
                b.bold, b.mono, b.align = self.v_bold.get(), self.v_mono.get(), self.v_align.get()
            else:
                b.width_pct = int(round(self.v_width.get()))
                b.brightness, b.contrast = self.v_bright.get(), self.v_contrast.get()
                b.dither, b.rotate90, b.invert = self.v_dither.get(), self.v_r90.get(), self.v_inv.get()
        except (tk.TclError, ValueError):
            return  # half-typed number in a spinbox
        i = self._sel_index()
        if i is not None:
            self.lst.delete(i)
            self.lst.insert(i, b.label())
            self.lst.selection_set(i)
        self._schedule_preview()

    def _insert_block(self, b):
        i = self._sel_index()
        i = len(self.doc.blocks) if i is None else i + 1
        self.doc.blocks.insert(i, b)
        self._refresh_list(select=i)

    def _add_text(self):
        self._insert_block(TextBlock("", 28))
        self.txt.focus_set()

    def _add_path(self, path):
        p = Path(path)
        if p.suffix.lower() in (".txt", ".md"):
            self.doc.blocks.append(TextBlock(p.read_text(errors="replace"), 24))
        else:
            self.doc.blocks.append(ImageBlock(str(p.resolve())))

    def _add_image(self):
        paths = filedialog.askopenfilenames(title="Add image", filetypes=IMAGE_TYPES)
        for p in paths:
            self._insert_block(ImageBlock(p))

    def _change_image(self):
        p = filedialog.askopenfilename(title="Choose image", filetypes=IMAGE_TYPES)
        if p and isinstance(self.current, ImageBlock):
            self.current.path = p
            self.v_path.set(p)
            self._editor_changed()

    def _reset_image(self):
        if isinstance(self.current, ImageBlock):
            path = self.current.path
            i = self._sel_index()
            self.doc.blocks[i] = ImageBlock(path)
            self._refresh_list(select=i)

    def _paste_image(self):
        try:
            data = ImageGrab.grabclipboard()
        except Exception as e:
            data = None
            err = str(e)
        else:
            err = "Clipboard does not contain an image"
        if isinstance(data, list):  # copied files
            for p in data:
                self._insert_block(ImageBlock(p))
            return
        if not isinstance(data, Image.Image):
            messagebox.showinfo("Paste image", err + "\n\n(On Linux this needs wl-paste or xclip installed.)")
            return
        CLIP_DIR.mkdir(parents=True, exist_ok=True)
        path = CLIP_DIR / f"clipboard-{time.strftime('%Y%m%d-%H%M%S')}.png"
        data.save(path)
        self._insert_block(ImageBlock(str(path)))

    def _move(self, d):
        i = self._sel_index()
        if i is None or not (0 <= i + d < len(self.doc.blocks)):
            return
        bl = self.doc.blocks
        bl[i], bl[i + d] = bl[i + d], bl[i]
        self._refresh_list(select=i + d)

    def _remove(self):
        i = self._sel_index()
        if i is not None:
            del self.doc.blocks[i]
            self._refresh_list(select=min(i, len(self.doc.blocks) - 1) if self.doc.blocks else None)

    # ---------------------------------------------------------------- preview
    def _sync_doc_settings(self):
        try:
            self.doc.spacing = max(0, int(self.v_spacing.get()))
            self.doc.feed = max(0, int(self.v_feed.get()))
        except (tk.TclError, ValueError):
            pass
        self.doc.rotate180 = self.v_rot.get()

    def _schedule_preview(self):
        if self._preview_job:
            self.root.after_cancel(self._preview_job)
        self._preview_job = self.root.after(120, self._update_preview)

    def _update_preview(self):
        self._preview_job = None
        self._sync_doc_settings()
        self.bitmap = render(self.doc)
        h = self.bitmap.height
        self.v_info.set(f"{self.bitmap.width} × {h} dots  ·  {h / DOTS_PER_MM:.0f} mm of paper")
        self._draw_preview()

    def _draw_preview(self):
        if not hasattr(self, "bitmap"):
            return
        cw = max(200, self.canvas.winfo_width())
        fit = max(0.5, min(2.0, (cw - 40) / (self.bitmap.width + 28)))
        zoom = {"1×": 1.0, "1.5×": 1.5, "2×": 2.0}.get(self.v_zoom.get(), fit)
        img = self.bitmap.rotate(180) if self.doc.rotate180 else self.bitmap
        # show the bitmap on a paper strip (slight off-white)
        disp = img.convert("L").point(lambda p: 250 if p else 30)
        resample = Image.Resampling.NEAREST if zoom >= 1 else Image.Resampling.BOX
        disp = disp.resize((int(img.width * zoom), int(img.height * zoom)), resample)
        self._photo = ImageTk.PhotoImage(disp)
        pad = int(14 * zoom)
        x0 = max(pad + 10, (cw - disp.width) // 2)
        self.canvas.delete("all")
        self.canvas.create_rectangle(x0 - pad, 10, x0 + disp.width + pad, 30 + disp.height, fill="#fafaf7", outline="")
        self.canvas.create_image(x0, 20, image=self._photo, anchor="nw")
        self.canvas.configure(scrollregion=(0, 0, max(cw, disp.width + 2 * pad + 20), disp.height + 50))

    def _wheel(self, e):
        step = -1 if (e.num == 4 or getattr(e, "delta", 0) > 0) else 1
        self.canvas.yview_scroll(step * 3, "units")

    def _save_png(self):
        p = filedialog.asksaveasfilename(defaultextension=".png", filetypes=[("PNG", "*.png")])
        if p:
            self._update_preview()
            img = self.bitmap.rotate(180) if self.doc.rotate180 else self.bitmap
            img.save(p)

    # ---------------------------------------------------------------- bluetooth
    def _post(self, kind, value=None):
        self.ui_q.put((kind, value))

    def _poll_ui(self):
        try:
            while True:
                kind, val = self.ui_q.get_nowait()
                if kind == "log":
                    self.v_status.set(val)
                elif kind == "progress":
                    self.pb["value"] = val
                elif kind == "error":
                    self.v_status.set("Error: " + val)
                    messagebox.showerror("Printer", val)
                elif kind == "done":
                    self._set_busy(False)
                elif kind == "scan":
                    self._show_scan(val)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_ui)

    def _set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.b_print, self.b_scan, self.b_status):
            b.config(state=state)

    def _run(self, coro_fn):
        if self.busy:
            return
        self._set_busy(True)
        self.pb["value"] = 0

        async def wrapper():
            try:
                await coro_fn()
            except Exception as e:
                self._post("error", str(e) or type(e).__name__)
            finally:
                self._post("done")

        asyncio.run_coroutine_threadsafe(wrapper(), self.loop)

    def _print(self):
        self._update_preview()
        if not self.doc.blocks:
            return
        rows = to_rows(self.bitmap, self.doc.rotate180)
        addr, intensity = self.v_addr.get().strip(), int(self.v_int.get())
        self._save_config()

        async def job():
            async with printer.MXW01(addr, log=lambda m: self._post("log", m)) as p:
                await p.print_bitmap(rows, intensity, progress=lambda f: self._post("progress", f))

        self._run(job)

    def _query_status(self):
        addr = self.v_addr.get().strip()

        async def job():
            async with printer.MXW01(addr, log=lambda m: self._post("log", m)) as p:
                st = await p.status()
                self._post("log", f"Printer: {st.describe()}" if st else "No status reply")

        self._run(job)

    def _scan(self):
        async def job():
            self._post("log", "Scanning for Bluetooth devices…")
            self._post("scan", await printer.scan())
            self._post("log", "Scan finished")

        self._run(job)

    def _show_scan(self, devices):
        win = tk.Toplevel(self.root)
        win.title("Choose printer")
        win.transient(self.root)
        lb = tk.Listbox(win, width=48, height=14)
        lb.pack(fill="both", expand=True, padx=8, pady=8)
        for addr, name in devices:
            lb.insert("end", f"{addr}   {name}")

        def choose(_e=None):
            s = lb.curselection()
            if s:
                self.v_addr.set(devices[s[0]][0])
                self._save_config()
                win.destroy()

        lb.bind("<Double-Button-1>", choose)
        ttk.Button(win, text="Use selected", command=choose).pack(pady=(0, 8))

    # ---------------------------------------------------------------- misc
    def _save_config(self):
        try:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(json.dumps({
                "address": self.v_addr.get().strip(), "intensity": int(self.v_int.get()),
                "rotate180": self.v_rot.get(), "feed": self.doc.feed, "spacing": self.doc.spacing,
                "zoom": self.v_zoom.get(),
            }, indent=2))
        except Exception:
            pass

    def _quit(self):
        self._sync_doc_settings()
        self._save_config()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root, sys.argv[1:])
    root.mainloop()


if __name__ == "__main__":
    main()
