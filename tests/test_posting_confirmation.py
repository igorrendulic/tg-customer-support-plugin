from __future__ import annotations

import pytest

from tg_support.support.drafting import create_draft
from tg_support.support.posting import PostingError, apply_confirmation
from tg_support.telegram_client import TelegramError


class SendGateway:
    def __init__(self):
        self.calls = []

    def login(self):
        return True

    def resolve_chat(self, chat):
        raise NotImplementedError

    def iter_history(self, chat, limit):
        raise NotImplementedError

    def send_reply(self, chat, text, reply_to_message_id):
        self.calls.append((chat, text, reply_to_message_id))
        return {"message_id": 500}


class FailingGateway:
    def send_reply(self, *_args):
        raise TelegramError("telegram unavailable")


def test_cancelled_draft_does_not_send(db):
    gateway = SendGateway()
    draft = create_draft(db, "support", "hello", {}, target_message_id=10)
    result = apply_confirmation(db, draft["cancel_token"], gateway)
    assert result["status"] == "cancelled"
    assert gateway.calls == []


def test_confirmation_tokens_are_cli_safe(db):
    draft = create_draft(db, "support", "hello", {}, target_message_id=10)

    assert draft["post_token"].startswith("post_")
    assert draft["cancel_token"].startswith("cancel_")
    assert not draft["post_token"].startswith("-")
    assert not draft["cancel_token"].startswith("-")


def test_confirmed_draft_sends_once(db):
    gateway = SendGateway()
    draft = create_draft(db, "support", "hello", {}, target_message_id=10)
    result = apply_confirmation(db, draft["post_token"], gateway)
    assert result["status"] == "posted"
    assert gateway.calls == [("support", "hello", 10)]
    with pytest.raises(PostingError):
        apply_confirmation(db, draft["post_token"], gateway)


def test_confirmed_draft_sends_actual_newline_bytes(db):
    gateway = SendGateway()
    draft = create_draft(db, "support", "a\n\nb", {}, target_message_id=10)
    result = apply_confirmation(db, draft["post_token"], gateway)
    assert result["status"] == "posted"
    assert gateway.calls == [("support", "a\n\nb", 10)]
    assert gateway.calls[0][1] != "a\\n\\nb"


def test_post_without_reply_target_fails(db):
    gateway = SendGateway()
    draft = create_draft(db, "support", "hello", {}, target_message_id=None)
    with pytest.raises(PostingError):
        apply_confirmation(db, draft["post_token"], gateway)
    assert gateway.calls == []


def test_missing_gateway_does_not_consume_post_token(db):
    draft = create_draft(db, "support", "hello", {}, target_message_id=10)
    with pytest.raises(PostingError):
        apply_confirmation(db, draft["post_token"])
    gateway = SendGateway()
    result = apply_confirmation(db, draft["post_token"], gateway)
    assert result["status"] == "posted"


def test_failed_gateway_send_is_not_retryable(db):
    draft = create_draft(db, "support", "hello", {}, target_message_id=10)
    with pytest.raises(PostingError, match='Delivery may have occurred'):
        apply_confirmation(db, draft["post_token"], FailingGateway())

    gateway = SendGateway()
    with pytest.raises(PostingError):
        apply_confirmation(db, draft["post_token"], gateway)
    assert gateway.calls == []


def test_cancel_then_post_and_post_then_cancel_are_terminal(db):
    for first, second in [('cancel_token', 'post_token'), ('post_token', 'cancel_token')]:
        gateway = SendGateway()
        draft = create_draft(db, 'support', 'hello', {}, target_message_id=10)
        result = apply_confirmation(db, draft[first], gateway)
        with pytest.raises(PostingError):
            apply_confirmation(db, draft[second], gateway)
        with db.connect() as conn:
            assert conn.execute('SELECT status FROM drafts WHERE id=?', (draft['draft_id'],)).fetchone()[0] == result['status']
        assert len(gateway.calls) == (first == 'post_token')


def test_concurrent_confirmation_has_one_network_claim(db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    entered, release = Event(), Event()
    class BlockingGateway(SendGateway):
        def send_reply(self, *args):
            entered.set()
            assert release.wait(5)
            return super().send_reply(*args)
    gateway = BlockingGateway()
    draft = create_draft(db, 'support', 'hello', {}, target_message_id=10)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(apply_confirmation, db, draft['post_token'], gateway)
        assert entered.wait(5)
        try:
            for token in (draft['post_token'], draft['cancel_token']):
                with pytest.raises(PostingError):
                    apply_confirmation(db, token, gateway)
        finally:
            release.set()
        assert future.result()['status'] == 'posted'
    assert len(gateway.calls) == 1


def test_crash_after_claim_is_not_retryable(db):
    class CrashGateway:
        def send_reply(self, *args):
            raise SystemExit('simulated crash')
    draft = create_draft(db, 'support', 'hello', {}, target_message_id=10)
    with pytest.raises(SystemExit):
        apply_confirmation(db, draft['post_token'], CrashGateway())
    with pytest.raises(PostingError, match='Delivery may have occurred'):
        apply_confirmation(db, draft['post_token'], SendGateway())
    with db.connect() as conn:
        assert conn.execute('SELECT status FROM drafts').fetchone()[0] == 'posting'
        assert conn.execute('SELECT status FROM post_attempts').fetchone()[0] == 'posting'


def test_unknown_token_and_success_audit(db):
    gateway = SendGateway()
    with pytest.raises(PostingError):
        apply_confirmation(db, 'unknown', gateway)
    assert not gateway.calls
    draft = create_draft(db, 'support', 'hello', {}, target_message_id=10)
    apply_confirmation(db, draft['post_token'], gateway)
    with db.connect() as conn:
        row = conn.execute('SELECT * FROM post_attempts').fetchone()
        assert row['status'] == 'posted'
        assert row['telegram_message_id'] == 500
        assert conn.execute('SELECT COUNT(*) FROM confirmations WHERE consumed_at IS NULL').fetchone()[0] == 0


def _confirm_process(path, token, start, queue):
    from tg_support.storage.db import SupportDatabase
    class Gateway:
        def send_reply(self, *args):
            queue.put('send')
            return {'message_id': 900}
    start.wait(5)
    try:
        queue.put(apply_confirmation(SupportDatabase(path), token, Gateway())['status'])
    except PostingError:
        queue.put('rejected')


@pytest.mark.parametrize('other_action', ['post_token', 'cancel_token'])
def test_competing_processes_share_atomic_claim(db, other_action):
    import multiprocessing
    context = multiprocessing.get_context('spawn')
    start, queue = context.Event(), context.Queue()
    draft = create_draft(db, 'support', 'hello', {}, target_message_id=10)
    workers = [context.Process(target=_confirm_process, args=(db.path, token, start, queue))
               for token in [draft['post_token'], draft[other_action]]]
    for worker in workers: worker.start()
    start.set()
    for worker in workers:
        worker.join(10)
        assert worker.exitcode == 0
    with db.connect() as conn:
        status = conn.execute('SELECT status FROM drafts').fetchone()[0]
        assert conn.execute('SELECT COUNT(*) FROM post_attempts').fetchone()[0] == 1
    count = 3 if status == 'posted' else 2
    results = [queue.get(timeout=2) for _ in range(count)]
    assert results.count('rejected') == 1
    assert results.count('send') == (status == 'posted')
    queue.close()
