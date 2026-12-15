"""Blueprint views for the generated gsd-cli documentation."""
import json
from dataclasses import dataclass
from importlib.resources import files
from typing import Literal

from . import policy
from .gsd_structure import GsdStructure, Step


@dataclass(frozen=True)
class AgentView:
    name: str
    phase: str | None
    model: str | None
    effort: str | None
    set_by: Literal['phase', 'agent']
    differs: bool


@dataclass(frozen=True)
class ReviewerView:
    name: str
    cli: str
    model: str
    effort: str
    default: bool


class Switches:
    """Workflow switch values from tracked defaults, GSD schema defaults, then fallbacks."""

    def __init__(self, defaults: dict, structure: GsdStructure, fallbacks: dict):
        self.defaults = defaults
        self.structure = structure
        self.fallbacks = fallbacks

    def value(self, key: str) -> object:
        node: object = self.defaults
        for part in key.split('.'):
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            return node
        if key in self.structure.schema_defaults:
            return self.structure.schema_defaults[key]
        return self.fallbacks.get(key)

    @staticmethod
    def text(value: object) -> str:
        return str(value).lower() if isinstance(value, bool) else str(value)

    def on(self, condition: str | None) -> bool:
        if condition is None:
            return True
        if '=' in condition:
            key, expected = condition.split('=', 1)
            value = self.value(key)
            return value is not None and self.text(value) == expected
        return bool(self.value(condition))

    def step_on(self, step: Step) -> bool:
        return self.on(step.activation) and self.on(step.when)


@dataclass(frozen=True)
class BlueprintView:
    runtime: str
    name: str
    session_model: str
    session_effort: str
    phases: dict[str, dict]
    agents: dict[str, AgentView]
    reviewers: tuple[ReviewerView, ...]
    structure: GsdStructure
    switches: Switches


def load_workflow() -> dict:
    return json.loads(files('gsd_cli').joinpath('data/docs-workflow.json').read_text(encoding='utf-8'))


def agent_view(name: str, agent: dict, phases: dict) -> AgentView:
    sources = (agent.get('model_source'), agent.get('effort_source'))
    set_by = 'agent' if any(s and '.agents.' in s for s in sources) else 'phase'
    model, effort = agent['model'], agent['effort']
    default = phases.get(agent['phase'], {})
    differs = model is not None and (model, effort) != (default.get('model'), default.get('effort'))
    return AgentView(name, agent['phase'], model, effort, set_by, differs)


def build_views(policy_data: dict, defaults: dict, structures: dict[str, GsdStructure],
                catalogs: dict[str, dict]) -> list[BlueprintView]:
    fallbacks = load_workflow()['fallbacks']
    views = []
    for runtime, section in policy_data['runtimes'].items():
        structure = structures[runtime]
        switches = Switches(defaults, structure, fallbacks)
        review = section['review']
        reviewers = tuple(ReviewerView(name, r['cli'], r['model'], review['effort'][r['cli']],
                                       name in review['default_reviewers'])
                          for name, r in review['reviewer_instances'].items())
        for name, blueprint in section['blueprints'].items():
            resolved = policy.resolve(policy_data, runtime, name, catalogs[runtime])
            phases = dict(blueprint['phases'])
            agents = {n: agent_view(n, a, phases) for n, a in resolved['agents'].items()}
            views.append(BlueprintView(runtime, name, blueprint['session']['model'],
                                       blueprint['session']['effort'], phases, agents, reviewers,
                                       structure, switches))
    return views
