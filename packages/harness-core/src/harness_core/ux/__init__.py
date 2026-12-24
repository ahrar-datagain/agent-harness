"""Measure a user's task and evaluate the evidence supplied by a trusted QA job."""

# Keep the edit hook independent of the inventory parser and release machinery.
EXTENSIONS = frozenset(
    ".jsx .tsx .vue .svelte .html .htm .astro .css .scss .sass .less .swift .dart".split()
)
SCRIPTS = frozenset({".js", ".ts", ".mjs", ".mts", ".cjs", ".cts"})
