"""Standalone adapter tests; no OctoPrint installation needed."""
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "moonraker_progress",
    Path(__file__).resolve().parents[1] / "octoprint_DisplayLayerProgress" / "moonraker_progress.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Response:
    def __init__(self, data=None, body=b""):
        self.data, self.body = data, body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    def json(self):
        return {"result": self.data}

    def iter_content(self, size):
        for offset in range(0, len(self.body), 7):
            yield self.body[offset:offset + 7]


class Printer:
    connection_state = {"connector": "moonraker", "host": "localhost",
                        "port": 7125, "apikey": "test"}


class Session:
    def __init__(self):
        self.body = b"G28\r\n;LAYER_CHANGE\r\nG1 Z0.2\r\n;BEFORE_LAYER_CHANGE\r\n;LAYER_CHANGE\r\nG1 Z0.4\n"
        self.info = {"current_layer": None, "total_layer": None}
        self.position = self.body.index(b"G1 Z0.4")
        self.state = "printing"
        self.downloads = 0

    def get(self, url, **kwargs):
        assert kwargs["headers"]["X-Api-Key"] == "test"
        if "/objects/query" in url:
            return Response({"status": {
                "print_stats": {"filename": "folder/test file.gcode", "state": self.state,
                                "info": self.info, "total_duration": 20, "print_duration": 15},
                "gcode_move": {"gcode_position": [1, 2, 0.4, 0]},
                "virtual_sdcard": {"file_position": self.position, "file_size": len(self.body)}}})
        if "/files/metadata" in url:
            return Response({"object_height": 0.4})
        assert url.endswith("/folder/test%20file.gcode")
        self.downloads += 1
        return Response(body=self.body)


class Tests(unittest.TestCase):
    def setUp(self):
        import logging
        self.session = Session()
        self.adapter = module.MoonrakerProgress(logging.getLogger("test"), self.session)

    def test_offsets_and_cache(self):
        result = self.adapter.poll(Printer())
        self.assertEqual((result["current"], result["total"], result["z"], result["height"]),
                         (2, 2, 0.4, 0.4))
        self.session.position = 0
        self.assertEqual(self.adapter.poll(Printer())["current"], 0)
        self.assertEqual(self.session.downloads, 1)
        self.adapter.poll(Printer(), generation=1)
        self.assertEqual(self.session.downloads, 2)

    def test_native(self):
        self.session.info = {"current_layer": 3, "total_layer": 8}
        result = self.adapter.poll(Printer())
        self.assertEqual((result["current"], result["total"]), (3, 8))
        self.assertEqual(self.session.downloads, 0)

    def test_paused_and_idle(self):
        self.session.state = "paused"
        self.assertEqual(self.adapter.poll(Printer())["current"], 2)
        self.session.state = "complete"
        self.assertIsNone(self.adapter.poll(Printer()))
        self.session.state = "printing"
        self.adapter.poll(Printer())
        self.assertEqual(self.session.downloads, 2)

    def test_numbered_and_legacy_markers(self):
        for body in (b";LAYER:0\nG1\n;LAYER:1\n",
                     b"M117 INDICATOR-Layer1\r\nM117 INDICATOR-Layer2"):
            offsets, size = module.layer_offsets([body[:5], body[5:]])
            self.assertEqual(len(offsets), 2)
            self.assertEqual(size, len(body))
            self.assertEqual(offsets[-1], size)

    def test_non_moonraker(self):
        class Serial:
            connection_state = {"connector": "serial"}
        self.assertIsNone(self.adapter.poll(Serial()))
        self.assertEqual(self.session.downloads, 0)


if __name__ == "__main__":
    unittest.main()
