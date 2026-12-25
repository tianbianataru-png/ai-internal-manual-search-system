"""承認・却下の結果と担当者の回答を、質問した本人にSlack/Teamsで知らせる。"""
import pytest

from app.config import get_settings
from app.db import database
from app.services import (asker_notify_service, auth_service, department_service, slack_action_service, slack_service,
                          teams_service, thread_service)
from tests.helpers import make_client
from tests.test_approval import _ask, _setup, env  # noqa: F401  同じ環境(AIは模擬)を使う


@pytest.fixture()
def chat(env, monkeypatch):  # noqa: F811
    """Slack/Teamsの送信を記録する。"""
    s = get_settings()
    monkeypatch.setattr(s, "asker_notify_enabled", True)
    monkeypatch.setattr(s, "slack_bot_token", "xoxb-test")
    monkeypatch.setattr(s, "slack_signing_secret", "secret")
    monkeypatch.setattr(s, "teams_app_id", "")
    monkeypatch.setattr(s, "teams_app_password", "")
    sent = []
    monkeypatch.setattr(asker_notify_service, "_run_background", lambda fn: fn())
    monkeypatch.setattr(slack_service, "post_message", lambda ch, text, thread_ts=None, blocks=None: sent.append((ch, thread_ts, text)))
    monkeypatch.setattr(slack_service, "find_user_by_email", lambda email: "U-" + email.split("@")[0])
    monkeypatch.setattr(teams_service, "post_reply", lambda ref, text: sent.append(("reply", ref["conversation"]["id"], text)))
    monkeypatch.setattr(teams_service, "send_message", lambda ref, text: sent.append(("new", ref["conversation"]["id"], text)))
    return sent


def _users():
    admin = make_client("admin", "admin")
    user = make_client("user1", "user")
    uid = user.get("/api/auth/me").json()["id"]
    auth_service.set_email(uid, "user1@example.com")
    return admin, user, uid


def _approve(admin, hid):
    assert admin.post(f"/api/approvals/{hid}/approve", json={}).status_code == 200


def _last_notice(admin):
    return admin.get("/api/audit", params={"action": "answer_notify"}).json()[0]["detail"]


def _slack_ask(uid, private=False):
    hid = thread_service.ask("休暇は何日?", uid, "slack:C1:1.1")["id"]
    asker_notify_service.remember_slack(hid, "C1", "1.1", private)
    return hid


def _teams_activity(kind):
    return {"id": "a1", "serviceUrl": "https://smba.test/", "conversation": {"id": f"conv-{kind}", "conversationType": kind},
            "from": {"id": "u"}, "recipient": {"id": "bot"}}


def _escalate_and_answer(admin, user, hid, monkeypatch):
    monkeypatch.setattr(get_settings(), "escalate_slack_webhook_url", "https://hooks.slack.test/e")
    eid = user.post("/api/escalations", json={"history_id": hid}).json()["id"]
    assert admin.put(f"/api/escalations/{eid}/answer", json={"answer": "総務に申請してください。"}).status_code == 200


def test_web_question_is_sent_to_the_asker_directly(chat):
    admin, user, _ = _users()
    _setup(admin)
    hid = _ask(user)["id"]
    assert chat == []  # 承認待ちの間は送らない
    _approve(admin, hid)
    (to, thread, text), = chat
    assert to == "U-user1" and thread is None and "5日まで" in text and "rule.txt" in text
    assert "Slack" in _last_notice(admin)


def test_slack_question_is_answered_in_the_same_thread(chat):
    admin, _, uid = _users()
    _setup(admin)
    _approve(admin, _slack_ask(uid))
    (to, thread, text), = chat
    assert (to, thread) == ("C1", "1.1") and "公開しました" in text and "5日まで" in text


def test_rejection_sends_comment_but_not_the_answer(chat):
    admin, _, uid = _users()
    _setup(admin)
    hid = _slack_ask(uid)
    assert admin.post(f"/api/approvals/{hid}/reject", json={"comment": "<!channel> 規定が古いです"}).status_code == 200
    text = chat[0][2]
    assert "公開されませんでした" in text and "規定が古い" in text and "5日まで" not in text and "<!channel>" not in text


def test_disabled_user_gets_nothing(chat):
    admin, user, uid = _users()
    _setup(admin)
    hid = _ask(user)["id"]
    assert admin.put(f"/api/users/{uid}/disabled", json={"disabled": True}).status_code == 204
    _approve(admin, hid)
    assert chat == []


def test_answer_is_withheld_when_access_was_removed(chat):
    admin, _, uid = _users()
    m = _setup(admin)
    hid = _slack_ask(uid)
    dept = admin.post("/api/departments", json={"name": "経理部"}).json()["id"]
    department_service.set_manual_departments(m["id"], [dept])
    _approve(admin, hid)
    text = chat[0][2]
    assert "5日まで" not in text and "rule.txt" not in text and "表示できません" in text


def test_escalation_answer_goes_privately_not_to_channel(chat, monkeypatch):
    admin, user, uid = _users()
    _setup(admin, approval=False)
    _escalate_and_answer(admin, user, _slack_ask(uid), monkeypatch)
    (to, thread, text), = chat
    assert to == "U-user1" and thread is None and "総務に申請" in text


def test_escalation_without_private_route_only_says_it_arrived(chat, monkeypatch):
    admin, user, uid = _users()
    auth_service.set_email(uid, None)  # 本人あてに送れない
    _setup(admin, approval=False)
    _escalate_and_answer(admin, user, _slack_ask(uid), monkeypatch)
    (to, thread, text), = chat
    assert (to, thread) == ("C1", "1.1") and "届きました" in text and "総務" not in text and "休暇は何日" not in text


def test_teams_web_question_uses_known_personal_chat(chat, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "slack_bot_token", "")
    monkeypatch.setattr(s, "teams_app_id", "app")
    monkeypatch.setattr(s, "teams_app_password", "pw")
    admin, user, uid = _users()
    _setup(admin)
    first = _ask(user)["id"]
    _approve(admin, first)
    assert chat == [] and "送り先がない" in _last_notice(admin)  # 1対1で話したことがない
    old = thread_service.ask("前の質問", uid, "teams:conv-personal")["id"]
    asker_notify_service.remember_teams(old, uid, _teams_activity("personal"))
    _approve(admin, _ask(user)["id"])
    (how, conv, text), = chat
    assert (how, conv) == ("new", "conv-personal") and "5日まで" in text


def test_teams_channel_question_replies_to_the_conversation(chat, monkeypatch):
    monkeypatch.setattr(get_settings(), "teams_app_id", "app")
    monkeypatch.setattr(get_settings(), "teams_app_password", "pw")
    admin, _, uid = _users()
    _setup(admin)
    hid = thread_service.ask("休暇は何日?", uid, "teams:conv-channel")["id"]
    asker_notify_service.remember_teams(hid, uid, _teams_activity("channel"))
    _approve(admin, hid)
    assert chat[0][:2] == ("reply", "conv-channel")
    with database.get_connection() as c:
        assert c.execute("SELECT COUNT(*) FROM teams_personal_refs").fetchone()[0] == 0


def test_send_failure_does_not_fail_the_approval(chat, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(slack_service, "post_message", boom)
    admin, user, _ = _users()
    _setup(admin)
    _approve(admin, _ask(user)["id"])
    assert "通知に失敗" in _last_notice(admin)


def test_can_be_turned_off(chat, monkeypatch):
    monkeypatch.setattr(get_settings(), "asker_notify_enabled", False)
    admin, user, _ = _users()
    _setup(admin)
    _approve(admin, _ask(user)["id"])
    assert chat == []


# ---- 承認の通知のボタン ----
def _capture_blocks(monkeypatch):
    blocks = []
    monkeypatch.setattr(slack_service, "post_message", lambda ch, text, thread_ts=None, blocks=None, _sink=blocks: _sink.append(blocks))
    return blocks


@pytest.mark.parametrize("private_route", [True, False])
def test_approved_notice_has_buttons(chat, monkeypatch, private_route):
    blocks = _capture_blocks(monkeypatch)
    admin, user, uid = _users()
    _setup(admin)
    hid = _ask(user)["id"] if private_route else _slack_ask(uid)  # 本人あて / 元のスレッド
    _approve(admin, hid)
    actions = blocks[0][-1]["elements"]
    assert [b["action_id"] for b in actions][:2] == ["answer_good", "answer_bad"] and actions[0]["value"] == str(hid)


def test_rejected_or_hidden_notice_has_no_buttons(chat, monkeypatch):
    blocks = _capture_blocks(monkeypatch)
    admin, _, uid = _users()
    m = _setup(admin)
    rejected, hidden = _slack_ask(uid), _slack_ask(uid)
    assert admin.post(f"/api/approvals/{rejected}/reject", json={"comment": "古いです"}).status_code == 200
    dept = admin.post("/api/departments", json={"name": "経理部"}).json()["id"]
    department_service.set_manual_departments(m["id"], [dept])
    _approve(admin, hidden)
    assert blocks == [None, None]


def test_long_text_is_split_into_sections():
    blocks = slack_action_service.answer_blocks("あ" * 3100, {"id": 1})
    assert [len(b["text"]["text"]) for b in blocks[:-1]] == [3000, 100] and blocks[-1]["type"] == "actions"
