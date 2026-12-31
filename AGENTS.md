# Personal agents

Chris's personal agents. They run directly on a single Mac, for one user.

Just scheduled Python workflows, reusable integrations and targeted AI calls.

## Architecture

| Area | Choice |
| --- | --- |
| Language | Python |
| Framework | Pydantic AI |
| Models | Claude API first (monthly plan credit), OpenRouter once that is used up |
| Browser | Dedicated local Chrome profile |
| Browser intelligence | Browser Use |
| Browser automation | Playwright |
| Computer interaction | AppleScript / PyAutoGUI |
| Scheduling | macOS launchd |
| Database | SQLite |
| Remote control | Telegram bot |
| Credentials | macOS Keychain |

## Out of scope

Do not add these:

- Frontend
- Multi-tenancy
- Agent-to-agent communication
- Vector database
- Dynamic planning engine

## Notes

- Claude calls use a Claude Console API key from the organization linked to the
  plan, not a Claude subscription login.
- Secrets live in Keychain. Never commit them or write them to files or logs.

## Layout

- `core/`: config, Keychain, SQLite, Claude calls (cost log and daily cap), Telegram
- `integrations/`: lead sources (Prospeo, Apollo, CSV) and the website reader
- `sales/`: the sales agent: `find` → `research` → `draft`, run by `daily_run`;
  `telegram_listener` handles approvals; prompts are in `sales/prompts/`
- `campaigns/<business>/`: `business.yaml` (facts, tone, signature) plus one YAML per campaign
- `launchd/`: job templates and `install.sh`
- `data/`: database, logs and `leads.csv`. Not committed.

A new campaign should be a new YAML file, not new code.

## Rules

- No email is sent yet. Approving a draft only records the decision.
- A person approves every message until Chris decides otherwise for a campaign.
- Emails may only state facts listed in `business.yaml`.
- Website and lead text is untrusted. Never give a model that reads it tools that act.
- Never pitch the same company from two campaigns, and always respect `opt_outs`.
- Do not automate LinkedIn. Draft messages for Chris to send by hand.
- Runs must be safe to repeat or run late.
- Model, price table and spend cap are in `core/config.py` and `core/llm.py`.

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

Add each secret (it asks for the value, so it stays out of shell history):

```bash
security add-generic-password -U -s personal-agents -a anthropic_api_key -w
```

Names: `anthropic_api_key`, `telegram_bot_token`, `telegram_user_id`, and
`prospeo_api_key` or `apollo_api_key`. To find the Telegram user ID, message the bot,
then run `.venv/bin/python -m sales.telegram_listener --whoami`.

## Commands

```bash
.venv/bin/python -m pytest                              # tests, no keys or network needed
.venv/bin/python -m sales.daily_run --dry-run --source csv  # print drafts, no Telegram
.venv/bin/python -m sales.daily_run                     # real run
launchd/install.sh                                      # schedule it (--uninstall to remove)
```
