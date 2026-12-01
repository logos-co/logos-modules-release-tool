# logos-modules-release-tool

`index.py` — a single command-line tool to build, edit, and inspect a Logos
module catalog's `index.json`. Works against `.lgx` files hosted **anywhere**:
GitHub Releases, S3, your own server, or just local files on disk. Output is
byte-compatible with what the GitHub-Actions `rebuild-index.yml` workflow in
[`logos-modules-release-action`](https://github.com/logos-co/logos-modules-release-action)
produces (in fact, that workflow uses this tool), so clients (`lgpd`, the
`package_downloader` module, the package-manager UI) consume it identically.

> 📖 **Format reference:** [`docs/catalog-format.md`](docs/catalog-format.md)
> is the full specification of the two catalog files — `logos-repo.json`
> (the catalog's identity card) and `index.json` (the package listing this
> tool produces) — including every field, the version-selection rules, and
> the download-verification contract clients enforce.

## Install

`index.py` is a single Python 3 file with no dependencies besides the
standard library. Clone the repo and run it directly:

```bash
git clone https://github.com/logos-co/logos-modules-release-tool
./logos-modules-release-tool/index.py --help
```

You also need the `lgx` binary for any subcommand that has to read a `.lgx`
file (`build`, `add`, `validate --full`):

```bash
nix build github:logos-co/logos-package#lgx
# Or grab a pre-built release: https://github.com/logos-co/logos-package/releases
```

`remove`, `list`, `show`, `validate` (without `--full`), `validate-repo` and
`validate-includes` are pure JSON operations — no network traffic.
`validate-includes` asks `lgx` to judge version ranges when it is on PATH, and
reports them as unchecked rather than failing when it is not.

## Subcommands

```
index.py build    <urls-file>         [-o index.json] [--name NAME] [-j JOBS]
                                      [--reuse INDEX] [--allow-empty]
                                      [--with-local URL PATH ...] [--fetch {missing,all,none}]
index.py add      <index.json> [<url>...] [--from-file FILE]
                                      [--with-local URL PATH ...] [--fetch {missing,all,none}]
index.py remove   <index.json> <package> [version]
index.py list     <index.json>
index.py show     <index.json> <package>
index.py validate <index.json> [--full] [--pairs-file FILE]
                                      [--with-local URL PATH ...] [--fetch {missing,all,none}]
index.py validate-repo     <logos-repo.json> [--self-url URL]
index.py validate-includes <includes.json>   [--self-url URL] [--index-url URL]
```

### `build` — full rebuild from a URL list

```bash
# urls-file: one entry per line — either `<url>` or `<url> <local-path>`
./index.py build urls.txt -o index.json --name "My Catalog"
```

`--name` falls back to the `name` field of `./logos-repo.json` if present,
then to `"unknown"`.

`-j/--jobs` sets how many packages are downloaded and verified concurrently
(default 8). Results are merged in input order, so the output is identical for
any value of `-j`.

`--reuse INDEX` takes a previously built `index.json` (path or `https://` URL).
A line whose `sha256:` digest and URL match one of its versions reuses that
entry and its icon instead of downloading and verifying the package again;
every other line is built as usual. If `INDEX` cannot be read or has another
`schemaVersion`, every package is rebuilt. Ignored with `--fetch all`.

An empty URL list is an error by default so a typo'd or truncated file can't
publish an empty catalog. Pass `--allow-empty` to write an index with
`"packages": []`, e.g. for a catalog with nothing published yet.

### `add` — merge new versions into an existing index

```bash
# Add by URL — the file is downloaded, verified, indexed.
./index.py add index.json https://my-host/foo-v1.0.0.lgx

# Add many at once from a file.
./index.py add index.json --from-file new-urls.txt

# The upload-then-index flow: you just built foo.lgx and uploaded it.
# Index the URL but read all metadata from the on-disk file — no
# re-download.
./index.py add index.json --with-local https://my-host/foo.lgx ./dist/foo.lgx
```

Versions are deduped on `(version, rootHash)`: re-adding an identical
entry is a silent no-op.

### `remove` — drop a package or one of its versions

```bash
./index.py remove index.json foo 1.2.0    # one version
./index.py remove index.json foo          # whole package
```

If you remove the last remaining version, the empty package entry is
dropped automatically (clients never need to see empty entries).

### `list`, `show`, `validate` — inspect / sanity-check

```bash
./index.py list index.json                # header + one line per package
./index.py show index.json foo            # versions + details for one
./index.py validate index.json            # structural / internal consistency
./index.py validate index.json --full     # also download every package
                                          # and cross-check index ↔ file
```

`validate --full` enforces the same index↔file bindings the client
(`verifyDownloadAgainstIndex` in `package_downloader_lib.cpp`) enforces at
install time — `rootHash`, manifest fields, signer DID, `sha256`, `size`.
Both modes report **every** problem found in a single run and exit
non-zero on any.

### `validate-repo`, `validate-includes` — check the hand-edited files

```bash
./index.py validate-repo logos-repo.json --self-url https://example.com/logos-repo.json

./index.py validate-includes includes.json \
    --self-url  https://example.com/logos-repo.json \
    --index-url https://example.com/index.json
```

`index.json` is generated; the catalog's other two files are written by hand.
`logos-repo.json` is the identity card, and `includesUrl` on it points at the
**includes document** listing the other catalogs yours draws packages from
([catalog-format §11](docs/catalog-format.md#11-drawing-from-other-catalogs-the-includes-document)).
That made both load-bearing. The client is deliberately lenient about them: a
malformed include is a warning, not a parse failure, so users of a broken
catalog still get the rest of it. The cost of that leniency is that a typo
quietly costs your catalog some of its packages. This is where it gets caught
instead.

`validate-repo` checks required fields, https URLs, `trustedSigners` shape, and
that `includesUrl` is a URL rather than an inlined list. `validate-includes`
checks the document: the `includes` array, and per entry a well-formed `repo`,
no duplicates, no pointing at your own catalog (that is what the two optional
URL flags are for), selector shapes, and `version` ranges via
`lgx semver valid-range`. Run both in CI — `logos-modules-release-base` does.

## Input file format

`urls-file`, `--from-file`, and `--pairs-file` all use the same shape:

```
# Comments start with `#`. Blank lines are ignored. Each non-comment
# line is either a single URL …
https://example.com/foo-v1.0.0.lgx

# … or a URL followed by a local path (any whitespace works).
https://example.com/bar-v1.0.0.lgx   /home/me/uploads/bar.lgx
https://example.com/baz-v1.0.0.lgx	./dist/baz.lgx

# … and either form can start with a Logos Storage CID, one per network.
logos:logos.test:zDvZRwzm3g3mPcYu1NmDKV5jCccw4FZ83XKyu85AjSCg7gH7zQdL   https://example.com/qux-v1.0.0.lgx

# … and with the file's expected sha256 digest before the URL.
sha256:6e3a8f1dded4844dad89fa4a49495b55c199c8e6f2299abe19e214de8691f007   https://example.com/quux-v1.0.0.lgx
```

The `logos:` sources and the URL all go into the entry's `urls`. The package
is downloaded from the URL. The `sha256:` digest is used by `build --reuse`
(and cross-checked on download).

Inline trailing `# ...` comments are stripped too.

## Fetch modes

Apply to `build`, `add`, and `validate --full`:

| `--fetch` | Behaviour |
|---|---|
| `missing` *(default)* | Use the paired local file if one was supplied; otherwise download. |
| `all` | Always download. Local paths are noted but ignored. |
| `none` | Never download. Every URL must have a local pairing or it's an error. |

## Catalog format

The two files that define a catalog —
[`logos-repo.json`](docs/catalog-format.md#2-logos-repojson) and
[`index.json`](docs/catalog-format.md#3-indexjson) — are specified in
full in **[`docs/catalog-format.md`](docs/catalog-format.md)**: every
field (required / optional / informational), the embedded `manifest` and
`signature` objects, how versions are ordered and selected, and the
[download-verification contract](docs/catalog-format.md#7-the-download-verification-contract)
the client enforces before installing a `.lgx`. Read it before
hand-authoring a `logos-repo.json` or debugging why a client won't install
from your catalog.

## How it fits together

Three repos cooperate:

- [`logos-modules-release-base`](https://github.com/logos-co/logos-modules-release-base) —
  fork-me template for running a Logos module catalog. Ships
  `scripts/catalog.sh` (drive the GitHub-Actions workflows from the
  terminal) and `scripts/add-module.sh`.
- [`logos-modules-release-action`](https://github.com/logos-co/logos-modules-release-action) —
  the build / sign / publish pipeline used by the catalog's workflows.
  Its `rebuild-index.yml` reusable workflow invokes **this** tool.
- **`logos-modules-release-tool`** *(you are here)* — the single
  `index.json` builder / editor / validator, used both by humans and by
  the action.

Catalog maintainers who want a fully non-GitHub setup (host `.lgx` files
on their own server, no Actions tab) can drive the entire publish
lifecycle from this tool alone. The GitHub Actions path stays available
for anyone who wants it.
