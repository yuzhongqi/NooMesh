# What We Learned

Open **What We Learned** in the macOS menu bar or Windows tray. The overview automatically shows a headline and count for the primary workspace. Open the dedicated view, switch workspaces, choose today or the last seven days, then filter by topic. Each lesson links to its original record. Copying a question prepares a prompt. You decide which agent receives it.

The learning home uses local midnight and the preceding six calendar days for the weekly view. The existing learning digest keeps its rolling 24-hour and 168-hour windows. New and revised Memos and locally checked observations count toward the list. A retrieval or a background source refresh does not create another lesson. The home shows the most recent 100 records. Use the full catalog for older records.

## Try the offline page

Run this from a checkout. The example creates a new standalone HTML file using seven synthetic lessons and a sample author-reviewed explanation. It uses a temporary store and makes no model requests.

```sh
python3 -m examples.teaching_demo --output "$HOME/noomesh-teaching.html"
```

To read an existing workspace, replace `example/generic` in these examples with the registered workspace ID. The interactive page works offline. The native view and local HTML file present the same source records and explanations.

```sh
llr learning-home --workspace example/generic --days 1
llr learning-open --workspace example/generic --days 7
llr learning-open --workspace example/generic --no-open
```

The last command returns the generated file path without opening a browser. Reopen the page to update a snapshot. NooMesh replaces one private HTML file per workspace. Forgetting the workspace removes that file, cached explanations and model preferences. Copies you export elsewhere remain yours to manage.

## How a lesson works

1. **Read the record.** The default view uses local topic rules in Chinese and English. Tags carry more weight than titles, followed by context and advice. The topics cover architecture, performance, debugging, state, testing, builds, product experience and other work. A category is a navigation aid.
2. **Compare.** Local prompts pair examples from a shared topic. Open the numbered references to compare their original conditions. The deterministic guidance is an exercise. A shared topic does not establish a common cause.
3. **Explain.** Optional AI explanations propose a plausible mechanism, a conditional principle, a concrete exercise and a follow-up question. The source indexes must refer to eligible records. Recheck every hypothesis against the actual work.
4. **Practice.** Answer the question before expanding the source. Ask what would change the result. If an explanation is wrong, flag the original Memo for correction. Held records remain readable but cannot be teaching sources. Drifted, expired or missing evidence cannot supply a new explanation.

## Teach with your current agent

Ask the agent to use `local_learning_explore` to explain a lesson, give a counterexample and check your reasoning. The MCP tool is read-only. It returns a bounded, numbered brief from one workspace. An optional `subject` focuses on a single record. The selected agent may send that brief to its configured provider, so choose a suitable agent for the workspace.

```sh
llr learning-explore --workspace example/generic --days 7
llr learning-explore --workspace example/generic --days 7 --subject language
```

To retain an explanation, review the proposed JSON first. Use the exact workspace, days, revision and optional subject from the brief. Reference its **one-based** source numbers. The sample below assumes two English records. Use Chinese for Chinese source titles. Each explanation must express uncertainty and include a question. Keep identifying or sensitive information out of it.

```json
{
  "workspace": "example/generic",
  "days": 7,
  "revision": "replace-with-the-revision-from-learning-explore",
  "headline": "Which component owns a preference cache?",
  "insights": [{
    "title": "Check what survives an account switch",
    "why": "The cache may live longer than the active session.",
    "principle": "Scope account preferences to the session unless the setting belongs to the device.",
    "try_next": "Switch between two accounts with different settings and compare the values.",
    "question": "Which setting should stay unchanged?",
    "sources": [1, 2]
  }]
}
```

```sh
llr learning-save "$HOME/reviewed-explanation.json" --workspace example/generic --approve
```

Each save creates a source-bound [history entry](study.md). Matching reviewed explanations take precedence over automated suggestions. A source change makes the old explanation ineligible. Saving an explanation never publishes a Memo, changes a claim, confers evidence or trains a model.

## Optional local model for Dream

Model access starts disabled. For hands-off synthesis, first choose a trusted local Ollama service and a locally installed chat model. The user is responsible for the server and model on this computer. NooMesh never installs a model, accepts remote URLs or selects a cloud fallback. Check the [Ollama local-only setting](https://docs.ollama.com/faq) and [chat protocol](https://docs.ollama.com/api/chat) before enabling it. Use the actual local model name in place of the example below.

```sh
llr learning-model --workspace example/generic --model qwen3:4b --port 11434 --approve
llr learning-generate --workspace example/generic --days 7 --approve
llr learning-model --workspace example/generic --disable --approve
```

- Configuration applies to one workspace. An explicitly selected [Codex or Copilot host](host-dream.md) takes precedence over automatic local inference. If idle Auto-Dream is enabled for that workspace, generation can run during the existing idle pass, with at most one automatic attempt per local date. It uses the week when fewer than two eligible records are available today. There is no separate always-on scheduler or external notification. The header and local prompts refresh independently when you work.
- A manual generation also requires approval. The ordinary `dream-pass` command, read-only MCP tools, page rendering and HUD polling do not initiate model work.
- The adapter checks local model metadata on `127.0.0.1` before sending up to eight short records to the chat endpoint. It excludes IDs, paths, raw traces and verification fields. Authored summaries can still be sensitive. Use a trusted local server and review what you record.
- One request budget covers metadata and generation for 30 seconds. Failed preflight, timeouts, invalid references, truncated responses or rejected prose leave the offline view available. The receipt distinguishes an attempted generation from a successful response. Unchanged inputs can reuse a cached explanation. Changing or disabling the model clears that model's local cache. The existing reader-approved teaching notes remain separate.
