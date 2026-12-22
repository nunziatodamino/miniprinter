# miniprinter

Print text and images on an **MXW01** Bluetooth thermal mini printer from Linux, with a GUI and live print preview.

**Printer:** [example listing on AliExpress](https://www.aliexpress.com/item/1005006892268252.html), featured in AliExpress's [MXW01 article](https://www.aliexpress.com/s/wiki-ssr/article/mxw01-printer). Sellers rarely state the model, so ask before buying: the printer's Bluetooth name should start with `MXW01`, as other models use different protocols.

## How to run

Needs Python 3 with `venv` and Tkinter (`sudo apt install python3-venv python3-tk` on Debian/Ubuntu).

```bash
git clone https://github.com/nunziatodamino/miniprinter
cd miniprinter
./miniprinter    # installs its dependencies on first run, then opens the GUI
```

Click **Scan…**, pick your printer, then **Print**.

From the terminal:

```bash
./miniprinter cli --scan
./miniprinter cli --address XX:XX:XX:XX:XX:XX --text "Hello" --image photo.jpg
```

## Credits

The printer protocol comes from the reverse-engineering work of:

- [Y0usaf3](https://github.com/Y0usaf3) (Youssef lmouden): [catprinter](https://crates.io/crates/catprinter) Rust crate, the main reference for the driver (MIT, see [THIRD_PARTY_LICENSES](THIRD_PARTY_LICENSES))
- [MaikelChan](https://github.com/MaikelChan): [CatPrinterBLE](https://github.com/MaikelChan/CatPrinterBLE), which documents the darkness and status commands and itself started from [Moblin](https://github.com/eerimoq/moblin) by [eerimoq](https://github.com/eerimoq)

Built with [Bleak](https://github.com/hbldh/bleak) and [Pillow](https://github.com/python-pillow/Pillow).

## License

[MIT](LICENSE)
