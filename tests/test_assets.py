import os
import subprocess
import tempfile
import unittest
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from playwright.sync_api import Error as PlaywrightError

from feishu_sync import assets, source


class AssetTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name)
        self.root = self.directory / "input"
        self.out = self.directory / "output"
        self.files = self.root / "assets"
        self.files.mkdir(parents=True)

    def write_image(self, name, *, path=None, format="PNG"):
        image = (self.files if path is None else path) / name
        Image.new("RGB", (20, 8), (18, 73, 164)).save(image, format=format)
        return image

    def test_native_references_and_relative_image_paths_share_identical_asset(self):
        raw = self.write_image("file_image.png").read_bytes()
        references = [
            r"library-file\:file_image#display=full",
            "project-file:file_image#display=minimal",
            "./assets/file_image.png",
        ]
        digest = sha256(raw).hexdigest()
        for ref in references:
            with self.subTest(ref=ref):
                materialized = assets.resolve_image(ref, self.root, self.out)
                self.assertEqual(materialized, {
                    "path": f"assets/{digest}.png", "width": 20, "height": 8,
                    "sha256": digest, "source_sha256": digest, "source": ref, "kind": "image",
                })
                self.assertEqual((self.out / materialized["path"]).read_bytes(), raw)
        self.assertEqual(len(list((self.out / "assets").iterdir())), 1)

    def test_local_filename_may_contain_unicode_spaces_and_encoded_hash(self):
        self.write_image("季度 #2.png")
        ref = "assets/%E5%AD%A3%E5%BA%A6%20%232.png"
        self.assertEqual(assets.resolve_image(ref, self.root, self.out)["width"], 20)

    def test_filename_extension_is_checked_against_decoded_format(self):
        self.write_image(" mislabeled.jpg", format="PNG")
        asset = assets.resolve_image("assets/%20mislabeled.jpg", self.root, self.out)
        self.assertTrue(asset["path"].endswith(".png"))

    def test_absolute_remote_and_traversal_paths_are_rejected(self):
        outside = self.write_image("outside.png", path=self.directory)
        for ref in (
            str(outside), outside.as_uri(), "https://example.invalid/remote.png",
            "//example.invalid/remote.png", "data:image/png;base64,no", "../outside.png",
            "%2e%2e%2foutside.png", "assets/%2e%2e/%2e%2e/outside.png", "assets/evil%00.png",
            r"C:\outside.png", "visualize:../outside", "library-file:%2e%2e",
        ):
            with self.subTest(ref=ref), self.assertRaises(assets.AssetError):
                assets.resolve_image(ref, self.root, self.out)

    @unittest.skipUnless(hasattr(os, "symlink"), "filesystem symlinks are unavailable")
    def test_symlink_escape_is_rejected_in_both_directions(self):
        outside = self.write_image("private.png", path=self.directory)
        (self.files / "file_escape.png").symlink_to(outside)
        with self.assertRaisesRegex(assets.AssetError, "inside the source directory"):
            assets.resolve_image("library-file:file_escape", self.root, self.out)

        asset = self.write_image("file_valid.png")
        self.out.mkdir()
        (self.out / "assets").symlink_to(self.directory, target_is_directory=True)
        with self.assertRaisesRegex(assets.AssetError, "symlink"):
            assets.resolve_image("library-file:file_valid", self.root, self.out)
        self.assertFalse((self.directory / f"{sha256(asset.read_bytes()).hexdigest()}.png").exists())

    def test_ambiguous_missing_and_invalid_assets_raise_clear_errors(self):
        self.write_image("file_duplicate.png")
        self.write_image("file_duplicate.jpg", format="JPEG")
        for ref in ("library-file:file_duplicate", "project-file:file_missing"):
            with self.subTest(ref=ref), self.assertRaisesRegex(assets.AssetError, "exactly one"):
                assets.resolve_image(ref, self.root, self.out)
        (self.files / "not_an_image.png").write_text("bad data", encoding="utf-8")
        with self.assertRaisesRegex(assets.AssetError, "invalid or cannot be decoded"):
            assets.resolve_image("assets/not_an_image.png", self.root, self.out)
        self.assertFalse(self.out.exists())

    def test_rejects_submitted_asset_over_size_limit(self):
        self.write_image("file_large.png")
        with patch.object(assets, "MAX_IMAGE_BYTES", 20):
            with self.assertRaisesRegex(assets.AssetError, "limit"):
                assets.resolve_image("library-file:file_large", self.root, self.out)

    def test_state_from_another_chart_is_rejected(self):
        (self.files / "file_chart.html").write_text("<div>Chart</div>", encoding="utf-8")
        with self.assertRaisesRegex(assets.AssetError, "different visualization"):
            assets.resolve_image(
                "visualize:file_chart", self.root, self.out,
                state={"file_id": "different_id", "state": {"modelContent": {"choice": 1}}},
            )

    def test_render_timeout_reports_failure(self):
        (self.files / "file_chart.html").write_text("<div>Chart</div>", encoding="utf-8")
        with patch.dict(os.environ, {"CODEX_SANDBOX": ""}), patch.object(
            subprocess, "run", side_effect=subprocess.TimeoutExpired("renderer", 30),
        ):
            with self.assertRaisesRegex(assets.AssetError, "exceeded .* seconds"):
                assets.resolve_image("visualize:file_chart", self.root, self.out)
        self.assertFalse(self.out.exists())

    def test_macos_codex_command_sandbox_blocks_renderer_before_launch(self):
        (self.files / "file_chart.html").write_text("<div>Chart</div>", encoding="utf-8")
        self.write_image("file_image.png")
        with patch.dict(os.environ, {"CODEX_SANDBOX": "seatbelt"}), patch.object(
            assets.sys, "platform", "darwin",
        ), patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(assets.AssetError, "approved local command session"):
                assets.resolve_image("visualize:file_chart", self.root, self.out)
            image = assets.resolve_image("library-file:file_image", self.root, self.out, allow_render=False)
            run.assert_not_called()
        self.assertEqual(image["kind"], "image")

    def test_visualization_source_digest_uses_html_and_state_independently_of_rendered_pixels(self):
        html_file = self.files / "file_chart.html"
        html_file.write_text("<div>Chart</div>", encoding="utf-8")
        ref = "visualize:file_chart"

        def frame(color):
            buffer = BytesIO()
            image = Image.new("RGB", (2, 2), color)
            image.putpixel((1, 1), (255, 255, 255))
            image.save(buffer, format="PNG")
            return buffer.getvalue(), []

        state = {"modelContent": {"level": 8, "mode": "示例"}, "privateContent": "test-only"}
        reordered = {"file_id": "file_chart", "state": {
            "privateContent": "test-only", "modelContent": {"mode": "示例", "level": 8},
        }}
        with patch.object(assets, "_render_with_deadline", side_effect=[
            frame("red"), frame("blue"), frame("blue"), frame("blue"),
        ]) as render:
            first = assets.resolve_image(ref, self.root, self.out, state=state)
            second = assets.resolve_image(ref, self.root, self.out, state=reordered)
            confirmed = {first["source_sha256"]: first}
            different_state = assets.resolve_image(
                ref, self.root, self.out, state={"level": 9}, confirmed_visualizations=confirmed,
            )
            html_file.write_text("<div>Chart</div>\n", encoding="utf-8")
            different_html = assets.resolve_image(
                ref, self.root, self.out, state=state, confirmed_visualizations=confirmed,
            )
            self.assertEqual(render.call_count, 4)

        self.assertNotEqual(first["sha256"], second["sha256"])
        self.assertEqual(first["source_sha256"], second["source_sha256"])
        self.assertNotEqual(first["source_sha256"], different_state["source_sha256"])
        self.assertNotEqual(first["source_sha256"], different_html["source_sha256"])
        self.assertEqual(first["scenario"], state["modelContent"])
        self.assertNotIn("privateContent", first)
        self.assertNotIn("scenario", different_state)

        html_file.write_text("<div>Chart</div>", encoding="utf-8")
        with patch.object(assets, "_render_with_deadline") as render:
            with self.assertRaisesRegex(assets.AssetError, "人工审阅"):
                assets.resolve_image(
                    ref, self.root, self.out, state={"level": 9},
                    confirmed_visualizations={first["source_sha256"]: first}, allow_render=False,
                )
            render.assert_not_called()

    def test_visualization_staging_reuses_the_exact_preview_png(self):
        ref = "visualize:file_chart"
        (self.files / "file_chart.html").write_text("<div>Chart</div>", encoding="utf-8")
        work = self.directory / "work"
        next_draft = self.directory / "next_draft"
        buffer = BytesIO()
        image = Image.new("RGB", (12, 4500), "green")
        image.putpixel((1, 1), (255, 255, 255))
        image.save(buffer, format="PNG")
        png = buffer.getvalue()

        with patch.object(assets, "_render_with_deadline", return_value=(png, [])) as render:
            preview = assets.resolve_image(ref, self.root, self.out)
            assets.stage_visualizations({"blocks": [{"assets": [preview]}]}, self.out, work)
            confirmed = {preview["source_sha256"]: preview}
            reused = assets.resolve_image(ref, self.root, next_draft, confirmed_visualizations=confirmed)
            render.assert_called_once()
        self.assertEqual(reused, preview)
        self.assertFalse(next_draft.exists())
        self.assertEqual((work / preview["path"]).read_bytes(), png)

        assets.stage_visualizations({"blocks": [{"assets": [reused]}]}, next_draft, work)
        self.assertEqual((next_draft / reused["path"]).read_bytes(), png)

    def test_repeated_visualization_source_renders_once_per_preparation(self):
        for name in ("chart_a.html", "chart_b.html"):
            (self.files / name).write_text("<div>Chart</div>", encoding="utf-8")
        buffer = BytesIO()
        image = Image.new("RGB", (2, 2), "green")
        image.putpixel((1, 1), (255, 255, 255))
        image.save(buffer, format="PNG")
        png = buffer.getvalue()
        markdown = self.root / "repeated.md"
        markdown.write_text(
            "# Synthetic charts\n\n![First](visualize:chart_a)\n\n![Second](visualize:chart_b#display=full)\n",
            encoding="utf-8",
        )
        with patch.object(assets, "_render_with_deadline", return_value=(png, [])) as render:
            prepared = source.prepare(markdown, self.out)
            render.assert_called_once()

        first, second = [asset for block in prepared["blocks"] for asset in block["assets"]]
        self.assertEqual(len(list((self.out / "assets").iterdir())), 1)
        self.assertEqual(first["path"], second["path"])
        self.assertEqual((self.out / second["path"]).read_bytes(), png)
        self.assertEqual(first["source"], "visualize:chart_a")
        self.assertEqual(second["source"], "visualize:chart_b#display=full")
        self.assertEqual((first["alt"], second["alt"]), ("First", "Second"))

    def test_visualization_staging_rejects_missing_invalid_and_tampered_frames(self):
        png = self.write_image("file_chart.png").read_bytes()
        digest = sha256(png).hexdigest()
        work = self.directory / "work"
        relative = f"assets/{digest}.png"
        asset = {"kind": "visualize", "sha256": digest, "path": relative}

        def stage(metadata):
            assets.stage_visualizations({"blocks": [{"assets": [metadata]}]}, self.out, work)

        for metadata in (dict(asset, sha256="../chart"), dict(asset, path="assets/other.png")):
            with self.subTest(metadata=metadata), self.assertRaisesRegex(assets.AssetError, "<sha256>"):
                stage(metadata)
        # Static images are materialized by resolve_image on every prepare.
        stage({"kind": "image", "path": "unused"})
        with self.assertRaisesRegex(assets.AssetError, "missing"):
            stage(asset)
        self.assertFalse(self.out.exists())
        self.assertFalse(work.exists())

        rendered = self.out / relative
        rendered.parent.mkdir(parents=True)
        rendered.write_bytes(b"corrupt-render")
        with self.assertRaisesRegex(assets.AssetError, "SHA-256"):
            stage(asset)
        self.assertFalse(work.exists())
        rendered.unlink()
        cached = work / relative
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"corrupt-cache")
        with self.assertRaisesRegex(assets.AssetError, "SHA-256"):
            stage(asset)
        self.assertFalse(rendered.exists())
        rendered.write_bytes(png)
        with self.assertRaisesRegex(assets.AssetError, "different content"):
            stage(asset)
        self.assertEqual(cached.read_bytes(), b"corrupt-cache")

    @unittest.skipUnless(hasattr(os, "symlink"), "filesystem symlinks are unavailable")
    def test_visualization_staging_rejects_symlinks_in_either_tree(self):
        image = self.write_image("file_chart.png")
        digest = sha256(image.read_bytes()).hexdigest()
        relative = f"assets/{digest}.png"
        manifest = {"blocks": [{"assets": [{"kind": "visualize", "sha256": digest, "path": relative}]}]}
        work = self.directory / "work"
        work.mkdir()
        (work / "assets").symlink_to(self.files, target_is_directory=True)
        with self.assertRaisesRegex(assets.AssetError, "symlink"):
            assets.stage_visualizations(manifest, self.out, work)

        work = self.directory / "regular_work"
        draft_frame = self.out / relative
        draft_frame.parent.mkdir(parents=True)
        draft_frame.symlink_to(image)
        with self.assertRaisesRegex(assets.AssetError, "symlink"):
            assets.stage_visualizations(manifest, self.out, work)
        self.assertFalse(work.exists())

    def test_renderer_has_no_system_browser_fallback(self):
        cases = (
            ("Executable doesn't exist", "install --only-shell chromium"),
            ("Synthetic launch failure", "Unable to start sandboxed Playwright Chromium"),
        )
        for detail, message in cases:
            with self.subTest(detail=detail), patch("playwright.sync_api.sync_playwright") as playwright:
                launch = playwright.return_value.__enter__.return_value.chromium.launch
                launch.side_effect = PlaywrightError(detail)
                with self.assertRaisesRegex(assets.AssetError, message):
                    assets._render_html("<div>Chart</div>", "null")
                launch.assert_called_once()
                args = launch.call_args.kwargs
                self.assertIs(args["headless"], True)
                self.assertIs(args["chromium_sandbox"], True)
                self.assertNotIn("channel", args)
                self.assertNotIn("executable_path", args)
                self.assertNotIn("--no-sandbox", args["args"])

    def render_chart(self, html, state=None):
        (self.files / "file_chart.html").write_text(html, encoding="utf-8")
        return assets.resolve_image("visualize:file_chart", self.root, self.out, state=state)

    @unittest.skipUnless(os.environ.get("FEISHU_SYNC_RENDER_TESTS") == "1", "opt-in headless shell test")
    def test_shell_renders_default_and_saved_state_with_network_blocked(self):
        html = """
        <canvas width="160" height="80"></canvas>
        <script>
        const canvas = document.querySelector('canvas').getContext('2d');
        function draw(state) {
            requestAnimationFrame(() => {
                canvas.fillStyle = state?.modelContent?.color ?? '#fe3040';
                canvas.fillRect(0, 0, 160, 80);
            });
        }
        draw(window.openai.widgetState);
        window.addEventListener('openai:set_globals', e => draw(e.detail.globals.widgetState));
        const remoteImage = new Image();
        remoteImage.src = 'https://example.invalid/would-change-color.png';
        const fileImage = new Image();
        fileImage.src = 'file:///nonexistent-local-image.png';
        </script>
        """
        default = self.render_chart(html)
        widget = self.render_chart(html, {"file_id": "file_chart", "state": {
            "modelContent": {"color": "#25713b"}, "privateContent": {"synthetic": 1},
        }})
        for asset, state_injected, rgb in ((default, False, (254, 48, 64)), (widget, True, (37, 113, 59))):
            with self.subTest(state_injected=state_injected):
                self.assertEqual(asset["kind"], "visualize")
                self.assertEqual(asset["state_injected"], state_injected)
                self.assertTrue(any("blocked" in warning for warning in asset["warnings"]))
                self.assertEqual(sha256((self.out / asset["path"]).read_bytes()).hexdigest(), asset["sha256"])
                with Image.open(self.out / asset["path"]) as image:
                    self.assertEqual(image.format, "PNG")
                    self.assertEqual(image.size, (asset["width"], asset["height"]))
                    self.assertEqual(image.convert("RGB").getpixel((30, 30)), rgb)

    @unittest.skipUnless(os.environ.get("FEISHU_SYNC_RENDER_TESTS") == "1", "opt-in headless shell test")
    def test_shell_rejects_blank_script_errors_and_overheight(self):
        cases = (
            ("<canvas></canvas>", "blank"),
            ("<p>Chart</p><script>throw new Error('synthetic')</script>", "script error"),
            ("<div style='height: 5000px'>Chart</div>", "supported dimensions"),
        )
        for html, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(assets.AssetError, error):
                self.render_chart(html)

    @unittest.skipUnless(os.environ.get("FEISHU_SYNC_RENDER_TESTS") == "1", "opt-in headless shell test")
    def test_shell_hides_screen_reader_table_without_changing_visible_table_or_height(self):
        visible = '<table><tr><td style="background:#00a050;width:72px;height:24px">Visible</td></tr></table>'
        hidden = ('<table class="sr-only"><tr><td style="background:#ff0000;'
                  'width:720px;height:240px">Screen reader description</td></tr></table>')
        before = self.render_chart(visible)
        after = self.render_chart(visible + hidden)

        self.assertEqual((before["width"], before["height"]), (after["width"], after["height"]))
        with Image.open(self.out / after["path"]) as image:
            rgb = image.convert("RGB")
            self.assertEqual(rgb.getpixel((90, 45)), (0, 160, 80))
            self.assertNotIn((255, 0, 0), {color for _count, color in rgb.getcolors(4096)})


if __name__ == "__main__":
    unittest.main()
