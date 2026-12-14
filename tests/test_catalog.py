import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "elba"))
from plugin_catalog import catalog


class ReleaseHeaders(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch("plugin_catalog.HTTPSConnection"))
        self.response = self.http.return_value.getresponse.return_value
        self.response.status = 302
        self.url = "https://github.com/grebennikovxyz/kontur-elba-mcp/releases"

    def test_only_the_release_header_is_read(self):
        self.response.getheader.return_value = self.url + "/tag/v0.7.1"
        self.assertEqual(catalog.github_release(), "0.7.1")
        self.http.assert_called_once_with("github.com", timeout=4)
        self.http.return_value.request.assert_called_once_with(
            "HEAD", "/grebennikovxyz/kontur-elba-mcp/releases/latest",
            headers={"User-Agent": "GrebennikovPlugins-Update"})
        self.http.return_value.close.assert_called_once()
        self.response.read.assert_not_called()

    def test_unexpected_destinations_are_never_followed(self):
        for status, target in [(302, self.url), (302, ""), (200, self.url + "/tag/v1.2.3"),
                               (302, self.url + "/tag/v1.2.3-beta"), (302, self.url + "/tag/v1.2.3?x"),
                               (302, "https://example.org/tag/v1.2.3"),
                               (302, self.url.replace("kontur-elba-mcp", "other") + "/tag/v1.2.3")]:
            with self.subTest(target=target, status=status):
                self.response.status = status
                self.response.getheader.return_value = target
                before = self.http.return_value.request.call_count
                with self.assertRaises(ValueError):
                    catalog.github_release()
                self.assertEqual(self.http.return_value.request.call_count, before + 1)
