# Blueprint pages

`gsd-cli docs` writes Markdown pages that show what each blueprint does, so the
team can read the policy without opening JSON.

```sh
gsd-cli docs            # write or update the pages
gsd-cli docs --check    # report drift, write nothing
gsd-cli docs --check --json
```

## What the pages show

The pages are written to `.gsd-cli/`:

- `README.md` is an index that compares the blueprints and lists the GSD
  version each runtime was read from.
- `<runtime>-<blueprint>.md` (for example `claude-low.md`) has one page per
  blueprint. Each has a Mermaid diagram of the GSD workflow showing which
  command starts which agent with which model and effort.

Models and efforts come from the same resolution a launch uses. The inputs are
`gsd-cli.config.json`, `.planning/config.default.json` (never the working
`.planning/config.json`) and the installed GSD. The command needs GSD 1.25.0 or
later for each runtime the policy defines, independent of `gsd.min_version`,
because it reads the installed GSD's capability registry.

## Commit `.gsd-cli/`

Commit `.gsd-cli/`. It is owned by `gsd-cli docs`: do not edit the pages by
hand, because the next run replaces them. Every page starts with an ownership
marker:

```text
<!-- gsd-cli docs: generated, do not edit. format=1 claude=X codex=Y -->
```

`format` is the page layout version; `claude` and `codex` are the GSD versions
the page was generated against. `gsd-cli docs` only overwrites or removes files
that carry the marker. Other files in `.gsd-cli/` are left alone.

## Regenerate after changes

Run `gsd-cli docs` and commit the result after any of these:

- you change `gsd-cli.config.json`
- you change `.planning/config.default.json`
- you update the installed GSD for either runtime

## What `--check` reports

`gsd-cli docs --check` writes nothing and exits 1 when the pages are stale:

| Reason | Meaning | Fix |
|---|---|---|
| `drift` | The committed pages differ from what the policy, tracked defaults and installed GSD produce | Run `gsd-cli docs` and commit |
| `gsd_version_mismatch` | The installed GSD version differs from the version recorded in the markers | Install the GSD version the team uses, or regenerate if the update was intended |

`gsd_version_mismatch` is the common CI failure: the pages were made against a
different GSD than the one installed on the runner. Pages are comparable only
across the same GSD version, so keep CI on the version your team uses.

## Keeping the pages current in CI

```yaml
name: blueprint-docs
on: [pull_request]

jobs:
  docs-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: "22"
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: pipx install gsd-workflow-cli
      # One install per runtime the policy defines. Pin the version and keep it
      # in step with the GSD your team uses.
      - run: npx -y --package=@opengsd/gsd-core@1.25.0 -- gsd-core --claude --global
      - run: npx -y --package=@opengsd/gsd-core@1.25.0 -- gsd-core --codex --global
      - run: gsd-cli docs --check
```

Drop the install line for a runtime your policy does not define. The installed
version is recorded in `~/.claude/gsd-core/VERSION` and
`~/.codex/gsd-core/VERSION`.
