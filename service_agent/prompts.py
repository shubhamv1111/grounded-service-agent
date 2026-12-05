"""Versioned prompt files. Every LLM call records name@version#sha so a trace or an eval result
always says exactly which prompt text produced it."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    text: str

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:10]

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}#{self.sha}"

    def render(self, **values: str) -> str:
        out = self.text
        for k, v in values.items():
            out = out.replace("{{" + k + "}}", v)
        return out


class PromptRegistry:
    def __init__(self, prompts_dir: Path, active: dict[str, str]):
        self.prompts = {name: Prompt(name, ver, (prompts_dir / f"{name}.{ver}.txt").read_text(encoding="utf-8"))
                        for name, ver in active.items()}

    def get(self, name: str) -> Prompt:
        return self.prompts[name]

    def refs(self) -> dict[str, str]:
        return {n: p.ref for n, p in self.prompts.items()}
