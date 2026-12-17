import csv
import os
import threading
import time
from queue import Queue, Empty


class CsvLogger:
    """
    Thread-safe CSV logger using a background writer thread.
    Rows are enqueued non-blocking and flushed periodically.
    """

    _SENTINEL = object()

    def __init__(self, headers: list[str], queue_maxsize: int = 5000):
        self._headers = headers
        self._queue: Queue = Queue(maxsize=queue_maxsize)
        self._thread: threading.Thread | None = None
        self._sentinel = object()

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(
        self,
        path: str,
        flush_every: int = 50,
        flush_interval_s: float = 2.0,
        include_header: bool = True,
        fsync: bool = False,
    ) -> None:
        if self.is_running:
            raise RuntimeError("CSV logger already running.")

        sentinel = self._sentinel

        def _writer():
            with open(path, "w", newline="") as f:
                writer = csv.writer(f)
                if include_header:
                    writer.writerow(self._headers)
                    f.flush()

                n = 0
                last_flush = time.monotonic()

                while True:
                    try:
                        row = self._queue.get(timeout=0.2)
                    except Empty:
                        row = None

                    if row is sentinel:
                        break

                    if row is not None:
                        writer.writerow(row)
                        n += 1

                    now = time.monotonic()
                    if (flush_every > 0 and n > 0 and (n % flush_every == 0)) or (
                        now - last_flush >= flush_interval_s
                    ):
                        f.flush()
                        if fsync:
                            os.fsync(f.fileno())
                        last_flush = now

                # Final flush
                f.flush()
                if fsync:
                    os.fsync(f.fileno())

        self._thread = threading.Thread(target=_writer, daemon=True)
        self._thread.start()

    def stop(self, join_timeout: float = 5.0) -> None:
        if not self.is_running:
            return
        self._queue.put(self._sentinel)
        self._thread.join(timeout=join_timeout)
        self._thread = None

    def enqueue(self, row: list) -> None:
        """Non-blocking enqueue; silently drops the row if the queue is full."""
        try:
            self._queue.put_nowait(row)
        except Exception:
            pass
