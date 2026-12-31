import json

import pytest

from agentacct.client_usage import discover_openclaw_usage


def _turn(timestamp, entry_id=None, message_id=None):
    return {
        "type": "message",
        "id": entry_id,
        "message": {
            "role": "assistant",
            "id": message_id,
            "timestamp": timestamp,
            "model": "synthetic",
            "provider": "local",
            "usage": {"input": 100, "output": 10, "cacheRead": 3, "cacheWrite": 2, "cost": {"total": 0.25}},
        },
    }


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (_turn(1_800_000_000_100, "a"), _turn(1_800_000_000_900, "b")),
        (_turn(1_800_000_000_100, "a", "shared"), _turn(1_800_000_000_100, "b", "shared")),
        (_turn(1_800_000_000_100, message_id="a"), _turn(1_800_000_000_100, message_id="b")),
        (_turn(1_800_000_000_100, 0), _turn(1_800_000_000_100, 1)),
        (_turn(1_800_000_000_100), _turn(1_800_000_000_900)),
        (_turn("2027-01-15T08:00:00.100Z", []), _turn("2027-01-15T08:00:00.900Z", {})),
    ],
)
def test_openclaw_counts_distinct_turns_in_one_second_once(tmp_path, first, second):
    event = _discover(tmp_path, [first, second, first])
    assert (event.turn_count, event.input_tokens, event.output_tokens) == (2, 200, 20)
    assert (event.cache_read_input_tokens, event.cache_creation_input_tokens) == (6, 4)
    assert event.client_reported_cost_usd == 0.5
    assert event.started_at == 1_800_000_000


def test_openclaw_entry_replay_with_changed_timestamp_is_not_a_new_turn(tmp_path):
    event = _discover(tmp_path, [_turn(1_800_000_000_100, "a"), _turn(1_800_000_001_100, "a")])

    assert (event.turn_count, event.input_tokens, event.output_tokens) == (1, 100, 10)
    assert event.client_reported_cost_usd == 0.25


def _discover(tmp_path, rows):
    sessions = tmp_path / "agents" / "main" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "example.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    event, = discover_openclaw_usage(openclaw_home=tmp_path)
    return event
