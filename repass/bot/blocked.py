"""A seller who blocked the bot: buyers could not reach them, nor the operator. Their listings go out of the catalog.

Telegram tells the bot the moment a user blocks it (``my_chat_member``, see ``handlers/common.py``); a message that
cannot be delivered because of a block (``Notifier.user``) catches those who blocked it before this was there.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .callbacks import AdmCb
from .context import Ctx
from .ui import btn, esc, kb

if TYPE_CHECKING:
    from .notify import Notifier


async def take_down(notifier: "Notifier", ctx: Ctx, user_id: int) -> list[int]:
    """Takes down the user's listings in the catalog or in moderation; the admins hear which. Returns their ids."""
    ids = await ctx.repo.take_down_blocked(user_id)
    if not ids:
        return ids
    user = await ctx.repo.get_user(user_id) or {}
    who = f'<a href="tg://user?id={int(user_id)}">{esc(user.get("tg_name") or str(user_id))}</a>' \
        + (f' @{esc(user["username"])}' if user.get("username") else "")
    await notifier.admins(ctx, lambda a: (
        a.t("admin.n.blocked", who=who, ids=", ".join(f"№{i}" for i in ids)),
        kb(*[[btn(a.t("admin.open_btn", id=i), AdmCb(action="open", id=i))] for i in ids])))
    return ids
