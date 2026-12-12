from __future__ import annotations

from tg_support.storage.db import SupportDatabase
from tg_support.telegram_client import TelegramGateway

RECONCILE = (
    'Delivery may have occurred. Inspect Telegram and the saved draft before '
    'creating a separately reviewed new draft. Never retry this token automatically.'
)


class PostingError(RuntimeError):
    pass


def apply_confirmation(db: SupportDatabase, token: str, gateway: TelegramGateway | None = None) -> dict:
    # Serialize only the claim, never the network call. This also protects CLI
    # callers in other processes sharing this database.
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conf = conn.execute('SELECT * FROM confirmations WHERE token = ?', (token,)).fetchone()
        if conf is None:
            raise PostingError('Unknown confirmation token.')
        draft = conn.execute('SELECT * FROM drafts WHERE id = ?', (conf['draft_id'],)).fetchone()
        if draft is None:
            raise PostingError('Draft no longer exists.')
        if draft['status'] in ('posting', 'delivery_unknown'):
            raise PostingError(RECONCILE)
        if draft['status'] != 'draft':
            raise PostingError(f"Draft is {draft['status']}; confirmation is no longer available.")
        if conf['consumed_at'] is not None:
            raise PostingError('Confirmation token has already been consumed.')
        action = conf['action']
        if action not in ('cancel', 'post'):
            raise PostingError('Unknown confirmation action.')
        if action == 'post':
            if not draft['target_chat'] or not draft['target_message_id'] or draft['target_message_id'] < 0:
                raise PostingError('Cannot post without a reply target message.')
            if gateway is None:
                raise PostingError('Posting requires a Telegram gateway.')
        status = 'cancelled' if action == 'cancel' else 'posting'
        conn.execute("UPDATE drafts SET status = ? WHERE id = ? AND status = 'draft'", (status, draft['id']))
        conn.execute('UPDATE confirmations SET consumed_at = CURRENT_TIMESTAMP WHERE draft_id = ?', (draft['id'],))
        attempt = conn.execute(
            'INSERT INTO post_attempts(draft_id, confirmation_id, status) VALUES (?, ?, ?)',
            (draft['id'], conf['id'], status),
        ).lastrowid
    if action == 'cancel':
        return {'status': 'cancelled', 'draft_id': draft['id']}
    try:
        result = gateway.send_reply(draft['target_chat'], draft['message_text'], draft['target_message_id'])
        message_id = result.get('message_id')
        if message_id is None:
            raise PostingError(RECONCILE)
        with db.connect() as conn:
            conn.execute("UPDATE drafts SET status = 'posted' WHERE id = ?", (draft['id'],))
            conn.execute(
                "UPDATE post_attempts SET status = 'posted', telegram_message_id = ? WHERE id = ?",
                (message_id, attempt),
            )
    except Exception:
        # The gateway may have sent before raising, or recording success may
        # have failed. Never reopen the tokens and never store private errors.
        try:
            with db.connect() as conn:
                conn.execute("UPDATE drafts SET status = 'delivery_unknown' WHERE id = ?", (draft['id'],))
                conn.execute("UPDATE post_attempts SET status = 'delivery_unknown', error = ? WHERE id = ?", (RECONCILE, attempt))
        except Exception:
            pass  # The committed 'posting' claim remains non-retryable.
        raise PostingError(RECONCILE) from None
    return {'status': 'posted', 'draft_id': draft['id'], 'telegram_message_id': message_id}
