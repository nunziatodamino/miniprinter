"""BLE driver for the MXW01 "cat" thermal mini printer.

Protocol knowledge from:
  * catprinter (Rust crate) by Youssef lmouden / Y0usaf3, MIT, see THIRD_PARTY_LICENSES
    https://crates.io/crates/catprinter
  * CatPrinterBLE by MaikelChan, https://github.com/MaikelChan/CatPrinterBLE

  * AE01  control characteristic  (write without response)
  * AE02  notify characteristic   (printer -> host)
  * AE03  data characteristic     (raw bitmap rows, write without response)

Control packet:  22 21 <cmd> 00 <len lo> <len hi> <payload...> <crc8(payload)> FF

Print job:
  A1 [00]                      get status (optional)
  A2 [intensity]               set print darkness 0..255 (optional)
  A9 [lines lo, lines hi, 30, mode]   request print, printer answers A9 (payload[0]==1 -> rejected)
  ...bitmap rows on AE03...    48 bytes / row, LSB = leftmost pixel, 1 = black
  AD [00]                      end of data
  <- AA                        print complete
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from bleak import BleakClient, BleakScanner

CONTROL_UUID = "0000ae01-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ae02-0000-1000-8000-00805f9b34fb"
DATA_UUID = "0000ae03-0000-1000-8000-00805f9b34fb"

WIDTH = 384                 # printhead dots
BYTES_PER_LINE = WIDTH // 8  # 48

CMD_STATUS = 0xA1
CMD_INTENSITY = 0xA2
CMD_PRINT = 0xA9
CMD_PRINT_COMPLETE = 0xAA
CMD_BATTERY = 0xAB
CMD_FLUSH = 0xAD

MODE_1BPP = 0x00


class PrinterError(Exception):
    pass


def crc8(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def build_packet(cmd: int, payload: bytes) -> bytes:
    n = len(payload)
    return bytes([0x22, 0x21, cmd, 0x00, n & 0xFF, n >> 8]) + payload + bytes([crc8(payload), 0xFF])


def parse_packet(data: bytes) -> tuple[int, bytes] | None:
    if len(data) < 7 or data[0] != 0x22 or data[1] != 0x21:
        return None
    n = data[4] | (data[5] << 8)
    return data[2], bytes(data[6:6 + n])


@dataclass
class Status:
    raw: bytes
    printing: bool | None = None
    battery: int | None = None
    temperature: int | None = None
    error_code: int | None = None

    @classmethod
    def parse(cls, payload: bytes) -> "Status":
        # Observed on firmware 1.9.3.1.1:  00 00 00 5d 13 00 00 00 0b 01
        #   [0] 0 = standby, 1 = printing   [3] battery %   [4] temperature °C
        #   [6] 0 = ok, else error          [7] error code
        s = cls(raw=payload)
        if len(payload) >= 8:
            s.battery = payload[3]
            s.temperature = payload[4]
            if payload[6] == 0:
                s.printing = payload[0] == 1
            else:
                s.error_code = payload[7]
        return s

    def describe(self) -> str:
        if self.error_code is not None:
            return f"error code 0x{self.error_code:02X} (check paper, lid and battery)"
        parts = []
        if self.printing is not None:
            parts.append("printing" if self.printing else "ready")
        if self.battery is not None:
            parts.append(f"battery {self.battery}%")
        if self.temperature is not None:
            parts.append(f"temp {self.temperature}°C")
        return ", ".join(parts) or f"raw {self.raw.hex()}"


async def scan(timeout: float = 6.0) -> list[tuple[str, str]]:
    """Return [(address, name)] of nearby BLE devices, likely printers first."""
    devices = await BleakScanner.discover(timeout=timeout)
    out = [(d.address, d.name or "") for d in devices]
    out.sort(key=lambda t: (not t[1].upper().startswith("MX"), t[1] == "", t[1]))
    return out


class MXW01:
    def __init__(self, address: str, log=print):
        self.address = address
        self.log = log
        self.client: BleakClient | None = None
        self._notes: asyncio.Queue[tuple[int, bytes]] = asyncio.Queue()

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, *exc):
        await self.disconnect()

    async def connect(self, timeout: float = 15.0):
        if not self.address:
            raise PrinterError("No printer address set. Scan for the printer first.")
        self.log(f"Looking for {self.address}…")
        device = await BleakScanner.find_device_by_address(self.address, timeout=timeout)
        if device is None:
            raise PrinterError(f"Printer {self.address} not found. Is it switched on and in range?")
        self.log("Connecting…")
        self.client = BleakClient(device)
        await self.client.connect(timeout=timeout)
        acquire = getattr(getattr(self.client, "_backend", None), "_acquire_mtu", None)
        if acquire:  # BlueZ: ask for the negotiated MTU so we can send bigger chunks
            try:
                await acquire()
            except Exception:
                pass
        await self.client.start_notify(NOTIFY_UUID, self._on_notify)
        self.log("Connected")

    async def disconnect(self):
        if self.client and self.client.is_connected:
            try:
                await self.client.stop_notify(NOTIFY_UUID)
            except Exception:
                pass
            await self.client.disconnect()

    def _on_notify(self, _char, data: bytearray):
        pkt = parse_packet(bytes(data))
        if pkt:
            self._notes.put_nowait(pkt)

    async def _send(self, cmd: int, payload: bytes):
        await self.client.write_gatt_char(CONTROL_UUID, build_packet(cmd, payload), response=False)

    async def _wait_for(self, cmd: int, timeout: float) -> bytes:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            c, payload = await asyncio.wait_for(self._notes.get(), remaining)
            if c == cmd:
                return payload

    def _drain(self):
        while not self._notes.empty():
            self._notes.get_nowait()

    async def status(self, timeout: float = 3.0) -> Status | None:
        self._drain()
        await self._send(CMD_STATUS, b"\x00")
        try:
            return Status.parse(await self._wait_for(CMD_STATUS, timeout))
        except asyncio.TimeoutError:
            return None

    async def print_bitmap(self, rows: bytes, intensity: int = 0x5D, progress=None):
        """rows: packed 1bpp bitmap, BYTES_PER_LINE bytes per line."""
        if len(rows) % BYTES_PER_LINE:
            raise ValueError("bitmap must be a whole number of 48-byte lines")
        lines = len(rows) // BYTES_PER_LINE

        st = await self.status()
        if st:
            self.log(f"Printer: {st.describe()}")
            if st.error_code is not None:
                raise PrinterError(f"Printer reports {st.describe()}")

        await self._send(CMD_INTENSITY, bytes([max(0, min(255, intensity))]))
        await asyncio.sleep(0.05)

        self._drain()
        await self._send(CMD_PRINT, bytes([lines & 0xFF, lines >> 8, 0x30, MODE_1BPP]))
        try:
            ack = await self._wait_for(CMD_PRINT, 3.0)
        except asyncio.TimeoutError:
            raise PrinterError("Printer did not acknowledge the print request")
        if ack[:1] == b"\x01":
            raise PrinterError("Printer rejected the print request (paper out / busy?)")

        mtu = getattr(self.client, "mtu_size", 23) or 23
        chunk = max(20, min(180, mtu - 3))
        self.log(f"Sending {lines} lines ({len(rows)} bytes, chunk {chunk})…")
        for i in range(0, len(rows), chunk):
            await self.client.write_gatt_char(DATA_UUID, rows[i:i + chunk], response=False)
            await asyncio.sleep(0.01)
            if progress:
                progress(min(1.0, (i + chunk) / len(rows)))

        await self._send(CMD_FLUSH, b"\x00")
        self.log("Printing…")
        try:
            await self._wait_for(CMD_PRINT_COMPLETE, 20.0 + lines * 0.02)
            self.log("Done")
        except asyncio.TimeoutError:
            self.log("No completion signal received (print may still have succeeded)")
