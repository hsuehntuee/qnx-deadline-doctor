# SPDX-License-Identifier: MIT
"""Report renderers: plain text (CLI), self-contained HTML, Perfetto/Chrome trace JSON."""

from .html import render_html
from .perfetto import render_perfetto
from .text import render_text

__all__ = ["render_html", "render_perfetto", "render_text"]
