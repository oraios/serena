# Using Infistar Multi-Model API with Serena

Serena provides semantic code intelligence and editing tools over MCP, while your coding agent supplies the LLM that orchestrates those tools.
[Infistar](https://www.infistar.cc/register?aff=SERENA&ref_source=link) is a unified multi-model API gateway supporting OpenAI-, Anthropic-, and Gemini-compatible endpoints, allowing you to use multiple model providers through a single API key alongside Serena.

## Prerequisites

1. Create an Infistar account via the [Infistar registration page](https://www.infistar.cc/register?aff=SERENA&ref_source=link) and generate an API key in the console.
2. Install Serena and connect it to your MCP client by following [Connecting Your MCP Client](../02-usage/030_clients.md).

## Client Configuration

Choose the section matching the coding agent you use with Serena. Replace `YOUR_API_KEY` and any model placeholder with your Infistar API key and an exact model ID available to that key.

### Claude Code

Set the Anthropic-compatible base URL and token before launching `claude` (do **not** append `/v1`, as Claude Code appends the request path automatically):

```bash
export ANTHROPIC_BASE_URL="https://infistar.cc"
export ANTHROPIC_AUTH_TOKEN="YOUR_API_KEY"
claude
```

To persist the configuration across sessions, add the variables to `~/.claude/settings.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://infistar.cc",
    "ANTHROPIC_AUTH_TOKEN": "YOUR_API_KEY"
  }
}
```

If you have not connected Serena to Claude Code yet, run `serena setup claude-code` and confirm with `/mcp` inside Claude Code.

### Codex CLI

Export your Infistar API key in the shell where you run `codex`:

```bash
export INFISTAR_API_KEY="YOUR_API_KEY"
```

Then configure Infistar as a provider in `~/.codex/config.toml` using a Responses-compatible model ID:

```toml
model = "YOUR_EXACT_MODEL_ID"
model_provider = "infistar"

[model_providers.infistar]
name = "Infistar"
base_url = "https://infistar.cc/v1"
env_key = "INFISTAR_API_KEY"
wire_api = "responses"
```

### OpenCode

Run `opencode`, execute `/connect`, select **Other**, enter `infistar` as the provider ID, and provide your API key. Then add `opencode.json` to your project:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "infistar": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Infistar",
      "options": {
        "baseURL": "https://infistar.cc/v1"
      },
      "models": {
        "YOUR_EXACT_MODEL_ID": {
          "name": "YOUR_EXACT_MODEL_ID"
        }
      }
    }
  }
}
```

### Other OpenAI-Compatible Clients (Cursor, Cline, Roo Code, etc.)

For other MCP-enabled IDEs and coding extensions that support a custom OpenAI-compatible provider:

- **Base URL**: `https://infistar.cc/v1`
- **API Key**: your Infistar API key
- **Model ID**: an exact model ID available to your key (see [Infistar Models & Pricing](https://infistar.cc/pricing))

## Verification

1. Launch your coding agent in a project directory where Serena MCP is configured.
2. Verify that Serena's MCP server is connected (for example, `/mcp` in Claude Code) and run a read-only check prompt such as asking the agent to confirm connectivity without editing files.
3. Keep files containing your API key (such as `~/.claude/settings.json` or `.env`) out of version control.

For additional client guides and endpoint details, see the [Infistar documentation](https://doc.infistar.cc/en).
