"""Смена сборки в общем потоке доски."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from backend import app


class BuildEvents(IsolatedAsyncioTestCase):
    async def test_build(self):
        with TemporaryDirectory() as root:
            dist = Path(root) / "dist"
            dist.mkdir()
            index = dist / "index.html"
            index.write_text('<meta name="taskboard-build" content="abc">\n'
                             '<!-- build-files {"main.js":3} -->', encoding="utf8")
            with patch.object(app, "DIST_DIR", dist), patch.object(app.watcher, "stopped") as stop:
                stop.is_set.return_value = False
                for folder in ("src", "node_modules"):
                    with patch.object(app, "build_version") as watch:
                        stream = (await app.api_events()).body_iterator
                        await anext(stream)
                        app.watcher.send("changed")
                        self.assertIn("changed", await anext(stream))
                        await stream.aclose()
                        watch.assert_not_called()
                    (Path(root) / folder).mkdir()
                asset = dist / "main.js"
                self.assertIsNone(app.build_version(dist))
                asset.write_bytes(b"a")
                self.assertIsNone(app.build_version(dist))
                asset.write_bytes(b"a\r\nb")
                self.assertEqual(app.build_version(dist), "abc")
                self.assertIsNone(app.build_version(dist, "abc"))
                asset.write_bytes(b"abc")
                for _ in range(2):
                    stream = (await app.api_events()).body_iterator
                    await anext(stream)
                    self.assertEqual(json.loads((await anext(stream))[6:]),
                                     {"event": "build", "version": "abc"})
                    app.watcher.send("changed")
                    self.assertIn("changed", await anext(stream))
                    await stream.aclose()
