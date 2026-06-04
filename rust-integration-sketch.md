# Rust integration sketch — `rtk reach`

This is the rough shape a Rust port would take inside the existing crate.
Nothing here is final — it's a starting point so a maintainer can evaluate
the contribution surface.

## Where it fits

```
src/
├── analytics/
│   ├── reach.rs        ← NEW: per-tool aggregation + report
│   └── mod.rs
├── discover/
│   └── provider.rs     ← MODIFY: add a sibling extractor that keeps
│                          non-Bash tool_use blocks
└── main.rs             ← MODIFY: register `Commands::Reach`
```

## Reusing existing code

`discover/provider.rs::ClaudeProvider` already does 90% of the work:

- `discover_sessions` — finds JSONL files, applies date and project filters.
- `extract_commands` — walks `tool_use` and `tool_result` blocks and
  matches by `tool_use_id`. Already used by `rtk discover` and
  `rtk session` (`analytics/session_cmd.rs`).

Inside `extract_commands` there's a line-level pre-filter:

```rust
// inside ClaudeProvider::extract_commands
if !line.contains("\"Bash\"") && !line.contains("\"tool_result\"") {
    continue;  // skip — saves CPU
}
```

This optimization is correct for `discover` / `session` but blocks any
tool other than Bash from being seen. The minimal change is to add a
sibling extractor that walks the same files without that filter:

```rust
// src/discover/provider.rs (new)
pub struct ToolResultExtract {
    pub tool_name: String,
    pub tool_use_id: String,
    pub bash_command: Option<String>,   // populated only when tool_name == "Bash"
    pub output_chars: usize,
    pub is_sidechain: bool,
    pub timestamp: Option<String>,
}

impl ClaudeProvider {
    /// Like `extract_commands` but emits one record per tool_result for
    /// every tool name, not just Bash.
    pub fn extract_tool_results(&self, path: &Path) -> Result<Vec<ToolResultExtract>>;
}
```

## New module: `analytics/reach.rs`

```rust
use crate::discover::provider::{ClaudeProvider, SessionProvider, ToolResultExtract};
use crate::discover::registry::{classify_command, Classification};

#[derive(Default)]
pub struct ReachStats {
    pub by_tool_chars: HashMap<String, usize>,
    pub by_tool_calls: HashMap<String, usize>,
    pub bash_rtk_wrapped: BashBucket,
    pub bash_rtk_coverable: BashBucket,
    pub bash_other: BashBucket,
}

#[derive(Default)]
pub struct BashBucket { pub chars: usize, pub calls: usize }

pub enum ReachBucket {
    RtkWrapped,
    RtkCoverable,
    BashOther,
    OutOfScope,
}

pub fn classify_record(rec: &ToolResultExtract) -> ReachBucket {
    if rec.tool_name != "Bash" {
        return ReachBucket::OutOfScope;
    }
    let cmd = rec.bash_command.as_deref().unwrap_or("");
    if cmd.trim_start().starts_with("rtk ") {
        return ReachBucket::RtkWrapped;
    }
    match classify_command(cmd) {
        Classification::Supported { .. } => ReachBucket::RtkCoverable,
        _ => ReachBucket::BashOther,
    }
}

pub fn aggregate(records: &[ToolResultExtract]) -> ReachStats { /* sum */ }

pub fn render(stats: &ReachStats, scope: &str) -> String { /* table */ }

pub fn run(args: ReachArgs) -> Result<()> {
    let provider = ClaudeProvider;
    let sessions = provider.discover_sessions(/* args */)?;
    let mut all = Vec::new();
    for s in sessions {
        all.extend(provider.extract_tool_results(&s.path)?);
    }
    println!("{}", render(&aggregate(&all), &args.scope_label()));
    Ok(())
}
```

The existing `Classification` enum in `discover/registry.rs` is already
used by `session_cmd.rs` (`Classification::Supported`, etc.). Rather than
adding `reach`-only variants to it, a separate `ReachBucket` enum in
`reach.rs` (as above) keeps `discover`'s classification decoupled from a
report-only consumer. Maintainer's call — either works.

## CLI registration

```rust
// src/main.rs
#[derive(Debug, Subcommand)]
enum Commands {
    // ... existing
    /// Show what fraction of Claude Code's input context RTK can reach
    Reach(ReachArgs),
}

#[derive(Debug, clap::Args)]
struct ReachArgs {
    /// Scan all projects (default: current cwd's project only)
    #[arg(short = 'a', long)]
    all: bool,

    /// Limit to sessions modified in the last N days
    #[arg(short = 's', long, default_value_t = 7)]
    since: u32,

    /// Filter sessions by file-path substring
    #[arg(short = 'p', long)]
    project: Option<String>,

    /// Output JSON instead of human-readable text
    #[arg(long)]
    json: bool,
}
```

## Tests

Reuse the JSONL fixtures in `provider.rs`'s tests (the same fixtures
`session_cmd.rs` exercises); add cases for:

- A session with mixed Bash + Read + Grep
- A session with Bash commands that are `rtk`-prefixed
- A session with sidechain (subagent) tool calls
- An empty session
- Edge case: `tool_result.content` being a string vs a list of blocks

## Behavioral parity with the Python prototype

The Python version's outputs and CLI flags are the contract. If the Rust
port matches them line-for-line, users can drop in the new binary without
script changes.

## Estimated effort

~150–250 lines of Rust + tests, given the existing infrastructure. Single
PR, no breaking changes.
