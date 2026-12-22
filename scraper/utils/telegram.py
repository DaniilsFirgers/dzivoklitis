from datetime import datetime, timezone
from enum import Enum
from math import ceil
import os
import asyncio
from typing import Awaitable, Callable, List, Optional

from aiogram import Bot, Dispatcher, types, F
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BufferedInputFile
from aiogram.filters import Command
from aiogram.types import BotCommand
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State

from scraper.database.crud import add_favorite, deactivate_user_filters, ensure_user, find_favorite, find_flat_by_id, find_flat_by_url, get_users, remove_favorite, get_favourites
from scraper.filters.handlers import register_filter_handlers
from scraper.parsers.flat.base import FlatModel
from scraper.sales.building import find_building_sales, format_building_sales
from scraper.schemas.shared import DealType
from scraper.utils.logger import logger
from scraper.utils.limiter import RateLimiterQueue
from shared_models.price import Price


# How many times to retry a message after Telegram asks us to slow down
MAX_RATE_LIMIT_RETRIES = 3


class MessageType(Enum):
    FLATS = "flats"
    FAVOURITES = "favourites"


class CheckFlatState(StatesGroup):
    waiting_for_link = State()


class TelegramBot:
    def __init__(self, rate_limiter: RateLimiterQueue):
        self.token = os.getenv("TELEGRAM_TOKEN")
        self.bot = Bot(token=self.token)
        self.dp = Dispatcher()
        self.rate_limiter = rate_limiter

        # Register handlers
        self.dp.callback_query.register(
            self.handle_add_to_favorites, F.data.startswith("add_to_favorites:"))
        self.dp.callback_query.register(
            self.handle_remove_from_favorites,  F.data.startswith("remove_from_favorites:"))
        self.dp.callback_query.register(
            self.handle_sales, F.data.startswith("sales:"))
        self.dp.message.register(
            self.send_favorites, Command("favorites"))
        self.dp.message.register(self.handle_start, Command("start"))
        self.dp.message.register(self.ping, Command("ping"))
        self.dp.message.register(self.cmd_checkflat, Command("checkflat"))
        register_filter_handlers(self.dp)
        self.dp.message.register(
            self.receive_link, CheckFlatState.waiting_for_link)

    async def set_bot_commands(self):
        commands = [
            BotCommand(command="start", description="Uzsākt botu"),
            BotCommand(command="favorites",
                       description="Apskatīt favorītu dzīvokļu sludinājumus"),
            BotCommand(command="filters",
                       description="Pārvaldīt meklēšanas filtrus"),
            BotCommand(command="ping", description="Pārbaudīt botu"),
            BotCommand(command="checkflat",
                       description="Pārbaudīt dzīvokļa sludinājuma saiti"),
        ]
        await self.bot.set_my_commands(commands)

    async def cmd_checkflat(self, message: types.Message, state: FSMContext):
        await message.answer("Lūdzu, nosūtiet dzīvokļa sludinājuma saiti, kuru vēlaties pārbaudīt.")
        await state.set_state(CheckFlatState.waiting_for_link)

    async def receive_link(self, message: types.Message, state: FSMContext):
        link = message.text.strip()

        if not link.startswith("http"):
            await message.answer("Lūdzu, ievadiet derīgu saiti uz dzīvokli.")
            return

        flat_record = await find_flat_by_url(link)

        if flat_record:
            flat = FlatModel.from_orm(flat_record)
            await self.send_flat_with_limiter(flat, flat_record.prices, message.from_user.id, True)
        else:
            await message.answer("Dzīvoklis ar šo saiti netika atrasts datubāzē.")

        await state.clear()

    async def ping(self, message: types.Message):
        """Handles the /ping command."""
        text = "Bots ir aktīvs! ✅"
        await self.send_text_msg_with_limiter(text, message.from_user.id)

    async def handle_start(self, message: types.Message):
        """Handles the /start command."""
        text = "Sveiki! Esmu bots, kas jums palīdzēs saņemt nekustamā īpašuma sludinājumu paziņojumus un sekot līdzi cenu izmaiņām!\n\nLai sāktu, pievienojiet filtru: /filters"
        await ensure_user(message.from_user.id, message.from_user.username)
        await self.send_text_msg_with_limiter(text, message.from_user.id)

    async def ping_users(self):
        """Sends a ping message to all users."""
        users = await get_users()
        for user in users:
            try:
                await self.send_text_msg_with_limiter(
                    "Bots ir aktīvs! ✅", user.tg_user_id)
            except Exception:
                logger.exception(
                    f"Error sending ping to user {user.tg_user_id}")

    async def handle_add_to_favorites(self, call: types.CallbackQuery):
        """Handles adding a flat to favorites."""
        try:
            id = call.data.split(":")[1]
            await ensure_user(call.from_user.id, call.from_user.username)
            if await add_favorite(id, call.from_user.id):
                logger.info(f"Added a flat with id {id} to favorites.")
                await self.bot.answer_callback_query(call.id, "Dzīvoklis tika pievienots favorītiem ❤️")
            else:
                await self.bot.answer_callback_query(call.id, "Dzīvoklis jau ir starp favorītiem ❤️")
        except Exception:
            logger.exception("Error adding a flat to favorites")
            await self.bot.answer_callback_query(call.id, "Error adding a flat to favorites 😢")

    async def handle_remove_from_favorites(self, call: types.CallbackQuery):
        """Handles removing a flat from favorites."""
        try:
            id = call.data.split(":")[1]
            await remove_favorite(id, call.from_user.id)
            await self.bot.answer_callback_query(call.id, "Dzīvokļa sludinājums izdzēsts no favorītiem 🗑️")
        except Exception:
            logger.exception("Error removing a flat from favorites")
            await self.bot.answer_callback_query(call.id, "Kļūda, dzēšot dzīvokļa sludinājumu no favorītiem 😢")

    async def handle_sales(self, call: types.CallbackQuery):
        """Sends registered sales in the building of the flat the button belongs to."""
        try:
            flat = await find_flat_by_id(call.data.split(":", 1)[1])
            if flat is None:
                await call.answer("Dzīvoklis netika atrasts datubāzē 😢")
                return
            latest = max(flat.prices, key=lambda p: p.updated_at, default=None)
            text = format_building_sales(
                flat, latest.price if latest else None, await find_building_sales(flat))
            await call.answer()
        except Exception:
            logger.exception("Error finding building sales")
            await call.answer("Kļūda, meklējot pārdošanas darījumus 😢")
            return
        user_id = call.from_user.id
        await self.rate_limiter.add_request(
            lambda: self._send_safely(user_id, lambda: self.bot.send_message(
                chat_id=user_id, text=text, parse_mode="HTML")))

    async def send_text_msg_with_limiter(self, message: str, tg_user_id: int):
        """Sends a message to the user."""
        await self.rate_limiter.add_request(
            lambda: self._send_safely(tg_user_id, lambda: self._send_text_message(message, tg_user_id)))

    async def notify_admin(self, text: str):
        """Sends a plain text message to the admin, if ADMIN_TELEGRAM_ID is set."""
        admin_id = os.getenv("ADMIN_TELEGRAM_ID")
        if admin_id is None:
            return
        # plain text: error descriptions can contain characters that break Markdown/HTML parsing
        await self.rate_limiter.add_request(
            lambda: self._send_safely(admin_id, lambda: self.bot.send_message(chat_id=admin_id, text=text)))

    async def _send_safely(self, tg_user_id: int | str, send: Callable[[], Awaitable]):
        """Runs a send call, handling Telegram rate limits and users who blocked the bot."""
        for attempt in range(1, MAX_RATE_LIMIT_RETRIES + 1):
            try:
                await send()
                return
            except TelegramRetryAfter as e:
                # sleeping here also holds the limiter worker, which is what we want: Telegram asked us to slow down
                logger.warning(
                    f"Telegram rate limit hit for {tg_user_id}, retrying in {e.retry_after}s ({attempt}/{MAX_RATE_LIMIT_RETRIES})")
                await asyncio.sleep(e.retry_after)
            except TelegramForbiddenError:
                deactivated = await deactivate_user_filters(int(tg_user_id))
                logger.warning(
                    f"User {tg_user_id} blocked the bot, deactivated {deactivated} filter(s)")
                return
        logger.error(
            f"Giving up on message to {tg_user_id} after {MAX_RATE_LIMIT_RETRIES} rate limit retries")

    async def _send_text_message(self, message: str, tg_user_id: int):
        """Sends a message to the user."""
        await self.bot.send_message(
            chat_id=tg_user_id,
            text=message,
            parse_mode="Markdown"
        )

    async def send_favorites(self, message: types.Message):
        """Sends the list of favorite flats to the user."""
        favorites = await get_favourites(message.from_user.id)
        if not favorites:
            text = "Jūs vēl neesat pievienojis nevienu iecienītāko dzīvokli 😢"
            return await self.send_text_msg_with_limiter(text, message.from_user.id)
        await self.send_text_msg_with_limiter("Šeit ir jūsu iecienītākie dzīvokļi ❤️", message.from_user.id)
        for _counter, favorite in enumerate(favorites, start=1):
            flat = FlatModel.from_orm(favorite)
            await self.send_flat_with_limiter(flat, favorite.prices, message.from_user.id, True)

    async def send_flat_with_limiter(self, flat: FlatModel, prev_prices: List[Price], tg_user_id: int, is_favourite: bool = False):
        """Puts a flat update message into the rate limiter queue."""
        await self.rate_limiter.add_request(
            lambda: self._send_safely(tg_user_id, lambda: self._send_flat_message(flat, prev_prices, tg_user_id, is_favourite)))

    async def _send_flat_message(self, flat: FlatModel, prices_info: List[Price], tg_user_id: int, is_favourite: bool = False):
        """Sends a flat's update message to the user."""

        text = self.format_flat_msg(flat, prices_info, is_favourite)

        # looked up here because is_favourite is also True for flats sent by /checkflat
        if await find_favorite(flat.id, tg_user_id):
            favourite_button = types.InlineKeyboardButton(
                text="🗑️ Noņemt no favorītiem", callback_data=f"remove_from_favorites:{flat.id}")
        else:
            favourite_button = types.InlineKeyboardButton(
                text="❤️ Pievienot favorītiem", callback_data=f"add_to_favorites:{flat.id}")

        inline_keyboard = [
            [
                types.InlineKeyboardButton(text="🔍Aplūkot URL", url=flat.url)
            ],
            [favourite_button]
        ]
        if flat.deal_type == DealType.SELL.value:
            inline_keyboard.append([types.InlineKeyboardButton(
                text="📊 Pārdotie dzīvokļi šajā mājā", callback_data=f"sales:{flat.id}")])

        markup = types.InlineKeyboardMarkup(inline_keyboard=inline_keyboard)

        if not flat.image_data:
            await self.bot.send_message(
                chat_id=tg_user_id,
                text=text,
                parse_mode="HTML",
                reply_markup=markup if markup else None
            )
        else:
            photo = BufferedInputFile(
                flat.image_data, filename=f"{flat.id}.jpg")
            await self.bot.send_photo(
                chat_id=tg_user_id,
                photo=photo,
                caption=text,
                parse_mode="HTML",
                reply_markup=markup if markup else None
            )

    def format_flat_msg(self, flat: FlatModel, prices_info: List[Price], show_trading_period: bool = False) -> str:
        """Generates the message text for a flat update."""
        prices_info = sorted(
            prices_info, key=lambda x: x.updated_at, reverse=False)

        latest_price = prices_info[-1].price if prices_info else flat.price
        previous_price = prices_info[-2].price if len(
            prices_info) >= 2 else None
        first_record = prices_info[0] if prices_info else None

        if previous_price:
            msg_title = "🎉 Cenas kritums!" if latest_price < previous_price else "😢 Cenas pieaugums!"
        else:
            msg_title = None

        price_history_lines = []

        prev_price = None
        for price_info in prices_info:
            date = price_info.updated_at.strftime("%d.%m.%Y")
            if prev_price is None:
                line = f"    <i>{date}</i>: {price_info.price}€"
            else:
                try:
                    change = ((price_info.price - prev_price) /
                              prev_price) * 100
                    arrow = "🔽" if change < 0 else "🔼"
                    line = f"    <i>{date}</i>: {price_info.price}€ ({arrow} {abs(change):.2f}%)"
                except ZeroDivisionError:
                    line = f"    <i>{date}</i>: {price_info.price}€ (–)"

            price_history_lines.append(line)
            prev_price = price_info.price

        text = (
            f"<b>Avots</b>: {flat.source.value}\n"
            f"<b>Darījums</b>: {flat.deal_type}\n"
            f"<b>Pilsēta</b>: {flat.city}\n"
            f"<b>Apkaime</b>: {flat.district}\n"
            f"<b>Iela</b>: {flat.street}\n"
            f"<b>Sērija</b>: {flat.series}\n"
            f"<b>Istabas</b>: {flat.rooms}\n"
            f"<b>Platība</b>: {flat.area}\n"
            f"<b>Stāvs</b>: {flat.floor}/{flat.floors_total}\n"
            f"<b>Cena €/m²</b>: {flat.price_per_m2}\n"
            f"<b>Cena €</b>: {latest_price}\n"
        )

        if show_trading_period or len(prices_info) > 1:
            if flat.removed_at:
                until = flat.last_seen_at or prices_info[-1].updated_at
            else:
                until = datetime.now(timezone.utc)
            delta = until - first_record.updated_at
            active_for_days = ceil(delta.total_seconds() / 86400)
            text += f"<b>Dzīvoklis tirgojas</b>: {active_for_days} dienas\n"

        if show_trading_period:
            if flat.removed_at:
                text += "❌ <b>Sludinājums vairs nav pieejams</b>\n"
            if flat.last_seen_at:
                text += f"<b>Pēdējoreiz redzēts</b>: {flat.last_seen_at.strftime('%d.%m.%Y')}\n"

        if len(prices_info) > 1:
            total_price_change = (
                ((flat.price - first_record.price) / first_record.price) * 100
                if first_record and first_record.price
                else 0
            )
            text += f"<b>Kopējā cenu izmaiņa</b>: {total_price_change:.2f}%\n"
            text += f"<b>Cenu vēsture:</b>\n" + \
                "\n".join(reversed(price_history_lines))

        if msg_title:
            text = f"<b>{msg_title}</b>\n" + text

        return text

    def flat_to_msg(self, flat: FlatModel, counter: int = None) -> str:
        """Generates the message text for a flat."""
        text = (
            f"<b>Avots</b>: {flat.source.value}\n"
            f"<b>Darījums</b>: {flat.deal_type}\n"
            f"<b>Pilsēta</b>: {flat.city}\n"
            f"<b>Apkaime</b>: {flat.district}\n"
            f"<b>Iela</b>: {flat.street}\n"
            f"<b>Sērija</b>: {flat.series}\n"
            f"<b>Istabas</b>: {flat.rooms}\n"
            f"<b>Platība</b>: {flat.area}\n"
            f"<b>Stāvs</b>: {flat.floor}/{flat.floors_total}\n"
            f"<b>Cena €/m²</b>: {flat.price_per_m2}\n"
            f"<b>Cena €</b>: {flat.price}\n"
        )

        return f"<b>Numurs</b>: {counter}\n" + text if counter is not None else text

    async def notify_subscribers(self, flat: FlatModel, subscribers: List[int], prices: Optional[List[Price]] = None):
        tasks = []
        for sub in subscribers:
            tasks.append(
                self.send_flat_with_limiter(
                    flat, prices, tg_user_id=sub)
            )

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for sub, res in zip(subscribers, results):
            if isinstance(res, Exception):
                logger.error(f"Notification failed for {sub}", exc_info=res)

    async def start_polling(self):
        """Polls Telegram for updates, restarting it if it crashes."""
        while True:
            try:
                # inside the loop so a failure at startup (e.g. no network) is retried too
                await self.set_bot_commands()
                # main.py handles SIGTERM/SIGINT; by default aiogram would replace those handlers
                await self.dp.start_polling(self.bot, handle_signals=False)
                return
            except Exception:
                logger.exception("Error in bot polling, restarting in 5s")
                await asyncio.sleep(5)
