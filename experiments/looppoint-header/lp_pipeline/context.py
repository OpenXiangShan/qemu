"""Explicit values passed between the four analysis stages."""
from dataclasses import dataclass, field
from pathlib import Path

@dataclass
class AnalysisContext:
    static: Path
    prepared: Path
    prepared_static: Path
    base: Path
    firmware: Path
    mapping: dict
    text: str
    model: dict
    code_identity: dict = field(default_factory=dict)
    inventory: dict = field(default_factory=dict)
    observed_edges: set | None = None
    runtime_plan: dict = field(default_factory=dict)
    candidates: dict = field(default_factory=dict)
    polls: Path | None = None
    marks: dict = field(default_factory=dict)
    profiles: list = field(default_factory=list)
    classification: dict = field(default_factory=dict)
    audit: dict = field(default_factory=dict)
    output: Path | None = None
    changed: bool = False
