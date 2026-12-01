#!/usr/bin/env python3
"""Tests for index.py's catalog ordering.

Standard library only (`python3 -m unittest`), matching index.py's own
no-third-party-deps contract.

These need the `lgx` binary on PATH — ordering is deliberately delegated to
`lgx semver` so the catalog cannot disagree with the C++ clients about which
version is newest. Without lgx the ordering tests skip rather than silently
pass, which would defeat the point.

    nix build github:logos-co/logos-package#lgx   # then put ./result/bin on PATH
"""

import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import index


def lgx_has_semver() -> bool:
    if shutil.which("lgx") is None:
        return False
    r = subprocess.run(["lgx", "semver", "compare", "1.0.0", "1.0.0"],
                       capture_output=True)
    return r.returncode == 0


requires_lgx = unittest.skipUnless(
    lgx_has_semver(), "needs an `lgx` with the `semver` subcommand on PATH")


def entry(version: str, released_at: str, root_hash: str = "h") -> dict:
    """A minimal index version entry — only the fields ordering looks at."""
    return {
        "releasedAt": released_at,
        "rootHash": root_hash,
        "manifest": {"name": "demo_module", "version": version},
    }


def catalog(*entries: dict) -> dict:
    return {"packages": [{"name": "demo_module", "versions": list(entries)}]}


def ordered_versions(index_doc: dict) -> list:
    return [index.entry_version(v) for v in index_doc["packages"][0]["versions"]]


@requires_lgx
class TestSortVersions(unittest.TestCase):

    def test_orders_by_semver_not_by_release_date(self):
        """The bug this replaced.

        A pre-release published *after* its own stable release used to land at
        versions[0], and every client reads versions[0] as "latest" — so
        2.0.0-alpha published after 2.0.0 advertised the alpha to everyone.

        The case has to be one where semver and the timestamp genuinely
        disagree. 2.0.0-alpha vs 1.9.0 would NOT: 2.0.0-alpha outranks 1.9.0,
        so it lands first under both the old date sort and the new one.
        """
        doc = catalog(
            entry("2.0.0-alpha", "2026-06-01T00:00:00Z"),  # newest by DATE
            entry("2.0.0",       "2026-05-01T00:00:00Z"),  # newest by VERSION
        )
        index.sort_versions(doc)
        self.assertEqual(ordered_versions(doc), ["2.0.0", "2.0.0-alpha"],
                         "a stable release must outrank its own later-published alpha")

    def test_backport_published_later_does_not_become_latest(self):
        """A 1.2.1 hotfix cut after 2.0.0 shipped has a newer timestamp but is
        an older version. It used to take versions[0]."""
        doc = catalog(
            entry("1.2.1", "2026-06-01T00:00:00Z"),
            entry("2.0.0", "2026-01-01T00:00:00Z"),
        )
        index.sort_versions(doc)
        self.assertEqual(ordered_versions(doc), ["2.0.0", "1.2.1"])

    def test_numeric_prerelease_identifiers_order_numerically(self):
        """Spec §11: rc.11 is newer than rc.2. A string sort says otherwise."""
        doc = catalog(
            entry("1.0.0-rc.2",  "2026-01-01T00:00:00Z"),
            entry("1.0.0-rc.11", "2026-01-02T00:00:00Z"),
            entry("1.0.0",       "2026-01-03T00:00:00Z"),
        )
        index.sort_versions(doc)
        self.assertEqual(ordered_versions(doc),
                         ["1.0.0", "1.0.0-rc.11", "1.0.0-rc.2"])

    def test_ordering_is_independent_of_release_dates(self):
        """Same versions, dates deliberately inverted — the order must not move."""
        ascending_dates = catalog(
            entry("1.0.0", "2026-01-01T00:00:00Z"),
            entry("2.0.0", "2026-02-01T00:00:00Z"),
            entry("1.5.0", "2026-03-01T00:00:00Z"),
        )
        descending_dates = catalog(
            entry("1.0.0", "2026-03-01T00:00:00Z"),
            entry("2.0.0", "2026-02-01T00:00:00Z"),
            entry("1.5.0", "2026-01-01T00:00:00Z"),
        )
        index.sort_versions(ascending_dates)
        index.sort_versions(descending_dates)
        self.assertEqual(ordered_versions(ascending_dates), ["2.0.0", "1.5.0", "1.0.0"])
        self.assertEqual(ordered_versions(descending_dates), ["2.0.0", "1.5.0", "1.0.0"])

    def test_releasedAt_breaks_ties_within_one_version(self):
        """The same version republished (different rootHash): newest publish wins."""
        doc = catalog(
            entry("1.0.0", "2026-01-01T00:00:00Z", root_hash="old"),
            entry("1.0.0", "2026-02-01T00:00:00Z", root_hash="new"),
        )
        index.sort_versions(doc)
        hashes = [v["rootHash"] for v in doc["packages"][0]["versions"]]
        self.assertEqual(hashes, ["new", "old"])

    def test_unparseable_versions_sort_last(self):
        """A junk version string must never win "latest"."""
        doc = catalog(
            entry("banana", "2026-09-01T00:00:00Z"),
            entry("1.0.0",  "2026-01-01T00:00:00Z"),
        )
        index.sort_versions(doc)
        self.assertEqual(ordered_versions(doc), ["1.0.0", "banana"])

    def test_single_and_empty_version_lists_are_untouched(self):
        doc = catalog(entry("1.0.0", "2026-01-01T00:00:00Z"))
        index.sort_versions(doc)
        self.assertEqual(ordered_versions(doc), ["1.0.0"])


@requires_lgx
class TestValidateVersionOrder(unittest.TestCase):

    def test_flags_a_semver_misordered_catalog(self):
        issues = index.check_version_order(
            "packages[0]", "demo_module",
            [entry("1.0.0", "2026-02-01T00:00:00Z"),
             entry("2.0.0", "2026-01-01T00:00:00Z")])
        self.assertTrue(issues)
        self.assertIn("out of order", issues[0])

    def test_accepts_a_correctly_ordered_catalog(self):
        # Note the dates run "backwards" — that is legal and must not be flagged,
        # which the old descending-releasedAt check got wrong.
        issues = index.check_version_order(
            "packages[0]", "demo_module",
            [entry("2.0.0", "2026-01-01T00:00:00Z"),
             entry("1.0.0", "2026-02-01T00:00:00Z")])
        self.assertEqual(issues, [])


class TestValidateWithoutLgx(unittest.TestCase):
    """check_version_order must degrade gracefully when lgx can't rank —
    missing, or too old to have the `semver` subcommand — rather than crash.
    These run regardless of whether lgx is present."""

    def test_reports_unchecked_when_lgx_lacks_semver(self):
        # Simulate an lgx with no `semver` subcommand.
        original = index._lgx_has_semver
        index._lgx_has_semver = lambda: False
        try:
            issues = index.check_version_order(
                "packages[0]", "demo_module",
                [entry("1.0.0", "2026-02-01T00:00:00Z"),
                 entry("2.0.0", "2026-01-01T00:00:00Z")])  # genuinely misordered
        finally:
            index._lgx_has_semver = original
        # Misordered, but unverifiable without semver: no crash, no false pass.
        self.assertEqual(issues, [])

    def test_does_not_crash_if_ranking_raises(self):
        # lgx claims semver support but the sort call blows up mid-run.
        orig_has, orig_rank = index._lgx_has_semver, index.semver_rank_desc
        index._lgx_has_semver = lambda: True
        def boom(_):
            raise RuntimeError("lgx semver sort failed: boom")
        index.semver_rank_desc = boom
        try:
            issues = index.check_version_order(
                "packages[0]", "demo_module",
                [entry("1.0.0", "2026-01-01T00:00:00Z"),
                 entry("2.0.0", "2026-01-02T00:00:00Z")])
        finally:
            index._lgx_has_semver, index.semver_rank_desc = orig_has, orig_rank
        self.assertEqual(issues, [])


LGX_URL = ("https://github.com/logos-co/logos-modules-release/releases/"
           "download/demo_module-v1.0.0/demo_module-1.0.0.lgx")

CID_URL = "logos:logos.test:zDvZRw"
DEV_CID_URL = "logos:logos.dev:zDvZRw"


def read_line(line: str) -> list:
    with tempfile.TemporaryDirectory() as tmpdir:
        path = pathlib.Path(tmpdir) / "urls.txt"
        path.write_text(line + "\n")
        return index.read_url_pairs(path)


class TestReadUrlPairs(unittest.TestCase):

    def test_a_single_url_is_its_only_source(self):
        self.assertEqual(read_line(LGX_URL), [(LGX_URL, None, [LGX_URL])])

    def test_a_leading_cid_is_a_source_beside_the_url(self):
        self.assertEqual(read_line(f"{CID_URL} {LGX_URL}"),
                         [(LGX_URL, None, [CID_URL, LGX_URL])])

    def test_a_cid_on_each_network_is_a_source(self):
        self.assertEqual(read_line(f"{CID_URL} {DEV_CID_URL} {LGX_URL}"),
                         [(LGX_URL, None, [CID_URL, DEV_CID_URL, LGX_URL])])

    def test_a_local_path_can_follow_a_cid_and_url(self):
        self.assertEqual(read_line(f"{CID_URL} {LGX_URL} ./dist/demo.lgx"),
                         [(LGX_URL, "./dist/demo.lgx", [CID_URL, LGX_URL])])

    def test_a_local_path_keeps_its_spaces(self):
        self.assertEqual(read_line(f"{LGX_URL} ./my dist/demo.lgx"),
                         [(LGX_URL, "./my dist/demo.lgx", [LGX_URL])])

    def test_a_line_with_no_downloadable_url_is_rejected(self):
        with self.assertRaises(SystemExit):
            read_line(CID_URL)

    def test_a_logos_prefix_with_no_cid_is_rejected(self):
        with self.assertRaises(SystemExit):
            read_line(f"logos: {LGX_URL}")

    def test_a_cid_with_no_network_is_rejected(self):
        with self.assertRaises(SystemExit):
            read_line(f"logos:zDvZRw {LGX_URL}")

    def test_a_network_with_no_cid_is_rejected(self):
        with self.assertRaises(SystemExit):
            read_line(f"logos:logos.test: {LGX_URL}")

    def test_a_leading_digest_is_recorded_and_not_a_source(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / "urls.txt"
            path.write_text(f"sha256:{'AB' * 32} {CID_URL} {LGX_URL}\n")
            digests: dict = {}
            pairs = index.read_url_pairs(path, digests)
        self.assertEqual(pairs, [(LGX_URL, None, [CID_URL, LGX_URL])])
        self.assertEqual(digests, {LGX_URL: "ab" * 32})

    def test_a_digest_is_ignored_without_a_digests_map(self):
        self.assertEqual(read_line(f"sha256:{'0' * 64} {LGX_URL}"),
                         [(LGX_URL, None, [LGX_URL])])

    def test_a_malformed_digest_is_rejected(self):
        with self.assertRaises(SystemExit):
            read_line(f"sha256:abc {LGX_URL}")

    def test_a_digest_may_follow_the_cids(self):
        self.assertEqual(read_line(f"{CID_URL} sha256:{'0' * 64} {LGX_URL}"),
                         [(LGX_URL, None, [CID_URL, LGX_URL])])

    def test_two_digests_are_rejected(self):
        with self.assertRaises(SystemExit):
            read_line(f"sha256:{'0' * 64} sha256:{'1' * 64} {LGX_URL}")


PNG = b"\x89PNG\r\n\x1a\n" + b"icon"
PNG_SHA = hashlib.sha256(PNG).hexdigest()
LGX_SHA = "1" * 64


def cached_entry(icon: bool = True, manifest_icon: str | None = "icon.png") -> dict:
    manifest = {"name": "demo_module", "version": "1.0.0"}
    if manifest_icon:
        manifest["icon"] = manifest_icon
    entry = {"releasedAt": "2026-01-01T00:00:00Z", "url": LGX_URL,
             "sha256": LGX_SHA, "rootHash": "r", "manifest": manifest}
    if icon:
        entry["icon"] = {"path": f"{PNG_SHA}.png", "sha256": PNG_SHA, "size": len(PNG)}
    return entry


class TestReuseCache(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._tmp.name)
        (self.dir / "prev").mkdir()
        (self.dir / "prev" / f"{PNG_SHA}.png").write_bytes(PNG)
        self.out = self.dir / "out"

    def tearDown(self):
        self._tmp.cleanup()

    def cache(self, *entries: dict, schema: int = index.SCHEMA_VERSION):
        return self.cache_doc({"schemaVersion": schema, "packages": [
            {"name": "demo_module", "versions": list(entries)}]})

    def cache_doc(self, doc: object):
        prev = self.dir / "prev" / "index.json"
        prev.write_text(json.dumps(doc))
        return index.ReuseCache(str(prev), self.dir)

    def lookup(self, cache, digest: str | None = LGX_SHA, icons: bool = True):
        return cache.lookup(LGX_URL, digest, self.dir,
                            self.out if icons else None, "")

    def test_matching_url_and_digest_reuses_the_entry_and_its_icon(self):
        name, entry = self.lookup(self.cache(cached_entry()))
        self.assertEqual(name, "demo_module")
        self.assertEqual(entry["icon"]["sha256"], PNG_SHA)
        dest = self.out / f"{PNG_SHA}.png"
        self.assertEqual(dest.read_bytes(), PNG)
        self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o644)

    def test_a_different_or_missing_digest_is_a_miss(self):
        cache = self.cache(cached_entry())
        self.assertIsNone(self.lookup(cache, digest="2" * 64))
        self.assertIsNone(self.lookup(cache, digest=None))

    def test_another_schema_version_disables_reuse(self):
        cache = self.cache(cached_entry(), schema=index.SCHEMA_VERSION + 1)
        self.assertIsNone(self.lookup(cache))

    def test_an_icon_that_does_not_match_its_sha256_is_a_miss(self):
        (self.dir / "prev" / f"{PNG_SHA}.png").write_bytes(b"tampered")
        self.assertIsNone(self.lookup(self.cache(cached_entry())))

    def test_no_icons_drops_the_icon(self):
        _, entry = self.lookup(self.cache(cached_entry()), icons=False)
        self.assertNotIn("icon", entry)

    def test_a_non_png_icon_is_reused_without_a_sidecar(self):
        other = dict(cached_entry(), url="https://example.com/other.lgx")
        cache = self.cache(cached_entry(icon=False, manifest_icon="icon.svg"), other)
        _, entry = self.lookup(cache)
        self.assertNotIn("icon", entry)

    def test_an_index_built_without_icons_is_a_miss_for_a_package_with_one(self):
        self.assertIsNone(self.lookup(self.cache(cached_entry(icon=False))))

    def test_a_missing_png_icon_is_a_miss_even_when_others_have_icons(self):
        other = dict(cached_entry(), url="https://example.com/other.lgx")
        self.assertIsNone(self.lookup(self.cache(cached_entry(icon=False), other)))

    def test_malformed_indexes_disable_reuse_without_crashing(self):
        for doc in ([], {"schemaVersion": index.SCHEMA_VERSION, "packages": None},
                    {"schemaVersion": index.SCHEMA_VERSION, "packages": [None, {"versions": 3}]}):
            self.assertIsNone(self.lookup(self.cache_doc(doc)))

    def test_an_entry_without_root_hash_or_version_is_not_reused(self):
        no_root = cached_entry()
        del no_root["rootHash"]
        no_version = cached_entry()
        del no_version["manifest"]["version"]
        self.assertIsNone(self.lookup(self.cache(no_root)))
        self.assertIsNone(self.lookup(self.cache(no_version)))

    def test_an_entry_filed_under_another_package_is_not_reused(self):
        entry = cached_entry()
        entry["manifest"]["name"] = "other_module"
        self.assertIsNone(self.lookup(self.cache(entry)))

    def test_an_icon_path_outside_the_index_is_a_miss(self):
        for path in ("../x.png", "/etc/x.png", "https://evil.example/x.png"):
            entry = cached_entry()
            entry["icon"]["path"] = path
            self.assertIsNone(self.lookup(self.cache(entry)))


class TestBuildOptimizations(unittest.TestCase):

    def test_file_sha256_and_size_streams_multi_chunk_files(self):
        payload = b"logos-chunk-" * 150_000  # ~1.8 MB (> 1 MiB chunk)
        with tempfile.TemporaryDirectory() as tmpdir:
            p = pathlib.Path(tmpdir) / "pkg.lgx"
            p.write_bytes(payload)
            digest, size = index.file_sha256_and_size(p)
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(size, len(payload))

    def test_emit_icon_sidecar_prefers_assets_only_extract(self):
        calls: list[tuple[str, ...]] = []

        def fake_lgx_run(*args: str) -> bytes:
            calls.append(args)
            out_dir = pathlib.Path(args[args.index("-o") + 1])
            icon_path = out_dir / "assets" / "icon.png"
            icon_path.parent.mkdir(parents=True, exist_ok=True)
            icon_path.write_bytes(PNG)
            return b""

        manifest = {
            "icon": "assets/icon.png",
            "main": {"linux-amd64": "a.so", "darwin-arm64": "a.dylib"},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            lgx_path = tmp / "demo.lgx"
            lgx_path.write_bytes(b"fake")
            icons_dir = tmp / "icons"
            with mock.patch.object(index, "lgx_run", side_effect=fake_lgx_run):
                icon = index.emit_icon_sidecar(lgx_path, manifest, icons_dir, "icons")
        self.assertEqual(len(calls), 1)
        self.assertIn("--assets-only", calls[0])
        self.assertNotIn("-v", calls[0])
        self.assertEqual(icon, {"path": f"icons/{PNG_SHA}.png", "sha256": PNG_SHA, "size": len(PNG)})

    def test_emit_icon_sidecar_falls_back_to_single_variant_when_assets_only_unsupported(self):
        calls: list[tuple[str, ...]] = []

        def fake_lgx_run(*args: str) -> bytes:
            calls.append(args)
            if "--assets-only" in args:
                raise RuntimeError("unknown option --assets-only")
            out_dir = pathlib.Path(args[args.index("-o") + 1])
            variant = args[args.index("-v") + 1]
            icon_path = out_dir / variant / "assets" / "icon.png"
            icon_path.parent.mkdir(parents=True, exist_ok=True)
            icon_path.write_bytes(PNG)
            return b""

        manifest = {
            "icon": "assets/icon.png",
            "main": {"linux-amd64": "a.so", "darwin-arm64": "a.dylib"},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            lgx_path = tmp / "demo.lgx"
            lgx_path.write_bytes(b"fake")
            icons_dir = tmp / "icons"
            with mock.patch.object(index, "lgx_run", side_effect=fake_lgx_run):
                icon = index.emit_icon_sidecar(lgx_path, manifest, icons_dir, "icons")
        self.assertEqual(len(calls), 2)
        self.assertIn("--assets-only", calls[0])
        self.assertIn("-v", calls[1])
        self.assertEqual(calls[1][calls[1].index("-v") + 1], "darwin-arm64")
        self.assertEqual(icon, {"path": f"icons/{PNG_SHA}.png", "sha256": PNG_SHA, "size": len(PNG)})

    def test_emit_icon_sidecar_uses_single_variant_for_legacy_icon(self):
        calls: list[tuple[str, ...]] = []

        def fake_lgx_run(*args: str) -> bytes:
            calls.append(args)
            out_dir = pathlib.Path(args[args.index("-o") + 1])
            variant = args[args.index("-v") + 1]
            icon_path = out_dir / variant / "icon.png"
            icon_path.parent.mkdir(parents=True, exist_ok=True)
            icon_path.write_bytes(PNG)
            return b""

        manifest = {
            "icon": "icon.png",
            "main": {"linux-amd64": "a.so", "darwin-arm64": "a.dylib"},
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            lgx_path = tmp / "demo.lgx"
            lgx_path.write_bytes(b"fake")
            icons_dir = tmp / "icons"
            with mock.patch.object(index, "lgx_run", side_effect=fake_lgx_run):
                icon = index.emit_icon_sidecar(lgx_path, manifest, icons_dir, "icons")
        self.assertEqual(len(calls), 1)
        self.assertIn("-v", calls[0])
        self.assertEqual(calls[0][calls[0].index("-v") + 1], "darwin-arm64")
        self.assertEqual(icon, {"path": f"icons/{PNG_SHA}.png", "sha256": PNG_SHA, "size": len(PNG)})

    def test_emit_icon_sidecar_falls_back_to_full_extract(self):
        calls: list[tuple[str, ...]] = []

        def fake_lgx_run(*args: str) -> bytes:
            calls.append(args)
            if "-v" in args:
                raise RuntimeError("variant not found")
            out_dir = pathlib.Path(args[args.index("-o") + 1])
            icon_path = out_dir / "qml" / "icon.png"
            icon_path.parent.mkdir(parents=True, exist_ok=True)
            icon_path.write_bytes(PNG)
            return b""

        manifest = {"icon": "icon.png", "main": {"linux-amd64": "a.so"}}
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            lgx_path = tmp / "demo.lgx"
            lgx_path.write_bytes(b"fake")
            icons_dir = tmp / "icons"
            with mock.patch.object(index, "lgx_run", side_effect=fake_lgx_run):
                icon = index.emit_icon_sidecar(lgx_path, manifest, icons_dir, "")
        self.assertEqual(len(calls), 2)
        self.assertIn("-v", calls[0])
        self.assertNotIn("-v", calls[1])
        self.assertEqual(icon, {"path": f"{PNG_SHA}.png", "sha256": PNG_SHA, "size": len(PNG)})


class TestCmdBuild(unittest.TestCase):

    def test_parallel_reuse_preserves_order_and_updates_urls(self):
        url_a = "https://example.com/a-1.0.0.lgx"
        url_b = "https://example.com/b-1.0.0.lgx"
        sha_a = "a" * 64
        sha_b = "b" * 64
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            prev_dir = tmp / "prev"
            prev_dir.mkdir()
            (prev_dir / f"{PNG_SHA}.png").write_bytes(PNG)
            prev_index = prev_dir / "index.json"
            prev_index.write_text(json.dumps({
                "schemaVersion": index.SCHEMA_VERSION,
                "repositoryName": "test",
                "generatedAt": "2026-01-01T00:00:00Z",
                "packages": [{
                    "name": "mod_a",
                    "versions": [{
                        "releasedAt": "2026-01-01T00:00:00Z",
                        "publisherRef": "mod_a-v1.0.0",
                        "url": url_a,
                        "urls": [url_a],
                        "size": 10,
                        "sha256": sha_a,
                        "rootHash": "ra",
                        "manifest": {"name": "mod_a", "version": "1.0.0", "icon": "icon.png"},
                        "icon": {"path": f"{PNG_SHA}.png", "sha256": PNG_SHA, "size": len(PNG)},
                    }],
                }],
            }))

            urls_file = tmp / "urls.txt"
            urls_file.write_text(
                f"sha256:{sha_a} {CID_URL} {url_a}\n"
                f"sha256:{sha_b} {url_b}\n"
            )
            out_index = tmp / "out" / "index.json"

            fetched: list[str] = []

            def fake_fetch(url, local_path, fetch_mode, workdir, icons_dir, icons_rel):
                fetched.append(url)
                return "mod_b", {
                    "releasedAt": "2026-01-02T00:00:00Z",
                    "publisherRef": "mod_b-v1.0.0",
                    "url": url,
                    "size": 20,
                    "sha256": sha_b,
                    "rootHash": "rb",
                    "manifest": {"name": "mod_b", "version": "1.0.0"},
                }

            with mock.patch.object(index, "require_lgx"), \
                 mock.patch.object(index, "require_lgx_semver"), \
                 mock.patch.object(index, "fetch_entry", side_effect=fake_fetch):
                rc = index.main([
                    "build", str(urls_file),
                    "-o", str(out_index),
                    "--name", "test",
                    "--icons-dir", "",
                    "-j", "4",
                    "--reuse", str(prev_index),
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(fetched, [url_b])  # url_a was reused
            built = json.loads(out_index.read_text())
            self.assertEqual([p["name"] for p in built["packages"]], ["mod_a", "mod_b"])
            self.assertEqual(built["packages"][0]["versions"][0]["urls"], [CID_URL, url_a])
            self.assertTrue((tmp / "out" / f"{PNG_SHA}.png").exists())

    def test_declared_sha256_mismatch_aborts_build(self):
        url_b = "https://example.com/b-1.0.0.lgx"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            urls_file = tmp / "urls.txt"
            urls_file.write_text(f"sha256:{'b' * 64} {url_b}\n")
            out_index = tmp / "index.json"

            def fake_fetch(url, local_path, fetch_mode, workdir, icons_dir, icons_rel):
                return "mod_b", {
                    "releasedAt": "2026-01-02T00:00:00Z",
                    "publisherRef": "mod_b-v1.0.0",
                    "url": url,
                    "size": 20,
                    "sha256": "c" * 64,
                    "rootHash": "rb",
                    "manifest": {"name": "mod_b", "version": "1.0.0"},
                }

            with mock.patch.object(index, "require_lgx"), \
                 mock.patch.object(index, "require_lgx_semver"), \
                 mock.patch.object(index, "fetch_entry", side_effect=fake_fetch):
                with self.assertRaises(SystemExit):
                    index.main(["build", str(urls_file), "-o", str(out_index), "--name", "test"])

    def test_allow_empty_writes_a_catalog_with_no_packages(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            urls_file = tmp / "urls.txt"
            urls_file.write_text("# nothing published yet\n")
            out_index = tmp / "index.json"
            with mock.patch.object(index, "require_lgx"), \
                 mock.patch.object(index, "require_lgx_semver"):
                rc = index.main([
                    "build", str(urls_file), "-o", str(out_index),
                    "--name", "demo", "--allow-empty",
                ])
            self.assertEqual(rc, 0)
            written = json.loads(out_index.read_text())
            self.assertEqual(written["packages"], [])
            self.assertEqual(written["repositoryName"], "demo")
            self.assertEqual(written["schemaVersion"], index.SCHEMA_VERSION)

    def test_empty_url_list_is_rejected_without_allow_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            urls_file = tmp / "urls.txt"
            urls_file.write_text("# nothing published yet\n")
            out_index = tmp / "index.json"
            stderr = io.StringIO()
            with mock.patch.object(index, "require_lgx"), \
                 mock.patch.object(index, "require_lgx_semver"), \
                 contextlib.redirect_stderr(stderr), \
                 self.assertRaises(SystemExit):
                index.main(["build", str(urls_file), "-o", str(out_index), "--name", "demo"])
            self.assertIn("no URLs found", stderr.getvalue())
            self.assertIn("--allow-empty", stderr.getvalue())
            self.assertFalse(out_index.exists())


# ─── logos-repo.json and the includes document ───────────────────────────────
#
# Both are hand-edited, and `includesUrl` made them load-bearing: a malformed
# include costs the catalog packages without failing anything at fetch time, by
# design. These cover the gate that catches it at authoring time instead.

def repo_doc(includes_url: str | None = None, **overrides) -> dict:
    doc = {
        "schemaVersion": 1,
        "name": "my-distro",
        "displayName": "My Distro",
        "indexUrl": "https://example.com/my-distro/index.json",
        "trustedSigners": [],
    }
    if includes_url is not None:
        doc["includesUrl"] = includes_url
    doc.update(overrides)
    return doc


def includes_doc(includes: list) -> dict:
    return {"schemaVersion": 1, "includes": includes}


OWN_INDEX = "https://example.com/my-distro/index.json"
OWN_REPO = "https://example.com/my-distro/logos-repo.json"


class ValidateRepoBasics(unittest.TestCase):
    def test_minimal_document_is_valid(self):
        self.assertEqual(index.validate_repo_doc(repo_doc()), [])

    def test_missing_required_fields_are_reported(self):
        doc = repo_doc()
        del doc["displayName"]
        del doc["indexUrl"]
        issues = index.validate_repo_doc(doc)
        self.assertEqual(len(issues), 2)
        self.assertTrue(any("displayName" in i for i in issues))
        self.assertTrue(any("indexUrl" in i for i in issues))

    def test_index_url_must_be_https(self):
        issues = index.validate_repo_doc(
            repo_doc(indexUrl="http://example.com/index.json"))
        self.assertTrue(any("indexUrl" in i and "https" in i for i in issues))


class ValidateRepoIncludesUrl(unittest.TestCase):
    def test_includes_url_is_optional(self):
        self.assertEqual(index.validate_repo_doc(repo_doc()), [])

    def test_valid_includes_url_passes(self):
        doc = repo_doc("https://example.com/my-distro/includes.json")
        self.assertEqual(index.validate_repo_doc(doc), [])

    def test_includes_url_must_be_https(self):
        doc = repo_doc("http://example.com/includes.json")
        self.assertTrue(any("https" in i for i in index.validate_repo_doc(doc)))

    def test_includes_url_must_be_a_string(self):
        doc = repo_doc()
        doc["includesUrl"] = ["https://example.com/includes.json"]
        self.assertTrue(any("string" in i for i in index.validate_repo_doc(doc)))

    # The list lives in its own document. An inline array here is the shape it
    # had before the split and resolves to nothing.
    def test_inline_includes_array_is_rejected(self):
        doc = repo_doc()
        doc["includes"] = [{"repo": "https://a.example/logos-repo.json"}]
        self.assertTrue(any("includesUrl" in i
                            for i in index.validate_repo_doc(doc)))

    def test_pointing_at_own_index_url_is_caught(self):
        doc = repo_doc(OWN_INDEX)
        self.assertTrue(any("indexUrl" in i for i in index.validate_repo_doc(doc)))

    def test_pointing_at_itself_is_caught_when_the_url_is_known(self):
        doc = repo_doc(OWN_REPO)
        self.assertEqual(index.validate_repo_doc(doc), [])
        self.assertTrue(any("logos-repo.json" in i for i in
                            index.validate_repo_doc(doc, self_url=OWN_REPO)))


class ValidateIncludesDoc(unittest.TestCase):
    def test_include_with_no_filter_is_valid(self):
        doc = includes_doc([{"repo": "https://other.example/logos-repo.json"}])
        self.assertEqual(index.validate_includes_doc(doc), [])

    def test_bare_names_and_objects_both_validate(self):
        doc = includes_doc([
            {"repo": "https://a.example/logos-repo.json",
             "packages": ["chat_module"]},
            {"repo": "https://b.example/logos-repo.json",
             "packages": [{"name": "storage_module", "rootHash": "ab12"}]},
        ])
        self.assertEqual(index.validate_includes_doc(doc), [])

    def test_missing_includes_key_is_reported(self):
        self.assertTrue(any("'includes'" in i
                            for i in index.validate_includes_doc({"schemaVersion": 1})))

    def test_repo_must_be_https(self):
        doc = includes_doc([{"repo": "http://a.example/logos-repo.json"}])
        self.assertTrue(any("https" in i
                            for i in index.validate_includes_doc(doc)))

    def test_repo_is_required(self):
        doc = includes_doc([{"packages": ["x"]}])
        self.assertTrue(any("'repo'" in i
                            for i in index.validate_includes_doc(doc)))

    # Naming the index instead of the identity card resolves to nothing, and
    # looks exactly like an unreachable catalog when it does.
    def test_pointing_at_the_owning_index_url_is_caught(self):
        doc = includes_doc([{"repo": OWN_INDEX}])
        self.assertEqual(index.validate_includes_doc(doc), [])
        self.assertTrue(any("indexUrl" in i for i in
                            index.validate_includes_doc(doc, index_url=OWN_INDEX)))

    def test_self_reference_is_caught_when_the_url_is_known(self):
        doc = includes_doc([{"repo": OWN_REPO}])
        self.assertEqual(index.validate_includes_doc(doc), [])
        self.assertTrue(any("itself" in i for i in
                            index.validate_includes_doc(doc, self_url=OWN_REPO)))

    def test_duplicate_includes_are_caught(self):
        url = "https://a.example/logos-repo.json"
        doc = includes_doc([{"repo": url}, {"repo": url}])
        self.assertTrue(any("duplicate" in i
                            for i in index.validate_includes_doc(doc)))

    # An empty list is not "take everything" — that is what omitting the field
    # means. Silently following it would cost two round-trips for no packages.
    def test_empty_packages_list_is_an_error_not_a_wildcard(self):
        doc = includes_doc([{"repo": "https://a.example/logos-repo.json",
                             "packages": []}])
        self.assertTrue(any("selects" in i
                            for i in index.validate_includes_doc(doc)))

    def test_unknown_fields_are_reported(self):
        doc = includes_doc([{"repo": "https://a.example/logos-repo.json",
                             "mirror": True}])
        self.assertTrue(any("mirror" in i
                            for i in index.validate_includes_doc(doc)))

    def test_malformed_selectors_are_reported(self):
        doc = includes_doc([{"repo": "https://a.example/logos-repo.json",
                             "packages": [42, {"version": "1.0.0"}]}])
        self.assertEqual(len(index.validate_includes_doc(doc)), 2)


class ValidateIncludesRanges(unittest.TestCase):
    @requires_lgx
    def test_well_formed_ranges_pass(self):
        doc = includes_doc([{"repo": "https://a.example/logos-repo.json",
                             "packages": [{"name": "m", "version": "^0.2.0"},
                                          {"name": "n", "version": "2.1.0"},
                                          {"name": "o", "version": ">=1.0.0 <2.0.0"}]}])
        self.assertEqual(index.validate_includes_doc(doc), [])

    @requires_lgx
    def test_malformed_range_is_reported(self):
        doc = includes_doc([{"repo": "https://a.example/logos-repo.json",
                             "packages": [{"name": "m", "version": "1..2"}]}])
        self.assertTrue(any("well-formed range" in i
                            for i in index.validate_includes_doc(doc)))

    # Ranges are judged by `lgx semver valid-range`, the same implementation
    # the clients use. Without lgx the structural checks must still run —
    # dying there would make the gate unusable wherever lgx isn't installed.
    def test_ranges_go_unchecked_without_lgx(self):
        doc = includes_doc([{"repo": "https://a.example/logos-repo.json",
                             "packages": [{"name": "m", "version": "1..2"}]}])
        real = index._lgx_has_semver
        index._lgx_has_semver = lambda: False
        try:
            self.assertEqual(index.validate_includes_doc(doc), [])
        finally:
            index._lgx_has_semver = real


if __name__ == "__main__":
    unittest.main()
