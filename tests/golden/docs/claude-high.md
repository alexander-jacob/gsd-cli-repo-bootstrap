<!-- gsd-cli docs: generated, do not edit. format=1 claude=1.25.0 codex=1.25.0 -->
# claude high

[Index](README.md) · claude: **high** · [medium](claude-medium.md) · [low](claude-low.md)

Launch with `gsd-cli claude high`. Session: claude-fable-5-2 · high. GSD 1.25.0.

```mermaid
flowchart TB
  S(["session · claude-fable-5-2 · high"])
  subgraph discuss["/gsd-discuss-phase → CONTEXT.md"]
    discuss_gsd_assumptions_analyzer["gsd-assumptions-analyzer<br/>fable · high<br/><i>assumptions mode</i><br/><i>off: workflow.discuss_mode is not assumptions</i>"]:::off
    discuss_gsd_advisor_researcher["gsd-advisor-researcher<br/>fable · high<br/><i>advisor mode, when USER-PROFILE.md exists</i>"]:::phase
  end
  subgraph plan["/gsd-plan-phase → PLAN.md"]
    plan_pre_gsd_phase_researcher["gsd-phase-researcher<br/>fable · high"]:::phase
    subgraph plan_pre_ui_phase["/gsd-ui-phase"]
      plan_pre_ui_phase_gsd_ui_researcher["gsd-ui-researcher<br/>fable · high"]:::phase
    end
    plan_pre_gsd_pattern_mapper["gsd-pattern-mapper<br/>opus · medium"]:::override
    plan_gsd_planner["gsd-planner<br/>fable · high"]:::phase
    plan_gsd_plan_checker["gsd-plan-checker<br/>fable · high<br/><i>off: workflow.plan_check</i>"]:::off
  end
  plan_pre_gsd_phase_researcher -->|RESEARCH.md| plan_gsd_planner
  plan_pre_ui_phase -->|UI-SPEC.md| plan_gsd_planner
  plan_pre_gsd_phase_researcher -->|RESEARCH.md| plan_pre_gsd_pattern_mapper
  plan_pre_gsd_pattern_mapper -->|PATTERNS.md| plan_gsd_planner
  plan_gsd_planner --> plan_gsd_plan_checker
  plan_gsd_plan_checker -.->|revise, max 3| plan_gsd_planner
  subgraph execute["/gsd-execute-phase → SUMMARY.md"]
    execute_gsd_codebase_mapper["gsd-codebase-mapper<br/>opus · medium<br/><i>drift gate</i>"]:::override
    execute_gsd_executor["gsd-executor<br/>fable · high<br/><i>per plan, in waves</i>"]:::phase
    subgraph execute_wave_post_code_review["/gsd-code-review"]
      execute_wave_post_code_review_gsd_code_reviewer["gsd-code-reviewer<br/>fable · high"]:::phase
    end
    execute_gsd_verifier["gsd-verifier<br/>fable · high<br/><i>phase goal</i>"]:::phase
  end
  execute_gsd_codebase_mapper -.-> execute_gsd_executor
  execute_gsd_executor -->|each wave| execute_wave_post_code_review --> execute_gsd_verifier
  subgraph verify["/gsd-verify-work → UAT.md"]
    verify_pre_gsd_behavior_verifier["gsd-behavior-verifier<br/>fable · high<br/><i>off: workflow.deep_verify</i>"]:::off
    uat(["UAT conversation with you"])
    verify_gsd_planner["gsd-planner<br/>fable · high<br/><i>gap plans</i>"]:::phase
    verify_gsd_plan_checker["gsd-plan-checker<br/>fable · high<br/><i>gap plans</i>"]:::phase
    verify_gsd_debugger["gsd-debugger<br/>fable · high<br/><i>also started</i>"]:::phase
  end
  verify_pre_gsd_behavior_verifier -.-> uat
  uat -->|gaps| verify_gsd_planner --> verify_gsd_plan_checker
  subgraph ship["/gsd-ship"]
    ship_post_gsd_mempalace_curator["gsd-mempalace-curator<br/>sonnet · high<br/><i>off: mempalace.enabled</i>"]:::off
  end
  subgraph review["/gsd-review → REVIEWS.md"]
    rv_fable_review["fable-review<br/>claude · claude-fable-5-2 · high<br/><i>on request</i>"]:::reviewer_optional
    rv_astra_review["astra-review<br/>codex · gpt-6-astra · high"]:::reviewer
    rv_grok_review["grok-review<br/>opencode · openrouter/x-ai/grok-4.7 · high"]:::reviewer
    rv_gemini_review["gemini-review<br/>opencode · openrouter/google/gemini-4-carbon · high"]:::reviewer
    rv_deepseek_review["deepseek-review<br/>opencode · openrouter/deepseek/deepseek-v4.1-flash-1017 · high<br/><i>on request</i>"]:::reviewer_optional
  end
  S --> discuss -->|CONTEXT.md| plan -->|PLAN.md| execute -->|SUMMARY.md| verify --> ship
  plan -.->|PLAN.md| review
  review -.->|"--reviews: replan"| plan
  classDef phase fill:#e8f0fe,stroke:#6b8fd6,color:#000
  classDef override fill:#fff3cd,stroke:#b8860b,color:#000
  classDef reviewer fill:#efe7fb,stroke:#8a63d2,color:#000
  classDef reviewer_optional fill:#efe7fb,stroke:#8a63d2,color:#000,stroke-dasharray: 4 4
  classDef skill fill:#fff,stroke:#999,color:#000
  classDef off fill:#f4f4f4,stroke:#aaa,color:#777,stroke-dasharray: 4 4
  class plan_pre_ui_phase skill
  class execute_wave_post_code_review skill
```

Blue agents run at their phase default; yellow agents (★) have their own model or effort. Grey dashed steps are switched off in this project, with the switch named. Purple boxes are the cross-AI reviewers: solid ones are default reviewers, dashed ones run on request.

<details><summary>All agents</summary>

| Phase | Agent | Model | Effort | Set by |
|---|---|---|---|---|
| planning | `gsd-pattern-mapper` ★ | opus | medium | agent |
| planning | `gsd-planner` | fable | high | agent |
| planning | `gsd-roadmapper` | fable | high | agent |
| discuss | `gsd-assumptions-analyzer` | fable | high | agent |
| research | `gsd-advisor-researcher` | fable | high | phase |
| research | `gsd-codebase-mapper` ★ | opus | medium | agent |
| research | `gsd-doc-classifier` ★ | sonnet | low | agent |
| research | `gsd-intel-updater` ★ | opus | medium | agent |
| research | `gsd-mempalace-curator` ★ | sonnet | high | agent |
| research | `gsd-phase-researcher` | fable | high | phase |
| research | `gsd-research-synthesizer` ★ | opus | high | agent |
| research | `gsd-ui-researcher` | fable | high | phase |
| research | `gsd-user-profiler` ★ | sonnet | medium | agent |
| execution | `gsd-debug-session-manager` | fable | high | phase |
| execution | `gsd-debugger` | fable | high | agent |
| execution | `gsd-executor` | fable | high | phase |
| verification | `gsd-behavior-verifier` | fable | high | phase |
| verification | `gsd-code-reviewer` | fable | high | phase |
| verification | `gsd-doc-verifier` ★ | opus | medium | agent |
| verification | `gsd-integration-checker` ★ | opus | high | agent |
| verification | `gsd-nyquist-auditor` ★ | opus | high | agent |
| verification | `gsd-plan-checker` | fable | high | agent |
| verification | `gsd-security-auditor` | fable | high | agent |
| verification | `gsd-ui-checker` | fable | high | phase |
| verification | `gsd-verifier` | fable | high | phase |

</details>

## Other commands

| Command | Agents |
|---|---|
| `/gsd-map-codebase` | `gsd-codebase-mapper` opus · medium ★ |
| `/gsd-new-project` | `gsd-roadmapper` fable · high |

Not started by any command: `gsd-debug-session-manager`, `gsd-doc-classifier`, `gsd-doc-verifier`, `gsd-integration-checker`, `gsd-intel-updater`, `gsd-nyquist-auditor`, `gsd-research-synthesizer`, `gsd-security-auditor`, `gsd-ui-checker`, `gsd-user-profiler`
