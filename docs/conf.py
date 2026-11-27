"""Sphinx configuration for gita documentation."""

project = "gita"
copyright = "2026, gita contributors"
author = "DevPranjal"
release = "0.1.0"

extensions = [
    "myst_parser",
    "sphinx_copybutton",
    "sphinxcontrib.mermaid",
]

myst_enable_extensions = [
    "colon_fence",
    "deflist",
    "fieldlist",
    "tasklist",
]

myst_fence_as_directive = ["mermaid"]
myst_heading_anchors = 3

source_suffix = {
    ".md": "markdown",
}

root_doc = "index"

exclude_patterns = [
    "_build",
    "Thumbs.db",
    ".DS_Store",
]

html_theme = "furo"
html_title = "gita"
html_static_path = []

html_theme_options = {
    "source_repository": "https://github.com/DevPranjal/gita",
    "source_branch": "main",
    "source_directory": "docs/",
    "navigation_with_keys": True,
}

copybutton_prompt_text = r"\$ |PS> |>>> "
copybutton_prompt_is_regexp = True
