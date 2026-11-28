# Installation

`gita` requires Python 3.11 or newer and a working `git` executable on your `PATH`. It runs on Windows, macOS, and Linux, and it installs no system services or background daemons.

## Install from source

Clone the repository and install the package into a virtual environment:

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

# Base CLI and Python API
pip install -e .

# Add the MCP server for coding agents
pip install -e ".[mcp]"

# Add development tools (pytest, MCP, YAML)
pip install -e ".[dev]"

# Add Sphinx to build these docs locally
pip install -e ".[docs]"
```

Verify that the command is available:

```bash
gita --help
```

## Runtime dependencies

The base package installs three runtime dependencies:

- `tree-sitter` (>= 0.25) parses source files into concrete syntax trees in native code.
- `tree-sitter-language-pack` (>= 0.9) ships prebuilt grammars for the supported languages, so `gita` does not download grammars at runtime.
- `tiktoken` (>= 0.7) counts exact tokens so `--budget` enforces a hard token cap instead of a rough character estimate.

The SQLite engine comes from Python's standard library (`sqlite3`), and compression uses standard-library `zlib` (or `compression.zstd` when running on Python 3.14).

## Supported languages

`gita` extracts named entities from eleven source and configuration formats:

| Format | File extensions | Extracted entity kinds |
| --- | --- | --- |
| Python | `.py`, `.pyi` | functions, classes |
| JavaScript | `.js`, `.mjs`, `.cjs`, `.jsx` | declarations, arrow functions, function expressions, classes, methods |
| TypeScript / TSX | `.ts`, `.mts`, `.cts`, `.tsx` | JavaScript kinds plus interfaces, type aliases, enums, namespaces/modules |
| C# | `.cs`, `.csx` | namespaces, classes, records, structs, interfaces, enums, delegates, methods, properties, indexers, events |
| C++ | `.cpp`, `.cc`, `.cxx`, `.c++`, `.h`, `.hpp`, `.hh`, `.hxx`, `.h++`, `.ipp`, `.tpp`, `.inl` | namespaces, classes, structs, unions, enums, functions, type aliases |
| Go | `.go` | functions, methods, type specs, function literals |
| Rust | `.rs` | functions, structs, enums, traits, impl blocks, modules, unions, macros, type items |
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
