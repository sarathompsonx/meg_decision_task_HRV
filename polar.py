import asyncio
import struct
import threading
from datetime import datetime
from typing import Callable, Optional, List, Tuple

import csv
import time
from queue import Queue, Empty

from collections import deque

from bleak import BleakScanner, BleakClient
from csv_logger import CsvLogger


class PolarPy:
    HR_SERVICE_UUID = "0000180d-0000-1000-8000-00805f9b34fb"
    HR_MEASUREMENT_CHAR_UUID = "00002a37-0000-1000-8000-00805f9b34fb"

    def __init__(self, address: Optional[str] = None):
        # address can be a MAC (Windows/Linux) or CoreBluetooth UUID (macOS)
        self._address: Optional[str] = address
        self.client: Optional[BleakClient] = None

        # Threaded streaming state
        self._stream_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stream_task: Optional[asyncio.Task] = None

        # Pre-connect state
        self._connected_event = threading.Event()
        self._connect_thread: Optional[threading.Thread] = None
        self._connect_stop_event = threading.Event()
        self._user_callback: Optional[Callable] = None
        self._log_to_csv: bool = False
        self._shared_ts_provider: Optional[Callable[[], object]] = None
        self._print_samples: bool = False

        # CSV logger
        self._logger = CsvLogger(headers=["ts_iso", "shared_ts", "hr", "rr_list"])

        # Plot buffer (time, hr)
        self._hr_buf = deque()  # holds tuples (t, hr)
        self._buf_lock = threading.Lock()

    @property
    def address(self) -> Optional[str]:
        return self._address

    async def _ensure_address(self, scan_timeout: float = 5.0) -> str:
        """Ensure we have a device address; if not, scan and pick one."""
        if not self._address:
            self._address = await self.pick_polar_device(timeout=scan_timeout)
        return self._address

    async def connect(self, scan_timeout: float = 5.0) -> None:
        """Connect (non-threaded). If address is missing, scan first."""
        address = await self._ensure_address(scan_timeout=scan_timeout)
        if self.client is None or getattr(self.client, "address", None) != address:
            self.client = BleakClient(address)

        await self.client.connect()

    async def disconnect(self) -> None:
        """Disconnect (non-threaded)."""
        if self.client is not None:
            try:
                await self.client.disconnect()
            finally:
                self.client = None

    @staticmethod
    async def pick_polar_device(timeout: float = 5.0) -> str:
        print(f"Scanning for {timeout} seconds...")
        devices = await BleakScanner.discover(timeout=timeout)

        polar_candidates = [d for d in devices if (d.name and "polar" in d.name.lower())]

        if not polar_candidates:
            print("No Polar devices found. Devices seen:")
            for d in devices:
                print(f"  {d.name or '(no name)'}  {d.address}")
            raise RuntimeError("No Polar device found during scan.")

        print("Polar candidates:")
        for i, d in enumerate(polar_candidates):
            print(f"  [{i}] {d.name}  {d.address}")

        chosen = polar_candidates[0]
        print(f"Using: {chosen.name}  {chosen.address}")
        return chosen.address

    @staticmethod
    def parse_hr_measurement(data: bytearray) -> Tuple[int, List[float]]:
        """
        Bluetooth SIG Heart Rate Measurement (0x2A37)
        Returns: (hr_bpm: int, rr_intervals_s: list[float])
        RR intervals are in units of 1/1024 seconds.
        """
        flags = data[0]
        hr_16bit = flags & 0x01
        rr_present = flags & 0x10

        offset = 1

        if hr_16bit:
            hr = struct.unpack_from("<H", data, offset)[0]
            offset += 2
        else:
            hr = data[offset]
            offset += 1

        # Energy Expended present (bit 3)
        ee_present = flags & 0x08
        if ee_present:
            offset += 2

        rr_intervals_s: List[float] = []
        if rr_present:
            while offset + 1 < len(data):
                rr_raw = struct.unpack_from("<H", data, offset)[0]
                rr_intervals_s.append(rr_raw / 1024.0)
                offset += 2

        return hr, rr_intervals_s

    # ---------------------------
    # Pre-connect lifecycle
    # ---------------------------
    @property
    def is_preconnected(self) -> bool:
        """True if a background connection thread is running (connect_threaded was called)."""
        return self._connect_thread is not None and self._connect_thread.is_alive()

    def connect_threaded(self, scan_timeout: float = 5.0) -> None:
        """
        Scan, connect, and start HR notifications in a background thread.
        The connection stays alive until disconnect_threaded() is called.
        HR data is only forwarded when _user_callback is set (via start_stream_threaded).
        """
        if self.is_preconnected:
            raise RuntimeError("Already connected.")
        if self._stream_thread and self._stream_thread.is_alive():
            raise RuntimeError("Stream already running (legacy mode).")

        self._connect_stop_event.clear()
        self._connected_event.clear()
        self._user_callback = None
        self._log_to_csv = False
        self._shared_ts_provider = None
        self._print_samples = False

        def _runner():
            async def _connect_and_hold():
                address = await self._ensure_address(scan_timeout=scan_timeout)
                async with BleakClient(address) as client:

                    def _on_notify(_sender, payload: bytearray):
                        hr, rr = self.parse_hr_measurement(bytearray(payload))
                        ts_iso = datetime.now().isoformat(timespec="milliseconds")
                        shared_ts = self._shared_ts_provider() if self._shared_ts_provider else None

                        if self._print_samples:
                            if rr:
                                rr_str = ", ".join(f"{x:.3f}s" for x in rr)
                                print(f"{ts_iso}  HR={hr:3d} bpm  RR=[{rr_str}]")
                            else:
                                print(f"{ts_iso}  HR={hr:3d} bpm")

                        if self._log_to_csv:
                            self._enqueue_log_row(ts_iso=ts_iso, hr=hr, rr=rr, shared_ts=shared_ts)

                        cb = self._user_callback
                        if cb is not None:
                            cb(ts_iso, hr, rr, shared_ts)

                    await client.start_notify(self.HR_MEASUREMENT_CHAR_UUID, _on_notify)
                    self._connected_event.set()

                    while not self._connect_stop_event.is_set():
                        await asyncio.sleep(0.1)

                    try:
                        await client.stop_notify(self.HR_MEASUREMENT_CHAR_UUID)
                    except Exception:
                        pass

            try:
                asyncio.run(_connect_and_hold())
            except Exception as e:
                print(f"[PolarPy] Connect thread error: {e}")
            finally:
                self._connected_event.clear()

        self._connect_thread = threading.Thread(target=_runner, daemon=True)
        self._connect_thread.start()

    def disconnect_threaded(self, join_timeout: float = 5.0) -> None:
        """Tear down the pre-connected BLE session."""
        if not (self._connect_thread and self._connect_thread.is_alive()):
            return
        self._user_callback = None
        self._log_to_csv = False
        self._connect_stop_event.set()
        self._connect_thread.join(timeout=join_timeout)
        self._connect_thread = None
        self._connected_event.clear()

    def wait_until_connected(self, timeout: float = 15.0) -> bool:
        """Block until the pre-connect handshake finishes. Returns True if connected."""
        return self._connected_event.wait(timeout=timeout)

    # ---------------------------
    # Threaded streaming methods
    # ---------------------------
    def start_stream_threaded(
            self,
            on_sample: Callable[[str, int, List[float], Optional[object]], None] | None = None,
            scan_timeout: float = 5.0,
            print_samples: bool = False,
            log_to_csv: bool = False,
            shared_ts_provider: Optional[Callable[[], object]] = None,
    ) -> None:
        """
        Start streaming HR in a background thread.

        If already pre-connected via connect_threaded(), this just sets the
        callback/logging attributes — no BLE work, data flows immediately.

        Otherwise falls back to the legacy behavior (connect + stream in one shot).

        - on_sample(ts_iso, hr_bpm, rr_intervals_s, shared_ts) is called from STREAM THREAD.
        - If log_to_csv=True, you must have already called start_csv_logger(path).
        - shared_ts_provider(): optional callable returning a shared timestamp (e.g., perf_counter() based).
        """
        # Fast path: already pre-connected — just set callback attributes
        if self.is_preconnected:
            self._user_callback = on_sample
            self._log_to_csv = log_to_csv
            self._shared_ts_provider = shared_ts_provider
            self._print_samples = print_samples
            return

        if self._stream_thread and self._stream_thread.is_alive():
            raise RuntimeError("Stream already running.")

        self._stop_event.clear()

        def _runner():
            async def _stream():
                address = await self._ensure_address(scan_timeout=scan_timeout)
                async with BleakClient(address) as client:

                    def _on_notify(_sender: int, payload: bytearray):
                        hr, rr = self.parse_hr_measurement(bytearray(payload))

                        ts_iso = datetime.now().isoformat(timespec="milliseconds")
                        shared_ts = shared_ts_provider() if shared_ts_provider else None

                        if print_samples:
                            if rr:
                                rr_str = ", ".join(f"{x:.3f}s" for x in rr)
                                print(f"{ts_iso}  HR={hr:3d} bpm  RR=[{rr_str}]")
                            else:
                                print(f"{ts_iso}  HR={hr:3d} bpm")

                        if log_to_csv:
                            self._enqueue_log_row(ts_iso=ts_iso, hr=hr, rr=rr, shared_ts=shared_ts)

                        if on_sample is not None:
                            on_sample(ts_iso, hr, rr, shared_ts)

                    await client.start_notify(self.HR_MEASUREMENT_CHAR_UUID, _on_notify)

                    while not self._stop_event.is_set():
                        await asyncio.sleep(0.1)

                    try:
                        await client.stop_notify(self.HR_MEASUREMENT_CHAR_UUID)
                    except Exception:
                        pass

            # asyncio.run() creates a fresh event loop, runs the coroutine,
            # cancels pending tasks, and closes the loop — compatible with Python 3.14.
            try:
                asyncio.run(_stream())
            except Exception as e:
                print(f"[PolarPy] Stream thread error: {e}")
            finally:
                self._loop = None
                self._stream_task = None

        self._stream_thread = threading.Thread(target=_runner, daemon=True)
        self._stream_thread.start()

    def stop_stream_threaded(self, join_timeout: float = 5.0, disconnect: bool = False) -> None:
        """Stop the background stream.

        If pre-connected, just clears the user callback (stops data forwarding)
        but keeps the BLE connection alive. Pass disconnect=True to also tear
        down the connection.

        In legacy mode (no pre-connect), tears down the stream thread as before.
        """
        # Pre-connected path: clear callback, optionally disconnect
        if self.is_preconnected:
            self._user_callback = None
            self._log_to_csv = False
            self._print_samples = False
            if disconnect:
                self.disconnect_threaded(join_timeout=join_timeout)
            return

        # Legacy path
        if not (self._stream_thread and self._stream_thread.is_alive()):
            return

        self._stop_event.set()
        self._stream_thread.join(timeout=join_timeout)
        self._stream_thread = None

    def start_csv_logger(self, path: str, flush_every: int = 50, flush_interval_s: float = 2.0,
                         include_header: bool = True, fsync: bool = False) -> None:
        self._logger.start(path, flush_every=flush_every, flush_interval_s=flush_interval_s,
                           include_header=include_header, fsync=fsync)

    def stop_csv_logger(self, join_timeout: float = 5.0) -> None:
        self._logger.stop(join_timeout=join_timeout)

    def _enqueue_log_row(
        self,
        ts_iso: str,
        hr: int,
        rr: List[float],
        shared_ts: Optional[object] = None,
    ) -> None:
        rr_str = str(rr)
        row = [ts_iso, "" if shared_ts is None else shared_ts, hr, rr_str]
        self._logger.enqueue(row)

    def push_sample_for_plot(self, t: float, hr: int) -> None:
        """Thread-safe: called from your stream callback to buffer plot data."""
        with self._buf_lock:
            self._hr_buf.append((t, hr))

    def setup_hr_plot(self, ax=None, window_s: float = 10.0):
        """
        Create/attach an HR plot. If ax is None, create a new figure/axis.
        Returns (fig, ax, line).
        """
        import matplotlib.pyplot as plt

        if ax is None:
            fig, ax = plt.subplots()
        else:
            fig = ax.figure

        # Create a persistent line object
        (line,) = ax.plot([], [], linewidth=1)

        ax.set_xlabel("Time (s)")
        ax.set_ylabel("Heart rate (bpm)")
        ax.set_title(f"HR (last {window_s:g}s)")
        ax.set_xlim(0, window_s)

        # Store plot handles for easy updates
        self._hr_plot = {
            "fig": fig,
            "ax": ax,
            "line": line,
            "window_s": float(window_s),
        }

        return fig, ax, line

    def update_hr_plot(self, now_t: float | None = None):
        """
        Update the HR plot using the last `window_s` of buffered data.
        X-axis shows absolute time (shared timestamp).
        Call this periodically from the MAIN THREAD.
        """
        if not hasattr(self, "_hr_plot"):
            raise RuntimeError("Call setup_hr_plot() first.")

        window_s = self._hr_plot["window_s"]
        line = self._hr_plot["line"]
        ax = self._hr_plot["ax"]

        # Determine right edge of window
        if now_t is None:
            with self._buf_lock:
                if not self._hr_buf:
                    return
                now_t = self._hr_buf[-1][0]

        t_min = now_t - window_s

        with self._buf_lock:
            # Drop old samples
            while self._hr_buf and self._hr_buf[0][0] < t_min:
                self._hr_buf.popleft()

            xs = [t for (t, _) in self._hr_buf]  # ABSOLUTE TIME
            ys = [hr for (_, hr) in self._hr_buf]

        line.set_data(xs, ys)
        ax.set_xlim(t_min, now_t)

        ax.set_ylim(40, 200)

        ax.figure.canvas.draw_idle()
