"""Render the Mapper's initial repository context."""

MAPPER_INSTRUCTIONS = """Map the main checkout to help an architect plan the brief.
Use the read-only repository tools to identify relevant entry points, modules,
public interfaces, test conventions, and build configuration. Cite actual paths
and distinguish confirmed behavior from open questions. Keep the map focused on
the brief. Call write_repo_map by itself to finish."""


def render_mapper_prompt(brief: str, listing: str) -> str:
    return f"## BRIEF.md\n{brief}\n\n## Top-level repository listing\n{listing}"
