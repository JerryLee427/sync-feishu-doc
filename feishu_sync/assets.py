"""Resolve local images and flatten exported Pages widgets into PNGs."""

from __future__ import annotations

import base64
import binascii
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image


class AssetError(ValueError):
    """The image could not be safely resolved, decoded, or rendered."""


IMAGE_EXTENSIONS = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}
IMAGE_SUFFIXES = (*IMAGE_EXTENSIONS.values(), "jpeg")
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_HTML_BYTES = 1024 * 1024
MAX_STATE_BYTES = 16 * 1024
MAX_RENDER_SECONDS = 30
MAX_RENDER_HEIGHT = 4096
RENDER_WIDTH = 1024
RENDER_SCALE = 1.5

_ASSET_REFERENCE = re.compile(
    r"(library-file|project-file|visualize)\\?:([A-Za-z0-9][\w-]{0,254})"
    r"(?:#display=(?:minimal|full))?", re.ASCII,
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_RENDER_URL = "https://visualization.invalid/"
_RENDER_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
    "connect-src 'none'; worker-src 'none'; frame-src 'none'; "
    "form-action 'none'; base-uri 'none'"
)
_DEFAULT_STYLE = """<!doctype html><meta charset="utf-8"><style>
:root {
  color-scheme: light;
  --background: #fff; --foreground: #171717;
  --card: #fff; --card-foreground: #171717;
  --popover: #fff; --popover-foreground: #171717;
  --primary: #171717; --primary-foreground: #fff;
  --secondary: #f4f4f5; --secondary-foreground: #27272a;
  --muted: #f4f4f5; --muted-foreground: #52525b;
  --accent: #e4e4e7; --accent-foreground: #18181b;
  --border: #d4d4d8; --input: #d4d4d8; --ring: #2563eb;
  --blue: #2563eb; --orange: #c2410c; --green: #15803d;
  --red: #b91c1c; --yellow: #a16207; --purple: #7e22ce;
  --viz-series-1: #2563eb; --viz-series-2: #c2410c;
  --viz-series-3: #15803d; --viz-series-4: #7e22ce;
  --viz-series-5: #b91c1c; --viz-series-6: #a16207;
  --font-size-base: 14px;
  background: var(--background); color: var(--foreground);
  font: var(--font-size-base)/1.5 system-ui, sans-serif;
}
body { margin: 12px; }
*, *::before, *::after { box-sizing: border-box; }
:where(.sr-only) {
  position: fixed; width: 1px; height: 1px; padding: 0; border: 0;
  overflow: hidden; clip-path: inset(50%); white-space: nowrap;
}
:where(.viz-controls) { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
:where(.viz-controls > .form-label) {
  display: grid; flex: 1 1 260px; grid-template-columns: minmax(0, 1fr) auto;
  align-items: baseline; gap: 2px 8px;
}
:where(.viz-controls > .form-label > .form-range) {
  grid-column: 1 / -1; width: 100%; margin: 0;
}
:where(.btn[aria-pressed="true"]) {
  color: var(--primary-foreground); background: var(--blue); border-color: var(--blue);
}
</style>
"""


def _source_file(root: Path, candidate: Path) -> Path:
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise AssetError("Source asset is missing or inaccessible") from exc
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise AssetError("Source asset must be a regular file inside the source directory")
    return resolved


def _locate(ref: str, root: Path) -> tuple[Path, str, str | None]:
    if not ref or any(ord(char) < 32 or ord(char) == 127 for char in ref):
        raise AssetError("Image reference is empty or contains control characters")
    native = _ASSET_REFERENCE.fullmatch(ref)
    if native:
        scheme, file_id = native.groups()
        if scheme == "visualize":
            source = _source_file(root, root / "assets" / f"{file_id}.html")
            return source, "visualize", file_id
        candidates = [root / "assets" / f"{file_id}.{suffix}" for suffix in IMAGE_SUFFIXES]
        matches = [path for path in candidates if path.exists() or path.is_symlink()]
        if len(matches) != 1:
            raise AssetError("Pages image must resolve to exactly one exported asset file")
        return _source_file(root, matches[0]), "image", file_id

    try:
        parsed = urlsplit(ref)
        # Decode the path before checking it. An encoded slash or .. is
        # still a filesystem separator or traversal component.
        reference = unquote(parsed.path, errors="strict")
    except (UnicodeError, ValueError) as exc:
        raise AssetError("Invalid image reference") from exc
    if parsed.scheme or parsed.netloc or "\\" in reference or re.match(r"[A-Za-z][\w+.-]*:", reference):
        raise AssetError("Image reference must be local or an exported Pages asset")
    if any(ord(char) < 32 or ord(char) == 127 for char in reference):
        raise AssetError("Image reference contains control characters")
    path = Path(reference)
    if path.is_absolute() or ".." in path.parts:
        raise AssetError("Image path must stay inside the source directory")
    if parsed.query or parsed.fragment:
        raise AssetError("Local image paths do not support query strings or fragments")
    return _source_file(root, root / path), "image", None


def _read_limited(path: Path, byte_limit: int) -> bytes:
    try:
        with path.open("rb") as stream:
            data = stream.read(byte_limit + 1)
    except OSError as exc:
        raise AssetError("Unable to read source asset") from exc
    if len(data) > byte_limit:
        raise AssetError(f"Asset exceeds the {byte_limit // (1024 * 1024)} MiB limit")
    return data


def _image_info(data: bytes, *, screenshot: bool = False) -> tuple[str, int, int]:
    try:
        with Image.open(io.BytesIO(data)) as image:
            extension = IMAGE_EXTENSIONS.get(image.format or "")
            if extension is None:
                raise AssetError("Only PNG, JPEG, GIF and WebP images are supported")
            width, height = image.size
            if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                raise AssetError("Image dimensions exceed the supported limit")
            if extension == "jpg" and image.getexif().get(274, 1) in {5, 6, 7, 8}:
                width, height = height, width
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if screenshot:
                if extension != "png":
                    raise AssetError("The visualization renderer did not produce PNG")
                extrema = image.convert("RGB").getextrema()
                if all(low == high for low, high in extrema):
                    raise AssetError("The visualization screenshot is blank")
    except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise AssetError("Image is invalid or cannot be decoded safely") from exc
    return extension, width, height


def _widget_state(state: dict | None, file_id: str) -> str:
    if state is not None and not isinstance(state, dict):
        raise AssetError("Visualization state must be a JSON object")
    if state is not None and "file_id" in state and "state" in state:
        if state["file_id"] != file_id:
            raise AssetError("Saved state belongs to a different visualization")
        state = state["state"]
        if state is not None and not isinstance(state, dict):
            raise AssetError("Visualization state must be a JSON object")
    try:
        encoded = json.dumps(state, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise AssetError("Visualization state cannot be serialized as UTF-8 JSON") from exc
    if size > MAX_STATE_BYTES:
        raise AssetError("Visualization state exceeds 16 KiB")
    return encoded


def _write_asset(out: Path, name: str, data: bytes) -> str:
    folder = out / "assets"
    relative = f"assets/{name}"
    try:
        if folder.is_symlink():
            raise AssetError("Output assets directory must not be a symlink")
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if target.is_symlink():
            raise AssetError("Output asset must not be a symlink")
        if target.exists():
            if _read_limited(target, MAX_IMAGE_BYTES) != data:
                raise AssetError("An output asset with the same name has different content")
            return relative
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                os.replace(pending, target)
            finally:
                pending.unlink(missing_ok=True)
    except OSError as exc:
        raise AssetError("Unable to save output asset") from exc
    return relative


def _visualization_filename(asset: dict) -> str | None:
    digest = asset.get("sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return None
    filename = f"{digest}.png"
    return filename if asset.get("path") == f"assets/{filename}" else None


def _stage_path(folder: Path, filename: str) -> Path:
    path = folder / "assets" / filename
    if any(parent.is_symlink() for parent in (folder, path.parent, path)):
        raise AssetError("Visualization cache paths must not be symlinks")
    if path.exists() and not path.is_file():
        raise AssetError("Cached visualization must be a regular file")
    return path


def stage_visualizations(manifest: dict, draft: Path, work: Path) -> None:
    """Save rendered PNGs or restore the exact images reviewed in the preview."""
    for block in manifest["blocks"]:
        for asset in block.get("assets", ()):
            if asset.get("kind") != "visualize":
                continue
            filename = _visualization_filename(asset)
            if filename is None:
                raise AssetError("Visualization must use an assets/<sha256>.png path")
            rendered = _stage_path(draft, filename)
            cached = _stage_path(work, filename)
            if rendered.is_file():
                source, destination = rendered, work
            elif cached.is_file():
                source, destination = cached, draft
            else:
                raise AssetError("Visualization PNG is missing from the draft and work directories")
            data = _read_limited(source, MAX_IMAGE_BYTES)
            if sha256(data).hexdigest() != asset["sha256"]:
                raise AssetError("Visualization PNG does not match its SHA-256")
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise AssetError("Cached visualization is not a PNG image")
            _write_asset(destination, filename, data)


def _confirmed_frame(asset: dict | None) -> dict | None:
    if not isinstance(asset, dict):
        return None
    filename = _visualization_filename(asset)
    width, height = asset.get("width"), asset.get("height")
    if (
        filename is None
        or type(width) is not int or not 1 <= width <= RENDER_WIDTH * RENDER_SCALE
        or type(height) is not int or not 1 <= height <= MAX_RENDER_HEIGHT * RENDER_SCALE
        or width * height > MAX_IMAGE_PIXELS
    ):
        return None
    return {"path": f"assets/{filename}", "width": width, "height": height, "sha256": asset["sha256"]}


def resolve_image(
    ref: str, root: Path, out: Path, *,
    state: dict | None = None, confirmed_visualizations: dict[str, dict] | None = None,
    allow_render: bool = True,
) -> dict:
    """Materialize an image and return its path relative to ``out`` and metadata.

    ``root`` is the directory containing the source Markdown or Pages export.
    A Pages export stores image bytes and visualization HTML in ``root/assets``.
    ``state`` accepts a widget-state object or the Pages ``{file_id, state}``
    envelope. Only the optional ``modelContent`` is retained as ``scenario``.
    ``source_sha256`` identifies the input independently of screenshot timing.
    For comparison, a matching confirmed visualization can return earlier
    image metadata without materializing its PNG. A supplied frame mapping also
    keeps matching references in one preparation on the same screenshot.
    When rendering is disabled, a visualization needs a matching saved frame.
    """
    source, kind, file_id = _locate(ref, root.resolve())
    warnings: list[str] = []
    state_injected = False
    source_digest = None
    scenario = None
    frame = None
    if kind == "visualize":
        html_bytes = _read_limited(source, MAX_HTML_BYTES)
        try:
            fragment = html_bytes.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AssetError("Visualization HTML is not valid UTF-8") from exc
        assert file_id is not None
        serialized_state = _widget_state(state, file_id)
        # Keep the widget's state order during rendering. Only the digest uses canonical key order.
        widget_state = json.loads(serialized_state)
        canonical_state = json.dumps(widget_state, sort_keys=True, separators=(",", ":"))
        source_digest = sha256(sha256(html_bytes).digest() + canonical_state.encode("ascii")).hexdigest()
        confirmed = (confirmed_visualizations or {}).get(source_digest)
        frame = _confirmed_frame(confirmed)
        if frame is None:
            if not allow_render:
                raise AssetError("新增或变更的交互图需要人工审阅。请手动预览并确认后再运行定时同步。")
            data, warnings = _render_with_deadline(fragment, serialized_state)
        else:
            assert confirmed is not None
            notes = confirmed.get("warnings")
            if isinstance(notes, list):
                warnings = [warning for warning in notes if isinstance(warning, str)]
        state_injected = widget_state is not None
        if widget_state is not None:
            scenario = widget_state.get("modelContent")
    else:
        data = _read_limited(source, MAX_IMAGE_BYTES)
    if frame is None:
        if len(data) > MAX_IMAGE_BYTES:
            raise AssetError("Rendered image exceeds the 10 MiB limit")
        extension, width, height = _image_info(data, screenshot=kind == "visualize")
        digest = sha256(data).hexdigest()
        frame = {
            "path": _write_asset(out, f"{digest}.{extension}", data),
            "width": width,
            "height": height,
            "sha256": digest,
        }
    result = {
        **frame,
        "source_sha256": source_digest if source_digest is not None else frame["sha256"],
        "source": ref,
        "kind": kind,
    }
    if kind == "visualize":
        result["state_injected"] = state_injected
        if scenario is not None:
            result["scenario"] = scenario
        mode = "saved widget state injected" if state_injected else "widget default state"
        warning = f"Interactive visualization flattened to PNG ({mode})"
        if warning not in warnings:
            warnings.insert(0, warning)
    if warnings:
        result["warnings"] = warnings
    if source_digest is not None and confirmed_visualizations is not None:
        confirmed_visualizations[source_digest] = result.copy()
    return result


def _render_with_deadline(html: str, state: str) -> tuple[bytes, list[str]]:
    if sys.platform == "darwin" and os.environ.get("CODEX_SANDBOX") == "seatbelt":
        raise AssetError(
            "The macOS Codex command sandbox blocks visualization rendering. "
            "Run the conversion in an approved local command session."
        )
    command = [sys.executable, str(Path(__file__).resolve()), "--visualization-worker"]
    # Killing a timed-out worker closes its Playwright pipe. The driver then
    # closes its browser and removes the temporary profile.
    try:
        process = subprocess.run(
            command, input=json.dumps({"html": html, "state": state}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=MAX_RENDER_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssetError(f"Visualization renderer exceeded {MAX_RENDER_SECONDS} seconds") from exc
    except OSError as exc:
        raise AssetError("Unable to start visualization renderer") from exc
    if process.returncode:
        raise AssetError("Visualization renderer exited unexpectedly")
    try:
        response = json.loads(process.stdout)
        error = response.get("error")
        if not error:
            return base64.b64decode(response["png"], validate=True), response["warnings"]
    except (AttributeError, KeyError, TypeError, json.JSONDecodeError, binascii.Error) as exc:
        raise AssetError("Visualization renderer returned invalid output") from exc
    raise AssetError(error)


def _render_html(html: str, state: str) -> tuple[bytes, list[str]]:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise AssetError("Visualization rendering requires Playwright") from exc

    def launch(chromium):
        # With headless=True and no channel or executable override, Playwright
        # uses its dedicated bundled chromium-headless-shell build.
        try:
            return chromium.launch(
                headless=True, chromium_sandbox=True, timeout=8_000,
                args=[
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                ],
            )
        except PlaywrightError as exc:
            if "Executable doesn't exist" in str(exc):
                raise AssetError(
                    "Playwright Chromium headless shell is missing. "
                    "Install it with `uv run playwright install --only-shell chromium`."
                ) from exc
            raise AssetError("Unable to start sandboxed Playwright Chromium headless shell") from exc

    try:
        with sync_playwright() as playwright, launch(playwright.chromium) as browser:
            context = browser.new_context(
                viewport={"width": RENDER_WIDTH, "height": 640},
                device_scale_factor=RENDER_SCALE,
                offline=True,
                service_workers="block",
                accept_downloads=False,
                reduced_motion="reduce",
            )
            page = context.new_page()
            page.set_default_timeout(7_000)
            page.set_default_navigation_timeout(10_000)
            source = re.sub(r"^\s*<!doctype\b[^>]*>", "", html, count=1, flags=re.IGNORECASE)
            blocked_requests = 0
            served = False
            script_errors = 0

            def count_script_error(_error):
                nonlocal script_errors
                script_errors += 1

            def route_request(route):
                nonlocal served, blocked_requests
                request = route.request
                if not served and request.url == _RENDER_URL and request.is_navigation_request():
                    served = True
                    route.fulfill(
                        headers={
                            "Content-Security-Policy": _RENDER_CSP,
                            "X-DNS-Prefetch-Control": "off",
                            "Referrer-Policy": "no-referrer",
                        },
                        content_type="text/html; charset=utf-8",
                        body=_DEFAULT_STYLE + source,
                    )
                else:
                    blocked_requests += 1
                    route.abort()

            context.route("**/*", route_request)
            page.on("pageerror", count_script_error)
            page.add_init_script(
                """(() => {
                  let widgetState = JSON.parse(""" + json.dumps(state) + """);
                  let blocked = 0;
                  window.addEventListener('securitypolicyviolation', () => { blocked += 1; });
                  Object.defineProperty(window, '__syncBlockedLoads', { get: () => blocked });
                  // Provide the documented Pages widget state API, kept in memory only.
                  window.openai = {
                    get widgetState() { return widgetState; },
                    async setWidgetState(value) { widgetState = value; }
                  };
                  for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'WebTransport']) {
                    Object.defineProperty(window, name, { value: undefined });
                  }
                  window.addEventListener('load', () => {
                    window.dispatchEvent(new CustomEvent('openai:set_globals', {
                      detail: { globals: { widgetState } }
                    }));
                  });
                })();"""
            )
            page.goto(_RENDER_URL, wait_until="load")
            page.wait_for_function("document.fonts.status === 'loaded'")
            page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            page.wait_for_timeout(150)
            if page.url != _RENDER_URL:
                raise AssetError("Visualization attempted to navigate away from the offline preview")
            stats = page.evaluate(
                """() => {
                  const body = document.body;
                  const root = document.documentElement;
                  const bounds = body.getBoundingClientRect();
                  const bottomMargin = parseFloat(getComputedStyle(body).marginBottom) || 0;
                  return {
                    width: Math.max(root.scrollWidth, body.scrollWidth + Math.max(0, bounds.left)),
                    height: Math.ceil(Math.max(bounds.bottom, bounds.top + body.scrollHeight) + bottomMargin),
                    blocked: window.__syncBlockedLoads
                  };
                }"""
            )
            if stats["height"] <= 0 or stats["height"] > MAX_RENDER_HEIGHT or stats["width"] > RENDER_WIDTH:
                raise AssetError("Visualization does not fit the offline renderer's supported dimensions")
            png = page.screenshot(
                type="png", animations="disabled", full_page=True,
                clip={"x": 0, "y": 0, "width": RENDER_WIDTH, "height": stats["height"]},
            )
            if script_errors:
                raise AssetError(f"Visualization reported {script_errors} script error(s) in offline preview")
    except PlaywrightError as exc:
        raise AssetError("Visualization did not finish rendering in sandboxed Playwright Chromium") from exc
    warnings = []
    if blocked_requests or stats["blocked"]:
        warnings.append("External resources were blocked in the offline visualization preview")
    return png, warnings


def _worker_main() -> None:
    request = json.load(sys.stdin)
    try:
        png, warnings = _render_html(request["html"], request["state"])
        if len(png) > MAX_IMAGE_BYTES:
            raise AssetError("Rendered image exceeds the 10 MiB limit")
        response = {"png": base64.b64encode(png).decode("ascii"), "warnings": warnings}
    except AssetError as exc:
        response = {"error": str(exc)}
    json.dump(response, sys.stdout)


if __name__ == "__main__" and sys.argv[1:] == ["--visualization-worker"]:
    _worker_main()
