#!/usr/bin/env python3
# Local index.json manager for a self-hosted Logos module catalog.
#
# The GitHub-Actions path (rebuild-index.yml → logos-modules-release-action's
# scripts/build_index.py) builds index.json by walking GitHub release tags
# and reading a sidecar.json baked into each release. This script does the
# same job from a plain URL list, so a catalog can host its .lgx files
# anywhere (S3, your own server, …) and still produce / mutate / inspect a
# byte-compatible index.json. Clients (lgpd, the package_downloader module,
# the package-manager UI) consume the output unchanged.
#
# Per-version entry format mirrors build_index.py:
#   { releasedAt, publisherRef, url, urls?, size, sha256, rootHash,
#     manifest, signature? }
#
# Usage:
#   ./index.py build    <urls-file>         [-o index.json] [--name NAME]
#                                           [-j JOBS] [--reuse INDEX] [--allow-empty]
#                                           [--with-local URL PATH ...] [--fetch {missing,all,none}]
#   ./index.py add      <index.json> [<url>...] [--from-file FILE]
#                                           [--with-local URL PATH ...] [--fetch {missing,all,none}]
#   ./index.py remove   <index.json> <package> [version]
#   ./index.py list     <index.json>
#   ./index.py show     <index.json> <package>
#   ./index.py validate <index.json> [--full] [--pairs-file FILE]
#                                           [--with-local URL PATH ...] [--fetch {missing,all,none}]
#   ./index.py validate-repo     <logos-repo.json> [--self-url URL]
#   ./index.py validate-includes <includes.json> [--self-url URL]
#                                                [--index-url URL]
#
# These check the catalog's other two files — the hand-edited ones. A catalog
# draws packages from other catalogs through `includesUrl` in logos-repo.json
# and the document it points at; the client treats a malformed include as a
# warning rather than a failure, so users of a broken catalog still get the
# rest of it. The cost of that leniency is that a typo silently costs the
# catalog some of its packages. This is where it gets caught.
#
# Input file format (urls-file / --from-file / --pairs-file): one entry
# per line, `[sha256:<hex>] [logos:<network>:<cid> ...] <url> [<local-path>]`
# (whitespace-separated). Blank lines and `#` comments are ignored.
#
# Fetch modes (build / add / validate --full):
#   --fetch missing  default — use the paired local file if one was
#                    supplied, otherwise download
#   --fetch all      always download; paired locals are ignored
#   --fetch none     never download; an unpaired URL is an error
#                    (build/add abort, validate reports per-entry)
#
# `build`, `add`, and `validate --full` require the `lgx` binary on PATH
# (every package is verified). `remove` / `list` / `show` need no network.
#
# `lgx` also owns VERSION ORDERING. `versions[]` is stored newest-first by
# SemVer 2.0.0 precedence (see sort_versions), and that order is computed by
# `lgx semver` rather than reimplemented here — it is the same implementation
# the C++ clients (lgpm, lgpd, the package-manager UI) use, so the catalog
# cannot disagree with them about which version is newest. `validate` (light)
# therefore also consults `lgx` when it is present, and reports the ordering as
# unchecked when it isn't.
#
# Install lgx:   nix build github:logos-co/logos-package#lgx
#
# Standard library only — `urllib`, `tarfile`-free (manifest + signature
# come from `lgx`), no third-party deps.

import argparse
import email.utils
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# How long to wait for a single socket read while downloading a .lgx
# before giving up. urllib.request.urlopen's `timeout=` applies per
# read(), so a stalled transfer mid-download is caught as well as
# unreachable hosts. 60s is generous enough for big packages over
# slow links but short enough that a dead URL doesn't hang the
# script forever.
DOWNLOAD_TIMEOUT_SECONDS = 60

DEFAULT_BUILD_JOBS = 8


class FetchError(Exception):
    """Raised by the download / verify / extract helpers on any
    package-level failure (download error, lgx verify failure,
    unparseable manifest, …). Wrapping these in an exception lets
    `cmd_build` / `cmd_add` translate to `die()` (single bad package
    aborts the run — the locked policy), while `validate --full`
    converts each one into a per-entry issue so the report covers the
    whole batch rather than stopping at the first miss.

    Previously these were direct `die()` calls and validate caught the
    resulting SystemExit only to immediately re-raise it — a bug PR
    review surfaced."""

SCHEMA_VERSION = 2
# Manifest fields the downloader cross-checks index ↔ file on
# (verifyDownloadAgainstIndex in package_downloader_lib.cpp). Keep this
# in sync with the C++ side — divergence would mean validate --full
# accepts indexes the client would later reject at install time.
MANIFEST_BINDING_FIELDS = ("name", "version", "main", "dependencies", "type")


# ── stdio helpers ────────────────────────────────────────────────────────

def info(msg: str) -> None:
    # `==>` prefix matches add-module.sh / catalog.sh conventions.
    print(f"==> {msg}", file=sys.stderr)


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> "_NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# ── lgx wrappers ─────────────────────────────────────────────────────────

def require_lgx() -> None:
    """Preflight: abort early when `lgx` isn't on PATH so we don't get a
    cryptic FileNotFoundError mid-download."""
    if shutil.which("lgx") is None:
        die(
            "the `lgx` binary is required but not on PATH.\n"
            "       Install with:  nix build github:logos-co/logos-package#lgx\n"
            "       Or skip the install path: this script's `remove` / `list` /\n"
            "       `show` / `validate` (light) subcommands work without lgx."
        )


def _lgx_has_semver() -> bool:
    """True if an `lgx` with the `semver` subcommand is on PATH."""
    if shutil.which("lgx") is None:
        return False
    r = subprocess.run(["lgx", "semver", "compare", "1.0.0", "1.0.0"],
                       capture_output=True)
    return r.returncode == 0


def require_lgx_semver() -> None:
    """Preflight: the `lgx` on PATH must have the `semver` subcommand.

    Catalog ordering is delegated to it (see semver_rank_desc). An older lgx
    predates it — abort loudly rather than silently falling back to sorting by
    release date, which is the bug this replaced and which is invisible in the
    output."""
    if not _lgx_has_semver():
        die(
            "the `lgx` on PATH has no `semver` subcommand (it predates it).\n"
            "       Version ordering is delegated to lgx so the catalog agrees\n"
            "       with the clients; refusing to fall back to a date sort.\n"
            "       Update with:  nix build github:logos-co/logos-package#lgx"
        )


def lgx_run(*args: str) -> bytes:
    """Run `lgx <args>` and return stdout bytes. Raises RuntimeError on
    non-zero exit, with the (decoded) stderr in the message."""
    r = subprocess.run(["lgx", *args], capture_output=True)
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "replace").strip() or "(no stderr)"
        raise RuntimeError(f"lgx {' '.join(args)} failed: {err}")
    return r.stdout


# ── time helpers ─────────────────────────────────────────────────────────

def iso_now() -> str:
    """ISO-8601 UTC second-precision with trailing Z — the exact shape
    build_index.py emits, so a manually-built index reads identically
    when diffed against the GitHub-Actions output."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_from_http_date(http_date: str | None) -> str | None:
    """Convert an HTTP `Last-Modified` header (RFC 7231 / RFC 2822 format)
    to the ISO `Z` shape used in index entries. Returns None when the
    header is absent or unparseable."""
    if not http_date:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(http_date)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    # parsedate_to_datetime may return a naive datetime (assumed UTC) or
    # an aware one — normalise both to aware-UTC before formatting.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── index I/O ────────────────────────────────────────────────────────────

def load_index(path: pathlib.Path) -> dict:
    """Read and minimally type-check an index.json. Used by every
    subcommand that operates on an existing index — load failure is
    fatal, structural defects surface here so subcommands don't have to
    re-validate the top-level shape themselves."""
    if not path.exists():
        die(f"index file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        die(f"failed to read {path}: {exc}")
    if not isinstance(data, dict) or "packages" not in data:
        die(f"{path} doesn't look like an index.json (no top-level `packages`)")
    if not isinstance(data["packages"], list):
        die(f"{path}: `packages` must be a JSON array")
    return data


def save_index(path: pathlib.Path, index: dict) -> None:
    """Write back with the same shape build_index.py uses — 2-space
    indent, sort_keys=False so the natural top-level field order
    (schemaVersion, repositoryName, generatedAt, packages) stays
    readable, trailing newline."""
    # Create the output directory. Publishing icons used to do this as a
    # side effect of its own mkdir, which made `--no-icons` fail on a path
    # the default flow handled — same command, different directory rules.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(index, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def resolve_repo_name(cli_name: str | None) -> str:
    """`repositoryName` precedence: --name > `logos-repo.json` in cwd >
    "unknown". Mirrors what build_index.py reads from the catalog
    repo's logos-repo.json so the generated index header looks the
    same."""
    if cli_name:
        return cli_name
    repo_file = pathlib.Path("logos-repo.json")
    if repo_file.exists():
        try:
            name = json.loads(repo_file.read_text(encoding="utf-8")).get("name", "")
            if isinstance(name, str) and name:
                return name
        except (OSError, json.JSONDecodeError):
            pass
    return "unknown"


# ── URL list parsing ─────────────────────────────────────────────────────

def is_sha256_hex(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def read_url_pairs(
    path: pathlib.Path,
    digests: dict[str, str] | None = None,
) -> list[tuple[str, str | None, list[str]]]:
    """One entry per line:
    `[sha256:<hex>] [logos:<network>:<cid> ...] <url> [<local-path>]`.
    Blank lines and `#` comments are ignored; an inline ` #...` trailing
    comment is stripped too — common shell-style file convention.

    Returns a list of (url, local_path, urls) tuples in file order, with
    `urls` holding the `logos:` sources (if any) then `url`, and
    `local_path = None` for URL-only lines. Backwards-compatible with
    the historical `<url> [<local-path>]` files.

    The optional `sha256:<hex>` token gives the expected digest of the
    file at `url`. When `digests` is supplied it is populated with
    `url -> hex` for every line that carries one; otherwise the token is
    validated and ignored."""
    pairs: list[tuple[str, str | None, list[str]]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        # Strip an inline comment if present, but only when preceded by
        # whitespace — URLs never contain `#` followed by whitespace and
        # this keeps a `#` that's actually part of the URL intact.
        if " #" in raw:
            raw = raw.split(" #", 1)[0]
        elif "\t#" in raw:
            raw = raw.split("\t#", 1)[0]
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        digest: str | None = None
        storage_urls = []
        while line.startswith(("logos:", "sha256:")):
            toks = line.split(None, 1)
            if toks[0].startswith("sha256:"):
                if digest is not None:
                    die(f"{path}: more than one sha256: token before the URL")
                digest = toks[0][len("sha256:"):].lower()
                if not is_sha256_hex(digest):
                    die(f"{path}: {toks[0]} is not sha256:<64 hex digits>")
                if len(toks) < 2:
                    die(f"{path}: no downloadable URL after {toks[0]}")
                line = toks[1]
                continue

            network, _, cid = toks[0][len("logos:"):].partition(":")

            if not network or not cid:
                die(f"{path}: {toks[0]} is not logos:<network>:<cid>")
            if len(toks) < 2:
                die(f"{path}: no downloadable URL after {toks[0]}")

            storage_urls.append(toks[0])
            line = toks[1]
        # `.split(None, 1)` splits on the first run of whitespace,
        # keeping any further whitespace inside the path token intact
        # (rare, but URLs and paths are user-supplied so don't lose it).
        toks = line.split(None, 1)
        url = toks[0]
        local_path = toks[1].strip() if len(toks) > 1 else None
        urls = storage_urls + [url]
        pairs.append((url, local_path, urls))
        if digest is not None and digests is not None:
            digests[url] = digest
    return pairs


def merge_cli_pairs(
    file_pairs: list[tuple[str, str | None, list[str]]],
    cli_with_local: list[list[str]] | None,
) -> list[tuple[str, str | None, list[str]]]:
    """Apply `--with-local URL PATH` overrides to a list of file pairs,
    preserving file order. A CLI pair whose URL is already present
    UPDATES the entry's local path; a CLI pair with a new URL is
    APPENDED at the end. Useful so `--with-local` works both for
    overriding what a file said and for adding pairs from the command
    line alone."""
    if not cli_with_local:
        return list(file_pairs)
    cli_map = {url: path for url, path in cli_with_local}
    seen: set[str] = set()
    out: list[tuple[str, str | None, list[str]]] = []
    for url, p, urls in file_pairs:
        out.append((url, cli_map.get(url, p), urls))
        seen.add(url)
    for url, p in cli_with_local:
        if url not in seen:
            out.append((url, p, [url]))
            seen.add(url)
    return out


def iso_from_mtime(path: pathlib.Path) -> str | None:
    """Format a file's mtime as ISO-8601 UTC `Z`, matching how `iso_now`
    and `iso_from_http_date` shape their output. Used as the `releasedAt`
    source for the local-files mode of build/add — the closest "made-
    available" timestamp we have when the file never went through HTTP.
    Returns None on stat() failure so the caller can fall back to now."""
    try:
        mt = path.stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mt, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── per-URL extraction (shared by build + add) ───────────────────────────

def download(url: str, dest: pathlib.Path) -> str | None:
    """Fetch a URL into `dest`, returning the response's Last-Modified
    header verbatim (or None when the server didn't send one). We don't
    parse it here — caller decides how to convert / fall back.

    Network/HTTP failures are turned into `FetchError` with a one-line
    message; the timeout applies per socket read so a stalled
    connection or unreachable host fails out in bounded time instead
    of hanging forever. Without this guard a transient failure
    surfaced as a raw Python traceback to the operator, which review
    correctly called out as unhelpful from a terminal."""
    info(f"downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "logos-index.py/1"})
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SECONDS) as resp:
            last_modified = resp.headers.get("Last-Modified")
            with dest.open("wb") as f:
                shutil.copyfileobj(resp, f)
    except urllib.error.HTTPError as exc:
        # Server responded with an error status (404, 403, 500, …).
        raise FetchError(f"download failed for {url}: HTTP {exc.code} {exc.reason}") from exc
    except urllib.error.URLError as exc:
        # Connection-level failure: DNS, refused, unreachable, TLS, …
        # `exc.reason` carries the underlying OSError / message.
        raise FetchError(f"download failed for {url}: {exc.reason}") from exc
    except socket.timeout as exc:
        # Stalled mid-transfer — urllib raises socket.timeout for
        # per-read deadlines on Python ≥ 3.10.
        raise FetchError(
            f"download timed out for {url} "
            f"(no data within {DOWNLOAD_TIMEOUT_SECONDS}s)"
        ) from exc
    except OSError as exc:
        # Catch-all for anything urllib lets through (e.g. disk full
        # mid-write). Keep the message single-line for terminal output.
        raise FetchError(f"download failed for {url}: {exc}") from exc
    return last_modified


def emit_icon_sidecar(
    lgx_path: pathlib.Path,
    manifest: dict,
    icons_dir: pathlib.Path | None,
    icons_rel: str = "icons",
) -> dict | None:
    """Extract the package icon and publish it beside the .lgx.

    Returns the index entry's `icon` object, or None when the package
    carries no usable icon — no `icon` field at all (a `core` module, for
    which it is optional), or a non-PNG one.

    Works for legacy packages too, deliberately: a pre-0.4.0 manifest names
    its icon by basename inside the variant, and the glob below matches that
    just as it matches 0.4.0's assets/icon.png. So the whole catalog gets
    pre-install icons, not only migrated modules — and basecamp renders a
    legacy icon inset rather than full-bleed, which is how it already looks
    once installed.

        {"path": "icons/<sha256>.png", "sha256": "...", "size": 12043}

    Why a sidecar at all: the icon lives inside the .lgx, so a client
    that has not installed a package cannot see its icon without
    downloading the whole thing — megabytes to render a 12 KB tile.
    Publishing a standalone copy is what makes pre-install icons
    possible. The two copies are byte-identical; the invariant
    `sha256(sidecar) == sha256(assets/icon.png)` is what lets the whole
    icon set be regenerated from a directory of .lgx files.

    The filename IS the content hash, not <name>@<version>: almost no
    package changes its icon between releases, so version-keyed names
    would republish identical bytes every time. Content-addressing
    dedupes across versions and packages, and makes the sidecar name
    identical to the client's cache key.

    `path` is repo-relative so re-mirroring a whole catalog is a
    base-URL swap, and the hash (carried in the signed index) is what
    makes the bytes trustworthy from any mirror.

    Extraction goes through `lgx extract`, not Python's tarfile, because
    `lgx` is the single implementation of the format. A second reader here
    would be free to drift from the spec, and — more importantly — would
    bypass the path-safety validation, decompression cap and forbidden-entry
    checks that logos-package applies to untrusted archives. This runs once
    per release, so the cost of unpacking a variant to recover one file is
    not worth trading those for."""
    icon_rel = manifest.get("icon", "")
    if not icon_rel or icons_dir is None:
        return None

    # Extraction order (fastest to broadest):
    #   1. `lgx extract --assets-only` when `icon_rel` is under `assets/`
    #      (0.4.0+ packages): extracts only root `assets/` into `<out>/assets/`
    #      without unpacking any platform binaries.
    #   2. `lgx extract -v <variant>` when `manifest.main` names a variant
    #      (legacy pre-0.4.0 icons inside a variant, or older `lgx` binaries
    #      without `--assets-only`): avoids unpacking all 4+ platform binaries.
    #   3. Full `lgx extract` fallback if neither of the above found the icon.
    preferred_variant: str | None = None
    main_map = manifest.get("main")
    if isinstance(main_map, dict):
        variant_names = sorted(k for k in main_map if isinstance(k, str) and k)
        if variant_names:
            preferred_variant = variant_names[0]

    with tempfile.TemporaryDirectory(prefix="logos-icon-") as td:
        out = pathlib.Path(td)
        found: list[pathlib.Path] = []
        if icon_rel.startswith("assets/"):
            try:
                lgx_run("extract", str(lgx_path), "--assets-only", "-o", str(out))
                candidate = out / icon_rel
                if candidate.is_file() and candidate.resolve().is_relative_to(out.resolve()):
                    found = [candidate]
            except RuntimeError:
                found = []

        if not found and preferred_variant is not None:
            try:
                lgx_run("extract", str(lgx_path), "-v", preferred_variant, "-o", str(out))
                found = sorted(out.glob(f"*/{icon_rel}"))
            except RuntimeError:
                found = []

        if not found:
            try:
                lgx_run("extract", str(lgx_path), "-o", str(out))
            except RuntimeError as exc:
                raise FetchError(
                    f"{lgx_path.name}: `lgx extract` failed while recovering "
                    f"icon '{icon_rel}': {exc}"
                ) from exc
            found = sorted(out.glob(f"*/{icon_rel}"))

        if not found:
            raise FetchError(
                f"{lgx_path.name}: manifest icon '{icon_rel}' is not present "
                f"in the extracted package"
            )
        data = found[0].read_bytes()

    # PNG only. Legacy (pre-0.4.0) packages ship whatever the author had, and
    # a few still carry SVG. Serving untrusted SVG from a catalog means a
    # client renders it BEFORE any signature check on the package — an SVG can
    # reference external resources or act as a render bomb, which is why
    # AppStream forbids it for catalog icons too. Those packages simply get no
    # sidecar and fall back to a monogram until they ship a PNG.
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        warn("%s: icon '%s' is not a PNG — no sidecar published "
             "(clients will show a monogram)" % (lgx_path.name, icon_rel))
        return None

    return publish_icon(data, icons_dir, icons_rel)


def publish_icon(data: bytes, icons_dir: pathlib.Path, icons_rel: str) -> dict:
    """Write icon bytes atomically to `icons_dir/<sha256>.png` and return
    the entry's `icon` object. Content-addressed: identical bytes are
    already published."""
    digest = hashlib.sha256(data).hexdigest()
    icons_dir.mkdir(parents=True, exist_ok=True)
    dest = icons_dir / f"{digest}.png"
    if not dest.exists():
        fd, tmp = tempfile.mkstemp(dir=icons_dir, suffix=".png.tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
        except BaseException:
            pathlib.Path(tmp).unlink(missing_ok=True)
            raise
        info(f"published icon {dest.name} ({len(data)} bytes)")

    # Relative to the index, so re-mirroring a catalog is a base-URL swap.
    # `icons_rel` is the subdirectory or "" for the flat layout.
    rel = f"{icons_rel}/{digest}.png" if icons_rel else f"{digest}.png"
    return {
        "path": rel,
        "sha256": digest,
        "size": len(data),
    }


def file_sha256_and_size(path: pathlib.Path) -> tuple[str, int]:
    """Stream-hash a file in 1 MiB chunks so large `.lgx` archives (hundreds
    of MB) don't spike Python heap usage, especially under concurrent builds."""
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def version_entry_from_lgx(
    url: str,
    lgx_path: pathlib.Path,
    released_at: str | None,
    icons_dir: pathlib.Path | None = None,
    icons_rel: str = "icons",
) -> tuple[str, dict]:
    """Turn a .lgx file into (package_name, version_entry).

    `released_at` is an ISO-8601 UTC `Z` string already (HTTP
    Last-Modified converted upstream, or local file mtime, or None
    when neither is known — caller has already normalised the source
    of "made-available" time). When None, the entry's `releasedAt`
    falls back to `iso_now()`.

    Pipeline:
      1. `lgx verify` — raises FetchError on failure (locked policy:
         build/add abort on any bad package; validate --full reports
         it as an issue and moves on).
      2. `lgx manifest --json` for the full manifest (matches what
         build_index.py records).
      3. `lgx signature` for the raw manifest.sig (empty = unsigned).
      4. sha256 + size from the file bytes.

    The entry shape is byte-compatible with what build_index.py emits,
    so a diff against the GitHub-Actions index for the same packages
    differs only in `releasedAt` (Last-Modified / mtime vs the GH
    release time) and the top-level `generatedAt`.

    Every failure path raises FetchError rather than calling die() so
    the validate --full loop can convert per-entry failures into report
    issues without aborting the batch (PR review fix)."""
    info(f"verifying {lgx_path.name}")
    try:
        lgx_run("verify", str(lgx_path))
    except RuntimeError as exc:
        raise FetchError(f"package failed `lgx verify` ({url}): {exc}") from exc

    try:
        raw_manifest = lgx_run("manifest", str(lgx_path), "--json")
    except RuntimeError as exc:
        raise FetchError(f"{url}: `lgx manifest --json` failed: {exc}") from exc
    try:
        manifest = json.loads(raw_manifest)
    except json.JSONDecodeError as exc:
        raise FetchError(f"{url}: package's manifest.json is unparseable: {exc}") from exc

    try:
        raw_sig = lgx_run("signature", str(lgx_path))
    except RuntimeError as exc:
        raise FetchError(f"{url}: `lgx signature` failed: {exc}") from exc
    signature: dict | None = None
    if raw_sig.strip():
        try:
            signature = json.loads(raw_sig)
        except json.JSONDecodeError as exc:
            raise FetchError(f"{url}: package's manifest.sig is unparseable: {exc}") from exc

    sha256, size = file_sha256_and_size(lgx_path)

    name = manifest.get("name", "")
    version = manifest.get("version", "")
    if not name or not version:
        raise FetchError(f"{url}: manifest is missing `name` or `version`")
    root_hash = manifest.get("hashes", {}).get("root", "")
    if not root_hash:
        raise FetchError(f"{url}: manifest has no `hashes.root`")

    entry: dict = {
        "releasedAt": released_at or iso_now(),
        # `publisherRef` is informational (the client ignores it). In
        # the GH flow it's the release tag; for a self-hosted catalog
        # there isn't one, so we synthesise the same shape.
        "publisherRef": f"{name}-v{version}",
        "url": url,
        "size": size,
        "sha256": sha256,
        "rootHash": root_hash,
        "manifest": manifest,
    }
    if signature is not None:
        entry["signature"] = signature

    icon = emit_icon_sidecar(lgx_path, manifest, icons_dir, icons_rel)
    if icon is not None:
        entry["icon"] = icon

    return name, entry


FETCH_MODES = ("missing", "all", "none")


def resolve_lgx(
    url: str,
    local_path: str | None,
    fetch_mode: str,
    workdir: pathlib.Path,
) -> tuple[pathlib.Path, str | None]:
    """Decide where the .lgx bytes come from for one (url, local_path)
    input, given the fetch mode. Returns (lgx_path, released_at_iso).

    The truth table the plan locked in:

      fetch_mode | local_path | action
      ---------- | ---------- | ---------------------------------------
      missing    | yes        | use local; releasedAt = file mtime
      missing    | no         | download
      all        | yes        | download (local ignored — info note)
      all        | no         | download
      none       | yes        | use local; releasedAt = file mtime
      none       | no         | raise FetchError (no network allowed)

    All errors raise FetchError so build/add can die() per the locked
    "single bad input aborts" policy and validate --full can collect
    issues per the batch-reporting contract."""
    if fetch_mode not in FETCH_MODES:
        raise FetchError(f"internal: unknown fetch mode {fetch_mode!r}")

    use_local = local_path is not None and fetch_mode != "all"
    if local_path is not None and fetch_mode == "all":
        # Surface the choice so a user mixing pairs + `--fetch all`
        # doesn't quietly wonder why their on-disk files weren't used.
        info(f"--fetch all: ignoring local path for {url}")

    if use_local:
        # mypy/runtime: use_local implies local_path is not None.
        assert local_path is not None
        p = pathlib.Path(local_path)
        if not p.exists():
            raise FetchError(
                f"local path not found for {url}: {local_path}"
            )
        if not p.is_file():
            raise FetchError(
                f"local path for {url} is not a regular file: {local_path}"
            )
        return p, iso_from_mtime(p)

    if fetch_mode == "none":
        raise FetchError(
            f"--fetch none: no local path supplied for {url} "
            f"(pair it via `<url> <path>` in the input file or "
            f"`--with-local {url} <path>` on the command line)"
        )

    # Disambiguate filenames with mkstemp so concurrent downloads never
    # collide in workdir, while keeping the package stem readable in logs.
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", url.rsplit("/", 1)[-1].removesuffix(".lgx"))[:80]
    fd, tmp_name = tempfile.mkstemp(dir=workdir, prefix=f"{stem}-", suffix=".lgx")
    os.close(fd)
    lgx_path = pathlib.Path(tmp_name)
    try:
        last_modified = download(url, lgx_path)
    except BaseException:
        lgx_path.unlink(missing_ok=True)
        raise
    return lgx_path, iso_from_http_date(last_modified)


def fetch_entry(
    url: str,
    local_path: str | None,
    fetch_mode: str,
    workdir: pathlib.Path,
    icons_dir: pathlib.Path | None = None,
    icons_rel: str = "icons",
) -> tuple[str, dict]:
    """Resolve the .lgx (download or take from disk) and convert it to
    a (name, version_entry) tuple. The fetch decision lives in
    `resolve_lgx`; this wrapper exists so the build/add/validate loops
    can keep their per-URL shape and the downstream
    `version_entry_from_lgx` stays one code path regardless of where
    the bytes came from.

    Downloaded temporary `.lgx` files are unlinked immediately after
    processing so peak disk usage stays bounded to active workers rather
    than the entire catalog."""
    lgx_path, released_at = resolve_lgx(url, local_path, fetch_mode, workdir)
    try:
        return version_entry_from_lgx(url, lgx_path, released_at, icons_dir, icons_rel)
    finally:
        if lgx_path.parent == workdir:
            lgx_path.unlink(missing_ok=True)


# ── index mutation helpers ───────────────────────────────────────────────

def find_package(index: dict, name: str) -> dict | None:
    """Linear scan by name. Catalogs are small (tens of entries); a hash
    index isn't worth the complexity."""
    for pkg in index["packages"]:
        if pkg.get("name") == name:
            return pkg
    return None


def merge_version(index: dict, name: str, entry: dict) -> bool:
    """Insert `entry` under the package called `name`, creating the
    package entry if it didn't exist. Dedupe on (version, rootHash) —
    an incoming exact duplicate is skipped (returns False). Caller
    re-sorts.

    Returns True when the index was modified."""
    incoming_v = entry["manifest"]["version"]
    incoming_h = entry["rootHash"]

    pkg = find_package(index, name)
    if pkg is None:
        index["packages"].append({"name": name, "versions": [entry]})
        return True

    for v in pkg["versions"]:
        if v.get("manifest", {}).get("version") == incoming_v \
                and v.get("rootHash") == incoming_h:
            info(f"skipping {name} v{incoming_v} — already present "
                 f"(rootHash matches)")
            return False
    pkg["versions"].append(entry)
    return True


def entry_version(entry: dict) -> str:
    """The version string of an index entry. `manifest` is legally null in
    catalogs produced by early action runs, hence the `or {}`."""
    manifest = entry.get("manifest") or {}
    return manifest.get("version") or ""


def semver_rank_desc(versions: list[str]) -> dict[str, int]:
    """Map each version to its rank, 0 = newest, by SemVer 2.0.0 precedence.

    Shells out to `lgx semver` rather than reimplementing semver here. `lgx`
    owns the single implementation that the C++ clients (lgpm, lgpd, the
    package-manager UI) also use, so the catalog cannot disagree with them
    about which version is newest — which is exactly how the ordering drifted
    before. It costs nothing: this script is stdlib-only but already requires
    `lgx` on PATH for the only two subcommands that sort (`build` / `add`).

    Entries with no version string rank last.
    """
    real = [v for v in versions if v]
    ordered: list[str] = []
    if real:
        out = lgx_run("semver", "sort", "--desc", *real).decode("utf-8", "replace")
        ordered = [line.strip() for line in out.splitlines() if line.strip()]
        if sorted(ordered) != sorted(real):
            raise RuntimeError(
                "lgx semver sort returned an unexpected set of versions "
                f"(asked for {sorted(real)}, got {sorted(ordered)})"
            )

    rank = {v: i for i, v in enumerate(ordered)}
    for v in versions:
        if not v:
            rank[v] = len(ordered)
    return rank


def sort_versions(index: dict) -> None:
    """Order each package's `versions` newest-first by SemVer precedence,
    tie-breaking on `releasedAt`.

    This used to sort on `releasedAt` alone. A release timestamp is not the
    same thing as a version, and every client — the downloader's resolver, the
    package-manager UI's row builder, `index.py list` — treats `versions[0]` as
    "latest". Publishing `1.2.1` (a backport) after `2.0.0` put the *lower*
    version at `versions[0]`; so did publishing `2.0.0-alpha` after `2.0.0`,
    since the pre-release ranks below its own release but carried the newer
    timestamp. A forced republish had the same effect (it refreshes the asset's
    Last-Modified, which is what `releasedAt` actually records). Note it is only
    a divergence when semver and the timestamp disagree: `2.0.0-alpha` published
    after `1.9.0` lands first under *both* orderings, because `2.0.0-alpha`
    genuinely outranks `1.9.0`.

    `releasedAt` still breaks ties *within* one version, e.g. the same version
    republished with a different rootHash.
    """
    for pkg in index["packages"]:
        entries = pkg["versions"]
        if len(entries) < 2:
            continue
        # Pre-sort by date; the rank sort below is stable, so this survives as
        # the tiebreak between entries sharing a version.
        entries.sort(key=lambda v: v.get("releasedAt", ""), reverse=True)
        rank = semver_rank_desc([entry_version(v) for v in entries])
        entries.sort(key=lambda v: rank[entry_version(v)])


def bump_generated_at(index: dict) -> None:
    index["generatedAt"] = iso_now()


# ── subcommand: build ────────────────────────────────────────────────────

def resolve_icons_dir(args: argparse.Namespace) -> pathlib.Path | None:
    """Where icon sidecars are written, or None to skip publishing them.

    `--icons-dir` accepts an empty string, which writes them BESIDE the
    index rather than in a subdirectory. That is what the GitHub-release
    flow needs: `index.json` is uploaded as a release asset, and release
    assets are a flat namespace — there is no `icons/` to put anything in,
    and a slash is not valid in an asset name.

    A self-hosted catalog on a plain web server can serve a real directory,
    which gets you listing and orphan cleanup for free, so the default
    stays `icons/`. The layout is a property of the transport, not of the
    format: `icon.path` is stored per-entry and resolved relative to the
    index URL, so a client never needs to know which form a repo chose."""
    if getattr(args, "no_icons", False):
        return None
    # `build` writes to --output; `add` mutates a positional `index` in
    # place. Icons must land beside whichever one this invocation targets,
    # or the index's relative `icon.path` will not resolve.
    target = getattr(args, "index", None) or getattr(args, "output", "index.json")
    out = pathlib.Path(target)
    base = out.parent if str(out.parent) != "" else pathlib.Path(".")
    sub = getattr(args, "icons_dir", "icons")
    return base / sub if sub else base


class ReuseCache:
    """Version entries of a previously built index, keyed by (url, sha256).

    An entry is reused only when the current input line carries the same
    url and `sha256:` digest, i.e. the exact bytes it was built from.
    INDEX itself is trusted: a reused entry's manifest and signature are
    copied from it, not re-derived from the package."""

    def __init__(self, source: str, workdir: pathlib.Path) -> None:
        self.source = source
        self.entries: dict[tuple[str, str], dict] = {}
        self.has_icons = False
        try:
            if source.startswith("https://"):
                local = workdir / "reuse-index.json"
                download(source, local)
            else:
                local = pathlib.Path(source)
            doc = json.loads(local.read_text(encoding="utf-8"))
        except (FetchError, OSError, ValueError) as exc:
            warn(f"--reuse {source}: {exc}; rebuilding every package")
            return
        if not isinstance(doc, dict) or doc.get("schemaVersion") != SCHEMA_VERSION:
            got = doc.get("schemaVersion") if isinstance(doc, dict) else None
            warn(f"--reuse {source}: schemaVersion {got!r} != {SCHEMA_VERSION}; "
                 f"rebuilding every package")
            return
        packages = doc.get("packages")
        for pkg in packages if isinstance(packages, list) else []:
            if not isinstance(pkg, dict) or not isinstance(pkg.get("versions"), list):
                continue
            for v in pkg["versions"]:
                if self._usable(pkg.get("name"), v):
                    self.entries[(v["url"], v["sha256"])] = v
        # Built without --no-icons, so a missing `icon` may mean a non-PNG one.
        self.has_icons = any("icon" in v for v in self.entries.values())

    @staticmethod
    def _usable(pkg_name: object, v: object) -> bool:
        if not isinstance(v, dict):
            return False
        manifest = v.get("manifest")
        return (isinstance(v.get("url"), str) and is_sha256_hex(v.get("sha256"))
                and isinstance(v.get("rootHash"), str) and v["rootHash"] != ""
                and isinstance(manifest, dict)
                and manifest.get("name") == pkg_name and isinstance(pkg_name, str)
                and isinstance(manifest.get("version"), str) and manifest["version"] != "")

    def _icon_bytes(self, rel: str, workdir: pathlib.Path) -> bytes:
        if self.source.startswith("https://"):
            fd, name = tempfile.mkstemp(dir=workdir, suffix=".png")
            os.close(fd)
            tmp = pathlib.Path(name)
            try:
                download(urllib.parse.urljoin(self.source, rel), tmp)
                return tmp.read_bytes()
            finally:
                tmp.unlink(missing_ok=True)
        return (pathlib.Path(self.source).parent / rel).read_bytes()

    @staticmethod
    def _safe_rel(rel: object) -> bool:
        if not isinstance(rel, str) or not rel or "\\" in rel or ":" in rel:
            return False
        parts = rel.split("/")
        return parts[0] != "" and ".." not in parts

    def lookup(
        self,
        url: str,
        digest: str | None,
        workdir: pathlib.Path,
        icons_dir: pathlib.Path | None,
        icons_rel: str,
    ) -> tuple[str, dict] | None:
        """Return (name, entry) for a cache hit, or None to build it."""
        if digest is None:
            return None
        cached = self.entries.get((url, digest))
        if cached is None:
            return None
        entry = json.loads(json.dumps(cached))
        manifest = entry["manifest"]
        icon = entry.get("icon")
        manifest_icon = manifest.get("icon")

        if icons_dir is None:
            entry.pop("icon", None)
        elif icon is None and manifest_icon:
            # A full build publishes no icon only for a non-PNG one.
            if not self.has_icons or str(manifest_icon).lower().endswith(".png"):
                return None
        elif icon is not None:
            if not isinstance(icon, dict) or not self._safe_rel(icon.get("path")) \
                    or not is_sha256_hex(icon.get("sha256")):
                return None
            dest = icons_dir / f"{icon['sha256']}.png"
            try:
                data = dest.read_bytes() if dest.exists() else \
                    self._icon_bytes(icon["path"], workdir)
            except (FetchError, OSError) as exc:
                info(f"cache miss for {url}: icon unavailable ({exc})")
                return None
            if hashlib.sha256(data).hexdigest() != icon["sha256"]:
                info(f"cache miss for {url}: icon sha256 mismatch")
                return None
            entry["icon"] = publish_icon(data, icons_dir, icons_rel)
        info(f"reusing {url}")
        return manifest["name"], entry


def cmd_build(args: argparse.Namespace) -> int:
    require_lgx()
    require_lgx_semver()
    urls_file = pathlib.Path(args.urls_file)
    if not urls_file.exists():
        die(f"urls file not found: {urls_file}")
    if args.reuse and args.reuse.startswith("http://"):
        die("--reuse: plain http:// is not accepted; use https:// or a local path")
    if args.reuse and args.reuse.startswith("https://") and args.fetch == "none":
        die("--reuse with a URL needs network access, which --fetch none forbids")
    digests: dict[str, str] = {}
    pairs = merge_cli_pairs(read_url_pairs(urls_file, digests), args.with_local)
    if not pairs and not args.allow_empty:
        die(f"{urls_file}: no URLs found (blank lines and `#` comments are ignored; "
            "pass --allow-empty for a catalog with nothing published yet)")

    index: dict = {
        "schemaVersion": SCHEMA_VERSION,
        "repositoryName": resolve_repo_name(args.name),
        "generatedAt": iso_now(),
        "packages": [],
    }

    icons_dir = resolve_icons_dir(args)
    with tempfile.TemporaryDirectory(prefix="logos-index-") as tmpdir:
        workdir = pathlib.Path(tmpdir)
        cache = ReuseCache(args.reuse, workdir) \
            if args.reuse and args.fetch != "all" else None

        def fetch(pair: tuple[str, str | None, list[str]]) -> tuple[str, dict, bool]:
            url, local_path, _ = pair
            if cache is not None and local_path is None:
                hit = cache.lookup(url, digests.get(url), workdir,
                                   icons_dir, args.icons_dir)
                if hit is not None:
                    return (*hit, True)
            name, entry = fetch_entry(url, local_path, args.fetch, workdir,
                                      icons_dir, args.icons_dir)
            expected = digests.get(url)
            if expected is not None and entry["sha256"] != expected:
                raise FetchError(f"{url}: sha256 {entry['sha256']} does not match "
                                 f"the declared sha256:{expected}")
            return name, entry, False

        reused = 0
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = pool.map(fetch, pairs)
            try:
                for (_, _, urls), (name, entry, hit) in zip(pairs, results):
                    reused += hit
                    entry["urls"] = urls
                    merge_version(index, name, entry)
            except BaseException as exc:
                pool.shutdown(wait=True, cancel_futures=True)
                if isinstance(exc, FetchError):
                    # Single-package failure aborts the build (locked
                    # policy: a bad input is not silently dropped).
                    die(str(exc))
                raise

        if cache is not None:
            info(f"reused {reused} of {len(pairs)} package(s) from {args.reuse}")

    sort_versions(index)
    out = pathlib.Path(args.output)
    save_index(out, index)
    info(f"wrote {out} — {len(index['packages'])} package(s)")
    return 0


# ── subcommand: add ──────────────────────────────────────────────────────

def cmd_add(args: argparse.Namespace) -> int:
    require_lgx()
    require_lgx_semver()
    index_path = pathlib.Path(args.index)
    index = load_index(index_path)

    # Build the (url, local_path) input list in precedence order:
    # positional URLs first (URL-only, no pair), then any --from-file
    # entries (which may be paired). Then --with-local CLI overrides
    # apply on top (updating known URLs or appending new ones).
    pairs: list[tuple[str, str | None, list[str]]] = [(u, None, [u]) for u in (args.url or [])]
    if args.from_file:
        pairs.extend(read_url_pairs(pathlib.Path(args.from_file)))
    pairs = merge_cli_pairs(pairs, args.with_local)
    if not pairs:
        die("add: need at least one URL "
            "(positional, --from-file, or --with-local)")

    added = 0
    icons_dir = resolve_icons_dir(args)
    with tempfile.TemporaryDirectory(prefix="logos-index-") as tmpdir:
        workdir = pathlib.Path(tmpdir)
        for url, local_path, urls in pairs:
            try:
                name, entry = fetch_entry(url, local_path, args.fetch, workdir,
                                          icons_dir, args.icons_dir)
            except FetchError as exc:
                # Same single-package-aborts policy as `build`.
                die(str(exc))

            entry["urls"] = urls

            if merge_version(index, name, entry):
                added += 1

    sort_versions(index)
    bump_generated_at(index)
    save_index(index_path, index)
    info(f"updated {index_path} — added {added} version(s) "
         f"({len(pairs) - added} skipped)")
    return 0


# ── subcommand: remove ───────────────────────────────────────────────────

def cmd_remove(args: argparse.Namespace) -> int:
    index_path = pathlib.Path(args.index)
    index = load_index(index_path)

    pkg = find_package(index, args.package)
    if pkg is None:
        die(f"package not found in index: {args.package}")

    if args.version is None:
        # Drop the whole package entry.
        n = len(pkg["versions"])
        index["packages"] = [
            p for p in index["packages"] if p.get("name") != args.package
        ]
        info(f"removed package `{args.package}` ({n} version(s))")
    else:
        # Drop every entry matching the version string (multiple are
        # technically possible if different rootHashes share a version
        # string — rare, but the index allows it; remove them all so the
        # command's contract is "this version is gone").
        before = len(pkg["versions"])
        pkg["versions"] = [
            v for v in pkg["versions"]
            if v.get("manifest", {}).get("version") != args.version
        ]
        removed = before - len(pkg["versions"])
        if removed == 0:
            die(f"version not found: {args.package} v{args.version}")
        # Empty package entry is useless to clients; drop it.
        if not pkg["versions"]:
            index["packages"] = [
                p for p in index["packages"] if p.get("name") != args.package
            ]
            info(f"removed `{args.package}` v{args.version} "
                 f"(was the last version — package dropped)")
        else:
            info(f"removed `{args.package}` v{args.version} "
                 f"({removed} entry(ies))")

    bump_generated_at(index)
    save_index(index_path, index)
    return 0


# ── subcommand: list ─────────────────────────────────────────────────────

def cmd_list(args: argparse.Namespace) -> int:
    index = load_index(pathlib.Path(args.index))
    print(f"repositoryName: {index.get('repositoryName', '?')}")
    print(f"schemaVersion:  {index.get('schemaVersion', '?')}")
    print(f"generatedAt:    {index.get('generatedAt', '?')}")
    print(f"packages:       {len(index['packages'])}")
    if not index["packages"]:
        return 0
    print()
    # Column-align: name | versions | latest
    name_w = max(len(p.get("name", "")) for p in index["packages"])
    name_w = max(name_w, len("name"))
    print(f"{'name':<{name_w}}  versions  latest")
    print(f"{'-' * name_w}  --------  ------")
    for pkg in index["packages"]:
        name = pkg.get("name", "?")
        versions = pkg.get("versions", [])
        latest = versions[0].get("manifest", {}).get("version", "?") if versions else "(none)"
        print(f"{name:<{name_w}}  {len(versions):>8}  {latest}")
    return 0


# ── subcommand: show ─────────────────────────────────────────────────────

def cmd_show(args: argparse.Namespace) -> int:
    index = load_index(pathlib.Path(args.index))
    pkg = find_package(index, args.package)
    if pkg is None:
        die(f"package not found in index: {args.package}")

    print(f"package: {pkg.get('name')}")
    print(f"versions ({len(pkg.get('versions', []))}):")
    for v in pkg.get("versions", []):
        version = v.get("manifest", {}).get("version", "?")
        released = v.get("releasedAt", "?")
        root_hash = v.get("rootHash", "")
        short_hash = root_hash[:12] + "…" if len(root_hash) > 12 else root_hash
        sig = v.get("signature") or {}
        signer = sig.get("did", "") if isinstance(sig, dict) else ""
        signed_marker = signer if signer else "(unsigned)"
        url = v.get("url", "")
        print(f"  v{version}")
        print(f"    releasedAt: {released}")
        print(f"    rootHash:   {short_hash}")
        print(f"    signed:     {signed_marker}")
        print(f"    url:        {url}")
    return 0


# ── subcommand: validate ─────────────────────────────────────────────────

def check_version_order(ctx: str, name: str, versions: list) -> list[str]:
    """`versions` must be newest-first by SemVer precedence, since every client
    reads `versions[0]` as "latest".

    This used to assert descending `releasedAt`. That check now has to go, and
    not just because the sort changed: it would actively *reject* a correctly
    ordered catalog, because a higher version legitimately carries an older
    timestamp (a backport, or a forced republish refreshing Last-Modified).

    Deciding the order needs semver, and semver lives in `lgx`. Light validate
    is documented as working without `lgx`, so when `lgx` is missing — or is too
    old to have the `semver` subcommand — we report the ordering as unchecked
    rather than crashing or quietly passing it.
    """
    if not _lgx_has_semver():
        warn(f"{ctx} ({name}): version ordering not checked — "
             "`lgx` is missing or has no `semver` subcommand")
        return []

    actual = [entry_version(v) for v in versions if isinstance(v, dict)]
    if len(actual) < 2:
        return []

    try:
        rank = semver_rank_desc(actual)
    except RuntimeError as e:
        warn(f"{ctx} ({name}): version ordering not checked — {e}")
        return []
    for i in range(len(actual) - 1):
        if rank[actual[i]] > rank[actual[i + 1]]:
            return [
                f"{ctx} ({name}): out of order — versions must be sorted newest-first "
                f"by semver precedence, but {actual[i]!r} precedes {actual[i + 1]!r}"
            ]
    return []


def _validate_light(index_path: pathlib.Path, index: dict) -> list[str]:
    """Structural + internal consistency. No network; uses `lgx` only to check
    version ordering, and says so when it can't (see check_version_order).

    Returns a list of human-readable problems (empty = clean)."""
    issues: list[str] = []
    # Header
    if index.get("schemaVersion") != SCHEMA_VERSION:
        issues.append(
            f"schemaVersion: expected {SCHEMA_VERSION}, "
            f"got {index.get('schemaVersion')!r}"
        )
    if not isinstance(index.get("repositoryName"), str) or not index["repositoryName"]:
        issues.append("repositoryName: missing or not a non-empty string")
    if not isinstance(index.get("generatedAt"), str):
        issues.append("generatedAt: missing or not a string")

    # Packages
    pkg_names_seen: set[str] = set()
    for pi, pkg in enumerate(index["packages"]):
        ctx = f"packages[{pi}]"
        if not isinstance(pkg, dict):
            issues.append(f"{ctx}: not an object")
            continue
        name = pkg.get("name")
        if not isinstance(name, str) or not name:
            issues.append(f"{ctx}: `name` missing or not a non-empty string")
            continue
        if name in pkg_names_seen:
            issues.append(f"{ctx}: duplicate package name {name!r}")
        pkg_names_seen.add(name)

        versions = pkg.get("versions")
        if not isinstance(versions, list) or not versions:
            issues.append(f"{ctx} ({name}): `versions` must be a non-empty array")
            continue

        seen_keys: set[tuple[str, str]] = set()
        # Ordering is checked once per package, after the per-entry walk — it is
        # a property of the sequence, not of any single entry, and it needs
        # `lgx semver` (see check_version_order).
        issues.extend(check_version_order(ctx, name, versions))
        for vi, v in enumerate(versions):
            vctx = f"{ctx}.versions[{vi}] ({name})"
            if not isinstance(v, dict):
                issues.append(f"{vctx}: not an object")
                continue
            # Required fields the downloader (and findBest) lean on.
            for required in ("releasedAt", "url", "rootHash", "manifest"):
                if required not in v:
                    issues.append(f"{vctx}: missing `{required}`")
            manifest = v.get("manifest")
            if not isinstance(manifest, dict):
                issues.append(f"{vctx}: `manifest` must be an object")
                continue
            for required in MANIFEST_BINDING_FIELDS:
                if required not in manifest:
                    issues.append(f"{vctx}: manifest missing `{required}`")
            mname = manifest.get("name")
            if mname is not None and mname != name:
                issues.append(
                    f"{vctx}: manifest.name {mname!r} != package name {name!r}"
                )
            # Dedup key
            key = (manifest.get("version", ""), v.get("rootHash", ""))
            if key in seen_keys:
                issues.append(
                    f"{vctx}: duplicate (version, rootHash)={key!r} within package"
                )
            seen_keys.add(key)
    return issues


def _validate_entry_against_file(
    pkg_name: str,
    entry: dict,
    local_path: str | None,
    fetch_mode: str,
    workdir: pathlib.Path,
) -> list[str]:
    """Cross-check one index entry against its actual .lgx file. Used by
    `--full` only. Mirrors the bindings the client enforces at install
    time in verifyDownloadAgainstIndex (rootHash + manifest fields +
    signer DID) — running this offline catches the same mismatches the
    download path would, but at index-publish time.

    `local_path` (when not None) skips the download; with `fetch_mode
    none` an unpaired entry surfaces as an issue rather than aborting
    the whole batch."""
    issues: list[str] = []
    url = entry.get("url", "")
    if not url:
        issues.append(f"{pkg_name}: entry has no url; cannot full-validate")
        return issues
    try:
        # Reuse the same fetch+verify+extract pipeline `add`/`build`
        # use. Per-entry FetchError becomes an issue and the caller
        # keeps going — so validate's contract ("report the whole
        # batch") is honoured even when several packages are broken.
        # Previously fetch_entry called die() and this function caught
        # the resulting SystemExit only to re-raise it, defeating the
        # batch contract; PR review caught the bug and the entire
        # error path is now exception-based.
        observed_name, observed = fetch_entry(
            url, local_path, fetch_mode, workdir
        )
    except FetchError as exc:
        issues.append(f"{pkg_name}: {exc}")
        return issues

    # Cross-checks — mirror verifyDownloadAgainstIndex's bindings.
    if observed_name != pkg_name:
        issues.append(
            f"{pkg_name}: file's manifest.name {observed_name!r} doesn't match "
            f"index package name"
        )
    if entry.get("rootHash") != observed.get("rootHash"):
        issues.append(
            f"{pkg_name} v{entry.get('manifest', {}).get('version', '?')}: "
            f"rootHash mismatch (index={entry.get('rootHash')}, "
            f"file={observed.get('rootHash')})"
        )
    idx_manifest = entry.get("manifest", {}) or {}
    obs_manifest = observed.get("manifest", {}) or {}
    for field in MANIFEST_BINDING_FIELDS:
        a = idx_manifest.get(field)
        b = obs_manifest.get(field)
        if a != b:
            issues.append(
                f"{pkg_name} v{idx_manifest.get('version', '?')}: "
                f"manifest.{field} mismatch (index vs file)"
            )
    idx_sig = entry.get("signature") or {}
    obs_sig = observed.get("signature") or {}
    if isinstance(idx_sig, dict) and idx_sig.get("did"):
        if not isinstance(obs_sig, dict) or obs_sig.get("did") != idx_sig.get("did"):
            issues.append(
                f"{pkg_name} v{idx_manifest.get('version', '?')}: "
                f"signature.did mismatch (index={idx_sig.get('did')}, "
                f"file={obs_sig.get('did') if isinstance(obs_sig, dict) else None})"
            )
    if "sha256" in entry and entry["sha256"] != observed.get("sha256"):
        issues.append(
            f"{pkg_name} v{idx_manifest.get('version', '?')}: sha256 mismatch"
        )
    if "size" in entry and entry["size"] != observed.get("size"):
        issues.append(
            f"{pkg_name} v{idx_manifest.get('version', '?')}: size mismatch "
            f"({entry['size']} vs {observed.get('size')})"
        )
    return issues


# ── logos-repo.json validation ───────────────────────────────────────────
#
# The identity card is hand-edited, and `includes[]` made it load-bearing: a
# typo there silently costs a catalog some of its packages rather than failing
# anything. The client is deliberately lenient (a malformed include entry is a
# warning, not a parse failure), which is a safety net for users — not a reason
# for a publisher to ship one. This is the gate that catches it at authoring
# time.

def _valid_range(rng: str) -> bool | None:
    """True/False if `lgx semver valid-range` can judge the range, None when
    there is no lgx on PATH to ask. Degrades rather than dying, the same way
    check_version_order does: a structural check of logos-repo.json is still
    worth running without lgx installed."""
    if not _lgx_has_semver():
        return None
    r = subprocess.run(["lgx", "semver", "valid-range", rng],
                       capture_output=True)
    return r.returncode == 0


def _validate_selector(where: str, sel: object,
                       unchecked_ranges: list[str]) -> list[str]:
    issues: list[str] = []
    if isinstance(sel, str):
        if not sel.strip():
            issues.append(f"{where}: selector is an empty name")
        return issues
    if not isinstance(sel, dict):
        issues.append(f"{where}: selector must be a package name or an object "
                      f"with a 'name', got {type(sel).__name__}")
        return issues
    name = sel.get("name")
    if not isinstance(name, str) or not name.strip():
        issues.append(f"{where}: selector has no non-empty string 'name'")
    for key in ("version", "rootHash"):
        if key in sel and not isinstance(sel[key], str):
            issues.append(f"{where}: '{key}' must be a string")
    rng = sel.get("version")
    if isinstance(rng, str) and rng:
        verdict = _valid_range(rng)
        if verdict is False:
            issues.append(f"{where}: 'version' is not a well-formed range: {rng!r}")
        elif verdict is None:
            unchecked_ranges.append(rng)
    for key in sel:
        if key not in ("name", "version", "rootHash"):
            issues.append(f"{where}: unknown selector field {key!r}")
    return issues


def validate_repo_doc(doc: dict, self_url: str | None = None) -> list[str]:
    """Structural issues in a logos-repo.json. Empty list means OK."""
    issues: list[str] = []

    for key in ("name", "displayName", "indexUrl"):
        value = doc.get(key)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"missing or empty required string field {key!r}")
    for key in ("description", "homepage"):
        if key in doc and not isinstance(doc[key], str):
            issues.append(f"{key!r} must be a string")

    index_url = doc.get("indexUrl")
    if isinstance(index_url, str) and index_url and not index_url.startswith("https://"):
        issues.append(f"'indexUrl' must be an https URL: {index_url!r}")

    signers = doc.get("trustedSigners", [])
    if not isinstance(signers, list):
        issues.append("'trustedSigners' must be an array")
    else:
        for i, signer in enumerate(signers):
            if not isinstance(signer, dict) or not isinstance(signer.get("did"), str):
                issues.append(f"trustedSigners[{i}]: needs a string 'did'")

    # The card POINTS at the includes list; it never carries it. Check the
    # document itself with validate-includes.
    if "includes" in doc:
        issues.append("'includes' is not a field of logos-repo.json — the list "
                      "lives in the document 'includesUrl' points at")
    includes_url = doc.get("includesUrl")
    if includes_url is not None:
        if not isinstance(includes_url, str) or not includes_url.strip():
            issues.append("'includesUrl' must be a non-empty string")
        else:
            if not includes_url.startswith("https://"):
                issues.append("'includesUrl' must be an https URL: "
                              f"{includes_url!r}")
            if includes_url == index_url:
                issues.append("'includesUrl' is this catalog's own indexUrl")
            if self_url and includes_url == self_url:
                issues.append("'includesUrl' points at this logos-repo.json")
    return issues


def validate_includes_doc(doc: dict, self_url: str | None = None,
                          index_url: str | None = None) -> list[str]:
    """Structural issues in an includes document. Empty list means OK.

    `self_url` is the owning catalog's logos-repo.json URL and `index_url` its
    indexUrl, when the caller knows them — both catch an include that names the
    catalog it belongs to, which resolves to nothing and reads afterwards like
    an unreachable catalog."""
    issues: list[str] = []

    includes = doc.get("includes")
    if not isinstance(includes, list):
        return ["missing or non-array 'includes'"]

    unchecked_ranges: list[str] = []
    seen: dict[str, int] = {}
    for i, inc in enumerate(includes):
        where = f"includes[{i}]"
        if not isinstance(inc, dict):
            issues.append(f"{where}: must be an object")
            continue
        repo = inc.get("repo")
        if not isinstance(repo, str) or not repo.strip():
            issues.append(f"{where}: needs a non-empty string 'repo'")
        else:
            if not repo.startswith("https://"):
                issues.append(f"{where}: 'repo' must be an https URL: {repo!r}")
            # Pointing at an index instead of an identity card resolves to
            # nothing, and looks like an unreachable catalog when it does.
            if index_url and repo == index_url:
                issues.append(f"{where}: 'repo' is this catalog's own indexUrl — "
                              "it must name the other catalog's logos-repo.json")
            if self_url and repo == self_url:
                issues.append(f"{where}: 'repo' is this catalog itself")
            if repo in seen:
                issues.append(f"{where}: duplicate of includes[{seen[repo]}] "
                              f"({repo})")
            else:
                seen[repo] = i
        for key in inc:
            if key not in ("repo", "packages"):
                issues.append(f"{where}: unknown field {key!r}")
        if "packages" not in inc:
            continue  # no filter: the whole catalog
        packages = inc["packages"]
        if not isinstance(packages, list):
            issues.append(f"{where}: 'packages' must be an array")
            continue
        if not packages:
            issues.append(f"{where}: 'packages' is empty — the include selects "
                          "nothing. Drop it, or omit 'packages' to take the "
                          "whole catalog.")
            continue
        for j, sel in enumerate(packages):
            issues.extend(_validate_selector(f"{where}.packages[{j}]", sel,
                                             unchecked_ranges))

    if unchecked_ranges:
        warn(f"{len(unchecked_ranges)} version range(s) left unchecked: `lgx` is "
             "missing or has no `semver` subcommand")
    return issues


def _load_json_object(path: pathlib.Path, what: str) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        die(f"no such file: {path}")
    except json.JSONDecodeError as exc:
        die(f"{path}: not valid JSON: {exc}")
    if isinstance(doc, list):
        # Worth naming: the includes list used to sit inline, so a bare array
        # is exactly what a hand-written document ends up being when the
        # wrapper is forgotten.
        die(f"{path}: {what} must be a JSON object, not a bare array "
            f'(wrap it: {{"schemaVersion": 1, "includes": [ ... ]}})')
    if not isinstance(doc, dict):
        die(f"{path}: {what} must be a JSON object")
    return doc


def _report(path: pathlib.Path, issues: list[str], ok_line: str,
            what: str) -> int:
    if not issues:
        print(f"{path}: {ok_line}")
        return 0
    for problem in issues:
        print(f"{path}: {problem}")
    print(f"\n{len(issues)} issue(s) — {what} failed validation", file=sys.stderr)
    return 1


def cmd_validate_repo(args: argparse.Namespace) -> int:
    path = pathlib.Path(args.repo_json)
    doc = _load_json_object(path, "logos-repo.json")
    issues = validate_repo_doc(doc, args.self_url)
    has = "includesUrl" in doc
    return _report(path, issues,
                   "OK" + (" (draws from other catalogs)" if has else ""),
                   "logos-repo.json")


def cmd_validate_includes(args: argparse.Namespace) -> int:
    path = pathlib.Path(args.includes_json)
    doc = _load_json_object(path, "the includes document")
    issues = validate_includes_doc(doc, args.self_url, args.index_url)
    n = len(doc.get("includes") or []) if isinstance(doc.get("includes"), list) else 0
    return _report(path, issues, f"OK ({n} include(s))", "includes document")


def cmd_validate(args: argparse.Namespace) -> int:
    index_path = pathlib.Path(args.index)
    index = load_index(index_path)

    issues = _validate_light(index_path, index)

    if args.full:
        require_lgx()
        # Build a lookup `{url: local_path}` from --pairs-file +
        # --with-local. Pairs whose URL doesn't match an entry in the
        # index get a soft warning at the end (stale path the user
        # supplied, or a typo) but don't fail the run — we still want
        # the cross-check to cover the rest of the index.
        pair_pairs: list[tuple[str, str | None, list[str]]] = []
        if args.pairs_file:
            pair_pairs.extend(read_url_pairs(pathlib.Path(args.pairs_file)))
        pair_pairs = merge_cli_pairs(pair_pairs, args.with_local)
        pair_lookup: dict[str, str | None] = {url: path for url, path, _ in pair_pairs}
        index_urls: set[str] = set()

        info("light pass complete; running --full cross-check against URLs…")
        with tempfile.TemporaryDirectory(prefix="logos-index-validate-") as tmpdir:
            workdir = pathlib.Path(tmpdir)
            for pkg in index["packages"]:
                pkg_name = pkg.get("name", "?")
                for entry in pkg.get("versions", []):
                    entry_url = entry.get("url", "")
                    if entry_url:
                        index_urls.add(entry_url)
                    local_path = pair_lookup.get(entry_url)
                    issues.extend(
                        _validate_entry_against_file(
                            pkg_name, entry, local_path, args.fetch, workdir
                        )
                    )

        # Warn about pairs whose URL didn't match any index entry —
        # most often a stale path the user kept around or a typo. Soft
        # warning rather than an issue: the index itself is still fine.
        unused = [u for u in pair_lookup if u not in index_urls]
        for u in unused:
            warn(f"--with-local / --pairs-file URL not in index: {u}")

    if not issues:
        print(f"{index_path}: OK ({len(index['packages'])} package(s)"
              + (", full check)" if args.full else ", light check)"))
        return 0
    for problem in issues:
        print(problem)
    print(f"\n{len(issues)} issue(s) — index failed validation",
          file=sys.stderr)
    return 1


# ── argparse wiring ──────────────────────────────────────────────────────

def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="index.py",
        description="Manage a self-hosted Logos catalog's index.json. "
                    "See module-level docstring for the full subcommand reference.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True, metavar="<command>")

    # ── Shared flags for URL-consuming subcommands ──
    # Defined inline because argparse subparsers don't share groups
    # cleanly (parents= works but obscures per-command help text). The
    # three flags below appear on build/add/validate identically.
    def _add_pair_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--with-local", nargs=2, action="append",
            metavar=("URL", "PATH"),
            help="declare one URL ↔ local-path pair on the command line "
                 "(repeatable). Overrides a same-URL entry from any file "
                 "input, or appends if the URL is new.",
        )
        p.add_argument(
            "--fetch", choices=FETCH_MODES, default="missing",
            help="missing (default): use the paired local file if one was "
                 "supplied, otherwise download. all: download every URL, "
                 "ignoring local paths. none: never download — every URL "
                 "must have a paired local.",
        )

    pb = sub.add_parser("build", help="full rebuild from a URL-list file")
    pb.add_argument("urls_file",
                    help="text file with one entry per line: "
                         "`[sha256:<hex>] [logos:<network>:<cid> ...] <url> [<local-path>]` "
                         "(whitespace-separated). "
                         "Blank lines + `#` comments ignored.")
    pb.add_argument("--icons-dir", default="icons",
                    help="directory (relative to the index) for icon sidecars; "
                         "pass an empty string to write them beside the index, "
                         "which is what GitHub release assets require "
                         "[default: icons]")
    pb.add_argument("--no-icons", action="store_true",
                    help="do not extract or publish icon sidecars")
    pb.add_argument("-o", "--output", default="index.json",
                    help="output path (default: index.json)")
    pb.add_argument("--name", default=None,
                    help="repositoryName for the header (default: read from "
                         "./logos-repo.json, fallback to 'unknown')")
    pb.add_argument("-j", "--jobs", type=_positive_int,
                    default=DEFAULT_BUILD_JOBS,
                    help="packages to download and verify concurrently; "
                         "output is identical for any value "
                         f"[default: {DEFAULT_BUILD_JOBS}]")
    pb.add_argument("--reuse", default=None, metavar="INDEX",
                    help="previous index.json (path or https URL), trusted: "
                         "reuse the entry and icon of every line whose "
                         "`sha256:` digest and url match one of its versions, "
                         "instead of downloading and verifying that package "
                         "again. Ignored with --fetch all")
    pb.add_argument("--allow-empty", action="store_true",
                    help="write an index with no packages when the URL list "
                         "is empty, for a catalog with nothing published yet "
                         "(default: an empty list is an error)")
    _add_pair_flags(pb)
    pb.set_defaults(func=cmd_build)

    pa = sub.add_parser("add", help="merge new .lgx URLs into an existing index")
    pa.add_argument("index", help="index.json path (modified in place)")
    pa.add_argument("--icons-dir", default="icons",
                    help="directory (relative to the index) for icon sidecars; "
                         "pass an empty string to write them beside the index, "
                         "which is what GitHub release assets require "
                         "[default: icons]")
    pa.add_argument("--no-icons", action="store_true",
                    help="do not extract or publish icon sidecars")
    pa.add_argument("url", nargs="*",
                    help=".lgx URL(s) — positional (URL-only; for pairs, use "
                         "--from-file or --with-local)")
    pa.add_argument("--from-file", default=None,
                    help="read additional URLs from this file (lines are "
                         "`[sha256:<hex>] [logos:<network>:<cid> ...] <url> [<local-path>]`)")
    _add_pair_flags(pa)
    pa.set_defaults(func=cmd_add)

    pr = sub.add_parser("remove", help="drop a package, or one of its versions")
    pr.add_argument("index", help="index.json path (modified in place)")
    pr.add_argument("package", help="package name to remove")
    pr.add_argument("version", nargs="?", default=None,
                    help="optional version string; omit to drop the whole package")
    pr.set_defaults(func=cmd_remove)

    pl = sub.add_parser("list", help="header + one line per package")
    pl.add_argument("index", help="index.json path")
    pl.set_defaults(func=cmd_list)

    ps = sub.add_parser("show", help="versions + details for one package")
    ps.add_argument("index", help="index.json path")
    ps.add_argument("package", help="package name")
    ps.set_defaults(func=cmd_show)

    pv = sub.add_parser("validate",
                        help="structural check (light); add --full to also "
                             "download every package and cross-check index↔file")
    pv.add_argument("index", help="index.json path")
    pv.add_argument("--full", action="store_true",
                    help="download (or read local) every package and verify "
                         "the index entry matches the actual .lgx — same "
                         "bindings the client enforces at install time")
    pv.add_argument("--pairs-file", default=None,
                    help="text file pairing index entry URLs with local "
                         "paths (`<url> <local-path>` per line). The URLs "
                         "must match index entry `url` fields exactly.")
    _add_pair_flags(pv)
    pv.set_defaults(func=cmd_validate)

    pr2 = sub.add_parser("validate-repo",
                         help="structural check of a logos-repo.json")
    pr2.add_argument("repo_json", help="logos-repo.json path")
    pr2.add_argument("--self-url", default=None,
                     help="the URL this logos-repo.json is published at")
    pr2.set_defaults(func=cmd_validate_repo)

    pi = sub.add_parser("validate-includes",
                        help="structural check of the document "
                             "`includesUrl` points at")
    pi.add_argument("includes_json", help="includes document path")
    pi.add_argument("--self-url", default=None,
                    help="the owning catalog's logos-repo.json URL, so an "
                         "include naming that catalog itself can be caught")
    pi.add_argument("--index-url", default=None,
                    help="the owning catalog's indexUrl, so an include "
                         "pointing at an index instead of an identity card "
                         "can be caught")
    pi.set_defaults(func=cmd_validate_includes)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
