"""Sphinx configuration for gita documentation."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath("../src"))

project = "gita"
copyright = "2026, Pranjal Gulati"
author = "Pranjal Gulati"
release = "1.0.0"

extensions = [
    "myst_parser",
    "sphinx_copybutton",
    "sphinxcontrib.mermaid",
]

source_suffix = {
    ".md": "markdown",
    ".rst": "restructuredtext",
}

root_doc = "index"

myst_enable_extensions = [
    "colon_fence",
    "deflist",
    "fieldlist",
    "tasklist",
]
myst_heading_anchors = 3
myst_fence_as_directive = ["mermaid"]

exclude_patterns = [
    "_build",
    "Thumbs.db",
    ".DS_Store",
    "HACKATHON-PRESENTATION.md",
    "QUICKSTART.md",
    "TECHNICAL.md",
    "FOUNDATION.md",
    "FUTURE.md",
]

html_theme = "furo"
html_title = "gita"
html_theme_options = {
    "source_repository": "https://github.com/DevPranjal/gita",
    "source_branch": "main",
    "source_directory": "docs/",
    "navigation_with_keys": True,
    "top_of_page_buttons": ["view"],
}

copybutton_prompt_text = r"\$ |>>> |\.\.\. "
copybutton_prompt_is_regexp = True
