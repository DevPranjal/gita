# Installation

`gita` requires Python 3.11 or newer and a working `git` executable on your `PATH`. It runs on Windows, macOS, and Linux, and it installs no system services or background daemons.

The package is published on PyPI as `gita-engine` (installing both the `gita` and `gita-engine` CLI commands, the Python `gita` module, and the `stdio` MCP server).

## Install from PyPI (recommended)

```bash
# Standard pip install
pip install gita-engine

# Isolated global CLI install with uv or pipx
uv tool install gita-engine
# or: pipx install gita-engine

# Zero-install execution via uvx
uvx gita-engine diff
uvx gita-engine setup --uvx
```

Verify that the command is available:

```bash
gita --version
gita --help
```

## One-command agent and hook setup

Inside any Git repository, run:

```bash
gita setup
```

`gita setup` auto-detects installed coding agents (VS Code, Claude Code, Codex), writes their MCP server entries without clobbering existing servers or comments, and installs lightweight `post-commit`, `post-merge`, and `post-checkout` hooks so `.git/gita/index.sqlite` updates automatically in the background after every commit. Add `--index` to build the initial index immediately, `--global` for user-level configs, or `--dry-run` to preview changes first.

## Install from source

Clone the repository and install the package into a virtual environment for development:

```bash
git clone https://github.com/DevPranjal/gita.git
cd gita
python -m venv .venv
```

Activate the environment, then install `gita` with the optional extras that you need:

```bash
# macOS / Linux
source .venv/bin/activate

# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# Editable CLI, Python API, and MCP server
pip install -e .

# Add development tools (pytest, YAML, build, twine)
pip install -e ".[dev]"

# Add Sphinx to build these docs locally
pip install -e ".[docs]"
```

Verify that the command is available:

```bash
gita --help
```

## Runtime dependencies

The base package installs five runtime dependencies:

- `tree-sitter` (>= 0.25) parses source files into concrete syntax trees in native code.
- `tree-sitter-language-pack` (>= 0.9, < 2) provides prebuilt grammars for all supported languages (automatically cached locally on first `gita setup` or `gita index`).
- `tree-sitter-c-sharp` (>= 0.24) supplies the corrected C# grammar for both extraction and indexed evidence, including interpolated verbatim strings with escaped quotes.
- `tiktoken` (>= 0.7) counts exact tokens so `--budget` enforces a hard token cap instead of a rough character estimate.
- `mcp` (>= 1.2) powers the `gita serve` `stdio` MCP server out of the box.

The SQLite engine comes from Python's standard library (`sqlite3`), and compression uses standard-library `zlib` (or `compression.zstd` when running on Python 3.14).

Parser dependencies are part of the index's parse-policy fingerprint. After upgrading them, rebuild existing indexes with `gita index --rebuild`; old generations are not silently reinterpreted under a new grammar.

## Supported languages

`gita` extracts named entities from fourteen source and configuration formats (10 programming languages + 4 structured document/config formats):

| Format | File extensions | Extracted entity kinds |
| --- | --- | --- |
| Python | `.py`, `.pyi` | functions, classes |
| JavaScript | `.js`, `.mjs`, `.cjs`, `.jsx` | declarations, arrow functions, function expressions, classes, methods |
| TypeScript / TSX | `.ts`, `.mts`, `.cts`, `.tsx` | JavaScript kinds plus interfaces, type aliases, enums, namespaces/modules |
| C# | `.cs`, `.csx` | namespaces, classes, records, structs, interfaces, enums, delegates, methods, properties, indexers, events |
| C++ | `.cpp`, `.cc`, `.cxx`, `.c++`, `.h`, `.hpp`, `.hh`, `.hxx`, `.h++`, `.ipp`, `.tpp`, `.inl` | namespaces, classes, structs, unions, enums, functions, type aliases |
| C | `.c` | structs, unions, enums, functions, typedefs, function-like preprocessor macros |
| Go | `.go` | functions, methods, type specs, function literals |
| Rust | `.rs` | functions, structs, enums, traits, impl blocks, modules, unions, macros, type items |
| Java | `.java` | classes, records, interfaces, annotations, enums, methods, constructors |
| PHP | `.php` | namespaces, classes, interfaces, traits, enums, methods, functions |
| Markdown | `.md`, `.markdown`, `.mdx` | sections (named from headings) |
| YAML | `.yaml`, `.yml` | top-level and nested mapping keys (bounded depth) |
| JSON | `.json` | top-level object keys (bounded depth) |
| TOML | `.toml` | tables and key pairs |

SQL files (`.sql`) are supported in stateless structural diffs through a dedicated scanner (`src/gita/entities/sql.py`). In the committed entity index, SQL files are recorded as unsupported in coverage metadata because there is no byte-accurate tree-sitter adapter for SQL.

Lockfiles (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `poetry.lock`, `Cargo.lock`, `uv.lock`, and similar) and minified or generated artifacts (`.min.js`, `.bundle.js`, `.deps.json`, `.js.map`) are excluded from fine-grained entity extraction by default. Index coverage discloses those exclusions explicitly.

## Building these docs locally

If you installed the `docs` extra, build the HTML site from the repository root:

```bash
sphinx-build -W -b html docs docs/_build/html
```

Open `docs/_build/html/index.html` in a browser to read the generated site.
