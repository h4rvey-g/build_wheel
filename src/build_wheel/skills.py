from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Callable
from urllib.request import Request, urlopen


BUILD_WHEEL_SKILL_URL = "https://raw.githubusercontent.com/h4rvey-g/build_wheel/main/SKILL.md"
LANGCHAIN_SKILLS_BASE = "https://raw.githubusercontent.com/langchain-ai/langchain-skills/main/skills/.legacy"
LANGGRAPH_SKILLS = (
    "langgraph-cli",
    "langgraph-decision-models",
    "langgraph-fundamentals",
    "langgraph-human-in-the-loop",
    "langgraph-persistence",
    "langgraph-python-quickstart",
    "langgraph-typescript-quickstart",
)


def default_skill_dir() -> Path:
    return Path.home() / ".agents" / "skills"


def skill_sources() -> dict[str, str]:
    sources = {"build-wheel": BUILD_WHEEL_SKILL_URL}
    sources.update({name: f"{LANGCHAIN_SKILLS_BASE}/{name}/SKILL.md" for name in LANGGRAPH_SKILLS})
    return sources


def fetch_skill(url: str) -> str:
    request = Request(url, headers={"User-Agent": "build-wheel-skill-installer"})
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def install_skills(
    target_dir: Path | None = None,
    *,
    force: bool = False,
    fetch: Callable[[str], str] = fetch_skill,
) -> list[Path]:
    destination_root = (target_dir or default_skill_dir()).expanduser().resolve()
    sources = skill_sources()
    destinations = [destination_root / name / "SKILL.md" for name in sources]
    existing = [path for path in destinations if path.exists()]
    if existing and not force:
        names = ", ".join(str(path.parent.name) for path in existing)
        raise FileExistsError(f"skills already exist: {names}; use --force to replace them")

    written: list[Path] = []
    for name, url in sources.items():
        destination = destination_root / name / "SKILL.md"
        content = fetch(url)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent, delete=False) as stream:
            stream.write(content)
            temporary = Path(stream.name)
        temporary.replace(destination)
        written.append(destination)
    return written
