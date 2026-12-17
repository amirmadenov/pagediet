"""Unit and CLI tests for PageDiet using synthetic temporary fixtures."""

import gzip
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pagediet as tool

SCRIPT = Path(__file__).resolve().parent.parent / "pagediet.py"


def incompressible_bytes(size: int) -> bytes:
    """Create deterministic pseudo-random bytes that do not compress well."""
    state = 0x12345678
    out = bytearray(size)
    for i in range(size):
        state = (1664525 * state + 1013904223) & 0xFFFFFFFF
        out[i] = (state >> 24) & 0xFF
    return bytes(out)


class PageDietTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.site = self.base / "dist"
        self.site.mkdir()

    def build_sample_site(self):
        html = "<!doctype html>\n<!-- banner comment -->\n<html><body>" + ("<p>Hello world bloat</p>\n" * 40) + "</body></html>\n"
        css = "/* header comment */\nbody {\n  color: #111;\n  margin: 0;\n}\n" * 30
        js = "// debug note\nexport function greet(name) {\n  return 'hi ' + name;\n}\n" * 35
        (self.site / "index.html").write_text(html, encoding="utf-8")
        assets = self.site / "assets"
        assets.mkdir()
        (assets / "app.css").write_text(css, encoding="utf-8")
        (assets / "app.js").write_text(js, encoding="utf-8")
        (assets / "app.js.map").write_text('{"version":3,"sources":["app.js"],"mappings":"AAAA"}' * 20, encoding="utf-8")

        # Duplicate files
        dup_payload = b"shared-icon-or-font-chunk-" * 40
        (assets / "logo-a.svg").write_bytes(dup_payload)
        (assets / "logo-b.svg").write_bytes(dup_payload)

        # Large incompressible image (> 200 KiB)
        hero = b"\x89PNG\r\n\x1a\n" + incompressible_bytes(210 * 1024)
        (assets / "hero.png").write_bytes(hero)

        # Ignored directories by default
        git_dir = self.site / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("hidden", encoding="utf-8")
        nm_dir = self.site / "node_modules"
        nm_dir.mkdir()
        (nm_dir / "pkg.js").write_text("console.log('dep');\n" * 40, encoding="utf-8")

    def run_cli(self, *args, code=0):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=self.base,
            encoding="utf-8",
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        return proc.stdout, proc.stderr

    def test_scan_flags_duplicates_cost_and_excludes_ignored_dirs(self):
        self.build_sample_site()
        report = tool.analyze_directory(self.site, price_per_gb=2.0)
        summary = report["summary"]
        paths = {f["path"]: f for f in report["files"]}

        self.assertNotIn(".git/config", paths)
        self.assertNotIn("node_modules/pkg.js", paths)
        self.assertIn("index.html", paths)
        self.assertIn("assets/app.js.map", paths)
        self.assertIn("high_compress_gain", paths["index.html"]["flags"])
        self.assertIn("source_map", paths["assets/app.js.map"]["flags"])
        self.assertIn("large_image", paths["assets/hero.png"]["flags"])
        self.assertIn("duplicate", paths["assets/logo-a.svg"]["flags"])
        self.assertIn("duplicate", paths["assets/logo-b.svg"]["flags"])
        self.assertEqual(summary["duplicate_groups"], 1)
        self.assertEqual(summary["duplicate_waste_bytes"], len(b"shared-icon-or-font-chunk-" * 40))
        self.assertIsNotNone(paths["assets/app.css"]["minify_estimate_bytes"])
        self.assertLessEqual(paths["assets/app.css"]["minify_estimate_bytes"], paths["assets/app.css"]["raw_bytes"])
        self.assertGreater(summary["cost_per_1k_visits_raw_usd"], summary["cost_per_1k_visits_gzip_usd"])

    def test_include_node_modules_flag(self):
        self.build_sample_site()
        report = tool.analyze_directory(self.site, include_node_modules=True)
        paths = {f["path"] for f in report["files"]}
        self.assertIn("node_modules/pkg.js", paths)
        self.assertNotIn(".git/config", paths)

    def test_cli_json_html_and_read_only_default(self):
        self.build_sample_site()
        # Filename with HTML metacharacters to check escaping
        (self.site / "a&b.txt").write_text("hello " * 100, encoding="utf-8")
        json_out = self.base / "out.json"
        html_out = self.base / "report.html"

        stdout, _ = self.run_cli(str(self.site), "--json", str(json_out), "--html", str(html_out), "--price-per-gb", "3.5")
        self.assertIn("PageDiet", stdout)
        self.assertIn("Cost / 1,000 visits (@ $3.50/GB)", stdout)
        self.assertFalse((self.site / "index.html.gz").exists())

        data = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertEqual(data["settings"]["price_per_gb"], 3.5)
        self.assertIn("summary", data)
        self.assertIn("files", data)

        html = html_out.read_text(encoding="utf-8")
        self.assertIn("default-src 'none'", html)
        self.assertIn("a&amp;b.txt", html)

        class TagCheck(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag == "script":
                    raise AssertionError("unexpected script tag")

        TagCheck().feed(html)

    def test_write_gz_creates_exact_roundtrip_siblings_without_touching_originals(self):
        self.build_sample_site()
        orig_html = (self.site / "index.html").read_bytes()
        orig_png = (self.site / "assets" / "hero.png").read_bytes()

        stdout, _ = self.run_cli(str(self.site), "--write-gz")
        self.assertIn("originals untouched", stdout)

        gz_html = self.site / "index.html.gz"
        gz_png = self.site / "assets" / "hero.png.gz"
        self.assertTrue(gz_html.is_file())
        self.assertFalse(gz_png.exists())
        self.assertEqual((self.site / "index.html").read_bytes(), orig_html)
        self.assertEqual((self.site / "assets" / "hero.png").read_bytes(), orig_png)
        self.assertEqual(gzip.decompress(gz_html.read_bytes()), orig_html)

    def test_symlinks_are_skipped_and_missing_folder_exits_2(self):
        self.build_sample_site()
        outside = self.base / "outside.txt"
        outside.write_text("secret " * 50, encoding="utf-8")
        try:
            (self.site / "link.txt").symlink_to(outside)
        except (OSError, NotImplementedError):
            pass
        else:
            report = tool.analyze_directory(self.site)
            paths = {f["path"] for f in report["files"]}
            self.assertNotIn("link.txt", paths)

        _, err = self.run_cli(str(self.base / "does-not-exist"), code=2)
        self.assertIn("Folder not found", err)


if __name__ == "__main__":
    unittest.main()
