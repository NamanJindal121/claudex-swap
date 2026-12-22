# Security

claudex-swap stores login credentials. If you find a flaw in how it stores, moves or exposes them, please report it privately and not in a public issue.

## What the tool can access

Claudex-Swap is an independent local tool, not endorsed by either provider. It can read, copy and replace login credentials. Use only your own authorized accounts. Protect the entire account store, backups and exports. Names, emails, aliases and workspace IDs can appear in output, JSON and logs. Redact those before sharing diagnostics. Do not paste credential files into issues.

- Claude Code: the live file is normally `~/.claude/.credentials.json` (or under `CLAUDE_CONFIG_DIR`); macOS uses Keychain. See [backup locations](README.md#data-locations). Treat `credentials/*.enc` and recovery copies as secrets, including macOS file fallbacks. Do not assume the extension means encryption.
- Codex: [live and inactive file locations](docs/codex.md#storage-and-concurrency). These are plaintext. Keep them out of synced or shared folders. Switching is not conversation isolation.
- [Uninstalling without deleting logins](README.md#uninstall) leaves these stores intact. Stop background clients before changing tools.

## Network requests

Claudex-Swap reads provider data directly over HTTPS. These are not offline counters. Live views can repeat requests. The installed CLIs and browser handle their own authentication, sessions, updates and any configured integrations separately.

| Destination | Purpose and data |
|---|---|
| `https://chatgpt.com/backend-api/wham/usage` | ChatGPT quota windows. Sends the account's bearer access token and workspace ID, not a refresh token or API key. |
| `https://auth.openai.com/oauth/token` | Renew an expired saved ChatGPT login for Codex, using its refresh token. The login in use is left to Codex. If the new login can't be saved, it is kept in that account's private folder until it can. The new login replaces the old one in the same file. |
| `https://api.anthropic.com/api/oauth/usage` | Claude usage windows with a bearer credential. |
| `https://api.anthropic.com/api/oauth/profile` | Claude account identity and plan with a bearer credential. |
| `https://api.anthropic.com/v1/messages` | Claude rate-limit probes can send a fixed test message requesting one output token. These are real model requests and may consume quota. |
| `https://platform.claude.com/v1/oauth/token` | Refresh eligible Claude OAuth credentials using a refresh token. |
| `https://pypi.org/pypi/claudex-swap/json` | Look up the newest Claudex-Swap release, about once a day and without account data. In an installation by uv, uv asks the configured package index instead. `cswap config set updates.check false` turns this off. |

Installing or upgrading contacts the configured Python package index, and GitHub for a Git-based installation. Verify the package name, or the repository and release, before installing.

## Provider restrictions

These integrations depend on internal interfaces, not guaranteed public billing APIs. An unavailable reading is not zero usage. A working endpoint is not permission to use it. Do not share accounts or bypass rate limits. Review employer and workspace policies as well as the terms applicable to your plan.

- [Anthropic consumer terms](https://www.anthropic.com/legal/consumer-terms) restrict automated access. [Claude Code authentication rules](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use) restrict third-party handling of Claude.ai credentials and session tokens. The distinction between signing in through the official CLI and separately storing or using its tokens matters here.
- [OpenAI terms](https://openai.com/policies/terms-of-use/) restrict automated extraction, account sharing and circumvention. The ChatGPT usage endpoint is internal. Permission for third-party polling has not been established.

## Reporting a vulnerability

Use **Security → Report a vulnerability** in this repository if available. Otherwise, ask the maintainer for a private channel without posting details of the vulnerability.

Say which cswap version and operating system you used and how to reproduce the problem. Do not include a token, an API key or the contents of a credential file.

## What is not a vulnerability

A program that runs as your own user can read the credentials cswap stores. The same is true of the login Claude Code keeps for itself, and cswap does not try to protect against it.

For non-security bugs, use the bug report form in this repository.
