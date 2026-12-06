"""Read-only Moonraker progress adapter for virtual-SD prints."""
from bisect import bisect_right
import re
import time
from urllib.parse import quote

import requests


PRUSA = re.compile(rb"^\s*;\s*LAYER_CHANGE\s*$", re.I)
SLIC3R = re.compile(rb"^\s*;\s*BEFORE_LAYER_CHANGE\s*$", re.I)
NUMBERED = re.compile(rb"^\s*;\s*LAYER:\s*[0-9]+\s*$", re.I)
INDICATOR = re.compile(rb"^\s*M117\s+INDICATOR-Layer[0-9]+\s*$", re.I)


def layer_offsets(chunks):
    """Index completed marker lines by exact byte offset, including CRLF."""
    groups = [[], [], [], []]
    patterns = (PRUSA, SLIC3R, NUMBERED, INDICATOR)
    pending = b""
    offset = 0
    for chunk in chunks:
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()
        for line in lines:
            offset += len(line) + 1
            if b"LAYER" in line.upper():
                for pattern, group in zip(patterns, groups):
                    if pattern.match(line):
                        group.append(offset)
                        break
    if pending:
        offset += len(pending)
        for pattern, group in zip(patterns, groups):
            if pattern.match(pending):
                group.append(offset)
                break
    # PrusaSlicer may contain both BEFORE_LAYER_CHANGE and LAYER_CHANGE.
    # Use one marker family, not their sum.
    return next((g for g in groups if g), []), offset


def connection_params(printer):
    state = getattr(printer, "connection_state", None) or {}
    if state.get("connector") != "moonraker":
        return None
    return state


class MoonrakerProgress:
    def __init__(self, logger, session=None):
        self.logger = logger
        self.session = session or requests.Session()
        self.job = None
        self.duration = None
        self.offsets = None
        self.height = None
        self.metadata_loaded = False
        self.next_index_retry = 0
        self.next_metadata_retry = 0
        self.warned = set()

    def close(self):
        self.session.close()

    def _warn(self, label, error):
        # Do not include URLs or credentials in log messages.
        if label not in self.warned:
            self.logger.warning("Moonraker progress: %s (%s)", label,
                                type(error).__name__)
            self.warned.add(label)

    def _json(self, base, headers, path, params=None):
        with self.session.get(base + path, headers=headers, params=params,
                              timeout=(2, 4), allow_redirects=False) as response:
            response.raise_for_status()
            return response.json()["result"]

    def _reset_job(self, job):
        self.job = job
        self.duration = None
        self.offsets = None
        self.height = None
        self.metadata_loaded = False
        self.next_index_retry = 0
        self.next_metadata_retry = 0
        self.warned.discard("file index unavailable")
        self.warned.discard("metadata unavailable")

    def poll(self, printer, generation=0):
        connection = connection_params(printer)
        if not connection or not connection.get("host") or not connection.get("port"):
            self._reset_job(None)
            return None
        host = connection["host"]
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        base = "http://{}:{}".format(host, connection["port"])
        headers = {"Accept-Encoding": "identity"}
        if connection.get("apikey"):
            headers["X-Api-Key"] = connection["apikey"]
        try:
            status = self._json(base, headers, "/printer/objects/query",
                                {"print_stats": "", "gcode_move": "",
                                 "virtual_sdcard": ""})["status"]
            self.warned.discard("status unavailable")
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            self._warn("status unavailable", error)
            return None

        stats = status.get("print_stats") or {}
        filename = stats.get("filename")
        if stats.get("state") not in ("printing", "paused") or not filename:
            self._reset_job(None)
            return None
        sd = status.get("virtual_sdcard") or {}
        size = sd.get("file_size")
        duration = stats.get("total_duration")
        job = (base, filename, size, generation)
        if (job != self.job or
                (duration is not None and self.duration is not None
                 and duration < self.duration)):
            self._reset_job(job)
        self.duration = duration
        now = time.monotonic()

        if not self.metadata_loaded and now >= self.next_metadata_retry:
            try:
                metadata = self._json(base, headers, "/server/files/metadata",
                                      {"filename": filename})
                self.height = metadata.get("object_height")
                self.metadata_loaded = True
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                self.next_metadata_retry = now + 15
                self._warn("metadata unavailable", error)

        info = stats.get("info") or {}
        current = info.get("current_layer")
        total = info.get("total_layer")
        if (current is None or total is None) and self.offsets is None and now >= self.next_index_retry:
            try:
                with self.session.get(base + "/server/files/gcodes/" + quote(filename, safe="/"),
                                      headers=headers, stream=True, timeout=(2, 4),
                                      allow_redirects=False) as response:
                    response.raise_for_status()
                    offsets, actual_size = layer_offsets(response.iter_content(65536))
                if size and actual_size != size:
                    raise ValueError("File size differs from virtual SD")
                self.offsets = offsets
            except (requests.RequestException, ValueError, OSError) as error:
                self.next_index_retry = time.monotonic() + 15
                self._warn("file index unavailable", error)

        if self.offsets:
            if total is None:
                total = len(self.offsets)
            if current is None and isinstance(sd.get("file_position"), int):
                current = bisect_right(self.offsets, sd["file_position"])
        position = (status.get("gcode_move") or {}).get("gcode_position") or []
        return {"current": current, "total": total,
                "z": position[2] if len(position) >= 3 else None,
                "height": self.height, "filename": filename,
                "print_duration": stats.get("print_duration")}
