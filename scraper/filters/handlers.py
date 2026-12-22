"""Telegram handlers to list, add, edit, pause and delete a user's filters."""
from typing import Optional

from aiogram import Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from pydantic import ValidationError

from scraper.database.crud import delete_filter, ensure_user, get_filters, save_filter, set_filter_active
from scraper.filters.districts import load_districts
from scraper.filters.form import FilterForm, describe_filter, filter_title, form_url
from scraper.utils.logger import logger
from shared_models import Filter

MAX_FILTERS = 20


def register_filter_handlers(dp: Dispatcher) -> None:
    dp.message.register(show_filters, Command("filters"))
    dp.message.register(receive_form, F.web_app_data)
    dp.callback_query.register(handle_filter_button, F.data.startswith("filter:"))


async def show_filters(message: types.Message) -> None:
    user = message.from_user
    await ensure_user(user.id, user.username)
    await _send_filters(message, user.id, "Pievienojiet vai labojiet filtrus ar pogām zem ziņas lauka 👇")


async def receive_form(message: types.Message) -> None:
    """Saves what the form sent. The sender comes from Telegram, everything else has to be checked."""
    user = message.from_user
    try:
        form = FilterForm.model_validate_json(message.web_app_data.data)
        if form.district not in load_districts():
            raise ValueError(f"unknown district {form.district}")
    except (ValidationError, ValueError) as e:
        logger.warning(f"Invalid filter from user {user.id}: {e!r}")
        await message.answer("Filtru neizdevās saglabāt: nederīgi dati 😢")
        return

    await ensure_user(user.id, user.username)
    if form.id is None and len(await get_filters(user.id)) >= MAX_FILTERS:
        await message.answer(f"Var saglabāt ne vairāk kā {MAX_FILTERS} filtrus.")
        return
    if not await save_filter(user.id, form.to_columns(), form.id):
        await _send_filters(message, user.id, "Šis filtrs vairs nepastāv 😢")
        return
    await _send_filters(message, user.id, "Filtrs saglabāts ✅")


async def handle_filter_button(call: types.CallbackQuery) -> None:
    _, action, filter_id = call.data.split(":")
    filter_id, user_id = int(filter_id), call.from_user.id

    if action in ("pause", "resume"):
        await set_filter_active(user_id, filter_id, action == "resume")
    elif action == "delete":
        await delete_filter(user_id, filter_id)

    await call.answer()
    if not isinstance(call.message, types.Message):
        return  # too old for the bot to change
    filters = await get_filters(user_id)
    try:
        await call.message.edit_text(
            _list_text(filters), parse_mode="HTML",
            reply_markup=_list_buttons(filters, confirm_id=filter_id if action == "ask" else None))
    except TelegramBadRequest:
        logger.warning("Filter list was not updated, probably the same button was pressed twice")
    if action == "delete" and form_url():
        # the edit buttons under the message field changed too
        await call.message.answer("Filtrs izdzēsts 🗑️", reply_markup=_form_buttons(filters))


async def _send_filters(message: types.Message, user_id: int, title: str) -> None:
    filters = await get_filters(user_id)
    if form_url() is None:
        logger.error("FILTERS_APP_URL is not set, filters can't be added or edited")
        await message.answer("Filtru forma pašlaik nav pieejama.")
    else:
        await message.answer(title, reply_markup=_form_buttons(filters))
    await message.answer(_list_text(filters), parse_mode="HTML", reply_markup=_list_buttons(filters))


def _form_buttons(filters: list[Filter]) -> types.ReplyKeyboardMarkup:
    # only buttons under the message field let a Mini App send data back to the bot
    buttons = [("➕ Jauns filtrs", form_url())]
    buttons += [(f"✏️ {i}. {filter_title(f)}", form_url(f)) for i, f in enumerate(filters, start=1)]
    return types.ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
        [types.KeyboardButton(text=text, web_app=types.WebAppInfo(url=url))] for text, url in buttons])


def _list_text(filters: list[Filter]) -> str:
    if not filters:
        return "Jums vēl nav neviena filtra."
    lines = ["⚙️ <b>Jūsu filtri</b>"]
    for i, f in enumerate(filters, start=1):
        paused = "" if f.is_active else " ⏸ <i>apturēts</i>"
        lines += ["", f"{i}. <b>{filter_title(f)}</b>{paused}", describe_filter(f)]
    return "\n".join(lines)


def _list_buttons(filters: list[Filter], confirm_id: Optional[int] = None) -> Optional[types.InlineKeyboardMarkup]:
    def button(text: str, action: str, f: Filter) -> types.InlineKeyboardButton:
        return types.InlineKeyboardButton(text=text, callback_data=f"filter:{action}:{f.id}")

    rows = []
    for i, f in enumerate(filters, start=1):
        if f.id == confirm_id:
            rows.append([button(f"Dzēst {i}. filtru?  Jā", "delete", f), button("Nē", "list", f)])
        else:
            toggle = button(f"⏸ Apturēt {i}.", "pause", f) if f.is_active else button(f"▶️ Atsākt {i}.", "resume", f)
            rows.append([toggle, button(f"🗑️ Dzēst {i}.", "ask", f)])
    return types.InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
