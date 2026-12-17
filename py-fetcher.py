#!/usr/bin/env python3
"""
Recursive Site & GitHub Pages Asset Fetcher
-------------------------------------------
Fetches a target URL (including GitHub Pages sites and GitHub repo URLs),
scans index.html, CSS, JS, manifest.json, and sw.js for linked assets
(href, src, iframes, relative paths, dynamic JS loaders, CSS url(), etc.),
mirrors the entire directory tree into Sites/<Sitename>/, and updates
Sites/manifest.json with an index of all fetched site folders and entry paths.

Uses only Python's standard library (no third-party pip packages required).
"""

import os
import re
import sys
import json
import time
import urllib.request
import urllib.parse
import urllib.error
from html.parser import HTMLParser
from pathlib import Path
from collections import deque


# File extensions allowed to be fetched and saved locally
ALLOWED_EXTENSIONS = {
    ".html", ".htm", ".css", ".js", ".mjs", ".json", ".webmanifest",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp3", ".wav", ".ogg", ".mp4", ".webm",
    ".txt", ".xml", ".csv", ".map", ".wasm"
}

# Text-based extensions that should be scanned recursively for nested asset paths
SCANNABLE_EXTENSIONS = {".html", ".htm", ".css", ".js", ".mjs", ".json", ".webmanifest"}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


class HTMLAssetExtractor(HTMLParser):
    """Parses HTML tags to extract all referenced resource URLs and inline scripts/styles."""

    def __init__(self):
        super().__init__()
        self.urls = set()
        self.inline_blocks = []
        self._capture_inline = False

    def handle_starttag(self, tag, attrs):
        attr_dict = dict(attrs)

        # Standard asset attributes across <link>, <script>, <img>, <iframe>, <audio>, <video>, <source>, <embed>, <object>
        for attr_name in ("href", "src", "data", "poster", "content"):
            val = attr_dict.get(attr_name)
            if not val:
                continue
            # Only treat meta content as URL if it points to a known asset extension
            if attr_name == "content" and not any(val.lower().endswith(ext) for ext in ALLOWED_EXTENSIONS):
                continue
            self.urls.add(val.strip())

        # Handle srcset (e.g., "img-1x.png 1x, img-2x.png 2x")
        srcset = attr_dict.get("srcset")
        if srcset:
            for item in srcset.split(","):
                candidate = item.strip().split(" ")[0]
                if candidate:
                    self.urls.add(candidate)

        # Inline style attribute (e.g., style="background-image: url('bg.png')")
        inline_style = attr_dict.get("style")
        if inline_style:
            self.inline_blocks.append(inline_style)

        if tag in ("script", "style"):
            self._capture_inline = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._capture_inline = False

    def handle_data(self, data):
        if self._capture_inline and data.strip():
            self.inline_blocks.append(data)


def normalize_github_url(raw_input: str) -> str:
    """
    Converts shorthand inputs or github.com repository URLs into fetchable web/Pages URLs.
    Examples:
      - "example.com" -> "https://example.com/"
      - "https://user.github.io/RepoName" -> "https://user.github.io/RepoName/"
      - "https://github.com/user/RepoName" -> "https://user.github.io/RepoName/"
    """
    url = raw_input.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    parsed = urllib.parse.urlparse(url)

    # Convert standard github.com/<user>/<repo> links to their GitHub Pages URL
    if parsed.netloc.lower() == "github.com":
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
            if repo.endswith(".git"):
                repo = repo[:-4]
            # Handle user/org root repo (owner.github.io)
            if repo.lower() == f"{owner.lower()}.github.io":
                return f"https://{owner}.github.io/"
            return f"https://{owner}.github.io/{repo}/"

    # Ensure directory-like root URLs end with a slash so relative resolution works properly
    if not parsed.path:
        url += "/"
    elif not parsed.path.endswith("/") and "." not in parsed.path.split("/")[-1]:
        url += "/"

    return url


def derive_site_folder_name(start_url: str) -> str:
    """Builds a clean folder name under Sites/<Sitename>/ from the URL."""
    parsed = urllib.parse.urlparse(start_url)
    host = parsed.netloc.replace(":", "_")
    path_parts = [p for p in parsed.path.split("/") if p and "." not in p]

    # For GitHub Pages project sites (user.github.io/RepoName/), use RepoName or user_RepoName
    if host.endswith(".github.io") and path_parts:
        raw_name = f"{host.split('.')[0]}_{path_parts[0]}"
    elif path_parts:
        raw_name = f"{host}_{path_parts[0]}"
    else:
        raw_name = host

    return re.sub(r"[^a-zA-Z0-9._-]", "_", raw_name)


def extract_paths_from_text(text: str, ext: str) -> set:
    """
    Scans HTML, CSS, JS, manifest.json, and sw.js content for:
      - HTML tags (href, src, iframe, srcset)
      - CSS url(...) and @import
      - Service Worker register('sw.js'), importScripts(...), caches.addAll([...])
      - JS fetch(), import(), and quoted relative/local file paths (.json, .js, .css, .html, images, etc.)
    """
    found = set()

    if ext in (".html", ".htm"):
        parser = HTMLAssetExtractor()
        try:
            parser.feed(text)
            found.update(parser.urls)
            for block in parser.inline_blocks:
                found.update(extract_paths_from_text(block, ".js"))
        except Exception:
            pass

    # 1. CSS url(...) and @import
    for match in re.findall(r"""url\(\s*['"]?([^'"\)\s]+)['"]?\s*\)""", text, flags=re.IGNORECASE):
        found.add(match)
    for match in re.findall(r"""@import\s+['"]([^'"]+)['"]""", text, flags=re.IGNORECASE):
        found.add(match)

    # 2. Service worker registration & importScripts
    for match in re.findall(r"""serviceWorker\.register\(\s*['"]([^'"]+)['"]""", text):
        found.add(match)
    for match in re.findall(r"""importScripts\(\s*['"]([^'"]+)['"]""", text):
        found.add(match)

    # 3. Quoted asset paths in JS / JSON / inline scripts (e.g., "./data/model.json", "assets/app.js", "sw.js")
    ext_pattern = "|".join(e.lstrip(".") for e in ALLOWED_EXTENSIONS)
    quoted_regex = rf"""['"`]((?:\./|\.\./|/)?[a-zA-Z0-9_./-]+?\.(?:{ext_pattern})(?:\?[^'"`#]*)?)['"`]"""
    for match in re.findall(quoted_regex, text, flags=re.IGNORECASE):
        found.add(match)

    # 4. If it's a Web App Manifest (.json / .webmanifest), parse icon & start_url fields cleanly
    if ext in (".json", ".webmanifest"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                if isinstance(data.get("start_url"), str):
                    found.add(data["start_url"])
                for icon in data.get("icons", []):
                    if isinstance(icon, dict) and isinstance(icon.get("src"), str):
                        found.add(icon["src"])
        except Exception:
            pass

    return found


def resolve_local_filepath(asset_url: str, base_scope_url: str, site_root_dir: Path) -> Path | None:
    """
    Maps a remote URL inside the target site's scope to a safe local file path
    inside Sites/<Sitename>/, creating nested subfolders automatically.
    """
    parsed_asset = urllib.parse.urlparse(asset_url)
    parsed_base = urllib.parse.urlparse(base_scope_url)

    # Skip external domains (CDNs, analytics, third-party links) so only the site's files are mirrored
    if parsed_asset.netloc.lower() != parsed_base.netloc.lower():
        return None

    base_path = parsed_base.path if parsed_base.path.endswith("/") else os.path.dirname(parsed_base.path) + "/"
    asset_path = parsed_asset.path

    # Make path relative to the site's root directory (important for GitHub Pages /RepoName/ subpaths)
    if asset_path.startswith(base_path):
        rel_path = asset_path[len(base_path):]
    else:
        rel_path = asset_path.lstrip("/")

    if not rel_path or rel_path.endswith("/"):
        rel_path += "index.html"

    # Strip query strings and prevent directory traversal outside site_root_dir
    rel_path = urllib.parse.unquote(rel_path).lstrip("/")
    target_path = (site_root_dir / rel_path).resolve()

    if not str(target_path).startswith(str(site_root_dir.resolve())):
        return None

    return target_path


def download_url(url: str) -> bytes | None:
    """Fetches raw bytes from a URL with a standard browser User-Agent."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        print(f"  [HTTP {e.code}] Skipped: {url}")
    except Exception as e:
        print(f"  [Error] Failed {url}: {e}")
    return None


def update_sites_manifest(sites_root: Path):
    """
    Scans all subdirectories inside Sites/ and writes Sites/manifest.json
    so an HTML directory/launcher page can dynamically read each site's
    display name, folder name, and index.html path.
    """
    sites_root.mkdir(parents=True, exist_ok=True)
    entries = []

    for folder in sorted(sites_root.iterdir()):
        if not folder.is_dir():
            continue

        index_file = folder / "index.html"
        if not index_file.exists():
            # Fallback to any .html file in the folder root if index.html is absent
            html_files = sorted(folder.glob("*.html"))
            entry_filename = html_files[0].name if html_files else "index.html"
        else:
            entry_filename = "index.html"

        # Extract <title> from index.html if present for a clean human-readable name
        display_name = folder.name
        entry_path_on_disk = folder / entry_filename
        if entry_path_on_disk.exists():
            try:
                html_text = entry_path_on_disk.read_text(encoding="utf-8", errors="ignore")
                title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
                if title_match and title_match.group(1).strip():
                    display_name = re.sub(r"\s+", " ", title_match.group(1)).strip()
            except Exception:
                pass

        entries.append({
            "name": display_name,
            "folder": folder.name,
            "path": f"Sites/{folder.name}/{entry_filename}",
            "index": f"{folder.name}/{entry_filename}"
        })

    manifest_data = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(entries),
        "sites": entries
    }

    manifest_path = sites_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
    print(f"Updated directory index: {manifest_path.resolve()} ({len(entries)} site(s))")


def crawl_site(raw_input: str):
    start_url = normalize_github_url(raw_input)
    site_name = derive_site_folder_name(start_url)
    sites_root = Path("Sites")
    site_dir = sites_root / site_name
    site_dir.mkdir(parents=True, exist_ok=True)

    print(f"\nTarget URL : {start_url}")
    print(f"Output Dir : {site_dir.resolve()}\n")

    # Ensure index.html is always queued first alongside the root URL
    queue = deque([start_url])
    if not start_url.endswith("index.html"):
        queue.append(urllib.parse.urljoin(start_url, "index.html"))

    visited = set()
    saved_count = 0

    while queue:
        current_url = queue.popleft()
        # Normalize fragment away
        current_url, _ = urllib.parse.urldefrag(current_url)

        if current_url in visited:
            continue
        visited.add(current_url)

        local_path = resolve_local_filepath(current_url, start_url, site_dir)
        if local_path is None:
            continue

        ext = local_path.suffix.lower()
        if ext and ext not in ALLOWED_EXTENSIONS:
            continue

        print(f"[Fetching] {current_url}")
        raw_bytes = download_url(current_url)
        if raw_bytes is None:
            continue

        # Create subfolders automatically and write file
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(raw_bytes)
        saved_count += 1
        print(f"   -> Saved: {local_path.relative_to(sites_root)}")

        # If this file is HTML, CSS, JS, JSON, or Manifest, scan it for more references
        if ext in SCANNABLE_EXTENSIONS:
            try:
                text_content = raw_bytes.decode("utf-8", errors="ignore")
                discovered_refs = extract_paths_from_text(text_content, ext)

                for ref in discovered_refs:
                    ref_clean = ref.strip()
                    if not ref_clean or ref_clean.startswith(("data:", "blob:", "mailto:", "tel:", "javascript:", "#")):
                        continue

                    # Resolve relative to current file URL AND relative to site root (for sw.js / manifest paths)
                    resolved_from_file = urllib.parse.urljoin(current_url, ref_clean)
                    resolved_from_root = urllib.parse.urljoin(start_url, ref_clean.lstrip("/"))

                    for candidate in (resolved_from_file, resolved_from_root):
                        candidate, _ = urllib.parse.urldefrag(candidate)
                        if candidate not in visited:
                            queue.append(candidate)
            except Exception as e:
                print(f"   [Scan Warning] Could not parse {local_path.name}: {e}")

        # Polite crawl delay
        time.sleep(0.1)

    # Rebuild Sites/manifest.json with all folders and index.html paths
    update_sites_manifest(sites_root)

    print(f"\nDone! Saved {saved_count} file(s) into: {site_dir.resolve()}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        target = " ".join(sys.argv[1:])
    else:
        target = input("Enter website or GitHub Pages URL to fetch: ").strip()

    if not target:
        print("No URL entered. Exiting.")
        sys.exit(1)

    crawl_site(target)
