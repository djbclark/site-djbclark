# Site Brew claims — Merged-Brewfile (Phase F4)

Step1 §4.3: each stack declares formulae in vars; the **site** projects one
merged annotated Brewfile for visibility and (later) safe `brew bundle cleanup`.
Concurrent brew mutations are serialized via the site justfile flock wrapper.

## Layout

| Path | Role |
| --- | --- |
| `brew/fragments/*.yml` | **Source of truth** — stack-owned package claims (hand-edited) |
| `generated/Merged-Brewfile` | **Projection** — generated; do not hand-edit |
| `bin/project_merged_brewfile.py` | Generate + diff against live snapshot |
| `bin/brew_flock.py` | Portable `flock`-style exclusive lock (fcntl) |

## Recipes

```bash
just brew-project          # write generated/Merged-Brewfile from fragments
just brew-diff             # project then compare to ~/system-state/Brewfile
just brew-diff --strict    # exit 1 if any claimed package is missing on live
just brew-lock -- <cmd…>   # run a command holding the site brew lock
```

## Diff semantics

- **claimed-missing**: in Merged-Brewfile, not in the live snapshot (install gap).
- **live-only**: in the live snapshot, not claimed by any fragment (informational;
  includes personal apps and F2 remove-candidates still on the machine).
- Diff is **read-only**. It never runs `brew bundle cleanup` or uninstalls.
  Destructive cleanup requires operator sign-off (see
  `human/F2-BREW-SERVICES-DECISIONS.md`).

Live snapshot path (first existing wins):

1. `$SITE_BREW_SNAPSHOT` (override)
2. `~/system-state/Brewfile` (system-state-backup mirror)
3. `/opt/homebrew/var/system-state/Brewfile` (arm64 canonical)
4. `/usr/local/var/system-state/Brewfile` (Intel)

## Flock lock

Lock file default: `~/.local/state/site-djbclark/brew.lock` (or `$XDG_RUNTIME_DIR` / macOS per-user `$TMPDIR`)  
Override: `SITE_BREW_LOCK=/path/to/lock just brew-lock -- …`

macOS has no util-linux `flock(1)` by default; `bin/brew_flock.py` uses
`fcntl.flock` (same advisory lock semantics). If an external `flock` binary is
on `PATH`, the wrapper still uses Python for consistent wait messaging.

## Rollback

1. Remove recipes from the root `justfile` (search for `F4` / `brew-project`).
2. Delete `generated/Merged-Brewfile` and optionally `brew/` + the two `bin/*`
   scripts.
3. Drop the `${OPS_ROOT:-~/ops}/site-public-djbclark/generated/Merged-Brewfile` path claim from
   `registry/paths.yml` if you remove the projection entirely.
4. No brew packages are installed or removed by F4 itself.

## Adding a claim

1. Edit the right fragment under `brew/fragments/` (`site.yml`,
   `stayturgid.yml`, or a new `*.yml` with `stack:` set).
2. `just brew-project && just brew-diff`
3. Commit fragments + regenerated `generated/Merged-Brewfile`.

## Security-review toolchain

Installed 2026-12-04 for generic open-source security reviews. The Homebrew
names are claimed in `brew/fragments/security-review.yml`. Install with
`just brew-lock -- brew install <names>`. No accounts, tokens or telemetry are
configured for any of them.

Already present from before (not claimed by this fragment): `semgrep`,
`gitleaks`, `actionlint`, `shellcheck`, `hadolint`, `ast-grep`, `nmap`, `llvm`,
`bandit`, `pip-audit`, `staticcheck`, `jq`, `gh`, `go`, `rustup`, `uv`, `node`.

Homebrew formulae:

| Tool | What it is for |
| --- | --- |
| `trufflehog` | Finds secrets and can check whether they still work |
| `osv-scanner` | Checks lockfiles against the OSV vulnerability database |
| `trivy` | Scans repos and images for vulnerabilities, misconfiguration and secrets |
| `grype` | Vulnerability scanner for images, folders and SBOMs |
| `syft` | Makes an SBOM (software bill of materials) |
| `zizmor` | Static checks for GitHub Actions workflows |
| `poutine` | Build-pipeline security scanner (GitHub Actions, GitLab CI) |
| `pinact` | Pins GitHub Actions to commit SHAs |
| `scorecard` | OpenSSF Scorecard checks for a repo |
| `gosec` | Security checks for Go code |
| `govulncheck` | Go vulnerability check that only reports code you really call |
| `cargo-audit` | Rust advisory check of `Cargo.lock` |
| `cargo-deny` | Rust licence, advisory, ban and source policy |
| `cargo-geiger` | Counts `unsafe` Rust in a crate and its dependencies |
| `cargo-fuzz` | Fuzzing for Rust (needs the nightly toolchain below) |
| `cargo-careful` | Runs Rust tests with extra undefined-behaviour checks (needs nightly) |
| `cargo-llvm-cov` | Rust code coverage |
| `cargo-binstall` | Installs prebuilt Cargo tools instead of compiling them |
| `afl++` | Coverage-guided fuzzer for C and C++ (`afl-fuzz`) |
| `joern` | Code property graph analysis (C, Java, JavaScript and more); slow first start |
| `weggli` | Semantic C and C++ pattern search |
| `cppcheck` | C and C++ static analysis |
| `flawfinder` | Quick scan for risky C and C++ functions |
| `cosign` | Verifies Sigstore signatures |
| `slsa-verifier` | Verifies SLSA build provenance |

Homebrew cask: `codeql` (the GitHub CodeQL command line, `brew install --cask codeql`).

Not in Homebrew core, installed another way (not claimed in the Merged-Brewfile):

| Tool | What it is for | Install method |
| --- | --- | --- |
| `opengrep` | Open-source Semgrep-compatible static analysis engine | Upstream `install.sh` from <https://github.com/opengrep/opengrep>, read first, run as `bash install.sh --verify-signatures` (cosign checks the binary). Puts the binary under `~/.opengrep/cli/<version>/` and links `~/.local/bin/opengrep`. Update by running it again. `semgrep` is untouched. |
| `cargo-vet` | Records and checks who audited each Rust dependency | `cargo binstall --no-confirm --locked cargo-vet` (prebuilt binary in `~/.cargo/bin`). Fallback if no binary: `cargo install --locked cargo-vet`, run through `bgrun`. |
| `guarddog` | Flags malicious PyPI and npm packages | `uv tool install --python 3.12 guarddog`. The pin to Python 3.12 is needed because the default Python 3.14 has no prebuilt `pygit2`, and that build needs a `libgit2` header. Drop the pin when `pygit2` ships 3.14 wheels. |
| `capslock` | Lists what a Go program can do (files, network, exec) | `go install github.com/google/capslock/cmd/capslock@latest` (lands in `~/go/bin`) |
| Rust nightly | Toolchain that `cargo-fuzz`, `cargo-careful` and Miri need | `rustup toolchain install nightly --component miri --component rust-src --component llvm-tools-preview --profile minimal`. The default toolchain stays `stable`; use nightly per command with `cargo +nightly ...`. |

## Intentionally unmanaged

- `default-folder-x` (2026-10-10): app stays in `/Applications` and updates
  via its own built-in updater; the brew cask receipt was removed after the
  upstream 6.3.2 cask checksum stopped matching the vendor download. Expect
  it to appear as live-only in `just brew-diff`.
