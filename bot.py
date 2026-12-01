import copy
import html
import json
import logging
import os
import re
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Kb
from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
try:  # python-telegram-bot >= 20.8
    from telegram import LinkPreviewOptions

    NO_PREVIEW = {"link_preview_options": LinkPreviewOptions(is_disabled=True)}
except ImportError:  # старые версии
    NO_PREVIEW = {"disable_web_page_preview": True}
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

# ---------- настройки ----------
BASE = Path(__file__).parent
ENV_FILE = BASE / ".env"
DATA_DIR = Path(os.environ.get("DATA_DIR") or BASE)
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "tournament.json"

logging.basicConfig(
    filename=BASE / "bot.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)

SLOTS = 8
PER_CIRCLE = SLOTS - 1  # туров в одном круге (7)
MAX_TOURS = 56
MAX_GOALS = 99

POINTS_WIN = 3
POINTS_DRAW = 1


def load_env():
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


load_env()
TOKEN = os.environ.get("BOT_TOKEN") or os.environ.get("TOKEN")
OWNER_ID = int(os.environ.get("OWNER_ID") or os.environ.get("OWNER") or 0)
if not TOKEN or not OWNER_ID:
    raise SystemExit("Заполни BOT_TOKEN и OWNER_ID в .env")

# часовой пояс для даты выкладывания результатов (3 = МСК)
TZ = timezone(timedelta(hours=float(os.environ.get("MATCH_TZ_OFFSET") or 3)))

# облачная копия данных (необязательно): секретный Gist на GitHub
GIST_TOKEN = os.environ.get("GIST_TOKEN") or ""
GIST_ID = os.environ.get("GIST_ID") or ""
GIST_FILE = "tournament.json"

# ---------- хранилище ----------
DEFAULT_DB = {
    "admins": [],
    "users": {},  # username -> id
    "teams": [None] * SLOTS,
    "tours": 7,
    "played": {},  # "тур:a:b" -> True (старые отметки без счёта)
    "results": {},  # "тур:a:b" -> [голы a, голы b]
    "dates": {},  # "тур:a:b" -> дата, когда админ внёс счёт (ДД.ММ.ГГГГ)
}


def _gist_request(method, payload=None):
    req = urllib.request.Request(
        f"https://api.github.com/gists/{GIST_ID}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {GIST_TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "heronesbot",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def gist_load():
    """Достаёт сохранённые данные из Gist. Возвращает dict или None."""
    if not (GIST_TOKEN and GIST_ID):
        return None
    try:
        files = _gist_request("GET").get("files", {})
        f = files.get(GIST_FILE)
        if f and f.get("content"):
            return json.loads(f["content"])
    except Exception:
        logging.exception("Не удалось загрузить данные из Gist")
    return None


_gist_lock = threading.Lock()
_gist_pending = {"data": None}


def _gist_worker():
    while True:
        with _gist_lock:
            data = _gist_pending["data"]
            _gist_pending["data"] = None
        if data is None:
            return
        try:
            _gist_request("PATCH", {"files": {GIST_FILE: {"content": data}}})
        except Exception:
            logging.exception("Не удалось сохранить данные в Gist")


_gist_thread = {"t": None}


def gist_save(data):
    if not (GIST_TOKEN and GIST_ID):
        return
    with _gist_lock:
        _gist_pending["data"] = data  # всегда отправляем самую свежую версию
        t = _gist_thread["t"]
        if t and t.is_alive():
            return
        t = threading.Thread(target=_gist_worker, daemon=True)
        _gist_thread["t"] = t
        t.start()


def apply_data(data):
    """Подставляет загруженные данные в db, не теряя значения по умолчанию."""
    fresh = copy.deepcopy(DEFAULT_DB)
    fresh.update(data)
    teams = list(fresh.get("teams") or [])[:SLOTS]
    teams += [None] * (SLOTS - len(teams))
    fresh["teams"] = teams
    db.clear()
    db.update(fresh)


db = copy.deepcopy(DEFAULT_DB)
_loaded = None
if DB_FILE.exists():
    try:
        _loaded = json.loads(DB_FILE.read_text(encoding="utf-8"))
    except Exception:
        logging.exception("Не удалось прочитать tournament.json")
if _loaded is None:
    # файла нет (например, после обновления на Render) -> берём копию из Gist
    _loaded = gist_load()
    if _loaded:
        logging.info("Данные восстановлены из Gist")
if _loaded:
    apply_data(_loaded)


def dump():
    return json.dumps(db, ensure_ascii=False, indent=2)


def save():
    data = dump()
    DB_FILE.write_text(data, encoding="utf-8")
    gist_save(data)


# ---------- утилиты ----------
esc = html.escape


def is_owner(uid):
    return uid == OWNER_ID


def is_allowed(uid):
    return is_owner(uid) or uid in db["admins"]


def all_filled():
    return all(db["teams"])


def team_name(i):
    return db["teams"][i] or f"Слот {i + 1}"


async def show(update: Update, text, kb=None):
    q = update.callback_query
    if q:
        try:
            await q.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                **NO_PREVIEW,
            )
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await update.effective_chat.send_message(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, **NO_PREVIEW
    )


# ---------- расписание (круговая система) ----------
def pairings(k):
    circle, r = divmod(k, PER_CIRCLE)
    rest = list(range(1, SLOTS))
    rot = rest[r:] + rest[:r]
    order = [0] + rot
    pairs = []
    for i in range(SLOTS // 2):
        a, b = order[i], order[SLOTS - 1 - i]
        if i == 0 and r % 2 == 1:
            a, b = b, a
        if circle % 2 == 1:  # в чётных кругах дом/гости меняются
            a, b = b, a
        pairs.append((a, b))
    return pairs


def pkey(t, a, b):
    return f"{t}:{a}:{b}"


def get_result(key):
    r = db["results"].get(key)
    return tuple(r) if r else None


def is_played(key):
    return key in db["results"] or bool(db["played"].get(key))


def score_str(key):
    r = get_result(key)
    return f"{r[0]}:{r[1]}" if r else None


def tour_text(k):
    s = ""
    if k % PER_CIRCLE == 0:
        s += f"<b>{k // PER_CIRCLE + 1}-й круг</b>\n"
    s += f"<b>{k + 1} тур</b>\n"
    for i, (a, b) in enumerate(pairings(k), start=1):
        key = pkey(k, a, b)
        sc = score_str(key)
        line = f"{i}. {esc(team_name(a))} — {esc(team_name(b))}"
        if sc:
            line += f"  {sc}"
        s += f"<s>{line}</s>\n" if is_played(key) else line + "\n"
    return s


async def send_schedule(update: Update):
    chunks, cur = [], ""
    for k in range(db["tours"]):
        t = tour_text(k)
        if len(cur) + len(t) > 3800:
            chunks.append(cur)
            cur = ""
        cur += t + "\n"
    if cur:
        chunks.append(cur)
    for c in chunks:
        await update.effective_chat.send_message(c, parse_mode=ParseMode.HTML)


def clear_played_for_slot(i):
    for store in (db["played"], db["results"], db["dates"]):
        for key in list(store.keys()):
            _, a, b = map(int, key.split(":"))
            if a == i or b == i:
                del store[key]


# ---------- турнирная таблица (только по сыгранным матчам со счётом) ----------
def standings():
    st = {i: {"p": 0, "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0, "pts": 0} for i in range(SLOTS)}
    for key, res in db["results"].items():
        t, a, b = map(int, key.split(":"))
        if t >= db["tours"]:
            continue
        ga, gb = res
        for team, gf, gc in ((a, ga, gb), (b, gb, ga)):
            s = st[team]
            s["p"] += 1
            s["gf"] += gf
            s["ga"] += gc
            if gf > gc:
                s["w"] += 1
                s["pts"] += POINTS_WIN
            elif gf == gc:
                s["d"] += 1
                s["pts"] += POINTS_DRAW
            else:
                s["l"] += 1
    rows = list(st.items())
    rows.sort(
        key=lambda x: (
            -x[1]["pts"],
            -(x[1]["gf"] - x[1]["ga"]),
            -x[1]["gf"],
            team_name(x[0]).lower(),
        )
    )
    return rows


def table_text():
    rows = standings()
    head = f"{'#':>2} {'Команда':<10} {'И':>2} {'В':>2} {'Н':>2} {'П':>2} {'Мячи':>5} {'О':>3}"
    lines = [head]
    for n, (i, s) in enumerate(rows, start=1):
        goals = f"{s['gf']}:{s['ga']}"
        lines.append(
            f"{n:>2} {team_name(i)[:10]:<10} {s['p']:>2} {s['w']:>2} {s['d']:>2} {s['l']:>2} "
            f"{goals:>5} {s['pts']:>3}"
        )
    body = esc("\n".join(lines))
    return (
        "<b>📊 Турнирная таблица</b>\n"
        f"<pre>{body}</pre>\n"
        "И — игры, В — победы, Н — ничьи, П — поражения, О — очки "
        f"({POINTS_WIN} за победу, {POINTS_DRAW} за ничью)."
    )


# ---------- счёт матчей (виден всем) ----------
def tours_with_results():
    ts = set()
    for key in db["results"]:
        t = int(key.split(":")[0])
        if t < db["tours"]:
            ts.add(t)
    return sorted(ts)


def tour_scores_text(t):
    out = []
    dates = [db["dates"][pkey(t, a, b)] for a, b in pairings(t) if pkey(t, a, b) in db["dates"]]
    if dates:
        first = min(dates, key=lambda d: datetime.strptime(d, "%d.%m.%Y"))
        out.append(f"<b>{first}</b>")
    out += [f"<b>{t + 1} тур</b>", ""]
    for a, b in pairings(t):
        res = get_result(pkey(t, a, b))
        if not res:
            continue
        ga, gb = res
        out.append(f"{esc(team_name(a))} {ga} — {gb} {esc(team_name(b))}")
        if ga == gb:
            out.append("❗️ — Ничья")
        else:
            win = a if ga > gb else b
            out.append(f"❗️ — Победа {esc(team_name(win))}")
        out.append("")
    return "\n".join(out).strip()


def scores_kb():
    ts = tours_with_results()
    rows, row = [], []
    for t in ts:
        row.append(Btn(f"{t + 1} тур", callback_data=f"sct:{t}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([BACK])
    return Kb(rows)


# ---------- клавиатуры ----------
MENU_TEXT = "<b>Меню</b>"
BACK = Btn("⬅️ Назад", callback_data="menu")


def main_menu(uid):
    # обычные пользователи видят только таблицу
    if not is_allowed(uid):
        return Kb(
            [
                [Btn("⚽ Счёт матчей", callback_data="scores")],
                [Btn("📊 Таблица", callback_data="table")],
            ]
        )

    rows = [
        [Btn("🏆 Команды (слоты)", callback_data="teams")],
        [Btn(f"🔢 Количество туров: {db['tours']}", callback_data="tours")],
        [Btn("📅 Расписание", callback_data="sched")],
        [Btn("✅ Результаты матчей", callback_data="mark")],
        [Btn("⚽ Счёт матчей", callback_data="scores")],
        [Btn("📊 Таблица", callback_data="table")],
    ]
    if is_owner(uid):
        rows.append([Btn("👑 Назначить администратора", callback_data="admin")])
    return Kb(rows)


def teams_menu():
    rows = [
        [Btn(f"{i + 1}. {t or '— пусто —'}", callback_data=f"slot:{i}")]
        for i, t in enumerate(db["teams"])
    ]
    rows.append([BACK])
    return Kb(rows)


def mark_kb(t):
    rows = []
    for i, (a, b) in enumerate(pairings(t)):
        key = pkey(t, a, b)
        sc = score_str(key)
        if sc:
            label = f"✅ {team_name(a)} {sc} {team_name(b)}"
        elif is_played(key):
            label = f"✅ {team_name(a)} — {team_name(b)}"
        else:
            label = f"⬜️ {team_name(a)} — {team_name(b)}"
        rows.append([Btn(label, callback_data=f"mk:{t}:{i}")])
    rows.append([Btn("🔢 Другой тур", callback_data="mark"), BACK])
    return Kb(rows)


def tour_prompt(t):
    return f"<b>{t + 1} тур</b> — нажми на матч, чтобы внести или изменить счёт:"


def match_text(t, i):
    a, b = pairings(t)[i]
    key = pkey(t, a, b)
    sc = score_str(key)
    if sc:
        status = f"Счёт: <b>{sc}</b>"
    elif is_played(key):
        status = "Сыгран (счёт не указан)"
    else:
        status = "Не сыгран"
    return f"<b>{t + 1} тур</b>\n{esc(team_name(a))} — {esc(team_name(b))}\n{status}"


def match_kb(t, i):
    return Kb(
        [
            [Btn("✏️ Внести счёт", callback_data=f"sc:{t}:{i}")],
            [Btn("🗑 Сбросить результат", callback_data=f"rs:{t}:{i}")],
            [Btn("⬅️ К туру", callback_data=f"tr:{t}")],
        ]
    )


def need_teams_kb():
    return Kb([[Btn("🏆 Команды", callback_data="teams")], [BACK]])


def admin_label(adm):
    uname = next((u for u, v in db["users"].items() if v == adm), None)
    return f"@{uname}" if uname else str(adm)


def admin_text():
    if db["admins"]:
        lst = "\n".join(f"• {esc(admin_label(a))}" for a in db["admins"])
    else:
        lst = "пока нет"
    return f"<b>Администраторы</b>\n{lst}"


def admin_kb():
    rows = [[Btn("➕ Добавить администратора", callback_data="admin_add")]]
    for adm in db["admins"]:
        rows.append([Btn(f"🗑 Снять: {admin_label(adm)}", callback_data=f"adm_del:{adm}")])
    rows.append([BACK])
    return Kb(rows)


# ---------- учёт пользователей (бот отвечает всем) ----------
async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        raise ApplicationHandlerStop
    # запоминаем всех, кто писал боту (чтобы назначать админов по юзернейму)
    if user.username:
        uname = user.username.lower()
        if db["users"].get(uname) != user.id:
            db["users"][uname] = user.id
            save()


# ---------- команды ----------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("pending", None)
    await show(update, MENU_TEXT, main_menu(update.effective_user.id))


# ---------- кнопки ----------
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data
    uid = update.effective_user.id
    ud = context.user_data

    # обычным пользователям доступны только меню и таблица
    public = data in ("menu", "table", "scores") or data.startswith("sct:")
    if not is_allowed(uid) and not public:
        await show(update, MENU_TEXT, main_menu(uid))
        return

    if data == "menu":
        ud.pop("pending", None)
        await show(update, MENU_TEXT, main_menu(uid))

    elif data == "teams":
        ud.pop("pending", None)
        await show(update, "<b>Команды</b>\nНажми на слот, чтобы добавить или заменить команду.", teams_menu())

    elif data.startswith("slot:"):
        i = int(data.split(":")[1])
        if not db["teams"][i]:
            ud["pending"] = {"type": "team", "slot": i}
            await show(
                update,
                f"Слот {i + 1} пустой. Напиши название команды:",
                Kb([[Btn("❌ Отмена", callback_data="teams")]]),
            )
        else:
            await show(
                update,
                f"Слот {i + 1}: <b>{esc(db['teams'][i])}</b>",
                Kb(
                    [
                        [
                            Btn("🔄 Заменить", callback_data=f"rep:{i}"),
                            Btn("🗑 Удалить", callback_data=f"del:{i}"),
                        ],
                        [Btn("⬅️ Назад", callback_data="teams")],
                    ]
                ),
            )

    elif data.startswith("rep:"):
        i = int(data.split(":")[1])
        ud["pending"] = {"type": "team", "slot": i}
        await show(
            update,
            f"Напиши новое название для слота {i + 1} (сейчас: <b>{esc(db['teams'][i] or '')}</b>):",
            Kb([[Btn("❌ Отмена", callback_data="teams")]]),
        )

    elif data.startswith("del:"):
        i = int(data.split(":")[1])
        db["teams"][i] = None
        clear_played_for_slot(i)
        save()
        await show(update, "<b>Команды</b>", teams_menu())

    elif data == "tours":
        ud.pop("pending", None)
        await show(
            update,
            f"Сейчас туров: <b>{db['tours']}</b>\nВ каждом туре 4 матча. 7 туров = 1 круг.\n"
            f"Выбери или введи своё число (1–{MAX_TOURS}):",
            Kb(
                [
                    [Btn(str(n), callback_data=f"tn:{n}") for n in (7, 14, 21, 28)],
                    [Btn("✏️ Своё число", callback_data="tcustom")],
                    [BACK],
                ]
            ),
        )

    elif data.startswith("tn:"):
        db["tours"] = int(data.split(":")[1])
        save()
        await show(update, MENU_TEXT, main_menu(uid))

    elif data == "tcustom":
        ud["pending"] = {"type": "tours"}
        await show(
            update,
            f"Напиши число туров (1–{MAX_TOURS}):",
            Kb([[Btn("❌ Отмена", callback_data="tours")]]),
        )

    elif data == "sched":
        if not all_filled():
            await show(update, "Сначала заполни все 8 слотов команд.", need_teams_kb())
            return
        await send_schedule(update)
        await update.effective_chat.send_message(
            MENU_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_menu(uid)
        )

    elif data == "table":
        ud.pop("pending", None)
        await show(update, table_text(), Kb([[BACK]]))

    elif data == "mark":
        if not all_filled():
            await show(update, "Сначала заполни все 8 слотов команд.", need_teams_kb())
            return
        ud["pending"] = {"type": "markTour"}
        await show(update, f"Напиши номер тура (1–{db['tours']}):", Kb([[BACK]]))

    elif data.startswith("tr:"):
        t = int(data.split(":")[1])
        ud.pop("pending", None)
        await show(update, tour_prompt(t), mark_kb(t))

    elif data.startswith("mk:"):
        _, t, i = data.split(":")
        t, i = int(t), int(i)
        ud.pop("pending", None)
        await show(update, match_text(t, i), match_kb(t, i))

    elif data.startswith("sc:"):
        _, t, i = data.split(":")
        t, i = int(t), int(i)
        ud["pending"] = {"type": "score", "t": t, "i": i}
        await show(
            update,
            match_text(t, i) + "\n\nНапиши счёт в формате <b>2:1</b> "
            "(первое число — голы первой команды):",
            Kb([[Btn("❌ Отмена", callback_data=f"mk:{t}:{i}")]]),
        )

    elif data.startswith("rs:"):
        _, t, i = data.split(":")
        t, i = int(t), int(i)
        a, b = pairings(t)[i]
        key = pkey(t, a, b)
        db["results"].pop(key, None)
        db["dates"].pop(key, None)
        db["played"].pop(key, None)
        save()
        ud.pop("pending", None)
        await show(update, tour_prompt(t), mark_kb(t))

    elif data == "scores":
        ud.pop("pending", None)
        if not tours_with_results():
            await show(update, "⚽ Счёт матчей\n\nПока нет внесённых результатов.", Kb([[BACK]]))
        else:
            await show(update, "<b>⚽ Счёт матчей</b>\nВыбери тур:", scores_kb())

    elif data.startswith("sct:"):
        t = int(data.split(":")[1])
        ud.pop("pending", None)
        await show(
            update,
            tour_scores_text(t),
            Kb([[Btn("⬅️ К турам", callback_data="scores")], [BACK]]),
        )

    elif data == "admin" and is_owner(uid):
        ud.pop("pending", None)
        await show(update, admin_text(), admin_kb())

    elif data == "admin_add" and is_owner(uid):
        ud["pending"] = {"type": "admin"}
        await show(
            update,
            "Напиши юзернейм нового администратора (например @username).\n"
            "Он должен сначала написать боту /start.",
            Kb([[Btn("❌ Отмена", callback_data="admin")]]),
        )

    elif data.startswith("adm_del:") and is_owner(uid):
        target = int(data.split(":")[1])
        if target in db["admins"]:
            db["admins"].remove(target)
            save()
        ud.pop("pending", None)
        await show(update, admin_text(), admin_kb())


# ---------- текстовый ввод ----------
SCORE_RE = re.compile(r"^\s*(\d{1,2})\s*[:\-–—]\s*(\d{1,2})\s*$")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    # обычному пользователю на любое сообщение показываем меню с таблицей
    if not is_allowed(uid):
        await update.message.reply_text(
            MENU_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_menu(uid)
        )
        return

    ud = context.user_data
    p = ud.get("pending")
    if not p:
        return
    text = update.message.text.strip()
    reply = update.message.reply_text

    if p["type"] == "team":
        if not text or len(text) > 30:
            await reply("Название должно быть от 1 до 30 символов. Попробуй ещё раз:")
            return
        dup = any(
            t and i != p["slot"] and t.lower() == text.lower() for i, t in enumerate(db["teams"])
        )
        if dup:
            await reply("Такая команда уже есть. Напиши другое название:")
            return
        if db["teams"][p["slot"]] != text:
            clear_played_for_slot(p["slot"])
        db["teams"][p["slot"]] = text
        save()
        ud.pop("pending", None)
        await reply("<b>Команды</b>", parse_mode=ParseMode.HTML, reply_markup=teams_menu())

    elif p["type"] == "tours":
        if not text.isdigit() or not (1 <= int(text) <= MAX_TOURS):
            await reply(f"Нужно целое число от 1 до {MAX_TOURS}:")
            return
        db["tours"] = int(text)
        save()
        ud.pop("pending", None)
        await reply(MENU_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_menu(uid))

    elif p["type"] == "markTour":
        if not text.isdigit() or not (1 <= int(text) <= db["tours"]):
            await reply(f"Нужно число от 1 до {db['tours']}:")
            return
        n = int(text)
        ud.pop("pending", None)
        await reply(
            tour_prompt(n - 1),
            parse_mode=ParseMode.HTML,
            reply_markup=mark_kb(n - 1),
        )

    elif p["type"] == "score":
        m = SCORE_RE.match(text)
        if not m:
            await reply("Не понял счёт. Напиши в формате 2:1 (числа от 0 до 99):")
            return
        ga, gb = int(m.group(1)), int(m.group(2))
        t, i = p["t"], p["i"]
        a, b = pairings(t)[i]
        key = pkey(t, a, b)
        db["results"][key] = [ga, gb]
        db["dates"].setdefault(key, datetime.now(TZ).strftime("%d.%m.%Y"))
        db["played"].pop(key, None)
        save()
        ud.pop("pending", None)
        await reply(
            f"Записано: {esc(team_name(a))} {ga}:{gb} {esc(team_name(b))}\n\n" + tour_prompt(t),
            parse_mode=ParseMode.HTML,
            reply_markup=mark_kb(t),
        )

    elif p["type"] == "admin" and is_owner(uid):
        username = text.lstrip("@").lower()
        target = db["users"].get(username)
        if not target:
            await reply(
                f"Пользователь @{username} не найден. Он должен сначала написать боту /start.\n"
                "Напиши другой юзернейм или нажми «Назад»."
            )
            return
        if target == OWNER_ID or target in db["admins"]:
            await reply("Он уже имеет доступ.")
            return
        db["admins"].append(target)
        save()
        ud.pop("pending", None)
        await reply(
            f"✅ @{esc(username)} теперь администратор.\n\n" + admin_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=admin_kb(),
        )


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.effective_chat.send_document(
        document=dump().encode("utf-8"),
        filename="tournament.json",
        caption="Копия данных. Чтобы восстановить, отправь этот файл боту.",
    )


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Владелец присылает tournament.json -> данные восстанавливаются."""
    if not is_owner(update.effective_user.id):
        return
    doc = update.message.document
    if not doc.file_name or not doc.file_name.lower().endswith(".json") or doc.file_size > 1_000_000:
        return
    try:
        f = await doc.get_file()
        data = json.loads(bytes(await f.download_as_bytearray()).decode("utf-8-sig"))
        if not isinstance(data, dict) or "teams" not in data:
            raise ValueError("нет поля teams")
        apply_data(data)
        save()
    except Exception:
        logging.exception("Не удалось восстановить данные из файла")
        await update.message.reply_text("Не получилось прочитать файл. Нужен tournament.json от этого бота.")
        return
    await update.message.reply_text("✅ Данные восстановлены: команды, туры и результаты.")


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    logging.error("Ошибка в обработчике", exc_info=context.error)


def start_keepalive():
    port = os.environ.get("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("0.0.0.0", int(port)), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def main():
    start_keepalive()
    app = (
        Application.builder()
        .token(TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .get_updates_connect_timeout(30)
        .get_updates_read_timeout(30)
        .build()
    )
    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    logging.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        logging.exception("Бот упал")
        raise
