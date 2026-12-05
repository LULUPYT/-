import asyncio
import ast
import logging
import math
import os
import random
import re
import time
import tempfile
import subprocess
import contextlib
from urllib.parse import quote, urlparse
from collections import defaultdict, deque
from datetime import datetime, timedelta
from io import BytesIO

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ChatPermissions, BotCommand
)
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import qrcode
except ImportError:
    qrcode = None

try:
    import aiohttp
except ImportError:
    aiohttp = None

try:
    from PIL import Image, ImageFilter, ImageOps, ImageDraw
except ImportError:
    Image = ImageFilter = ImageOps = ImageDraw = None

try:
    import edge_tts
except ImportError:
    edge_tts = None

# Set BOT_TOKEN in environment or paste your token below.
BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_BOT_TOKEN_HERE")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("lilibot")
bot = Bot(BOT_TOKEN) if BOT_TOKEN != "PASTE_BOT_TOKEN_HERE" and ":" in BOT_TOKEN else None
dp = Dispatcher()

# Runtime state (cleared when the process restarts)
warns = defaultdict(int)
reminder_tasks: set[asyncio.Task] = set()
started_at = time.monotonic()
business_muted = {}  # (business_connection_id, user_id) -> muting operator id
business_mute_buttons = {}  # token -> (connection_id, target_id, operator_id)
mad_users = set()
last_action = defaultdict(float)

MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.",
    "G": "--.", "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..",
    "M": "--", "N": "-.", "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.",
    "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---",
    "3": "...--", "4": "....-", "5": ".....", "6": "-....", "7": "--...",
    "8": "---..", "9": "----.", "?": "..--..", ".": ".-.-.-", ",": "--..--",
}
MORSE_REV = {v: k for k, v in MORSE.items()}


def user_label(user) -> str:
    if not user:
        return "пользователь"
    return user.full_name or str(user.id)


def target_from_message(message: Message):
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user
    return None


def is_owner(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id == OWNER_ID)


def safe_calculate(source: str):
    source = source.replace("^", "**")
    if len(source) > 120 or not re.fullmatch(r"[0-9+\-*/().%\s**]+", source):
        raise ValueError("Недопустимое выражение")
    tree = ast.parse(source, mode="eval")

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = evaluate(node.operand)
            return val if isinstance(node.op, ast.UAdd) else -val
        if isinstance(node, ast.BinOp) and type(node.op) in {
            ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow
        }:
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Add): result = left + right
            elif isinstance(node.op, ast.Sub): result = left - right
            elif isinstance(node.op, ast.Mult): result = left * right
            elif isinstance(node.op, ast.Div): result = left / right
            elif isinstance(node.op, ast.FloorDiv): result = left // right
            elif isinstance(node.op, ast.Mod): result = left % right
            else:
                if abs(right) > 8 or abs(left) > 1e9:
                    raise ValueError("Слишком большое число")
                result = left ** right
            if not math.isfinite(float(result)) or abs(result) > 1e100:
                raise ValueError("Слишком большой результат")
            return result
        raise ValueError("Можно использовать только числа и арифметические знаки")

    return evaluate(tree)


def parse_duration(text: str) -> int:
    """Accept e.g. 10s, 5m, 2h. Max 30 days."""
    match = re.fullmatch(r"\s*(\d{1,6})\s*([smhd])\s*", text.lower())
    if not match:
        raise ValueError("Формат времени: 10s, 5m, 2h или 1d")
    amount = int(match.group(1))
    multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    seconds = amount * multiplier
    if not 1 <= seconds <= 30 * 86400:
        raise ValueError("Время должно быть от 1 секунды до 30 дней")
    return seconds


async def require_group(message: Message) -> bool:
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply("Эта команда работает в группах.")
        return False
    return True


async def bot_is_admin(message: Message) -> bool:
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
        return member.status in ("administrator", "creator")
    except TelegramBadRequest:
        return False


async def delete_command(message: Message):
    try:
        await message.delete()
    except TelegramBadRequest:
        pass


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "Привет! Я Lilibot 🤖\n\n"
        "Напиши /help, чтобы посмотреть команды.\n"
        "Для модерации в группе боту нужны права администратора."
    )


@dp.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer(
        "📚 <b>Команды Lilibot</b>\n\n"
        "🎲 <b>Игры:</b> /coin, /roll, /ball, /rps, /revo\n"
        "🔤 <b>Текст:</b> /flip, /zalgo, /morse, /calc\n"
        "🛠 <b>Утилиты:</b> /id, /info, /stats, /qr, /weather, /remind\n"
        "🎨 <b>Медиа:</b> /blur, /ramka, /chp, /speed, /frame\n"
        "🔊 <b>Голос:</b> /say, /fsay\n"
        "🌍 <b>Сеть и гео:</b> /short, /unshort, /geo, /iss, /g\n"
        "👮 <b>Модерация:</b> /warn, /warns, /mute, /unmute, /mad, /unmad\n\n"
        "Модерационные команды применяются к сообщению-ответу.\n"
        "Время для /remind: 30s, 5m, 2h или 1d.\n"
        "🎉 <b>Сообщения:</b> /haha, .sp, .spam (до 3 сообщений за запуск, пауза 1 секунда).",
        parse_mode="HTML"
    )


@dp.message(Command("coin"))
async def coin(message: Message):
    await message.reply(f"🪙 {random.choice(['Орёл', 'Решка'])}!")


@dp.message(Command("roll"))
async def roll(message: Message, command: CommandObject):
    try:
        sides = int(command.args or "6")
        if not 2 <= sides <= 1000:
            raise ValueError
    except ValueError:
        await message.reply("Используй: /roll [число граней от 2 до 1000]")
        return
    await message.reply(f"🎲 Выпало: {random.randint(1, sides)} из {sides}")


@dp.message(Command("ball"))
async def ball(message: Message, command: CommandObject):
    if not command.args:
        await message.reply("Задай вопрос после команды.")
        return
    await message.reply(random.choice([
        "Да!", "Скорее да.", "Похоже на то.", "Не уверен.",
        "Спроси позже.", "Скорее нет.", "Нет.", "Всё возможно!"
    ]))


@dp.message(Command("rps"))
async def rps(message: Message):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🪨 Камень", callback_data="rps:rock"),
        InlineKeyboardButton(text="📄 Бумага", callback_data="rps:paper"),
        InlineKeyboardButton(text="✂️ Ножницы", callback_data="rps:scissors"),
    ]])
    await message.reply("Выбери ход:", reply_markup=keyboard)


@dp.callback_query(F.data.startswith("rps:"))
async def rps_callback(call: CallbackQuery):
    choice = call.data.split(":", 1)[1]
    options = ["rock", "paper", "scissors"]
    if choice not in options:
        await call.answer("Неизвестный ход", show_alert=True)
        return
    bot_choice = random.choice(options)
    labels = {"rock": "Камень", "paper": "Бумага", "scissors": "Ножницы"}
    if choice == bot_choice:
        result = "Ничья!"
    elif (choice, bot_choice) in (("rock", "scissors"), ("paper", "rock"), ("scissors", "paper")):
        result = "Ты выиграл!"
    else:
        result = "Я выиграл!"
    try:
        await call.message.edit_text(
            f"Твой ход: {labels[choice]}\nМой ход: {labels[bot_choice]}\n\n{result}"
        )
    except TelegramBadRequest:
        pass
    await call.answer()


@dp.message(Command("revo"))
async def harmless_wheel(message: Message):
    # Harmless replacement for Russian roulette: no weapons, injury or danger.
    outcomes = ["🎉 Джекпот!", "🍀 Удача рядом!", "🎁 Получаешь виртуальный подарок!",
               "😎 Сегодня твой день!", "🌀 Колесо решило: повтори попытку!"]
    await message.reply("🎡 Колесо удачи: " + random.choice(outcomes))


@dp.message(Command("flip"))
async def flip(message: Message, command: CommandObject):
    text = command.args or (message.reply_to_message.text if message.reply_to_message and message.reply_to_message.text else "")
    if not text:
        await message.reply("Напиши текст: /flip текст")
        return
    await message.reply(text[::-1][:4000])


@dp.message(Command("zalgo"))
async def zalgo(message: Message, command: CommandObject):
    text = command.args or ""
    if not text:
        await message.reply("Напиши текст: /zalgo текст")
        return
    marks = ["̷", "̸", "̶", "̴", "̵", "̍", "̎", "̏", "̐", "̒", "̓", "̔"]
    out = "".join(ch + "".join(random.sample(marks, k=2)) if ch.strip() else ch for ch in text[:500])
    await message.reply(out[:3500])


@dp.message(Command("morse"))
async def morse(message: Message, command: CommandObject):
    text = (command.args or "").strip()
    if not text:
        await message.reply("Используй /morse текст или /morse .- -... для обратного перевода")
        return
    if re.fullmatch(r"[.\-/\s]+", text):
        words = text.split(" / ")
        decoded = " ".join("".join(MORSE_REV.get(code, "?") for code in word.split()) for word in words)
        await message.reply(decoded)
    else:
        encoded = " ".join(MORSE.get(ch.upper(), "?") for ch in text if ch != " ")
        await message.reply(encoded)


@dp.message(Command("calc"))
async def calc(message: Message, command: CommandObject):
    try:
        if not command.args:
            raise ValueError
        result = safe_calculate(command.args)
        await message.reply(f"🧮 {result}")
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError):
        await message.reply("Не получилось вычислить. Пример: /calc (12+5)*3")


@dp.message(Command("id"))
async def id_cmd(message: Message):
    target = target_from_message(message) or message.from_user
    if target:
        await message.reply(f"👤 ID: <code>{target.id}</code>", parse_mode="HTML")
    else:
        await message.reply(f"💬 ID чата: <code>{message.chat.id}</code>", parse_mode="HTML")


@dp.message(Command("info"))
async def info(message: Message):
    target = target_from_message(message) or message.from_user
    if not target:
        await message.reply("Не удалось определить пользователя.")
        return
    username = f"@{target.username}" if target.username else "не указан"
    await message.reply(
        f"👤 <b>{user_label(target)}</b>\nID: <code>{target.id}</code>\nUsername: {username}",
        parse_mode="HTML"
    )


@dp.message(Command("stats"))
async def stats(message: Message):
    uptime = int(time.monotonic() - started_at)
    hours, remainder = divmod(uptime, 3600)
    minutes, seconds = divmod(remainder, 60)
    await message.reply(f"📊 Lilibot работает: {hours}ч {minutes}м {seconds}с")


@dp.message(Command("remind"))
async def remind(message: Message, command: CommandObject):
    if not command.args:
        await message.reply("Используй: /remind 10m текст напоминания")
        return
    parts = command.args.split(maxsplit=1)
    if len(parts) != 2:
        await message.reply("Добавь текст: /remind 10m пора проверить")
        return
    try:
        seconds = parse_duration(parts[0])
    except ValueError as exc:
        await message.reply(str(exc))
        return
    text = parts[1][:1000]
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0

    async def later():
        await asyncio.sleep(seconds)
        try:
            await bot.send_message(chat_id, f"⏰ Напоминание для <a href='tg://user?id={user_id}'>тебя</a>: {text}", parse_mode="HTML")
        except (TelegramForbiddenError, TelegramBadRequest):
            log.info("Reminder could not be delivered")

    task = asyncio.create_task(later())
    reminder_tasks.add(task)
    task.add_done_callback(reminder_tasks.discard)
    await message.reply("⏰ Напоминание поставлено.")


@dp.message(Command("qr"))
async def qr_cmd(message: Message, command: CommandObject):
    if not qrcode:
        await message.reply("Для QR установи пакет qrcode[pil].")
        return
    text = (command.args or "").strip()
    if not text:
        await message.reply("Используй: /qr текст или ссылка")
        return
    img = qrcode.make(text[:2000])
    bio = BytesIO()
    bio.name = "qr.png"
    img.save(bio, "PNG")
    bio.seek(0)
    await message.answer_photo(bio, caption="QR-код готов")


@dp.message(Command("weather"))
async def weather(message: Message, command: CommandObject):
    city = (command.args or "").strip()
    if not city:
        await message.reply("Используй: /weather Tallinn")
        return
    if not aiohttp:
        await message.reply("Для погоды установи aiohttp.")
        return
    url = "https://wttr.in/" + city.replace(" ", "+") + "?format=3"
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                if response.status != 200:
                    raise RuntimeError
                result = await response.text()
        await message.reply(result[:500])
    except Exception:
        await message.reply("Не удалось получить погоду. Попробуй позже или проверь название города.")


# Group moderation: reply to a user's message, then issue the command.
@dp.message(Command("warn"))
async def warn(message: Message, command: CommandObject):
    if not await require_group(message):
        return
    target = target_from_message(message)
    if not target:
        await message.reply("Ответь на сообщение пользователя командой /warn [1–150].")
        return
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна администраторам.")
        return
    try:
        amount = int(command.args or "1")
        if not 1 <= amount <= 150:
            raise ValueError
    except ValueError:
        await message.reply("Количество предупреждений: от 1 до 150.")
        return
    key = (message.chat.id, target.id)
    warns[key] += amount
    await message.reply(f"⚠️ {user_label(target)} получил {amount} предупреждений. Всего: {warns[key]}")


@dp.message(Command("warns"))
async def warns_cmd(message: Message):
    target = target_from_message(message) or message.from_user
    if target:
        await message.reply(f"⚠️ Предупреждений: {warns[(message.chat.id, target.id)]}")


@dp.message(Command("mute"))
async def mute(message: Message, command: CommandObject):
    if not await require_group(message):
        return
    target = target_from_message(message)
    if not target:
        await message.reply("Ответь на сообщение пользователя: /mute 10m")
        return
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна администраторам.")
        return
    try:
        seconds = parse_duration(command.args or "10m")
    except ValueError as exc:
        await message.reply(str(exc))
        return
    until = datetime.now() + timedelta(seconds=seconds)
    try:
        await bot.restrict_chat_member(
            message.chat.id, target.id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until
        )
        await message.reply(f"🔇 {user_label(target)} ограничен на {command.args or '10m'}.")
    except TelegramBadRequest as exc:
        await message.reply("Не удалось ограничить пользователя. Проверь права бота и статус цели.")
        log.info("mute failed: %s", exc)


@dp.message(Command("unmute"))
async def unmute(message: Message):
    if not await require_group(message):
        return
    target = target_from_message(message)
    if not target:
        await message.reply("Ответь на сообщение пользователя командой /unmute.")
        return
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна администраторам.")
        return
    try:
        await bot.restrict_chat_member(
            message.chat.id, target.id,
            permissions=ChatPermissions(
                can_send_messages=True, can_send_audios=True, can_send_documents=True,
                can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
                can_add_web_page_previews=True
            )
        )
        await message.reply(f"🔊 Ограничение снято с {user_label(target)}.")
    except TelegramBadRequest:
        await message.reply("Не удалось снять ограничение. Проверь права бота.")


@dp.message(Command("typing"))
async def typing_cmd(message: Message, command: CommandObject):
    try:
        seconds = int(command.args or "3")
        seconds = max(1, min(30, seconds))
    except ValueError:
        seconds = 3
    await message.reply(f"⌨️ Показываю статус набора {seconds} сек.")
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        await bot.send_chat_action(message.chat.id, "typing")
        await asyncio.sleep(min(4, max(0.5, end - time.monotonic())))



# -------------------- Expanded utilities and media tools --------------------

def _cooldown(key, seconds=2.0):
    now = time.monotonic()
    if now - last_action[key] < seconds:
        return False
    last_action[key] = now
    return True


async def _get_reply_media(message: Message):
    """Download a replied-to photo/video/document into a temporary file."""
    if not message.reply_to_message:
        return None, None, None
    target = message.reply_to_message
    media = None
    suffix = ".bin"
    if target.photo:
        media = target.photo[-1]
        suffix = ".jpg"
    elif target.video:
        media = target.video
        suffix = ".mp4"
    elif target.document:
        media = target.document
        suffix = os.path.splitext(target.document.file_name or "")[1] or ".bin"
    if not media:
        return None, None, None
    fd, path = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    try:
        await bot.download(media, destination=path)
        return path, suffix, target
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(path)
        raise


async def _send_processed_image(message: Message, image, caption):
    output = BytesIO()
    output.name = "lilibot_edit.png"
    image.save(output, "PNG")
    output.seek(0)
    await message.answer_photo(output, caption=caption)


@dp.message(Command("blur"))
async def blur_cmd(message: Message):
    if Image is None:
        await message.reply("Для обработки изображений установи Pillow.")
        return
    try:
        path, suffix, target = await _get_reply_media(message)
        if not path or not target or not target.photo:
            await message.reply("Ответь командой /blur на фотографию.")
            return
        with Image.open(path) as im:
            im = im.convert("RGB").filter(ImageFilter.GaussianBlur(radius=9))
            await _send_processed_image(message, im, "Размытие готово.")
    except Exception as exc:
        log.warning("blur failed: %s", exc)
        await message.reply("Не удалось обработать изображение.")
    finally:
        if 'path' in locals() and path:
            with contextlib.suppress(OSError):
                os.remove(path)


@dp.message(Command("ramka"))
async def frame_border_cmd(message: Message):
    if Image is None:
        await message.reply("Для рамок установи Pillow.")
        return
    try:
        path, suffix, target = await _get_reply_media(message)
        if not path or not target or not target.photo:
            await message.reply("Ответь командой /ramka на фотографию.")
            return
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            border = max(12, min(48, int(min(w, h) * 0.035)))
            canvas = Image.new("RGB", (w + border * 2, h + border * 2), "#1b2630")
            canvas.paste(im, (border, border))
            draw = ImageDraw.Draw(canvas)
            draw.rectangle((2, 2, canvas.width - 3, canvas.height - 3), outline="#75e6e0", width=max(2, border // 5))
            await _send_processed_image(message, canvas, "Рамка добавлена.")
    except Exception as exc:
        log.warning("ramka failed: %s", exc)
        await message.reply("Не удалось добавить рамку.")
    finally:
        if 'path' in locals() and path:
            with contextlib.suppress(OSError):
                os.remove(path)


@dp.message(Command("chp"))
async def chp_cmd(message: Message):
    """A simple monochrome / high-contrast photo effect."""
    if Image is None:
        await message.reply("Для эффекта установи Pillow.")
        return
    try:
        path, suffix, target = await _get_reply_media(message)
        if not path or not target or not target.photo:
            await message.reply("Ответь командой /chp на фотографию.")
            return
        with Image.open(path) as im:
            im = ImageOps.grayscale(im).point(lambda px: 255 if px > 150 else 0).convert("RGB")
            await _send_processed_image(message, im, "Чёрно-белый эффект готов.")
    except Exception as exc:
        log.warning("chp failed: %s", exc)
        await message.reply("Не удалось обработать изображение.")
    finally:
        if 'path' in locals() and path:
            with contextlib.suppress(OSError):
                os.remove(path)


async def _ffmpeg_available():
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-version", stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        return await proc.wait() == 0
    except (FileNotFoundError, OSError):
        return False


@dp.message(Command("speed"))
async def speed_cmd(message: Message, command: CommandObject):
    if not command.args:
        await message.reply("Используй: ответь на видео командой /speed 1.5 (от 0.5 до 2.0).")
        return
    try:
        factor = float(command.args.strip())
        if not 0.5 <= factor <= 2.0:
            raise ValueError
    except ValueError:
        await message.reply("Скорость должна быть от 0.5 до 2.0.")
        return
    if not await _ffmpeg_available():
        await message.reply("На сервере не найден FFmpeg. Установи его для обработки видео.")
        return
    path = None
    out = None
    try:
        path, suffix, target = await _get_reply_media(message)
        if not path or not target or not target.video:
            await message.reply("Ответь командой /speed на видео.")
            return
        fd, out = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)
        # Keep audio tempo within FFmpeg's supported range.
        tempo = 1.0 / factor
        cmd = ["ffmpeg", "-y", "-i", path, "-filter:v", f"setpts={tempo}*PTS",
               "-filter:a", f"atempo={factor}", "-c:v", "libx264", "-preset", "veryfast",
               "-c:a", "aac", "-movflags", "+faststart", out]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        if await proc.wait() != 0:
            # Retry for silent videos.
            cmd = ["ffmpeg", "-y", "-i", path, "-filter:v", f"setpts={tempo}*PTS",
                   "-an", "-c:v", "libx264", "-preset", "veryfast", "-movflags",
                   "+faststart", out]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            if await proc.wait() != 0:
                raise RuntimeError("ffmpeg failed")
        await message.answer_video(__import__("aiogram").types.FSInputFile(out), caption=f"Скорость: ×{factor:g}")
    except Exception as exc:
        log.warning("speed failed: %s", exc)
        await message.reply("Не удалось обработать видео. Проверь формат и размер файла.")
    finally:
        for item in (path, out):
            if item:
                with contextlib.suppress(OSError):
                    os.remove(item)


@dp.message(Command("frame"))
async def video_frame_cmd(message: Message, command: CommandObject):
    if not await _ffmpeg_available():
        await message.reply("Для извлечения кадра на сервере нужен FFmpeg.")
        return
    try:
        seconds = float(command.args or "1")
        if not 0 <= seconds <= 600:
            raise ValueError
    except ValueError:
        await message.reply("Используй /frame [секунда от 0 до 600], ответив на видео.")
        return
    path = out = None
    try:
        path, suffix, target = await _get_reply_media(message)
        if not path or not target or not target.video:
            await message.reply("Ответь командой /frame на видео.")
            return
        fd, out = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-ss", str(seconds), "-i", path, "-frames:v", "1",
            "-q:v", "2", out, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        if await proc.wait() != 0 or not os.path.getsize(out):
            raise RuntimeError("frame extraction failed")
        await message.answer_photo(__import__("aiogram").types.FSInputFile(out), caption=f"Кадр на {seconds:g} сек.")
    except Exception as exc:
        log.warning("frame failed: %s", exc)
        await message.reply("Не получилось извлечь кадр.")
    finally:
        for item in (path, out):
            if item:
                with contextlib.suppress(OSError):
                    os.remove(item)


@dp.message(Command("say"))
async def say_cmd(message: Message, command: CommandObject):
    text = (command.args or "").strip()
    if not text and message.reply_to_message:
        text = message.reply_to_message.text or message.reply_to_message.caption or ""
    if not text:
        await message.reply("Используй /say текст или ответь командой на сообщение.")
        return
    if len(text) > 700:
        await message.reply("Ограничение для озвучки — 700 символов.")
        return
    if edge_tts is None:
        await message.reply("Для озвучки установи edge-tts.")
        return
    path = None
    try:
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        voice = "ru-RU-SvetlanaNeural"
        await edge_tts.Communicate(text, voice).save(path)
        await message.answer_voice(__import__("aiogram").types.FSInputFile(path))
    except Exception as exc:
        log.warning("TTS failed: %s", exc)
        await message.reply("Не удалось создать озвучку. Проверь доступ к сервису синтеза речи.")
    finally:
        if path:
            with contextlib.suppress(OSError):
                os.remove(path)


@dp.message(Command("fsay"))
async def fsay_cmd(message: Message, command: CommandObject):
    # Same TTS engine, sent as an audio file rather than a voice note.
    text = (command.args or "").strip()
    if not text and message.reply_to_message:
        text = message.reply_to_message.text or message.reply_to_message.caption or ""
    if not text:
        await message.reply("Используй /fsay текст.")
        return
    if len(text) > 700:
        await message.reply("Ограничение для озвучки — 700 символов.")
        return
    if edge_tts is None:
        await message.reply("Для озвучки установи edge-tts.")
        return
    path = None
    try:
        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        await edge_tts.Communicate(text, "ru-RU-DmitryNeural").save(path)
        await message.answer_audio(__import__("aiogram").types.FSInputFile(path), title="Lilibot TTS")
    except Exception as exc:
        log.warning("fsay failed: %s", exc)
        await message.reply("Не удалось создать озвучку.")
    finally:
        if path:
            with contextlib.suppress(OSError):
                os.remove(path)


@dp.message(Command("short"))
async def short_cmd(message: Message, command: CommandObject):
    url = (command.args or "").strip()
    if not re.match(r"^https?://", url, re.I):
        await message.reply("Используй: /short https://example.com")
        return
    if not aiohttp:
        await message.reply("Для сокращения ссылок нужен aiohttp.")
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get("https://is.gd/create.php", params={"format": "simple", "url": url}) as resp:
                result = await resp.text()
        if result.startswith("http"):
            await message.reply(f"Короткая ссылка: {result}")
        else:
            await message.reply("Сервис не смог сократить эту ссылку.")
    except Exception:
        await message.reply("Сервис сокращения сейчас недоступен.")


@dp.message(Command("unshort"))
async def unshort_cmd(message: Message, command: CommandObject):
    url = (command.args or "").strip()
    if not re.match(r"^https?://", url, re.I):
        await message.reply("Используй: /unshort https://короткая-ссылка")
        return
    if not aiohttp:
        await message.reply("Для раскрытия ссылок нужен aiohttp.")
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), headers={"User-Agent": "Lilibot/1.0"}) as session:
            async with session.get(url, allow_redirects=True) as resp:
                await message.reply(f"Конечный адрес:\n{resp.url}")
    except Exception:
        await message.reply("Не удалось раскрыть ссылку.")


@dp.message(Command("geo"))
async def geo_cmd(message: Message, command: CommandObject):
    query = (command.args or "").strip()
    if not query:
        await message.reply("Используй: /geo город или адрес.")
        return
    if not aiohttp:
        await message.reply("Для поиска координат нужен aiohttp.")
        return
    try:
        headers = {"User-Agent": "Lilibot/1.0 (geocoding command)"}
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get("https://nominatim.openstreetmap.org/search",
                                   params={"q": query[:150], "format": "json", "limit": 1}) as resp:
                data = await resp.json()
        if not data:
            await message.reply("Место не найдено.")
            return
        item = data[0]
        await message.reply(f"📍 {item.get('display_name','Место')}\nШирота: {item['lat']}\nДолгота: {item['lon']}\nhttps://www.openstreetmap.org/?mlat={item['lat']}&mlon={item['lon']}")
    except Exception:
        await message.reply("Не удалось найти координаты.")


@dp.message(Command("iss"))
async def iss_cmd(message: Message):
    if not aiohttp:
        await message.reply("Для получения координат МКС нужен aiohttp.")
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.get("https://api.wheretheiss.at/v1/satellites/25544") as resp:
                data = await resp.json()
        await message.reply(f"🛰 МКС сейчас примерно здесь:\nШирота: {data['latitude']:.4f}\nДолгота: {data['longitude']:.4f}\nВысота: {data['altitude']:.1f} км\nСкорость: {data['velocity']:.0f} км/ч")
    except Exception:
        await message.reply("Не удалось получить координаты МКС.")


@dp.message(Command("g"))
async def google_search_cmd(message: Message, command: CommandObject):
    query = (command.args or "").strip()
    if not query:
        await message.reply("Используй: /g поисковый запрос")
        return
    await message.reply("🔎 Поиск: https://www.google.com/search?q=" + quote(query[:250]))


@dp.message(Command("mad"))
async def mad_cmd(message: Message, command: CommandObject):
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна администраторам.")
        return
    target = target_from_message(message)
    if not target:
        await message.reply("Ответь на сообщение пользователя командой /mad.")
        return
    mad_users.add((message.chat.id, target.id))
    await message.reply(f"😤 Режим MAD включён для {user_label(target)}.")


@dp.message(Command("unmad"))
async def unmad_cmd(message: Message):
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна администраторам.")
        return
    target = target_from_message(message)
    if not target:
        await message.reply("Ответь на сообщение пользователя командой /unmad.")
        return
    mad_users.discard((message.chat.id, target.id))
    await message.reply(f"🙂 Режим MAD выключен для {user_label(target)}.")


@dp.message(Command("print"))
async def print_cmd(message: Message, command: CommandObject):
    text = (command.args or "").strip()
    if not text:
        await message.reply("Используй /print текст.")
        return
    text = text[:180]
    sent = await message.reply("▌")
    current = ""
    for char in text:
        current += char
        try:
            await sent.edit_text(current + "▌")
        except TelegramBadRequest:
            pass
        await asyncio.sleep(0.08)
    with contextlib.suppress(TelegramBadRequest):
        await sent.edit_text(current)


@dp.message(Command("r"))
async def reverse_animation_cmd(message: Message, command: CommandObject):
    text = (command.args or "").strip()
    if not text:
        await message.reply("Используй /r текст.")
        return
    await message.reply(text[::-1][:3500])


@dp.message(Command("a"))
async def ascii_art_cmd(message: Message, command: CommandObject):
    text = (command.args or "").strip()
    if not text:
        await message.reply("Используй /a текст.")
        return
    await message.reply(" ".join(list(text[:180])))


@dp.message(F.business_connection_id, F.text)
async def business_incoming_guard(message: Message):
    """Handle business mute commands and suppress muted incoming messages."""
    if not message.from_user or not message.business_connection_id:
        return
    text = (message.text or "").strip()

    if text.lower().startswith(".mute"):
        target = message.reply_to_message.from_user if message.reply_to_message else None
        if not target:
            await message.reply("Ответь на сообщение клиента командой .mute.")
            return
        key = (message.business_connection_id, target.id)
        business_muted[key] = message.from_user.id
        import secrets
        token = secrets.token_urlsafe(8)
        business_mute_buttons[token] = (message.business_connection_id, target.id, message.from_user.id)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔊 Снять бизнес-мут", callback_data=f"bmu:{token}")
        ]])
        await message.reply("🤪 СОБЕСЕДНИК В БИЗНЕС-ЧАТЕ В МУТЕ", reply_markup=keyboard)
        return

    if text.lower().startswith(".unmute"):
        target = message.reply_to_message.from_user if message.reply_to_message else None
        if not target:
            await message.reply("Ответь на сообщение клиента командой .unmute.")
            return
        key = (message.business_connection_id, target.id)
        operator_id = business_muted.get(key)
        if operator_id != message.from_user.id:
            await message.reply("Снять этот мут может только тот, кто его выдал.")
            return
        business_muted.pop(key, None)
        await message.reply("🔊 Бизнес-мут снят.")
        return

    key = (message.business_connection_id, message.from_user.id)
    if key not in business_muted:
        return
    try:
        await bot.delete_business_messages(
            business_connection_id=message.business_connection_id,
            message_ids=[message.message_id]
        )
    except Exception as exc:
        log.info("Could not remove muted business message: %s", exc)


@dp.callback_query(F.data.startswith("bmu:"))
async def business_unmute_button(call: CallbackQuery):
    token = call.data.split(":", 1)[1]
    record = business_mute_buttons.get(token)
    if not record:
        await call.answer("Кнопка уже не действует.", show_alert=True)
        return
    connection_id, target_id, operator_id = record
    if not call.from_user or call.from_user.id != operator_id:
        await call.answer("Снять мут может только тот, кто его выдал.", show_alert=True)
        return
    business_muted.pop((connection_id, target_id), None)
    business_mute_buttons.pop(token, None)
    with contextlib.suppress(TelegramBadRequest):
        await call.message.edit_reply_markup(reply_markup=None)
    await call.answer("Бизнес-мут снят.")


@dp.message(F.text.startswith(".clone"))
async def clone_cmd(message: Message):
    # Transparent copy, not a forged message pretending to be written by someone else.
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна владельцу или администраторам.")
        return
    target = message.reply_to_message
    if not target:
        await message.reply("Ответь на сообщение командой .clone.")
        return
    try:
        await message.reply("📋 Копия сообщения (пересланное содержимое):")
        await bot.copy_message(
            chat_id=message.chat.id, from_chat_id=message.chat.id,
            message_id=target.message_id
        )
    except Exception:
        await message.reply("Не удалось скопировать это сообщение.")


@dp.message(F.text.startswith(".nogif"))
async def nogif_cmd(message: Message):
    if not await require_group(message):
        return
    if not (is_owner(message) or await bot_is_admin(message)):
        await message.reply("Команда доступна администраторам.")
        return
    await message.reply("ℹ️ Telegram Bot API не предоставляет боту универсального переключателя запрета GIF для группы. Используй настройки разрешений/медленных режимов группы.")


# Small, bounded repeat-message commands. These are available to all users.
repeat_locks = defaultdict(asyncio.Lock)


def _repeat_count_and_text(raw: str, default_count: int = 3):
    parts = (raw or "").strip().split()
    count = default_count
    if parts and parts[-1].isdigit():
        count = int(parts.pop())
    count = max(1, min(500, count))
    return count, " ".join(parts)



async def _send_repeated(message: Message, text_to_send: str, count: int, cooldown: float = 10.0):
    user_id = message.from_user.id if message.from_user else 0
    key = (message.chat.id, user_id, "repeat")

    async with repeat_locks[key]:
        if not _cooldown(key, cooldown):
            await message.reply("Подожди немного перед следующим запуском этой команды.")
            return

        for index in range(count):
            await message.answer(text_to_send)

            if index + 1 < count:
                await asyncio.sleep(1.0)



async def _repeat_text_command(message: Message, raw_args: str, command_label: str):
    count, text_to_send = _repeat_count_and_text(raw_args, default_count=3)
    if not text_to_send and message.reply_to_message:
        # Copying arbitrary replied content repeatedly is intentionally not supported.
        await message.reply(f"Добавь текст: {command_label} привет 3")
        return
    if not text_to_send:
        await message.reply(f"Используй: {command_label} текст [1-3]")
        return
    await _send_repeated(message, text_to_send[:500], count)


@dp.message(F.text.regexp(r"^\.sp(?:\s|$)"))
async def sp_cmd(message: Message):
    raw = message.text[3:].strip()
    await _repeat_text_command(message, raw, ".sp")


@dp.message(F.text.regexp(r"^\.spam(?:\s|$)"))
async def spam_cmd(message: Message):
    raw = message.text[5:].strip()
    await _repeat_text_command(message, raw, ".spam")


@dp.message(Command("haha"))
async def haha_cmd(message: Message, command: CommandObject):
    count, _ = _repeat_count_and_text(command.args or "", default_count=3)
    await _send_repeated(message, "ахаха 😂", count)



async def set_commands():
    commands = [
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="help", description="Список команд"),
        BotCommand(command="coin", description="Орёл или решка"),
        BotCommand(command="roll", description="Бросить кубик"),
        BotCommand(command="ball", description="Магический шар"),
        BotCommand(command="rps", description="Камень, бумага, ножницы"),
        BotCommand(command="calc", description="Калькулятор"),
        BotCommand(command="id", description="Узнать ID"),
        BotCommand(command="info", description="Информация о пользователе"),
        BotCommand(command="warn", description="Предупреждение в группе"),
        BotCommand(command="mute", description="Ограничить пользователя"),
        BotCommand(command="unmute", description="Снять ограничение"),
        BotCommand(command="say", description="Озвучить текст"),
        BotCommand(command="blur", description="Размыть фото"),
        BotCommand(command="ramka", description="Добавить рамку"),
        BotCommand(command="speed", description="Изменить скорость видео"),
        BotCommand(command="geo", description="Найти координаты"),
        BotCommand(command="iss", description="Положение МКС"),
    ]
    await bot.set_my_commands(commands)


async def main():
    global bot
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_BOT_TOKEN_HERE" or ":" not in BOT_TOKEN:
        raise SystemExit("Укажи корректный BOT_TOKEN в переменной окружения или в начале lilibot.py")
    if bot is None:
        bot = Bot(BOT_TOKEN)
    await set_commands()
    log.info("Lilibot is starting")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("Lilibot stopped")
