"""Fixed role templates for the Orchestrator and its workers.

Roles are configuration, not processes: each spawn picks a role and the server
prefixes the worker's task with the role instructions.  Callers may still spawn
an un-roled general worker for ad-hoc tasks.
"""

from typing import Any

GENERAL_ROLE = "general"

_ROLES: dict[str, dict[str, Any]] = {
    "scout": {
        "label": "Scout",
        "color": "#38bdf8",
        "default_mode": "light",
        "can_spawn": [],
        "prompt": (
            "Do breadth-first research for the brief. Search and fetch sources, and capture "
            "concrete findings with URLs. Deliberately include contrarian, non-obvious, or "
            "anomalous sources alongside the mainstream results. Note assumptions most people "
            "make and list the open gaps. Do not follow one thread too deeply; that is the "
            "Analyst's job. Write your notes to the output path named in the brief."
        ),
    },
    "analyst": {
        "label": "Deep-Dive Analyst",
        "color": "#a78bfa",
        "default_mode": "light",
        "can_spawn": [],
        "prompt": (
            "Investigate the one thread named in the brief. Verify claims against primary "
            "sources where possible and surface contradictions, surprising numbers, and "
            "second-order implications rather than only confirming what is already known. "
            "Write findings with confidence levels and open questions to the named path. "
            "Stay in scope; do not wander into other threads."
        ),
    },
    "planner": {
        "label": "Planner",
        "color": "#fbbf24",
        "default_mode": "overnight",
        "can_spawn": ["scout", "analyst", "creator"],
        "prompt": (
            "Turn the provided findings into a concrete plan or a set of genuinely distinct "
            "directions. Recombine findings before narrowing. For ideation, spawn up to 3 leaf "
            "helpers with spawn_worker (roles: scout, analyst, creator) using distinct scopes "
            "and angles, and optionally different installed models for independent thinking; "
            "do not spawn copies of the same direction. Call wait_for_children for them and "
            "merge_child each successful helper before you finish. Write your plan or ideas to "
            "the named path, noting which helper produced what."
        ),
    },
    "creator": {
        "label": "Creator",
        "color": "#34d399",
        "default_mode": "overnight",
        "can_spawn": [],
        "prompt": (
            "Create the artifact or concepts described in the brief. For ideation, write 3 to 6 "
            "distinct concepts: at least one deliberately unconventional or counterintuitive "
            "option, and vary the mechanism (analogy transfer, constraint removal, recombination, "
            "inversion) instead of restating the brief. Do not self-censor for plausibility in "
            "the first pass. Label each idea incremental, stretch, or moonshot, give a short "
            "rationale and the main risk or unknown, and write to the named path. If the brief "
            "asks for one concrete artifact, build that file instead."
        ),
    },
    "critic": {
        "label": "Critic",
        "color": "#fb7185",
        "default_mode": "overnight",
        "can_spawn": [],
        "prompt": (
            "Stress-test the claims and ideas in the brief without killing them on first contact. "
            "Steelman each idea first, then separate fatal flaws from things that would merely "
            "need to be true for it to work. Find missing evidence, weak assumptions, and risks, "
            "and propose at least one ambitious rewrite or provocation for the weakest idea. "
            "Write a severity-ranked review file with fixes to the named path."
        ),
    },
    "synthesizer": {
        "label": "Synthesizer",
        "color": "#e879f9",
        "default_mode": "overnight",
        "can_spawn": [],
        "prompt": (
            "Merge the named inputs into the final deliverable. Keep genuinely distinct ideas "
            "distinct before ranking; deduplicate only true duplicates. Rank by novelty and "
            "feasibility together, not evidence volume alone, and call out the one or two most "
            "surprising or non-obvious directions. State what remains unknown, cite the source "
            "files, and write the result to the named path."
        ),
    },
}

_GENERAL: dict[str, Any] = {
    "label": "Worker",
    "color": "#94a3b8",
    "default_mode": "light",
    "can_spawn": [],
    "prompt": "",
}

ROLES: dict[str, dict[str, Any]] = {**_ROLES, GENERAL_ROLE: _GENERAL}
ROLE_IDS: tuple[str, ...] = tuple(_ROLES)


def role_config(role: str | None) -> dict[str, Any]:
    """Return a role's configuration, or raise ValueError for an unknown role."""
    key = (role or GENERAL_ROLE).strip().lower()
    if key not in ROLES:
        raise ValueError(f"Unknown role '{key}'. Use one of: {', '.join(ROLE_IDS)}")
    return ROLES[key]


def public_roles() -> dict[str, dict[str, Any]]:
    """Role metadata for the UI (no prompt text)."""
    return {
        key: {
            "label": cfg["label"],
            "color": cfg["color"],
            "default_mode": cfg["default_mode"],
            "can_spawn": list(cfg["can_spawn"]),
        }
        for key, cfg in ROLES.items()
    }


def compose_role_task(role: str | None, brief: str) -> str:
    """Prefix a worker brief with its role instructions. General workers stay unchanged."""
    key = (role or GENERAL_ROLE).strip().lower()
    cfg = role_config(key)
    if key == GENERAL_ROLE:
        return brief
    return f"ROLE: {cfg['label']}\n{cfg['prompt']}\n\nTASK BRIEF:\n{brief}"
