"""Slackの回答のボタン(評価・担当者に聞く)。"""
import json
from urllib.parse import urlencode

import pytest

from app.config import get_settings
from app.db import database
from app.services import escalation_service, slack_action_service, slack_service
from tests.test_slack import _link, _mention, _post, _sign, env  # noqa: F401  (envはfixture)


@pytest.fixture()
def buttons(env, monkeypatch):  # noqa: F811
    admin, posted, emails = env
    blocks, replies = [], []
    monkeypatch.setattr(slack_service, "post_message",
                        lambda ch, text, thread_ts=None, blocks=None, _sink=blocks: _sink.append(blocks))
    monkeypatch.setattr(slack_action_service, "_respond", lambda url, text, thread_ts: replies.append(text))
    monkeypatch.setattr(escalation_service, "enabled", lambda: True)
    monkeypatch.setattr(escalation_service, "_send", lambda esc: (["Slack"], {}))
    _link(admin)
    return admin, blocks, replies, emails


def _click(client, action_id, value, user="U1", signed=True):
    payload = {"type": "block_actions", "user": {"id": user}, "response_url": "https://hooks.slack.com/actions/x",
               "actions": [{"action_id": action_id, "value": str(value)}]}
    body = urlencode({"payload": json.dumps(payload)}).encode()
    return client.post("/api/slack/interactions", content=body, headers=_sign(body if signed else b"other"))


def _ask(admin, blocks):
    _post(admin, _mention())
    return [b["action_id"] for b in blocks[-1][1]["elements"]], int(blocks[-1][1]["elements"][0]["value"])


def _one(sql):
    with database.get_connection() as c:
        return c.execute(sql).fetchone()


def test_answer_has_buttons_and_rating_is_saved(buttons):
    admin, blocks, replies, _ = buttons
    ids, history_id = _ask(admin, blocks)
    assert ids == ["answer_good", "answer_bad", "answer_escalate"]
    assert _click(admin, "answer_bad", history_id).status_code == 200
    assert _one("SELECT rating FROM chat_history")["rating"] == -1 and "役に立たなかった" in replies[-1]
    _click(admin, "answer_good", history_id)
    assert _one("SELECT rating FROM chat_history")["rating"] == 1


def test_escalate_once(buttons):
    admin, blocks, replies, _ = buttons
    _, history_id = _ask(admin, blocks)
    _click(admin, "answer_escalate", history_id)
    assert "担当者に送りました" in replies[-1]
    _click(admin, "answer_escalate", history_id)
    assert "すでに担当者へ転送済み" in replies[-1]
    assert _one("SELECT COUNT(*) AS n FROM escalations")["n"] == 1


def test_only_the_asker_can_use_buttons(buttons):
    admin, blocks, replies, emails = buttons
    _, history_id = _ask(admin, blocks)
    _link(admin, "hanako@example.com", "hanako")
    emails["U2"] = "hanako@example.com"
    for action in ("answer_good", "answer_escalate"):
        _click(admin, action, history_id, user="U2")
        assert replies[-1] == slack_action_service.MSG_NOT_OWNER
    _click(admin, "answer_good", history_id, user="U9")  # このシステムにいない人
    assert replies[-1] == slack_action_service.MSG_UNLINKED
    assert _one("SELECT rating FROM chat_history")["rating"] is None
    assert _one("SELECT COUNT(*) AS n FROM escalations")["n"] == 0


def test_rejects_bad_signature_and_bad_body(buttons):
    admin, _, replies, _ = buttons
    assert _click(admin, "answer_good", 1, signed=False).status_code == 401
    assert admin.post("/api/slack/interactions", content=b"x=1", headers=_sign(b"x=1")).status_code == 400
    assert replies == []


def test_no_buttons_when_disabled_or_pending(buttons, monkeypatch):
    admin, blocks, _, _ = buttons
    assert slack_action_service.answer_blocks("x", {"id": 1, "pending": True}) is None
    monkeypatch.setattr(get_settings(), "slack_buttons_enabled", False)
    _post(admin, _mention())
    assert blocks == [None]


def test_no_escalate_button_without_destination(buttons, monkeypatch):
    admin, blocks, _, _ = buttons
    monkeypatch.setattr(escalation_service, "enabled", lambda: False)
    ids, _ = _ask(admin, blocks)
    assert ids == ["answer_good", "answer_bad"]


def test_response_url_must_be_slack(monkeypatch):
    monkeypatch.setattr(slack_action_service.urllib.request, "urlopen", lambda *a, **k: pytest.fail("送ってはいけない"))
    slack_action_service._respond("https://example.com/x", "a", None)
