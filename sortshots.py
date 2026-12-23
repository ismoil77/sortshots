#!/usr/bin/env python3
"""Сортировка скриншотов локальной нейросетью (Ollama + Qwen3-VL).

  sortshots pull     скопировать папку Screenshots с телефона (adb), телефон не меняется
  sortshots sample   прогнать случайные N скриншотов и предложить список тем
  sortshots run      разобрать все скриншоты и разложить по папкам
  sortshots place    только разложить заново (после правки тем)
  sortshots app      приложение с живым прогрессом и проверкой: http://127.0.0.1:8765
"""
import argparse, base64, hashlib, io, json, os, random, re, shutil, subprocess, zipfile
import sys, tempfile, threading, time, urllib.error, urllib.request, zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image

ROOT = Path(os.environ.get("SORTSHOTS_ROOT", Path.home() / "Pictures" / "Скриншоты"))
SRC = ROOT / "_исходники"
DATA = ROOT / "_данные"
RESULTS = DATA / "results.jsonl"
TOPICS = DATA / "topics.json"
OVERRIDES = DATA / "overrides.json"
PLACED = DATA / "placed.json"
HINTS = DATA / "hints.json"            # подсказки владельца: попадают в инструкцию модели
QUEUE = DATA / "recheck_queue.json"    # уже разобранные скриншоты, которые надо разобрать заново
GROUPS = DATA / "same_screens.json"  # почти одинаковые экраны, которые нейросеть разложила по-разному
NOTES = DATA / "notes.json"            # комментарии владельца к отдельным скриншотам: «это не то, а вот что»
EXAMPLES = DATA / "examples"           # вырезанные куски скриншотов — образцы для обучения
LABELS = DATA / "labels.json"          # разметка {sha: тема}: на ней, вместе с исправлениями, учится классификатор
LEARNED = DATA / "learned.json"        # что думает классификатор: {sha: [тема, уверенность]} (similar.learn)
# С какой уверенности классификатор спорит с нейросетью. На 100 проверочных скриншотах: нейросеть одна 72 %,
# с ним при 0.5 — 84 % (93 % там, где тема однозначна)
LEARN_SURE = 0.5
# С облаком порог выше: где классификатор уверен на 0.9, он прав в 94 % случаев, а на остальных (пятая часть) — в 50 %
CLOUD_SURE = 0.9
# Сходство «тот же экран» (similar.py). На настоящих скриншотах при 0.97 и выше разные темы у пары почти всегда
# ошибка нейросети (одинаковые экраны набора номера в трёх разных папках), поэтому пример владельца решает сам.
SAME_SCREEN = 0.97
CROP_SIDE = 384    # образец до 384 px: читается; Ollama всё равно растянет любую картинку минимум до 1024 токенов
# Qwen3-VL тратит токен на каждые 32×32 px: 1080×2160 — 2312 токенов и ~5 с на чтение картинки,
# 900×1800 — ~1600. Меньше 1024 токенов Ollama не даст: картинку она растянет обратно.
SHOT_PIXELS = int(os.environ.get("SORTSHOTS_PIXELS", 900 * 1800))
# окно модели: инструкция ~1650 + скриншот ≤ ~1600 + пример 1024 + ответ до 768. Постоянное:
# с другим окном Ollama перезагружает модель
NUM_CTX = 5120    # KV-кэш q8_0 пробовали: ответы те же, но на 20 % медленнее, а 4B и так целиком в видеопамяти

WIN = sys.platform == "win32"
NO_WINDOW = subprocess.CREATE_NO_WINDOW if WIN else 0  # на Windows не мигать чёрными окнами консоли
APP_DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "Sortshots"

OLLAMA = "http://127.0.0.1:11434"
# На 100 проверочных скриншотах qwen3.5:4b одна — 78 %, qwen3-vl:4b-instruct — 66 % при той же видеопамяти
FAST_BY_MEMORY = {"low": "qwen3.5:2b", "high": "qwen3.5:4b"}
FAST = os.environ.get("SORTSHOTS_FAST", FAST_BY_MEMORY["high"])
STRONG = os.environ.get("SORTSHOTS_STRONG", "qwen3-vl:8b-instruct")
CLOUD = "codex"  # облако по подписке ChatGPT: официальная программа Codex, вход в неё пользователь делает сам
PHONE_DIRS = ["/sdcard/Pictures/Screenshots", "/sdcard/DCIM/Screenshots"]
EXTS = {".png", ".jpg", ".jpeg", ".webp"}

CHECK = "Проверить"
SECRET = "Личное и секретное"
# Что на скриншоте делает его секретным. Узко: «токен» (крипта) и «seed» (семена подсолнуха) на твоих
# скриншотах ловили обычное. Полный номер карты — 16 цифр подряд; «**** 1234» в чеках сюда не попадает.
SECRET_WORDS = re.compile(r"парол|password|код подтвержд|кода подтвержд|(?:смс|sms)[ -]?код|код из (?:смс|sms)|"
                          r"одноразов\w* код|verification code|login code|cvv|cvc|пин-код|pin[ -]код|"
                          r"seed[ -]phrase|сид-фраз|секретн\w* (?:фраз|ключ|слов)|резервн\w* код|recovery code|"
                          r"api[ -]?key|api-ключ|паспорт|passport", re.I)
CARD_NUMBER = re.compile(r"(?<!\d)(?:\d{4}[ -]?){3}\d{4}(?!\d)")
OTHER = "Разное"
DEV = [
    "Разработка/GitHub-репозитории",
    "Разработка/Claude скилы и плагины",
    "Разработка/MCP-серверы",
    "Разработка/AI-инструменты и модели",
    "Разработка/Код и ошибки",
    "Разработка/Другие инструменты",
]
DEFAULT_TOPICS = DEV + [
    "Переписки", "Контакты и звонки", "Банк и платежи", "Покупки и заказы", "Документы и справки",
    "Соцсети и посты", "Видео и музыка", "Карты и адреса", "Мемы и картинки",
    "Учёба и статьи", "Настройки телефона", SECRET, OTHER,
]
KINDS = ["github_repo", "skill", "mcp_server", "ai_tool", "dev_tool", "url"]
KIND_TITLES = {
    "github_repo": "GitHub-репозитории", "skill": "Скилы и плагины", "mcp_server": "MCP-серверы",
    "ai_tool": "AI-инструменты и модели", "dev_tool": "Другие инструменты", "url": "Ссылки",
}

TOPIC_HINTS = {
    "Разработка/GitHub-репозитории": "страница репозитория или README на GitHub/GitLab, список репозиториев, "
        "пост или статья, где главное — конкретный репозиторий (owner/repo, ⭐ Star, Fork)",
    "Разработка/Claude скилы и плагины": "скилы (skills, SKILL.md), плагины, slash-команды, сабагенты, хуки, "
        "CLAUDE.md / AGENTS.md для Claude Code, Codex, Cursor, OpenCode и других AI-агентов",
    "Разработка/MCP-серверы": "Model Context Protocol: MCP-серверы, их списки, установка и конфиг (mcpServers, npx … mcp)",
    "Разработка/AI-инструменты и модели": "нейросети и AI-сервисы (ChatGPT, Claude, Gemini, Midjourney…), модели, "
        "бенчмарки, промпты, ответы ИИ — если это не код, не скил и не MCP",
    "Разработка/Код и ошибки": "код, терминал, логи, стектрейсы, сообщения об ошибках, редактор кода "
        "(не калькулятор и не задача по математике)",
    "Разработка/Другие инструменты": "прочие программы, библиотеки, сервисы и CLI для разработчиков и дизайнеров (не AI, "
        "не калькулятор и не обычные приложения телефона)",
    "Переписки": "чаты в мессенджерах, SMS, письма — главное здесь разговор людей",
    "Контакты и звонки": "карточка контакта, номер телефона, профиль человека или компании (в телефонной книге, "
        "Telegram, WhatsApp), экран звонка, набор номера, журнал вызовов, пропущенный вызов — "
        "даже если в карточке есть адрес или город",
    "Банк и платежи": "переводы, чеки, балансы, банковские приложения, оплата, курсы валют",
    "Покупки и заказы": "товары, цены, корзина, заказы, доставка и отслеживание посылок, маркетплейсы, "
        "фото товара, упаковки или этикетки, журналы заказов и продаж торгового приложения",
    "Документы и справки": "справки, билеты, договоры, госуслуги, официальные бумаги (не журналы заказов и продаж)",
    "Соцсети и посты": "посты, сторис, профили, комментарии (Instagram, Telegram-каналы, X, TikTok) не про разработку",
    "Видео и музыка": "плееры, YouTube, фильмы, песни, кадры из видео",
    "Карты и адреса": "карты, маршруты, адреса, геолокация, такси",
    "Мемы и картинки": "мемы, юмор, красивые картинки, обои (не фото товара и не планы, схемы или таблицы)",
    "Учёба и статьи": "статьи, учебные материалы, курсы, новости, инструкции не про разработку",
    "Настройки телефона": "экраны настроек Android, системные уведомления и ошибки (не главный экран, "
        "не меню приложений и не пустой экран)",
    SECRET: "пароли, коды из SMS, полный номер карты с CVV, паспорт и другие документы с личными данными, "
        "ключи и секретные фразы — то, что опасно случайно переслать",
    OTHER: "калькулятор, пустой или чёрный экран, главный экран и меню приложений телефона, "
        "всё, для чего нет темы выше",
}

PROMPT = """Ты раскладываешь скриншоты с телефона по папкам. На входе один скриншот.
Сначала внимательно рассмотри его целиком: шапку приложения, адресную строку, заголовки, логотипы, иконки, мелкий текст.
Читай текст точно, буква в букву. Ничего не придумывай: пиши только то, что действительно видно.

Заполни поля строго в этом порядке:

app — какое это приложение или сайт: «Telegram», «GitHub», «Chrome: habr.com», «Google Maps»…
  Называй только если на экране видно название, адрес сайта или узнаваемый логотип. Иначе пиши «неизвестно» — не угадывай.

seen — главное на экране, одно предложение до 20 слов, с ключевыми словами как на экране.

topic — ровно одна тема из списка:
{topics}

Как выбирать тему:
1. Решай по главному содержимому, а не по приложению. Пост в Telegram про перевод денег — «Банк и платежи».
   Карточка или профиль человека с номером, экран звонка — «Контакты и звонки», а не «Переписки»: переписка — это когда видны сообщения.
   Пароль, код из SMS, полный номер карты, CVV, паспорт, секретная фраза или ключ на экране — «Личное и секретное», даже если это чат или банк.
2. Разработка важнее всего: если главное на экране — программирование, ИИ, репозиторий, скил или MCP, выбирай «Разработка/…», даже если это пост в соцсети, переписка или видео.
3. Если подходит несколько тем «Разработка/…», бери самую конкретную в таком порядке: MCP-серверы, Claude скилы и плагины, GitHub-репозитории, AI-инструменты и модели, Код и ошибки, Другие инструменты.

title — название файла на русском, 3–7 слов, конкретно про содержание.
  Хорошо: «Репозиторий browser-use на GitHub», «Перевод 500 сомони Алишеру», «Ошибка CORS в Nuxt», «MCP-сервер для Figma».
  Плохо: «Скриншот экрана», «Интересный пост», «Текст», «Изображение».
  Названия программ, репозиториев и имена людей — как на экране (латиницей, если так написано). Без даты, кавычек и эмодзи.

description — одно предложение до 20 слов на русском: что конкретно на скриншоте.

keywords — 3–6 ключевых слов: русские или как на экране.

entities — всё про разработку и ИИ, что видно на экране (если ничего — пустой список):
  github_repo — репозиторий: name «owner/repo», если видны оба, иначе только имя репозитория;
  skill — скил, плагин, slash-команда или сабагент для AI-агента;
  mcp_server — MCP-сервер;
  ai_tool — AI-сервис или модель;
  dev_tool — программа, библиотека, пакет, CLI для разработки;
  url — любая другая ссылка, видимая на экране.
  name — точно как на экране. url — только если ссылка видна на экране, или для github_repo, когда виден owner/repo (https://github.com/owner/repo); иначе пустая строка.

phones — номера телефонов, которые видны на экране (если нет — пустой список):
  number — цифры как на экране, вместе с «+» и кодом страны, если они видны;
  name — имя человека или компании рядом с номером, как на экране; если имени нет — пустая строка.

confidence — насколько ты уверен в теме:
  0.95 — тема очевидна; 0.8 — уверен, но есть похожая тема; 0.6 — колеблешься между двумя; 0.4 и ниже — не понял, что на экране.
  Будь честен: заниженная уверенность лучше, чем ошибка.

Пиши по-русски; названия и имена — как на экране. Никогда не используй китайские или другие иероглифы.
Ответь JSON в одну строку, без отступов и переносов."""


def topic_lines(topic_list):
    return "\n".join(f"- {t}: {TOPIC_HINTS[t]}" if t in TOPIC_HINTS else f"- {t}" for t in topic_list)


def schema(topics):
    return {
        "type": "object",
        "properties": {  # порядок важен: модель сначала описывает, что видит, и только потом выбирает тему
            "app": {"type": "string"},
            "seen": {"type": "string"},
            "topic": {"type": "string", "enum": topics} if topics else {"type": "string"},
            "title": {"type": "string"},
            "description": {"type": "string"},
            "keywords": {"type": "array", "items": {"type": "string"}},
            "entities": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string", "enum": KINDS},
                "name": {"type": "string"}, "url": {"type": "string"}},
                "required": ["kind", "name", "url"]}},
            "phones": {"type": "array", "maxItems": 5, "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "number": {"type": "string"}}, "required": ["name", "number"]}},
            "confidence": {"type": "number"},
        },
        "required": ["app", "seen", "topic", "title", "description", "keywords", "entities", "phones", "confidence"],
    }


# ---------- общие ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def topics():
    """Список тем. Всегда новый список: его можно менять, не портя кеш."""
    t = _cached_json(TOPICS, None)
    if t is None:
        save_json(TOPICS, DEFAULT_TOPICS)
        t = DEFAULT_TOPICS
    return t + ([] if OTHER in t else [OTHER])


def sources():
    return sorted(p for p in SRC.rglob("*") if p.suffix.lower() in EXTS and p.is_file())


def sha1(path):
    return hashlib.sha1(path.read_bytes()).hexdigest()


def load_results():
    res = {}
    if RESULTS.exists():
        for line in RESULTS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                res.setdefault(r["sha"], {}).update(r)
    return res


_lock = threading.Lock()


def append_result(rec):
    with _lock, RESULTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def shot_date(path):
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", path.name)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")


# ---------- ollama ----------

def ollama_up():
    try:
        urllib.request.urlopen(OLLAMA + "/api/version", timeout=2)
        return True
    except OSError:
        return False


class OllamaMissing(RuntimeError):
    pass


def run(cmd, **kw):
    return subprocess.run(cmd, creationflags=NO_WINDOW, **kw)


def popen(cmd, **kw):
    return subprocess.Popen(cmd, creationflags=NO_WINDOW, **kw)


def open_path(path):
    if WIN:
        os.startfile(path)
    else:
        popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)], start_new_session=True)


def find_ollama():
    found = shutil.which("ollama")
    if not found and WIN:  # установщик Ollama кладёт сюда; PATH обновится только после перезапуска
        exe = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
        found = str(exe) if exe.exists() else None
    return found


def ensure_ollama():
    if ollama_up():
        return
    exe = find_ollama()
    if not exe:
        raise OllamaMissing("Ollama не установлена")
    DATA.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, OLLAMA_NUM_PARALLEL="1", OLLAMA_FLASH_ATTENTION="1", OLLAMA_KEEP_ALIVE="30m")
    popen([exe, "serve"], env=env, stdout=open(DATA / "ollama.log", "ab"),
          stderr=subprocess.STDOUT, start_new_session=not WIN)
    for _ in range(60):
        if ollama_up():
            return
        time.sleep(0.5)
    raise RuntimeError("Ollama не запустилась, смотри " + str(DATA / "ollama.log"))


def download(url, dest, progress=None):
    """Скачать файл с прогрессом progress(done, total)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=60) as r, tmp.open("wb") as f:
        total, done = int(r.headers.get("Content-Length") or 0), 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    tmp.replace(dest)


def find_adb(progress=None):
    """adb из PATH, иначе свой из Android platform-tools (скачивается один раз, ~13 МБ)."""
    found = shutil.which("adb")
    if found:
        return found
    exe = APP_DATA / "platform-tools" / ("adb.exe" if WIN else "adb")
    if not exe.exists():
        osname = "windows" if WIN else "darwin" if sys.platform == "darwin" else "linux"
        z = APP_DATA / "platform-tools.zip"
        download(f"https://dl.google.com/android/repository/platform-tools-latest-{osname}.zip", z, progress)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(APP_DATA)
        z.unlink()
        if not WIN:
            exe.chmod(0o755)
    return str(exe)


def prep_image(path, pixels=None):
    """Скриншот для нейросети: не больше pixels точек (и не шире 1080), чтобы мелкий текст читался,
    а длинный скриншот с прокруткой не съедал всё окно модели."""
    with Image.open(path) as im:
        im = im.convert("RGB")
        w, h = im.size
        k = min(1.0, 1080 / w, ((pixels or SHOT_PIXELS) / (w * h)) ** 0.5)
        if k < 1:
            im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode()


def save_crop(path, box, name):
    """Вырезать часть скриншота (box — доли от 0 до 1: x, y, ширина, высота) в образец. Вернёт путь от DATA."""
    x, y, w, h = (max(0.0, min(1.0, float(v))) for v in box)
    EXAMPLES.mkdir(parents=True, exist_ok=True)
    with Image.open(path) as im:
        im = im.convert("RGB")
        iw, ih = im.size
        left, top = int(x * iw), int(y * ih)
        part = im.crop((left, top, max(left + 1, min(iw, int((x + w) * iw))), max(top + 1, min(ih, int((y + h) * ih)))))
        part.thumbnail((CROP_SIDE, CROP_SIDE))
        out = EXAMPLES / f"{name}.jpg"
        part.save(out, "JPEG", quality=88)
    return out.relative_to(DATA).as_posix()


def b64_file(path):
    return base64.b64encode(Path(path).read_bytes()).decode()


def small_image(path, side=448):
    """Пример для нейросети: виден вид экрана, а мелкий текст не нужен — так он дешевле в токенах."""
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((side, side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def examples_messages(similar, image=True):
    """Похожие примеры владельца (их находит similar.nearest) — отдельной парой сообщений перед скриншотом."""
    if not similar:
        return []
    # картинкой только самый похожий пример: каждая картинка стоит не меньше 1024 токенов,
    # а остальным хватает текста — тема и пояснение владельца
    images, lines = [], []
    for i, (score, e) in enumerate(similar, 1):
        what = "кусок скриншота, который выделил владелец" if e["kind"] == "crop" else "похожий скриншот"
        if i == 1 and image:
            images.append(b64_file(DATA / e["crop"]) if e["kind"] == "crop" else small_image(e["path"]))
            head = f"Картинка — {what}"
        else:
            head = f"Ещё {what}, без картинки"
        lines.append(f"{head} (сходство {score:.0%})"
                     + (f": владелец отнёс его к теме «{e['topic']}»" if e.get("topic") else "")
                     + (f". Владелец пояснил: {e['text']}" if e.get("text") else "") + ".")
    return [{"role": "user", "images": images,
             "content": "Примеры, на которых владелец тебя поправил. Они похожи на скриншот, который будет дальше:\n"
                        + "\n".join(lines)
                        + "\nЕсли скриншот действительно такой же по смыслу, разбери его так, как хочет владелец."},
            {"role": "assistant", "content": "Понял, учту эти примеры."}]


def hints_block():
    """Правила владельца — в сообщении рядом со скриншотом: маленькая модель так слушается их лучше,
    чем в общей инструкции, а сама инструкция не меняется и остаётся в кеше Ollama."""
    # правила по приложению работают по имени файла, нейросеть его не видит — ей они ни к чему
    hints = [h for h in load_json(HINTS, []) if h.get("text") and not h.get("app")]
    if not hints:
        return ""
    lines = [f"- {h['text']}" + (f" → тема «{h['topic']}»" if h.get("topic") else "") for h in hints]
    return ("\n\nПравила владельца. Они важнее общих правил: если скриншот подходит под правило, "
            "ставь тему из правила.\n" + "\n".join(lines))


_cache = {}


def _cached_json(path, default, make=None):
    """Файл, который читают на каждый скриншот: перечитывается, только если изменился.
    make — что построить из прочитанного (строится тоже один раз)."""
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        stamp = None
    key = (path, make)  # один файл читают и как есть, и разобранным: это разные записи
    if _cache.get(key, (0,))[0] != stamp:
        value = load_json(path, default)
        _cache[key] = (stamp, make(value) if make else value)
    return _cache[key][1]


def same_screens():
    """{sha: [тема большинства, сколько таких же]} — пересчитывает app после каждой раскладки."""
    return _cached_json(GROUPS, {})


def labels():
    return _cached_json(LABELS, {})


def learned():
    return _cached_json(LEARNED, {})


def word_rules():
    """Подсказки с папкой и словами или приложением: [(регулярка или None, тема, слова, приложение)]."""
    return _cached_json(HINTS, [], _rules)


def _rules(hints):
    return [(words_pattern(h.get("words", "")), h["topic"], h.get("words", ""), h.get("app", ""))
            for h in hints if h.get("topic") and (h.get("app") or words_pattern(h.get("words", "")))]


# Samsung и большинство Android пишут приложение в имя файла: Screenshot_20240402_130343_Calculator Plus.jpg
APP_IN_NAME = re.compile(r"Screenshot_\d{8}[_-]\d{6}_(.+?)(?:~\d+)?\.\w+$")


def app_of(src):
    """Приложение из имени файла скриншота или пустая строка."""
    m = APP_IN_NAME.match(Path(src).name)
    return m.group(1).strip() if m else ""


def answer_text(f):
    """Текст прошлого ответа модели, по которому ищем похожие скриншоты."""
    return " ".join([f.get(k, "") for k in ("app", "seen", "title", "description")] + f.get("keywords", [])) if f else ""


def words_pattern(words):
    """«контакт, номер телефона» → регулярка, которая находит любое из слов."""
    parts = [re.escape(w.strip()) for w in re.split(r"[,;\n]", words) if w.strip()]
    return re.compile("|".join(parts), re.I) if parts else None


def queue_matching(pattern, res=None, skip=()):
    """Поставить в очередь перепроверки разобранные скриншоты, чей ответ подходит под pattern. Вернёт сколько."""
    res = res if res is not None else load_results()
    return queue_add([sha for sha, r in res.items() if sha not in skip and pattern.search(answer_text(r.get("fast")))])


def queue_add(shas, front=False):
    """Добавить в очередь перепроверки; front — разобрать раньше всех остальных. Вернёт сколько новых."""
    with _lock:
        q, new = load_json(QUEUE, []), list(dict.fromkeys(shas))
        old, first = set(q), set(new)
        if front:
            save_json(QUEUE, new + [x for x in q if x not in first])
            return len(first - old)
        added = [x for x in new if x not in old]
        save_json(QUEUE, q + added)
        return len(added)


def add_topic(name):
    t = topics()
    if name and name not in t:
        t.insert(len(t) - 1 if t[-1] == OTHER else len(t), name)
        save_json(TOPICS, t)
    return t


def ask(model, path, topic_list, host=OLLAMA, sha=None, similar=None, pixels=None, stats=None):
    """stats — словарь, куда записать, сколько токенов прочитано и сколько секунд ушло (для замеров)."""
    try:
        # в облако уходит только сам скриншот: картинки других скриншотов (примеры) не отправляем
        return _ask(model, path, topic_list, host, sha, similar, pixels, stats, image=model != CLOUD)
    except urllib.error.HTTPError as e:
        if e.code != 400 or b"exceeds" not in e.read():
            raise
    # не влезло в окно (много правил, вырезка в комментарии): пример без картинки, скриншот поменьше
    return _ask(model, path, topic_list, host, sha, similar, 736 * 1472, stats, image=False)


def _ask(model, path, topic_list, host, sha, similar, pixels, stats, image):
    user = {"role": "user", "images": [prep_image(path, pixels)], "content": "Разбери этот скриншот." + hints_block()}
    note = load_json(NOTES, {}).get(sha) if sha else None
    if note:
        user["content"] += ("\n\nВладелец уже смотрел этот скриншот и сказал, что прошлый разбор неверный. "
                            "Его комментарий важнее всего остального: " + (note.get("text") or "разбери внимательнее"))
        if note.get("crop") and (DATA / note["crop"]).exists():
            user["images"].append(b64_file(DATA / note["crop"]))
            user["content"] += "\nВторая картинка — часть этого скриншота, на которую владелец просит обратить внимание."
    body = {
        "model": model, "stream": False, "think": False, "keep_alive": "30m",
        "format": schema(topic_list),
        "options": {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": 768},
        "messages": [  # инструкция в system: Ollama кеширует её между запросами, модель читает только картинку
            {"role": "system", "content": PROMPT.format(topics=topic_lines(topic_list or DEFAULT_TOPICS))},
            *examples_messages(similar, image and not (note or {}).get("crop")), user],
    }
    if model == CLOUD:
        resp = ask_codex(body["messages"], body["format"])
    else:
        req = urllib.request.Request(host + "/api/chat", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            resp = json.loads(r.read())
    out = json.loads(resp["message"]["content"])
    if model == CLOUD:
        out["cloud"] = True
    if stats is not None:
        stats.update(prompt=resp.get("prompt_eval_count"), answer=resp.get("eval_count"),
                     seconds=round(resp.get("total_duration", 0) / 1e9, 2))
    out["confidence"] = max(0.0, min(1.0, float(out.get("confidence") or 0)))
    if similar:  # на какие примеры опиралась: нужно, чтобы поймать спор с примером владельца
        out["similar"] = [{"score": sc, "topic": e.get("topic", ""), "kind": e["kind"]} for sc, e in similar]
    return out


def codex_ready():
    """Codex установлен и в него вошли: «готов», «нет входа» или «не установлен»."""
    exe = shutil.which("codex")
    if not exe:
        return "не установлен"
    try:
        return "готов" if run([exe, "login", "status"], capture_output=True, timeout=20).returncode == 0 else "нет входа"
    except (OSError, subprocess.TimeoutExpired):
        return "нет входа"


def strict(node):
    """Схема ответа для Codex: ему нужно явное «других полей нет» у каждого объекта."""
    if node["type"] == "object":
        return dict(node, additionalProperties=False, properties={k: strict(v) for k, v in node["properties"].items()})
    return dict(node, items=strict(node["items"])) if node["type"] == "array" else node


def ask_codex(messages, fmt):
    """Тот же вопрос, но через Codex. Ключей и паролей приложение не видит: вход хранит сам Codex.
    Без команд оболочки и в пустой папке: текст на скриншоте не должен заставить его что-то сделать."""
    exe = shutil.which("codex")
    if not exe:
        raise RuntimeError("Codex не установлен")
    with tempfile.TemporaryDirectory(prefix="sortshots-") as tmp:
        tmp, pics = Path(tmp), []
        for b in (b for m in messages for b in m.get("images", [])):
            pics += ["-i", str(tmp / f"{len(pics)}.jpg")]
            Path(pics[-1]).write_bytes(base64.b64decode(b))
        (tmp / "schema.json").write_text(json.dumps(strict(fmt), ensure_ascii=False), encoding="utf-8")
        r = run([exe, "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "-s", "read-only",
                 "--disable", "shell_tool", "-C", str(tmp), "--output-schema", str(tmp / "schema.json"),
                 "-o", str(tmp / "out.json"), *pics, "-"],
                input="\n\n".join(m["content"] for m in messages), capture_output=True, text=True, encoding="utf-8", timeout=300)
        if r.returncode or not (tmp / "out.json").exists():
            raise RuntimeError("Codex не ответил (вход или лимит подписки?): " + (r.stderr or r.stdout).strip()[-200:])
        return {"message": {"content": (tmp / "out.json").read_text(encoding="utf-8")}}


def analyze(items, model, stage, topic_list, workers=1):
    done, total, t0 = 0, len(items), time.time()
    with ThreadPoolExecutor(workers) as pool:
        futs = {pool.submit(ask, model, p, topic_list, sha=sha): (sha, p) for sha, p in items}
        for fut in as_completed(futs):
            sha, p = futs[fut]
            done += 1
            try:
                append_result({"sha": sha, "src": p.relative_to(SRC).as_posix(), stage: fut.result()})
            except Exception as e:  # одна битая картинка не должна останавливать весь прогон
                print(f"  ошибка {p.name}: {e}", file=sys.stderr)
            if done % 10 == 0 or done == total:
                el = time.time() - t0
                print(f"  {stage}: {done}/{total}, {el / done:.1f} с/шт, осталось ~{el / done * (total - done) / 60:.0f} мин")


# ---------- решение по теме ----------

def final(r, topic_list):
    ov = _cached_json(OVERRIDES, {}).get(r["sha"])
    fast, strong = r.get("fast"), r.get("strong")
    guess = learned().get(r["sha"])
    best = strong or fast
    sure = max(LEARN_SURE, CLOUD_SURE) if (best or {}).get("cloud") else LEARN_SURE
    if not (guess and guess[1] >= sure and guess[0] in topic_list):
        guess = None
    if not best:
        quick = labels().get(r["sha"]) or (guess and guess[0])
        if not quick:
            return None
        # нейросеть до него ещё не дошла, а папка уже известна: лежит там под именем приложения,
        # название и описание появятся после разбора
        best = {"topic": quick, "title": app_of(r["src"]) or "Скриншот", "description": "", "keywords": [],
                "confidence": guess[1] if guess else 1.0}
    # Самооценке маленькой модели верить нельзя (почти всегда 0.95), поэтому главный сигнал —
    # согласие двух моделей. Разошлись — решает человек в «Проверить».
    topic = best["topic"] if best["topic"] in topic_list else CHECK
    if strong and fast and strong["topic"] != fast["topic"] and not strong.get("cloud"):  # облаку верим: оно точнее
        topic = CHECK
    elif max((x["confidence"] for x in (fast, strong) if x), default=1) < 0.7:
        topic = CHECK
    why = "проверено в облаке" if best.get("cloud") else ""
    # Почти одинаковые экраны — туда же, куда большинство таких же (нейросеть иногда кладёт их по-разному)
    group = same_screens().get(r["sha"])
    if group and group[0] in topic_list and topic != CHECK:
        topic, why = group[0], f"как такие же экраны ({group[1]} шт.)"
    # Классификатор, обученный на разметке и исправлениях владельца: по картинке целиком он точнее нейросети
    if guess:
        topic, why = guess[0], f"по обучению ({guess[1]:.0%})"
    # Секретное: пароль, код, полный номер карты, паспорт — отдельно, чтобы случайно не переслать
    said_all = " ".join([best.get("title", ""), best.get("description", ""), best.get("seen", "")] + best.get("keywords", []))
    if SECRET in topic_list and (m := SECRET_WORDS.search(said_all) or CARD_NUMBER.search(said_all)):
        topic, why = SECRET, "секретное: " + ("номер карты" if m.re is CARD_NUMBER else m.group(0).lower())
    # Правило владельца: скриншот из приложения из подсказки или в названии и ключевых словах есть
    # слово из неё — сразу в её папку
    said = " ".join([best.get("title", "")] + best.get("keywords", []))
    app = app_of(r.get("src", ""))
    for pat, rule_topic, words, rule_app in word_rules():
        if rule_topic not in topic_list:
            continue
        if rule_app and rule_app == app and topic != SECRET:  # пароль в банке всё равно в секретное
            topic, why = rule_topic, f"из приложения {app}"
            break
        if pat and pat.search(said):
            topic, why = rule_topic, f"по словам: {words}"
            break
    # Почти тот же экран, что владелец уже разложил сам, — туда же, что бы ни сказала нейросеть
    same = [x for x in best.get("similar", []) if x["score"] >= SAME_SCREEN and x["kind"] == "shot"
            and x["topic"] in topic_list + [CHECK]]
    if same:
        topic, why = same[0]["topic"], f"как твой пример (сходство {same[0]['score']:.0%})"
    label = labels().get(r["sha"])
    if label in topic_list:
        topic, why = label, "по разметке"
    if isinstance(ov, str):  # старый формат: только папка
        ov = {"topic": ov}
    ov = ov or {}
    out = dict(best, topic=ov.get("topic") or topic, why="исправлено вручную" if ov.get("topic") else why)
    if ov.get("title"):  # название, исправленное вручную
        out["title"] = ov["title"]
    return out


def needs_strong(r, topic_list, cloud=False):
    """cloud — перепроверяет облако: туда идёт всё, в чём локальный разбор не уверен, кроме секретного."""
    f = r.get("fast")
    if not f or r.get("strong"):
        return False
    if cloud and (f["topic"] == SECRET or final(r, topic_list)["topic"] == SECRET):
        return False
    guess = learned().get(r["sha"])
    if guess and guess[1] >= (max(LEARN_SURE, CLOUD_SURE) if cloud else LEARN_SURE):  # папку уже знает классификатор: сильная модель (в 8 раз медленнее)
        return guess[0].startswith("Разработка/")  # нужна только ради имён и ссылок в «Разработке»
    if cloud:
        return r["sha"] not in labels()
    return f["confidence"] < 0.8 or f["topic"].startswith("Разработка/") or f["topic"] not in topic_list


# ---------- метаданные (без пережатия картинки) ----------

XMP_HDR = b"http://ns.adobe.com/xap/1.0/\x00"


def xmp_packet(title, desc, keywords, topic):
    li = "".join(f"<rdf:li>{escape(k)}</rdf:li>" for k in keywords)
    return (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:xmp="http://ns.adobe.com/xap/1.0/">'
        f'<dc:title><rdf:Alt><rdf:li xml:lang="x-default">{escape(title)}</rdf:li></rdf:Alt></dc:title>'
        f'<dc:description><rdf:Alt><rdf:li xml:lang="x-default">{escape(desc)}</rdf:li></rdf:Alt></dc:description>'
        f"<dc:subject><rdf:Bag>{li}</rdf:Bag></dc:subject><xmp:Label>{escape(topic)}</xmp:Label>"
        '</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>'
    ).encode()


def utf16(s):
    return (s + "\x00").encode("utf-16-le")


def jpeg_meta(data, path, title, desc, keywords, xmp):
    with Image.open(path) as im:
        exif = im.getexif()
    exif[0x010E] = desc.encode()   # ImageDescription, байты: иначе Pillow заменит кириллицу на «?»
    exif[0x9C9B] = utf16(title)    # XPTitle (видно в свойствах файла в Windows)
    exif[0x9C9C] = utf16(desc)     # XPComment
    exif[0x9C9E] = utf16("; ".join(keywords))  # XPKeywords
    exif_bytes = exif.tobytes()
    if not exif_bytes.startswith(b"Exif"):
        exif_bytes = b"Exif\x00\x00" + exif_bytes
    i, keep = 2, []
    while i + 4 <= len(data) and data[i] == 0xFF and data[i + 1] != 0xDA:
        n = int.from_bytes(data[i + 2:i + 4], "big")
        seg = data[i:i + 2 + n]
        if not (data[i + 1] == 0xE1 and (seg[4:].startswith(b"Exif\x00\x00") or seg[4:].startswith(XMP_HDR))):
            keep.append(seg)
        i += 2 + n
    app1 = lambda p: b"\xff\xe1" + (len(p) + 2).to_bytes(2, "big") + p
    new = [app1(exif_bytes)] if len(exif_bytes) < 65000 else []
    new.append(app1(XMP_HDR + xmp))
    app0 = [s for s in keep if s[1] == 0xE0]
    return b"\xff\xd8" + b"".join(app0 + new + [s for s in keep if s[1] != 0xE0]) + data[i:]


def png_meta(data, title, desc, keywords, xmp):
    chunk = lambda t, b: len(b).to_bytes(4, "big") + t + b + zlib.crc32(t + b).to_bytes(4, "big")
    itxt = lambda k, v: chunk(b"iTXt", k.encode() + b"\x00\x00\x00\x00\x00" + v)
    ours = {b"XML:com.adobe.xmp", b"Title", b"Description", b"Keywords"}
    out, i = [data[:8]], 8
    while i < len(data):
        n = int.from_bytes(data[i:i + 4], "big")
        t, body = data[i + 4:i + 8], data[i + 8:i + 8 + n]
        if not (t in (b"iTXt", b"tEXt", b"zTXt") and body.split(b"\x00", 1)[0] in ours):
            out.append(data[i:i + 12 + n])
        if t == b"IHDR":
            out += [itxt("XML:com.adobe.xmp", xmp), itxt("Title", title.encode()),
                    itxt("Description", desc.encode()), itxt("Keywords", "; ".join(keywords).encode())]
        i += 12 + n
    return b"".join(out)


def write_with_meta(src, dst, info):
    data, kw = src.read_bytes(), [k for k in info["keywords"] if k][:12]
    xmp = xmp_packet(info["title"], info["description"], kw, info["topic"])
    try:
        if data[:2] == b"\xff\xd8":
            data = jpeg_meta(data, src, info["title"], info["description"], kw, xmp)
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            data = png_meta(data, info["title"], info["description"], kw, xmp)
    except Exception as e:  # метаданные — бонус, файл всё равно копируем
        print(f"  метаданные не записались в {dst.name}: {e}", file=sys.stderr)
        data = src.read_bytes()
    dst.write_bytes(data)
    st = src.stat()
    os.utime(dst, (st.st_atime, st.st_mtime))
    for k, v in (("user.xdg.comment", info["description"]), ("user.xdg.tags", ",".join(kw))):
        try:
            os.setxattr(dst, k, v.encode())
        except (OSError, AttributeError):  # AttributeError: на Windows нет setxattr
            pass


# ---------- раскладка ----------

def clean_name(s):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", s).strip(" .")
    return re.sub(r"\s+", " ", s)[:90] or "скриншот"


def load_placed():
    """Куда разложен каждый скриншот: {sha: путь от ROOT}. Пути относительные, чтобы папку можно было
    перенести (или открыть с другого диска/системы). Старые записи с полным путём вне ROOT пропускаем."""
    return _cached_json(PLACED, {}, _relative)  # страница спрашивает раз в секунду: не менять, а копировать


def _relative(raw):
    out, root = {}, ROOT.as_posix().rstrip("/") + "/"
    for sha, p in raw.items():
        p = p.replace("\\", "/")
        if p.lower().startswith(root.lower()):
            out[sha] = p[len(root):]
        elif not (p.startswith("/") or re.match(r"^[A-Za-z]:", p)):
            out[sha] = p
    return out


def place(verbose=True, res=None):
    """res — уже загруженные результаты (приложение держит их в памяти и не перечитывает файл)."""
    topic_list, res = topics(), res if res is not None else load_results()
    placed, taken = dict(load_placed()), set()
    rows, ents = [], []
    for sha, r in sorted(res.items(), key=lambda kv: kv[1]["src"]):
        src = SRC / r["src"]
        info = final(r, topic_list)
        if not info or not src.exists():
            continue
        base = f"{shot_date(src)} {clean_name(info['title'])}"
        folder = ROOT / info["topic"]
        name, n = base + src.suffix.lower(), 2
        while str(folder / name) in taken:
            name, n = f"{base} ({n}){src.suffix.lower()}", n + 1
        dst = folder / name
        taken.add(str(dst))
        old, rel = placed.get(sha), dst.relative_to(ROOT).as_posix()
        if old != rel or not dst.exists():
            if old and old != rel and (ROOT / old).exists():
                (ROOT / old).unlink()
            folder.mkdir(parents=True, exist_ok=True)
            write_with_meta(src, dst, info)
            placed[sha] = rel
        rows.append([str(rel), info["topic"], info["title"], info["description"],
                     ", ".join(info["keywords"]), f"{info['confidence']:.2f}", r["src"]])
        ents += [(e, info, rel) for e in info.get("entities", []) if e.get("name")]
    save_json(PLACED, placed)
    for top in ROOT.iterdir():  # пустые папки от старых тем (служебные «_…» не обходим: там тысячи файлов)
        if top.is_dir() and not top.name.startswith("_"):
            for d, _, _ in os.walk(top, topdown=False):
                if not os.listdir(d):
                    os.rmdir(d)
    write_index(rows)
    write_dev(ents)
    if verbose:
        print(Counter(r[1] for r in rows).most_common())
        print(f"Готово: {len(rows)} файлов в {ROOT}")


def write_index(rows):
    import csv
    with (ROOT / "index.csv").open("w", newline="", encoding="utf-8-sig") as f:  # -sig: Excel поймёт кириллицу
        w = csv.writer(f)
        w.writerow(["файл", "тема", "название", "описание", "ключевые слова", "уверенность", "исходник"])
        w.writerows(rows)


CONTACT_TOPIC = "Контакты и звонки"
CONTACT_WORDS = re.compile(r"звон|вызов|контакт|номер телефона|абонент", re.I)  # старые разборы без поля phones
PHONE = re.compile(r"\+?\d[\d\s().-]{6,}\d")
NAME_AFTER = re.compile(r"(?:\bот|[Кк]онтакт|[Пп]рофиль|[Вв]ызов|[Зз]вонок)\s+(?!на\b|по\b|с\b|номер)([А-ЯЁA-Z][^,;|]*?)"
                        r"(?=\s+(?:в|на|из|с)\s|\s*[,;|]|$)")


def phone_key(raw):
    """Номер для телефонной книги. 9 цифр — мобильный Таджикистана без кода: добавляем +992."""
    digits = re.sub(r"\D", "", raw)
    if not 9 <= len(digits) <= 13:  # короче — обрывок, длиннее — склеенные цифры, а не номер
        return None
    if len(digits) == 9:
        return "+992" + digits
    if raw.strip().startswith("+") or (len(digits) == 12 and digits.startswith("992")):
        return "+" + digits
    return digits


def contacts(topic_list=None):
    """Номера со всех скриншотов: из поля phones (новые разборы) или из текста скриншотов в «Контактах и звонках»."""
    topic_list = topic_list or topics()
    book = {}
    for r in load_results().values():
        f = final(r, topic_list) if r.get("fast") else None
        if not f:
            continue
        found = [(p.get("name", ""), p.get("number", "")) for p in f.get("phones", [])]
        if not found and (f["topic"] == CONTACT_TOPIC or CONTACT_WORDS.search(f["title"])):
            text = " ".join([f["title"], f.get("seen", ""), f.get("description", "")])
            m = NAME_AFTER.search(f["title"])
            found = [(m.group(1).strip() if m else "", n) for n in PHONE.findall(text)]
        for name, number in found:
            key = phone_key(number)
            if key and (key not in book or len(name) > len(book[key])):
                book[key] = name.strip()
    return book


def write_vcf(book, path=None):
    path = path or ROOT / "Контакты.vcf"
    cards = []
    for number, name in sorted(book.items(), key=lambda kv: (kv[1] == "", kv[1].lower())):
        fn = (name or number).replace("\\", "").replace(";", ",")
        cards.append(f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:{fn}\r\nN:{fn};;;;\r\nTEL;TYPE=CELL:{number}\r\n"
                     f"NOTE:Найдено на скриншоте (Разбор скриншотов)\r\nEND:VCARD\r\n")
    path.write_text("".join(cards), encoding="utf-8")
    return path


def write_dev(ents):
    seen = {}
    for e, info, rel in ents:
        key = (e["kind"], e["name"].strip().lower())
        item = seen.setdefault(key, {"e": e, "files": [], "desc": info["description"]})
        if e.get("url") and not item["e"].get("url"):
            item["e"] = e
        item["files"].append(rel)
    lines = ["# Разработка: всё, что нашлось на скриншотах", "",
             "Ссылки собраны нейросетью с экрана. Если ссылки нет, значит на скриншоте её не было видно.", ""]
    for kind in KINDS:
        items = sorted((v for k, v in seen.items() if k[0] == kind), key=lambda v: v["e"]["name"].lower())
        if not items:
            continue
        lines += [f"## {KIND_TITLES[kind]} ({len(items)})", ""]
        for v in items:
            e = v["e"]
            url = e.get("url") or (f"https://github.com/{e['name']}" if kind == "github_repo"
                                   and re.fullmatch(r"[\w.-]+/[\w.-]+", e["name"]) else "")
            head = f"[{e['name']}]({url})" if url else e["name"]
            shots = ", ".join(f"[{i + 1}](<{f}>)" for i, f in enumerate(v["files"][:5]))
            desc = v["desc"].rstrip(" .") + "."
            lines.append(f"- **{head}**: {desc} Скриншоты: {shots}")
        lines.append("")
    (ROOT / "РАЗРАБОТКА.md").write_text("\n".join(lines), encoding="utf-8")


# ---------- команды ----------

def cmd_pull(_):
    adb = find_adb()
    out = run([adb, "get-state"], capture_output=True, text=True)
    if out.stdout.strip() != "device":
        sys.exit("Телефон не готов: " + (out.stderr.strip() or out.stdout.strip())
                 + "\nРазблокируй телефон и нажми «Разрешить отладку по USB».")
    SRC.mkdir(parents=True, exist_ok=True)
    for d in PHONE_DIRS:
        if run([adb, "shell", "test", "-d", d]).returncode == 0:
            print("Копирую", d)
            dest = SRC / Path(d).parent.name  # Pictures/ и DCIM/ отдельно, чтобы одинаковые имена не затёрлись
            dest.mkdir(parents=True, exist_ok=True)
            run([adb, "pull", "-a", d, str(dest)], check=True)
    print(f"На компьютере: {len(sources())} скриншотов в {SRC}. Телефон больше не нужен.")


def index_sources():
    cache = load_json(DATA / "sha_cache.json", {})
    out, changed = [], False
    for p in sources():
        st = p.stat()
        key = f"{p.relative_to(SRC)}|{st.st_size}|{int(st.st_mtime)}"
        if key not in cache:
            cache[key], changed = sha1(p), True
        out.append((cache[key], p))
    if changed:
        save_json(DATA / "sha_cache.json", cache)
    uniq = {}
    for sha, p in out:
        uniq.setdefault(sha, p)  # одинаковые скриншоты разбираем один раз
    return list(uniq.items())


def cmd_sample(a):
    ensure_ollama()
    items = index_sources()
    random.seed(1)
    pick = random.sample(items, min(a.n, len(items)))
    print(f"Пробный прогон: {len(pick)} скриншотов")
    res = [{"src": p.name, **ask(FAST, p, None)} for _, p in pick]
    save_json(DATA / "sample.json", res)
    for t, n in Counter(r["topic"] for r in res).most_common():
        print(f"{n:4}  {t}")


def cmd_run(a):
    ensure_ollama()
    topic_list, items = topics(), index_sources()
    res = load_results()
    todo = [(s, p) for s, p in items if "fast" not in res.get(s, {})]
    print(f"Всего {len(items)} уникальных, новых {len(todo)}")
    if todo:
        analyze(todo, FAST, "fast", topic_list)
    res = load_results()
    by = dict(items)
    todo = [(s, by[s]) for s, r in res.items() if s in by and needs_strong(r, topic_list)]
    if todo and not a.no_strong:
        print(f"Перепроверка сильной моделью: {len(todo)}")
        analyze(todo, STRONG, "strong", topic_list, workers=1)
    place()


CONTACT_HINT = "контакт, профил, звон, вызов, визитк, номер телефона, телефонн"


def cmd_recheck(a):
    """Поставить в очередь и заново разобрать скриншоты, где в прошлом ответе есть одно из слов a.match."""
    if a.add_topic and not a.dry_run:
        add_topic(a.add_topic)
    pat = words_pattern(a.match)
    if a.dry_run:
        print("Подходит:", sum(1 for r in load_results().values() if pat.search(answer_text(r.get("fast")))))
        return
    print("В очередь добавлено:", queue_matching(pat))
    if not a.queue_only:
        process_queue()


def process_queue():
    ensure_ollama()
    res, by = load_results(), dict(index_sources())
    todo = [(sha, by[sha]) for sha in load_json(QUEUE, []) if sha in by]
    print(f"Перепроверка: {len(todo)}")
    if todo:
        analyze(todo, FAST, "fast", topics())
        for sha, _ in todo:
            recheck_done(sha, res.get(sha, {}))
        place()


def recheck_done(sha, r):
    """Скриншот разобран заново: убрать из очереди и сбросить старую перепроверку сильной моделью."""
    if r.get("strong"):
        append_result({"sha": sha, "src": r["src"], "strong": None})
    with _lock:
        save_json(QUEUE, [x for x in load_json(QUEUE, []) if x != sha])


def cmd_place(_):
    place()


def cmd_app(_):
    import app
    app.main()


def main():
    for stream in (sys.stdout, sys.stderr):  # консоль Windows не в UTF-8: без этого кириллица роняет print
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pull").set_defaults(f=cmd_pull)
    s = sub.add_parser("sample")
    s.add_argument("-n", type=int, default=80)
    s.set_defaults(f=cmd_sample)
    r = sub.add_parser("run")
    r.add_argument("--no-strong", action="store_true", help="без перепроверки сильной моделью")
    r.set_defaults(f=cmd_run)
    sub.add_parser("place").set_defaults(f=cmd_place)
    rc = sub.add_parser("recheck", help="перепроверить часть скриншотов (по умолчанию — похожие на контакты)")
    rc.add_argument("--match", default=CONTACT_HINT, help="слова через запятую, которые ищем в прошлом ответе модели")
    rc.add_argument("--queue-only", action="store_true", help="только поставить в очередь (разберёт приложение)")
    rc.add_argument("--add-topic", default="Контакты и звонки", help="добавить тему, если её ещё нет ('' — не добавлять)")
    rc.add_argument("--dry-run", action="store_true", help="только посчитать")
    rc.set_defaults(f=cmd_recheck)
    sub.add_parser("app").set_defaults(f=cmd_app)
    a = ap.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    a.f(a)


if __name__ == "__main__":
    main()
