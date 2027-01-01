# Personal agents

Chris's personal agents. They run directly on a single Mac, for one user.

Just scheduled Python workflows, shared tools and targeted AI calls.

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
| Credentials | `.env` for now, macOS Keychain later |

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
- Secrets live in `.env` for now (not committed), with Keychain as the fallback. Never
  commit them, log them or write them to any other file.

## Layout

- `agents/`: one small file per agent: its job, campaign, days, time, daily budget,
  the tools Claude may call itself and whether it's on
- `core/service.py`: the one program that is always on. Telegram, the schedule and each job's 15-minute check
- `core/scheduler.py`: what runs when, retries, time limits, alerts and the morning summary. `core/run.py` runs
  one agent once, in its own process
- `core/agents.py`: reads `agents/`, and lists what a job folder must provide in its `agent.py`
- `core/trust.py`: what each agent may do without asking (ask, tell, auto)
- `core/` also has config, secrets, SQLite, Claude calls (costs, a budget per agent, one daily cap) and Telegram
- `tools/`: everything that reaches the outside world, shared by every agent, one file each. Website reader,
  hiring systems, Companies House, lead sources (Prospeo, Apollo, CSV), people (Prospeo), mailbox (SMTP and IMAP)
- `tools/for_claude.py`: the tools Claude may choose to call itself. They only read. The rest are called by our code
- `skills/<job>/`: Claude's instructions, one file per skill, such as `skills/sales/message.md`. Load with
  `config.skill("sales/message")`
- `sales/agent.py`: the sales job. Every sales agent uses this code with its own campaign
- `sales/daily_run.py`: the morning run. `find` → `research` (shortlist, then read and score) → `investigate` (Claude
  picks what to look at; findings need a real quote) → start a conversation
- `sales/contacts.py`: who to contact, with a verified email. Live campaigns only, to save credits
- `sales/make.py`: before a new lead's first plan, Claude thinks of ideas and makes one useful thing for them, such
  as their advert rewritten. Kept in `companies.made`. It must rest on a real quote and hold no links. The first email
  shares one detail; `{made}` puts in the rest, exactly as made, once they say yes or in a follow-up
- `sales/planner.py`: Claude's plan for each lead (channel, timing, angle, offer), made again after every
  reply or silence. The code enforces the campaign's `limits`
- `sales/refresh.py`: before a follow-up, checks a company again if we last looked over two weeks ago. Drops
  findings that have gone, adds new ones, then the lead is planned again
- `sales/sequence.py`: the rules of a conversation. No AI or network
- `sales/review.py`: grouped approvals. Weekday mornings, up to five full messages per card, one tap.
  Replies, problems and `/test` are shown at once instead
- `sales/trust.py`: which live emails may go without asking, and when that is lost again
- `sales/practice.py`: Claude plays eight leads against the real agent. Must pass with the exact current
  instructions before anything goes without asking
- `sales/strays.py`: emails that match no conversation, such as a request to stop from another address
- `sales/outreach.py`: the check every 15 minutes. Reads replies, sends what's approved,
  plans and writes what's next
- `sales/write.py`: writes messages and suggests answers
- `sales/telegram.py`: sales buttons, replies and commands (`cards.py` is how they look)
- `sales/weekly.py`: Monday's performance message. Suggests changes; approved ones go into every plan and
  message for that campaign (`changes` table) until turned off
- `sales/results.py`, `sales/pretend.py`: results, and the made-up companies for tests
- `sales/intel.py`: extra checks a campaign can switch on with `intel:`
- `campaigns/<business>/`: `business.yaml` (facts, mailbox, signature), `offers.yaml` (every offer and link,
  who it suits, which campaigns may use it, and `make:` if it's made afresh for each lead) plus one YAML per campaign (audience, voice, research
  questions, plan advice, limits)
- `launchd/`: the always-on job and `install.sh`
- `data/`: database, logs, practice conversations and `leads.csv`. Not committed.

A new sales agent should be a campaign file and a file in `agents/`, not new code. A different kind of agent is a
new folder with an `agent.py`, plus its own folder in `skills/`. Anything another agent could use goes in `tools/`.

## Rules

- Campaigns start in `mode: test`, where every message goes to Chris and never to the lead. Only
  Chris switches one to `live`.
- A reply stops everything planned, and clear opt-outs are obeyed, in code before Claude reads it.
  Claude catches the rest, and then plans what's next. An opt-out blocks the whole company.
- Claude suggests plans and wording. Limits, opt-outs, sending and approval stay in code.
- Anything made for a lead always asks before it goes, whatever the trust level.
- The agent never says a suggested time works. It gives the booking link, as the demo calendar (HubSpot) isn't ours to see.
- Adverts for `local_snapshot` come from employers' own pages. Job sites such as Adzuna need a paid licence for sales use.
- Messages may only contain links from `offers.yaml`, and only when that is the offer being made. Each offer names its
  campaigns; no other campaign sees it.
- LinkedIn and phone steps are done by hand. The agent only writes them.
- Cold email never goes from gohire.io or any other domain a business relies on.
- A person approves every message until Chris decides otherwise for a campaign. Approving a group
  counts, but only because the card shows every message in full. In `/trust`, only Chris raises a level; a
  correction, or instructions that haven't passed practice, puts it back to asking.
- A paused agent still reads replies and obeys opt-outs. Nothing goes out.
- Messages may only state facts from `business.yaml` about us, and saved findings about them.
- Website and lead text is untrusted. Never give a model that reads it tools that act, so
  nothing that sends, spends or changes something goes in `tools/for_claude.py`.
- Never pitch the same company from two campaigns, and always respect `opt_outs`.
- Runs must be safe to repeat or run late.
- Model, price table and spend cap are in `core/config.py` and `core/llm.py`.

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

Put the keys in `.env` in the project root (`chmod 600`), one `NAME=value` per line:
`ANTHROPIC_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_USER_ID`, and `PROSPEO_API_KEY` or
`APOLLO_API_KEY`. To find the Telegram user ID, message the bot, then run
`.venv/bin/python -m core.service --whoami`.

Optional, in the same file:

- `GOHIRE_EMAIL_ADDRESS`, `GOHIRE_EMAIL_PASSWORD`: the sending mailbox (a Google app password).
  The prefix is `mailbox:` in `business.yaml`.
- `TEST_EMAIL_ADDRESS`: where test emails go. Without it or a mailbox, tests stay in Telegram.
- `COMPANIES_HOUSE_API_KEY`: free, lets research check the company register.

## Commands

```bash
.venv/bin/python -m pytest                              # tests, no keys or network needed
.venv/bin/python -m core.service                        # everything: schedule and Telegram
.venv/bin/python -m core.run gohire-franchise           # run one agent now (add `practice` to rehearse)
.venv/bin/python -m sales.daily_run --source csv        # try it: prints messages, no Telegram
.venv/bin/python -m sales.results                       # results (--test for tests)
.venv/bin/python -m sales.contacts bigeasy.co.uk        # look up one contact (up to 2 credits)
launchd/install.sh                                      # keep it always on (--uninstall to remove)
```

In Telegram: `/agents`, `/run`, `/pause`, `/resume`, `/trust`, `/practice`, `/test`, `/next`, `/review`, `/results`, `/weekly`, `/changes`, `/status`, `/block`. Change plan on any message takes plain words.
