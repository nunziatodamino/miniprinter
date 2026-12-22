#!/usr/bin/env python3
"""Command-line printing.

  ./cli.py --text "Hello" --image cat.jpg            print text then image
  ./cli.py --text "Shopping list" --bold --size 40 --text "- milk" --preview out.png
  echo "from stdin" | ./cli.py --text -
  ./cli.py --scan
  ./cli.py --status
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

import printer
from layout import Document, ImageBlock, TextBlock, render, to_rows
from gui import load_config


class Collect(argparse.Action):
    """Keep --text/--image in the order given on the command line."""
    def __call__(self, parser, ns, value, option_string=None):
        items = getattr(ns, "items", None) or []
        items.append((self.dest, value, dict(size=ns.size, bold=ns.bold, mono=ns.mono, align=ns.align,
                                             dither=not ns.no_dither, width=ns.width)))
        ns.items = items


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Print to an MXW01 Bluetooth mini printer")
    ap.add_argument("--size", type=int, default=28, help="font size for following --text (default 28)")
    ap.add_argument("--bold", action="store_true", help="bold for following --text")
    ap.add_argument("--mono", action="store_true", help="monospace for following --text")
    ap.add_argument("--align", choices=["left", "center", "right"], default="left")
    ap.add_argument("--no-dither", action="store_true", help="threshold following images instead of dithering")
    ap.add_argument("--width", type=int, default=100, help="width %% for following images")
    ap.add_argument("--text", action=Collect, help="text to print ('-' reads stdin); repeatable")
    ap.add_argument("--image", action=Collect, help="image file to print; repeatable")
    ap.add_argument("--address", default=cfg["address"])
    ap.add_argument("--darkness", type=int, default=cfg["intensity"], help="0-255")
    ap.add_argument("--feed", type=int, default=cfg["feed"], help="blank dots after content")
    ap.add_argument("--rotate180", action="store_true", default=cfg["rotate180"])
    ap.add_argument("--preview", metavar="PNG", help="save preview instead of printing")
    ap.add_argument("--scan", action="store_true", help="list nearby Bluetooth devices")
    ap.add_argument("--status", action="store_true", help="query printer status")
    a = ap.parse_args()

    if a.scan:
        for addr, name in asyncio.run(printer.scan()):
            print(addr, name)
        return
    if a.status:
        async def st():
            async with printer.MXW01(a.address) as p:
                s = await p.status()
                print(s.describe() if s else "no reply", f"(raw {s.raw.hex()})" if s else "")
        try:
            asyncio.run(st())
        except printer.PrinterError as e:
            sys.exit(f"Error: {e}")
        return

    items = getattr(a, "items", None)
    if not items:
        ap.error("nothing to print: give --text and/or --image")
    doc = Document(feed=a.feed, rotate180=a.rotate180)
    for kind, value, o in items:
        if kind == "text":
            text = sys.stdin.read() if value == "-" else value.replace("\\n", "\n")
            doc.blocks.append(TextBlock(text, o["size"], o["bold"], o["mono"], o["align"]))
        else:
            doc.blocks.append(ImageBlock(value, dither=o["dither"], width_pct=o["width"]))
    img = render(doc)
    if a.preview:
        (img.rotate(180) if a.rotate180 else img).save(a.preview)
        print(f"Preview saved to {a.preview} ({img.width}x{img.height})")
        return

    async def job():
        async with printer.MXW01(a.address) as p:
            await p.print_bitmap(to_rows(img, a.rotate180), a.darkness)
    try:
        asyncio.run(job())
    except printer.PrinterError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
