"""How each campaign is doing.

    python -m sales.results            # live results
    python -m sales.results --test     # test conversations
"""

import argparse
import sqlite3

from core import config
from core.db import connect
from sales.cards import CHANNELS

ENOUGH = 100  # people contacted before comparing anything
EACH = 50     # messages or people in each half of a comparison
CLEAR = 2.0   # standard errors apart, so roughly a 1 in 20 chance of being luck
FEW_REPLIES, MANY_STOPS = 0.02, 0.03


def report(db: sqlite3.Connection, mode: str = "live") -> str:
    parts = [_campaign(db, name, mode) for name in config.campaign_ids()]
    parts = [part for part in parts if part]
    return "\n\n".join(parts) or f"No {'live ' if mode == 'live' else 'test '}messages sent yet."


def _campaign(db: sqlite3.Connection, campaign_id: str, mode: str) -> str:
    _, campaign = config.load_campaign(campaign_id)
    # One row per person contacted. Automatic replies don't count as replies.
    people = db.execute(
        "SELECT s.id, s.angle, s.outcome, s.stop_reason,"
        " EXISTS (SELECT 1 FROM messages r WHERE r.sequence_id = s.id AND r.direction = 'in'"
        "         AND COALESCE(r.intent, '') != 'out_of_office') AS replied"
        " FROM sequences s WHERE s.campaign = ? AND s.mode = ? AND EXISTS"
        " (SELECT 1 FROM messages m WHERE m.sequence_id = s.id AND m.direction = 'out' AND m.status = 'sent')",
        (campaign_id, mode)).fetchall()
    if not people:
        return ""
    total = len(people)

    def count(test) -> str:
        number = sum(1 for person in people if test(person))
        return f"{number} ({number / total:.0%})"

    lines = [f"📊 {campaign.name}{' (test)' if mode == 'test' else ''}", f"Contacted: {total}",
             f"Replied: {count(lambda p: p['replied'])}",
             f"Interested: {count(lambda p: p['outcome'] in ('interested', 'won'))}",
             f"Won ({campaign.win}): {count(lambda p: p['outcome'] == 'won')}",
             f"Bounced: {count(lambda p: p['stop_reason'] == 'bounced')}",
             f"Asked us to stop: {count(lambda p: p['stop_reason'] == 'opted out')}"]
    # A reply is credited to the message it answered.
    for title, column in (("By channel:", "channel"), ("By offer:", "offer")):
        lines += ["", title]
        for row in _by(db, campaign_id, mode, column):
            # Answers count for offers, as that's where most booking links are sent.
            name = CHANNELS.get(row["name"], (row["name"] or "none").replace("_", " "))
            lines.append(f"• {name}: {row['sent']} sent, {row['replies']} replied")
    lines += ["", "By angle:"]
    for angle in sorted({person["angle"] for person in people}):
        group = [person for person in people if person["angle"] == angle]
        lines.append(f"• {(angle or 'none').replace('_', ' ')}: {len(group)} contacted,"
                     f" {sum(p['replied'] for p in group)} replied,"
                     f" {sum(p['outcome'] in ('interested', 'won') for p in group)} interested")
    if total < ENOUGH:
        lines += ["", f"Too early to compare: wait for about {ENOUGH} people."]
    return "\n".join(lines)


def _by(db: sqlite3.Connection, campaign_id: str, mode: str, column: str) -> list[sqlite3.Row]:
    return db.execute(
        f"SELECT m.{column} AS name, COUNT(DISTINCT m.id) AS sent, COUNT(DISTINCT CASE WHEN"
        " COALESCE(r.intent, '') != 'out_of_office' THEN r.sequence_id END) AS replies FROM messages m"
        " JOIN sequences s ON s.id = m.sequence_id LEFT JOIN messages r ON r.reply_to = m.id AND r.direction = 'in'"
        " WHERE s.campaign = ? AND s.mode = ? AND m.direction = 'out' AND m.status = 'sent'"
        f"{' AND m.step IS NOT NULL' if column == 'channel' else ''} GROUP BY m.{column} ORDER BY sent DESC", (campaign_id, mode)).fetchall()


def week(db: sqlite3.Connection, campaign_id: str, mode: str) -> dict[str, int]:
    """What happened in the last 7 days."""
    row = db.execute(
        "SELECT COUNT(DISTINCT CASE WHEN m.direction = 'out' AND m.status = 'sent' THEN m.id END) AS sent,"
        " COUNT(DISTINCT CASE WHEN {got} THEN s.id END) AS replied,"
        " COUNT(DISTINCT CASE WHEN {got} AND s.outcome IN ('interested', 'won') THEN s.id END) AS interested,"
        " COUNT(DISTINCT CASE WHEN {got} AND s.outcome = 'won' THEN s.id END) AS won,"
        " COUNT(DISTINCT CASE WHEN {got} AND s.stop_reason = 'opted out' THEN s.id END) AS opted_out"
        " FROM messages m JOIN sequences s ON s.id = m.sequence_id WHERE s.campaign = ? AND s.mode = ?"
        " AND m.handled_at > datetime('now', '-7 days')".format(
            got="m.direction = 'in' AND COALESCE(m.intent, '') != 'out_of_office'"), (campaign_id, mode)).fetchone()
    return dict(row)


def differences(db: sqlite3.Connection, campaign_id: str, mode: str) -> list[str]:
    """Angles, offers and channels that clearly get more or fewer replies than the rest. Usually none."""
    found = []
    angles = db.execute(
        "SELECT s.angle AS name, COUNT(*) AS sent, SUM(EXISTS (SELECT 1 FROM messages r WHERE r.sequence_id = s.id"
        " AND r.direction = 'in' AND COALESCE(r.intent, '') != 'out_of_office')) AS replies FROM sequences s"
        " WHERE s.campaign = ? AND s.mode = ? AND EXISTS (SELECT 1 FROM messages m WHERE m.sequence_id = s.id"
        " AND m.direction = 'out' AND m.status = 'sent') GROUP BY s.angle", (campaign_id, mode)).fetchall()
    for kind, rows in (("angle", angles), ("offer", _by(db, campaign_id, mode, "offer")),
                       ("channel", _by(db, campaign_id, mode, "channel"))):
        sent, replies = sum(row["sent"] for row in rows), sum(row["replies"] for row in rows)
        for row in rows:
            others = sent - row["sent"]
            if min(row["sent"], others) < EACH or not 0 < replies < sent:
                continue
            here, there, overall = row["replies"] / row["sent"], (replies - row["replies"]) / others, replies / sent
            error = (overall * (1 - overall) * (1 / row["sent"] + 1 / others)) ** 0.5
            if abs(here - there) >= CLEAR * error:
                name = CHANNELS.get(row["name"], (row["name"] or "none").replace("_", " "))
                found.append(f"{kind.capitalize()} '{name}' is getting {'more' if here > there else 'fewer'} replies:"
                             f" {here:.0%} of {row['sent']}, against {there:.0%} of {others} for the rest")
    return found


def warnings(db: sqlite3.Connection, campaign_id: str, mode: str) -> list[str]:
    """Signs the whole campaign isn't working, once enough people have been contacted."""
    total, replied, stopped = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(EXISTS (SELECT 1 FROM messages r WHERE r.sequence_id = s.id AND r.direction = 'in'"
        " AND COALESCE(r.intent, '') != 'out_of_office')), 0), COALESCE(SUM(s.stop_reason = 'opted out'), 0)"
        " FROM sequences s WHERE s.campaign = ? AND s.mode = ? AND EXISTS (SELECT 1 FROM messages m"
        " WHERE m.sequence_id = s.id AND m.direction = 'out' AND m.status = 'sent')", (campaign_id, mode)).fetchone()
    if total < ENOUGH:
        return []
    found = []
    if replied / total < FEW_REPLIES:
        found.append(f"Only {replied} of {total} people have replied. The audience or the message probably needs to change.")
    if stopped / total > MANY_STOPS:
        found.append(f"{stopped} of {total} people asked us to stop, which is high.")
    return found


def learned(db: sqlite3.Connection, campaign_id: str) -> str:
    """Live results for Claude to plan with."""
    return _campaign(db, campaign_id, "live") or "No live results yet."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Show campaign results.")
    parser.add_argument("--test", action="store_true", help="test conversations instead of live ones")
    print(report(connect(config.DB_PATH), "test" if parser.parse_args().test else "live"))
