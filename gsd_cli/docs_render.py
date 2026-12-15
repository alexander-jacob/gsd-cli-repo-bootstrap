"""Render generated gsd-cli documentation pages from blueprint views."""
import re

from .docs import AgentView, BlueprintView, load_workflow
from .gsd_structure import Step

FORMAT = 1
MARKER_PREFIX = '<!-- gsd-cli docs: generated, do not edit.'
MARKER = re.compile(r'^<!-- gsd-cli docs: generated, do not edit\.((?: [a-z]+=[^\s=]+)+) -->$')
ESCAPE = str.maketrans({'"': '#quot;', '<': '#lt;', '>': '#gt;', '|': '#124;', '#': '#35;'})
GSD_DEFAULT = 'GSD default'
REVIEW_COMMAND = 'review'
CLASS_DEFS = (
    'classDef phase fill:#e8f0fe,stroke:#6b8fd6,color:#000',
    'classDef override fill:#fff3cd,stroke:#b8860b,color:#000',
    'classDef reviewer fill:#efe7fb,stroke:#8a63d2,color:#000',
    'classDef reviewer_optional fill:#efe7fb,stroke:#8a63d2,color:#000,stroke-dasharray: 4 4',
    'classDef skill fill:#fff,stroke:#999,color:#000',
    'classDef off fill:#f4f4f4,stroke:#aaa,color:#777,stroke-dasharray: 4 4',
)
LEGEND = ('Blue agents run at their phase default; yellow agents (★) have their own model or effort. '
          'Grey dashed steps are switched off in this project, with the switch named. '
          'Purple boxes are the cross-AI reviewers: solid ones are default reviewers, '
          'dashed ones run on request.')


def marker(versions: dict[str, str]) -> str:
    fields = ' '.join([f'format={FORMAT}'] + [f'{runtime}={version}' for runtime, version in versions.items()])
    return f'{MARKER_PREFIX} {fields} -->\n'


def parse_marker(text: str) -> dict[str, str] | None:
    match = MARKER.match(text.split('\n', 1)[0])
    if not match:
        return None
    return dict(field.split('=', 1) for field in match.group(1).split())


def page_name(runtime: str, blueprint: str) -> str:
    return f'{runtime}-{blueprint}.md'


def esc(text: str) -> str:
    return text.translate(ESCAPE)


def cell(text: str) -> str:
    return text.replace('|', '\\|')


def node_id(*parts: str) -> str:
    return '_'.join(re.sub(r'[^A-Za-z0-9]', '_', part) for part in parts)


def model_effort(agent: AgentView) -> str:
    if agent.model is None and agent.effort is None:
        return GSD_DEFAULT
    return f'{agent.model or GSD_DEFAULT} · {agent.effort or GSD_DEFAULT}'


def box_id(command: str) -> str:
    return command.split('-', 1)[0]


def box_title(command: str, produces: str | None) -> str:
    return f'/gsd-{command}' + (f' → {produces}' if produces else '')


class Diagram:
    def __init__(self, view: BlueprintView, workflow: dict):
        self.view = view
        self.switches = view.switches
        self.workflow = workflow
        self.core = {c['command']: {e['agent']: e for e in c['core']} for c in workflow['commands']}
        self.lines: list[str] = []
        self.box_classes: list[str] = []

    # --- steps and switches -------------------------------------------------

    def off_key(self, *conditions: str | None) -> str | None:
        for condition in conditions:
            if not self.switches.on(condition):
                key, _, value = condition.partition('=')
                return f'{key} is not {value}' if value else key
        return None

    def steps_at(self, point: str) -> list[Step]:
        seen, result = set(), []
        for step in self.view.structure.steps:
            key = (step.cap_id, step.agent, step.skill)
            if step.point == point and (step.agent or step.skill) and key not in seen:
                seen.add(key)
                result.append(step)
        return result

    def unplaced(self, prefix: str, placed: tuple[str, ...]) -> list[Step]:
        seen, result = set(), []
        for step in self.view.structure.steps:
            key = (step.point, step.cap_id, step.agent, step.skill)
            if (step.point.split(':', 1)[0] == prefix and step.point not in placed
                    and (step.agent or step.skill) and key not in seen):
                seen.add(key)
                result.append(step)
        return result

    # --- nodes --------------------------------------------------------------

    def agent(self, indent: str, node: str, name: str, note: str | None = None, off: str | None = None,
              plain_off: bool = False) -> str:
        agent = self.view.agents.get(name)
        if agent is None:
            label, style = f'{esc(name)}<br/>not in GSD catalog', 'off'
        else:
            label = f'{esc(name)}<br/>{esc(model_effort(agent))}'
            style = 'override' if agent.differs else 'phase'
        if note:
            label += f'<br/><i>{esc(note)}</i>'
        if off:
            label += f'<br/><i>off: {esc(off)}</i>'
        if off or plain_off:
            style = 'off'
        self.lines.append(f'{indent}{node}["{label}"]:::{style}')
        return node

    def core_agent(self, command: str, name: str, with_note: bool = True) -> str:
        entry = self.core.get(command, {}).get(name, {})
        note = entry.get('note') if with_note else None
        return self.agent('    ', node_id(box_id(command), name), name, note, self.off_key(entry.get('when')))

    def step(self, step: Step) -> str:
        scope = node_id(step.point)
        off = self.off_key(step.activation, step.when)
        if step.agent:
            return self.agent('    ', node_id(scope, step.agent), step.agent, off=off)
        box = node_id(scope, step.skill)
        title = esc(f'/gsd-{step.skill}') + (f'<br/><i>off: {esc(off)}</i>' if off else '')
        agents = self.view.structure.commands.get(step.skill, ())
        if not agents:
            self.lines.append(f'    {box}["{title}"]:::{"off" if off else "skill"}')
            return box
        self.lines.append(f'    subgraph {box}["{title}"]')
        for name in agents:
            self.agent('      ', node_id(box, name), name, plain_off=bool(off))
        self.lines.append('    end')
        self.box_classes.append(f'  class {box} {"off" if off else "skill"}')
        return box

    def edge(self, text: str) -> None:
        self.lines.append(f'  {text}')

    # --- command boxes ------------------------------------------------------

    def open_box(self, command: dict) -> None:
        self.lines.append(f'  subgraph {box_id(command["command"])}["{esc(box_title(command["command"], command["produces"]))}"]')

    def close_box(self, command: str) -> None:
        for name in self.also_started(command):
            self.agent('    ', node_id(box_id(command), name), name, 'also started')
        self.lines.append('  end')

    def also_started(self, command: str) -> list[str]:
        """Agents GSD credits to a command that neither its core table nor its steps draw."""
        drawn = set(self.core.get(command, {}))
        for step in self.view.structure.steps:
            if step.point.split(':', 1)[0] == box_id(command):
                drawn.add(step.agent)
                drawn.update(self.view.structure.commands.get(step.skill, ()) if step.skill else ())
        return [a for a in self.view.structure.commands.get(command, ()) if a not in drawn]

    def discuss(self, command: dict) -> None:
        self.open_box(command)
        for entry in command['core']:
            self.core_agent(command['command'], entry['agent'])
        for step in self.unplaced('discuss', ()):
            self.step(step)
        self.close_box(command['command'])

    def plan(self, command: dict) -> None:
        name = command['command']
        self.open_box(command)
        pre = [(self.step(s), s) for s in self.steps_at('plan:pre')]
        planner = self.core_agent(name, 'gsd-planner')
        checker = self.core_agent(name, 'gsd-plan-checker', with_note=False)
        for step in self.unplaced('plan', ('plan:pre',)):
            self.step(step)
        self.close_box(name)
        products = {p: node for node, s in pre for p in s.produces}
        for node, s in pre:
            for consumed in s.consumes:
                if consumed in products and products[consumed] != node:
                    self.edge(f'{products[consumed]} -->|{esc(consumed)}| {node}')
            if s.produces and self.off_key(s.activation, s.when):
                self.edge(f'{node} -.-> {planner}')
            else:
                for product in s.produces:
                    self.edge(f'{node} -->|{esc(product)}| {planner}')
        self.edge(f'{planner} --> {checker}')
        self.edge(f'{checker} -.->|revise, max 3| {planner}')

    def execute(self, command: dict) -> None:
        name = command['command']
        self.open_box(command)
        drift = self.core_agent(name, 'gsd-codebase-mapper')
        executor = self.core_agent(name, 'gsd-executor')
        wave_steps = self.steps_at('execute:wave:post')
        wave_keys = {(s.cap_id, s.agent, s.skill) for s in wave_steps}
        wave = [self.step(s) for s in wave_steps]
        post = [self.step(s) for s in self.steps_at('execute:post')
                if (s.cap_id, s.agent, s.skill) not in wave_keys]
        verifier = self.core_agent(name, 'gsd-verifier')
        for step in self.unplaced('execute', ('execute:wave:post', 'execute:post')):
            self.step(step)
        self.close_box(name)
        self.edge(f'{drift} -.-> {executor}')
        for node in wave:
            self.edge(f'{executor} -->|each wave| {node} --> {verifier}')
        for node in post:
            self.edge(f'{executor} --> {node} --> {verifier}')

    def verify(self, command: dict) -> None:
        name = command['command']
        self.open_box(command)
        pre = [self.step(s) for s in self.steps_at('verify:pre')]
        self.lines.append('    uat(["UAT conversation with you"])')
        planner = self.core_agent(name, 'gsd-planner')
        checker = self.core_agent(name, 'gsd-plan-checker')
        post = [self.step(s) for s in self.steps_at('verify:post')]
        for step in self.unplaced('verify', ('verify:pre', 'verify:post')):
            self.step(step)
        self.close_box(name)
        for node in pre:
            self.edge(f'{node} -.-> uat')
        self.edge(f'uat -->|gaps| {planner} --> {checker}')
        for node in post:
            self.edge(f'uat --> {node}')

    def ship(self, command: dict) -> None:
        self.open_box(command)
        for entry in command['core']:
            self.core_agent(command['command'], entry['agent'])
        steps = self.unplaced('ship', ())
        for step in steps:
            self.step(step)
        if not steps and not command['core'] and not self.also_started(command['command']):
            self.lines.append('    ship_none["no agents"]:::off')
        self.close_box(command['command'])

    def review(self) -> None:
        self.lines.append(f'  subgraph review["{esc(box_title(REVIEW_COMMAND, "REVIEWS.md"))}"]')
        for reviewer in self.view.reviewers:
            label = esc(reviewer.name) + '<br/>' + esc(f'{reviewer.cli} · {reviewer.model} · {reviewer.effort}')
            if reviewer.default:
                self.lines.append(f'    {node_id("rv", reviewer.name)}["{label}"]:::reviewer')
            else:
                self.lines.append(f'    {node_id("rv", reviewer.name)}["{label}<br/><i>on request</i>"]'
                                  ':::reviewer_optional')
        self.lines.append('  end')

    def render(self) -> list[str]:
        view = self.view
        session = esc(f'session · {view.session_model} · {view.session_effort}')
        self.lines += ['```mermaid', 'flowchart TB', f'  S(["{session}"])']
        for command in self.workflow['commands']:
            getattr(self, box_id(command['command']))(command)
        self.review()
        self.lines += ['  S --> discuss -->|CONTEXT.md| plan -->|PLAN.md| execute -->|SUMMARY.md| verify --> ship',
                       '  plan -.->|PLAN.md| review',
                       '  review -.->|"--reviews: replan"| plan']
        self.lines += [f'  {line}' for line in CLASS_DEFS]
        # A subgraph takes a class only when it comes after the classDef.
        self.lines += self.box_classes
        self.lines.append('```')
        return self.lines


def agent_cell(agent: AgentView) -> str:
    star = ' ★' if agent.differs else ''
    return f'`{agent.name}` {cell(model_effort(agent))}{star}'


def agents_table(view: BlueprintView) -> list[str]:
    order = {phase: index for index, phase in enumerate(view.phases)}
    agents = sorted(view.agents.values(),
                    key=lambda a: (a.phase is None, order.get(a.phase, len(order)), a.phase or '', a.name))
    lines = ['| Phase | Agent | Model | Effort | Set by |', '|---|---|---|---|---|']
    for a in agents:
        star = ' ★' if a.differs else ''
        lines.append(f'| {cell(a.phase or "—")} | `{a.name}`{star} | {cell(a.model or GSD_DEFAULT)} '
                     f'| {cell(a.effort or GSD_DEFAULT)} | {a.set_by} |')
    return lines


def other_commands(view: BlueprintView, workflow: dict) -> list[str]:
    structure = view.structure
    main = {c['command'] for c in workflow['commands']} | {REVIEW_COMMAND}
    skills = {s.skill for s in structure.steps if s.skill}
    rows = []
    for command in sorted(structure.commands):
        if command in main or command in skills:
            continue
        cells = [agent_cell(view.agents[a]) if a in view.agents else f'`{a}`' for a in structure.commands[command]]
        if cells:
            rows.append(f'| `/gsd-{command}` | ' + '<br>'.join(cells) + ' |')
    lines = ['## Other commands', '']
    lines += ['| Command | Agents |', '|---|---|'] + rows if rows else ['No other command starts agents.']
    started = {a for agents in structure.commands.values() for a in agents}
    started |= {s.agent for s in structure.steps if s.agent}
    started |= {e['agent'] for c in workflow['commands'] for e in c['core']}
    unstarted = sorted(set(view.agents) - started)
    if unstarted:
        lines += ['', 'Not started by any command: ' + ', '.join(f'`{a}`' for a in unstarted)]
    return lines


def navigation(view: BlueprintView, siblings: list[str]) -> str:
    links = [f'**{name}**' if name == view.name else f'[{name}]({page_name(view.runtime, name)})'
             for name in siblings]
    return f'[Index](README.md) · {view.runtime}: ' + ' · '.join(links)


def render_page(view: BlueprintView, siblings: list[str], versions: dict[str, str]) -> str:
    workflow = load_workflow()
    lines = [
        marker(versions).rstrip('\n'),
        f'# {view.runtime} {view.name}',
        '',
        navigation(view, siblings),
        '',
        f'Launch with `gsd-cli {view.runtime} {view.name}`. '
        f'Session: {view.session_model} · {view.session_effort}. GSD {view.structure.version}.',
        '',
        *Diagram(view, workflow).render(),
        '',
        LEGEND,
        '',
        '<details><summary>All agents</summary>',
        '',
        *agents_table(view),
        '',
        '</details>',
        '',
        *other_commands(view, workflow),
    ]
    return '\n'.join(lines) + '\n'


PHASE_ROWS = ('discuss', 'research', 'planning', 'execution', 'verification')
INDEX_INTRO = (
    'A blueprint is a named set of models and efforts for one runtime: the session, each GSD phase and the '
    'agents that deviate from their phase. Launch one with `gsd-cli claude high`; its page shows the '
    'workflow with the model and effort every agent runs at.\n\n'
    'These pages are generated by `gsd-cli docs`; do not edit them. Run `gsd-cli docs` to regenerate them.')
INDEX_NOTE = (
    '> [!NOTE]\n'
    "> \\* Agents that run with a different model or effort than their phase's default in that blueprint: "
    'the highlighted boxes in its diagram and the ★ rows in its agent table. '
    "The rest of its agents run exactly at their phase's model and effort.")


def phase_cell(view: BlueprintView, phase: str) -> str:
    entry = view.phases.get(phase)
    if not entry:
        return GSD_DEFAULT
    return f'{entry.get("model") or GSD_DEFAULT} · {entry.get("effort") or GSD_DEFAULT}'


def index_table(views: list[BlueprintView]) -> list[str]:
    header = '| | ' + ' | '.join(f'[`{cell(v.name)}`]({page_name(v.runtime, v.name)})' for v in views) + ' |'
    rows = [header, '|---|' + '---|' * len(views),
            '| session | ' + ' | '.join(cell(f'{v.session_model} · {v.session_effort}') for v in views) + ' |']
    for phase in PHASE_ROWS:
        rows.append(f'| {phase} | ' + ' | '.join(cell(phase_cell(v, phase)) for v in views) + ' |')
    counts = (str(sum(1 for a in v.agents.values() if a.differs)) for v in views)
    rows.append('| agents off phase default\\* | ' + ' | '.join(counts) + ' |')
    return rows


def render_index(views: list[BlueprintView], versions: dict[str, str]) -> str:
    runtimes = list(dict.fromkeys(v.runtime for v in views))
    lines = [marker(versions).rstrip('\n'), '# gsd-cli blueprints', '', INDEX_INTRO, '', '## Overview']
    for runtime in runtimes:
        lines += ['', f'### {runtime} blueprints', '', *index_table([v for v in views if v.runtime == runtime]),
                  '', INDEX_NOTE]
    lines.append('')
    lines += [f'- Built from GSD {versions[runtime]} ({runtime})' for runtime in runtimes]
    return '\n'.join(lines) + '\n'
