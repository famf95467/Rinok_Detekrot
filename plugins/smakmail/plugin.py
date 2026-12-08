# -*- coding: utf-8 -*-
"""Плагин «Почты SmakMail»: выдача адреса почты покупателю и пересылка magic-link из письма (версия 1.5).

Поток: заказ оплачен -> покупателю в чат уходит адрес свободной почты и инструкция -> покупатель вводит адрес на сайте
платформы и пишет команду !ссылка -> плагин ждёт письмо по IMAP и отправляет ссылку в чат заказа.
Плагин ничего не покупает у SmakMail: ящики (адрес:пароль) вы загружаете сами. API SmakMail нужен только чтобы понять,
пуст ли ящик (свободный ящик = в нём нет писем).

Безопасность (сделано намеренно):
  - плагин по умолчанию ВЫКЛЮЧЕН; автовыдача адреса и автовыдача ссылки включаются отдельными галочками, тоже выключены;
  - работает только с заказами по лотам, которые вы отметили в настройках (пока ни один не выбран, не делает ничего);
  - заказы, найденные при первом запуске или после долгого простоя, не трогает (их можно взять вручную кнопкой);
  - на заказ один адрес и не больше N ссылок; журнал отправки пишется ДО отправки, при неясном исходе повтора нет;
  - пароли ящиков, токен SmakMail и ссылки не пишутся ни в журнал, ни в ответы API, ни в оповещения, ни в orders.json;
    ссылка живёт только в памяти до отправки в чат;
  - данные лежат в plugins_data/smakmail/ (в резервные копии не входят).
Версия 1.5: быстрее реакция на команду покупателя. Задание плагина идёт раз в 3 секунды (нужен app.py с правкой plugins_loop),
чат заказа в первые 15 минут после адреса смотрится каждые ready_poll_sec (по умолчанию 5 с), позже реже (30 с, через 2 часа 120 с).
Битый байт в токене, списке почт или журнале больше не роняет панель.
Версия 1.4: (1) письмо действует link_max_age секунд (15 минут), возраст берётся из даты самого письма: более старые письма не
берутся, покупателю уходит текст «просрочено». (2) Правило лота «mails»: сколько почт выдавать на одну штуку заказа (1..5); число штук читается со страницы заказов (qty из app.py), всего не больше 10. Покупатель
вводит все почты на сайте и пишет одну команду !ссылка: по каждой почте письмо приходит отдельным сообщением с пометкой почты.
Если по какой-то почте письма нет, о ней уходит отдельное сообщение, а повторная команда ждёт только недостающие почты.
Версия 1.3: поиск писем (IMAP, ссылка и код) целиком внутри этого файла, без magic_link_auto.py. Плагин сам каждые
orders_poll_sec секунд читает страницу заказов (раньше новые заказы приходили только из цикла автопилота, раз в 5–20 минут).
Письма ждут параллельно, а не по одному. Для каждого лота задаётся, какую ссылку искать в письме и отправлять ли код.
Версия 1.2: у каждого лота своё правило. Пул почт (отдельный список ящиков) и профиль текстов (инструкция, команда,
шаблон ссылки) назначаются лоту отдельно. Лотам можно назначить один и тот же пул: тогда они делят общий список почт.
Пул «main» это прежний mailboxes.txt, «стандартный» профиль это прежние тексты из настроек: без новых назначений всё работает как в 1.1.
Файлы в папке данных: mailboxes.txt (СЕКРЕТ: адрес:пароль; для других пулов mailboxes_<имя>.txt и pool_state_<имя>.json), smak_token.txt (СЕКРЕТ), pool_state.json, orders.json, settings.json,
lots_cache.json (список ваших лотов), clean_state.json, log.csv.
"""
import datetime, hashlib, imaplib, inspect, json, os, re, threading, time
import urllib.error, urllib.request
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from html import unescape

from mailbox_pool import Pool, PoolError, check_mailbox, EMPTY, HAS_MAIL, BAD, UNKNOWN

# ================================================================ ПОИСК ПИСЕМ (IMAP) — всё здесь, внешних файлов не нужно
# Одно IMAP-подключение держится на всё ожидание письма (раньше на каждую проверку открывалось новое, из-за этого
# ждали по 15–20 с между проверками и упирались в лимит SmakMail). Письма читаются без пометки «прочитано»;
# помечается только то, из которого взяты ссылка или код. Ссылки и коды наружу (в журнал, в файлы) не пишутся.
IMAP_HOST, IMAP_PORT = 'imap.smakmail.com', 993
DEFAULT_LINK_PATTERN = r'https?://[^\s"\'<>]*magic-link[^\s"\'<>]*'
URL_TAIL = r'[^\s"\'<>]*'
CODE_GRACE = 20            # если ссылка пришла, а кода в письмах нет: ждём код ещё столько секунд и отправляем одну ссылку

_KW = (r'\b(?:verif\w*|confirm\w*|security|log[- ]?in|sign[- ]?in|one[- ]time|otp\b|'
       r'passcode|code\b|pin\b|код\w*|подтвержд\w*|пин\w*)')
_CODE_AFTER_KW = re.compile(_KW + r'[^\d]{0,60}?(?<![\w#.])(\d{4,8})(?!\w)(?!\.\d)', re.IGNORECASE)    # «код подтверждения: 774512»
_CODE_BEFORE_KW = re.compile(r'(?<![\w#.])(\d{4,8})(?!\w)(?!\.\d)[^\d]{0,30}?' + _KW, re.IGNORECASE)   # «123456 is your code»
_CODE_LONE_6 = re.compile(r'(?<![\w#./=&%-])(\d{6})(?![\w,/%-])(?!\.\d)')                              # запасной: отдельное 6-значное число


class MailError(Exception):
    """Базовая ошибка почты (сеть, сервер)."""


class AuthError(MailError):
    """Ящик не принял логин/пароль: повторять бессмысленно."""


class MailTimeout(MailError):
    """Нужное письмо не пришло за отведённое время."""


class MailExpired(MailTimeout):
    """Нужное письмо было, но оно старше допустимого возраста (просрочено), свежего так и не пришло."""


class WorkerError(MailError):
    """Внешний сервис (наш VPS), который получает ссылку через браузер, не ответил или сообщил об ошибке."""


def link_regex(value):
    """Шаблон ссылки -> скомпилированное выражение. Можно писать просто часть адреса (magic-link, site.com/login?t=):
    тогда ищется любая ссылка, содержащая её. Если в строке есть символы регулярок (\\ [ ] ( ) { } ^ $ * + |), это обычное выражение."""
    v = str(value).strip()
    if not v:
        raise re.error('пустой шаблон')
    if not re.search(r'[\\\[\](){}^$*+|]', v):
        m = re.match(r'(?i)https?://', v)
        v = (r'https?://' + re.escape(v[m.end():]) + URL_TAIL) if m else (r'https?://' + URL_TAIL + re.escape(v) + URL_TAIL)
    return re.compile(v, re.IGNORECASE)


def html_to_text(html):
    html = re.sub(r'(?is)<(script|style|head)\b.*?</\1>', ' ', html)
    html = re.sub(r'(?s)<!--.*?-->', ' ', html)
    html = re.sub(r'(?i)<br\s*/?>|</(p|div|tr|li|h\d)>', '\n', html)
    html = re.sub(r'(?s)<[^>]+>', ' ', html)
    return re.sub(r'[ \t\r\f\v\u00a0]+', ' ', unescape(html))


def header_text(value):
    if not value:
        return ''
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:
        return str(value)


def mail_parts(msg):
    """(raw, clean): raw — исходный текст/HTML (для ссылок), clean — текст без тегов (для кода)."""
    raw_chunks, clean_chunks = [], []
    for part in msg.walk():
        if part.is_multipart() or part.get_content_type() not in ('text/plain', 'text/html'):
            continue
        if 'attachment' in str(part.get('Content-Disposition') or '').lower():
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        try:
            text = payload.decode(part.get_content_charset() or 'utf-8', errors='replace')
        except LookupError:
            text = payload.decode('utf-8', errors='replace')
        raw_chunks.append(text)
        clean_chunks.append(html_to_text(text) if part.get_content_type() == 'text/html' else text)
    return '\n'.join(raw_chunks), '\n'.join(clean_chunks)


def _join_groups(text):
    text = re.sub(r'(?<![\d-])(\d{3})[ -](\d{3})(?![\d-])', r'\1\2', text)        # «381 922», «123-456»
    return re.sub(r'(?<![\d-])(\d{4})[ -](\d{4})(?![\d-])', r'\1\2', text)        # «1234 5678»


def find_code(subject, body, custom=None):
    """Код из письма: свой шаблон (первая группа), иначе число рядом со словами «код/code/verification…», иначе отдельные 6 цифр."""
    texts = (subject, body)
    if custom is not None:
        for t in texts:
            m = custom.search(t)
            if m:
                return m.group(1) if m.groups() else m.group(0)
        return None
    for t in texts:
        for variant in (_join_groups(t), t):
            for rx in (_CODE_AFTER_KW, _CODE_BEFORE_KW):
                for m in rx.finditer(variant):
                    c = m.group(1)
                    if not (len(c) == 4 and 1990 <= int(c) <= 2100):               # «2026» в подвале — не код
                        return c
    for t in texts:
        m = _CODE_LONE_6.search(t)
        if m:
            return m.group(1)
    return None


def find_link(raw, link_re):
    m = link_re.search(unescape(raw))                                               # &amp; -> & в HTML-письмах
    return m.group(0).rstrip('.,;:!?)]}>') if m else None


def imap_connect(login, password):
    try:
        conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=20)
    except (OSError, imaplib.IMAP4.error) as e:
        raise MailError(f'Нет соединения с {IMAP_HOST}:{IMAP_PORT}: {e}') from e
    try:
        conn.login(login, password)
    except imaplib.IMAP4.error as e:
        try:
            conn.logout()
        except Exception:
            pass
        raise AuthError(f'Ошибка авторизации: {e}') from e
    return conn


def imap_unseen(conn):
    status, _ = conn.select('INBOX')                      # повторный SELECT в той же сессии обновляет список писем
    if status != 'OK':
        raise MailError('Не удалось открыть INBOX')
    status, data = conn.uid('search', None, 'UNSEEN')
    if status != 'OK':
        raise MailError('Ошибка поиска писем')
    return [int(x) for x in data[0].split()]


def mail_age(msg):
    """Возраст письма в секундах по его заголовку Date. None: даты нет или она не разобрана (такое письмо считаем свежим)."""
    try:
        dt = parsedate_to_datetime(str(msg.get('Date') or ''))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds()
    except Exception:
        return None


def wait_for_mail(login, password, want_link, want_code, link_re=None, code_re=None, timeout=300, interval=4, grace=CODE_GRACE, max_age=None):
    """Ждёт письмо и возвращает {'link': ..., 'code': ...} (нужного нет — None). Бросает AuthError, MailTimeout или MailError.
    want_link: нужна ссылка (по link_re). want_code: нужен код. Если нужны оба: ждём письмо со ссылкой и берём код из этого же
    или любого другого непрочитанного письма; если за grace секунд после ссылки кода нет, возвращаем одну ссылку.
    Если нужен только код: возвращаем, как только он найден.
    max_age: письма старше этого числа секунд (по заголовку Date) не берутся; если такие были, а свежих нет, бросает MailExpired."""
    if not (want_link or want_code):
        raise MailError('Не выбрано, что искать: ссылку или код.')
    interval = max(2.0, float(interval))
    deadline = time.monotonic() + timeout
    conn, checked, used = None, set(), []
    got = {'link': None, 'code': None}
    link_at = None
    stale = False
    last_error = None
    try:
        while True:
            try:
                if conn is None:
                    conn = imap_connect(login, password)
                for uid in reversed(imap_unseen(conn)):                      # от новых к старым
                    if uid in checked:
                        continue
                    status, data = conn.uid('fetch', str(uid), '(BODY.PEEK[])')
                    if status != 'OK' or not data or not isinstance(data[0], tuple):
                        continue
                    checked.add(uid)                                          # это письмо больше не скачиваем
                    msg = message_from_bytes(data[0][1])
                    raw, clean = mail_parts(msg)
                    age = mail_age(msg) if max_age else None
                    if age is not None and age > max_age:                     # письмо просрочено: не берём и не помечаем прочитанным
                        if (want_link and find_link(raw, link_re)) or (want_code and find_code(header_text(msg.get('Subject')), clean, code_re)):
                            stale = True
                        continue
                    taken = False
                    if want_link and not got['link']:
                        got['link'] = find_link(raw, link_re)
                        taken = bool(got['link'])
                        if taken:
                            link_at = time.monotonic()
                    if want_code and not got['code']:
                        got['code'] = find_code(header_text(msg.get('Subject')), clean, code_re)
                        taken = taken or bool(got['code'])
                    if taken:
                        used.append(uid)
                last_error = None
            except AuthError:
                raise
            except (imaplib.IMAP4.abort, imaplib.IMAP4.error, MailError, OSError) as e:
                last_error = e if isinstance(e, MailError) else MailError(f'Ошибка IMAP: {e}')
                if conn is not None:
                    try:
                        conn.logout()
                    except Exception:
                        pass
                    conn = None                                               # переподключимся на следующем круге
            have_link = bool(got['link']) or not want_link
            have_code = bool(got['code']) or not want_code
            if have_link and have_code and (got['link'] or got['code']):
                break
            if want_link and want_code and got['link'] and link_at and time.monotonic() - link_at >= grace:
                break                                                         # кода в письмах нет: отдаём одну ссылку
            if time.monotonic() + interval > deadline:
                if want_link and want_code and got['link']:
                    break
                if last_error:
                    raise last_error
                if stale:
                    raise MailExpired(f'Письмо просрочено: старше {max_age:.0f} сек.')
                raise MailTimeout(f'Письмо не пришло за {timeout:.0f} сек.')
            time.sleep(interval)
        if conn is not None:
            for uid in used:                                                  # помечаем прочитанными только письма, из которых что-то взято
                try:
                    conn.uid('store', str(uid), '+FLAGS', '\\Seen')
                except Exception:
                    pass
        return got
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass



PLUGIN = {'id': 'smakmail', 'name': 'Почты SmakMail', 'tab': 'Почты', 'version': '1.5',
          'description': 'Выдаёт покупателю адрес почты из вашего пула и присылает в чат ссылку и/или код из письма.'}

DEFAULTS = {
    'lots': [],                    # названия выбранных лотов (список из вашего аккаунта); пусто = плагин ничего не делает
    'auto_send': False,            # сам отправлять адрес покупателю
    'auto_link': False,            # сам ждать письмо и отправлять ссылку, когда покупатель написал «готово»
    'ready_cmd': '!ссылка',        # команда покупателя (можно несколько через запятую); сообщение должно НАЧИНАТЬСЯ с неё
    'link_worker_url': '',         # адрес сервиса на VPS, который получает ссылку через браузер (http://IP:порт)
    'instant_link_timeout': 120,   # сколько секунд ждать ответ от внешнего сервиса на ОДНУ почту
    'instant_link_poll_sec': 3,    # как часто спрашивать у сервиса, готова ли ссылка
    'max_age_hours': 24,           # заказы старше не берутся
    'max_links': 3,                # попыток получить ссылку на заказ
    'link_timeout': 300,           # сколько секунд ждать письмо
    'link_max_age': 900,           # письмо действует столько секунд (15 минут); возраст по дате самого письма
    'mail_poll_sec': 4,            # пауза между проверками ящика на ОДНОМ подключении (не меньше 2)
    'link_parallel': 5,            # сколько писем ждём одновременно
    'orders_poll_sec': 30,         # как часто плагин сам читает страницу заказов (не меньше 15)
    'link_pattern': DEFAULT_LINK_PATTERN,
    'max_per_tick': 5,             # адресов за одну проверку
    'ready_poll_sec': 5,           # как часто смотреть чат заказа, который ждёт команду (первые 15 минут; потом реже)
    'wait_hours': 6,               # сколько ждать «готово», потом заказ помечается просроченным
    'pool_low': 5,                 # предупреждать, когда непроверенных и свободных ящиков не больше
    'address_text': ('Почта закреплена за вашим заказом #{order}.\nТовар: {item}\nПочта: {email}\n'
                     'Введите эту почту на сайте платформы и запросите письмо с подтверждением. '
                     'Когда запросите, напишите здесь команду {cmd}, и я пришлю ссылку из письма.'),
    'link_text': 'Ссылка для входа (почта {email}): {link}\nОна одноразовая и действует 15 минут: откройте её сразу.',
    'code_text': 'Код для входа (почта {email}): {code}\nОн одноразовый и действует 15 минут: введите его сразу.',
    'nolink_text': ('Письмо на почту {email} пока не пришло. Проверьте, что эта почта введена на сайте без ошибок, запросите письмо ещё раз '
                    'и снова напишите {cmd}.'),
    'expired_text': ('Письмо на почту {email} просрочено: оно действует 15 минут. Введите эту почту на сайте заново, '
                     'запросите новое письмо и снова напишите {cmd}.'),
    'multi_text': ('В заказе почт: {count}. Введите каждую на сайте и запросите письма, затем напишите {cmd}: '
                   'я пришлю письмо от каждой почты с пометкой, от какой оно.'),
    'instant_text': ('Заказ #{order} оформляется автоматически.\nТовар: {item}\n'
                     'Ссылка для входа придёт сюда в течение нескольких минут: ничего вводить на сайте не нужно.'),
    'pools': ['main'],             # имена пулов почт; main = прежний mailboxes.txt
    'profiles': {},                # имя профиля -> {поле: значение} (только поля, отличающиеся от стандартных)
    'lot_rules': {},               # название лота (в нижнем регистре) -> {'pool', 'profile', 'send_link', 'send_code', 'link_pattern', 'code_pattern'}
}
PROFILE_KEYS = ('address_text', 'link_text', 'code_text', 'nolink_text', 'instant_text', 'ready_cmd', 'link_pattern')
POOL_NAME_RE = re.compile(r'[\w-]{1,24}')
MAX_POOLS, MAX_PROFILES = 20, 20
TEXT_VARS = {'address_text': ('order', 'email', 'cmd', 'item'), 'link_text': ('order', 'link', 'email'), 'code_text': ('order', 'code', 'email'),
             'nolink_text': ('order', 'cmd', 'email'), 'expired_text': ('order', 'cmd', 'email'), 'multi_text': ('order', 'count', 'cmd'),
             'instant_text': ('order', 'item')}
MAX_MAILS = 5                                   # сколько почт можно выдавать на одну штуку заказа
MAX_TOTAL_MAILS = 10                            # всего на один заказ (штук × почт на штуку); больше: заказ уходит на ручной разбор
OLD_TEXTS = {    # прежние стандартные тексты: если они так и стоят в настройках, заменяются новыми
    'address_text': ('Здравствуйте! По заказу #{order} ваша почта: {email}\n'
                     'Введите этот адрес на сайте платформы, где нужен вход. Когда введёте, напишите здесь «готово», '
                     'и я пришлю ссылку из письма.',),
    'nolink_text': ('Письмо пока не пришло. Проверьте, что адрес введён без ошибок, запросите письмо ещё раз '
                    'и напишите «готово».',
                    'Письмо пока не пришло. Проверьте, что почта введена без ошибок, запросите письмо ещё раз '
                    'и снова напишите {cmd}.'),
    'link_text': ('Ваша ссылка для входа: {link}\nОна одноразовая и действует недолго: откройте её сразу.',),
    'code_text': ('Ваш код для входа: {code}\nОн одноразовый и действует недолго: введите его сразу.',),
}
MB_LOCK = threading.RLock()                     # изменения mailboxes.txt
STATES = {'new': 'ждёт адреса', 'no_mailbox': 'нет свободных почт', 'sending_addr': 'адрес отправляется',
          'addr_sent': 'адрес отправлен, ждём «готово»', 'instant_queued': 'ссылка оформляется автоматически', 'link_queue': 'в очереди на ссылку',
          'link_working': 'ждём письмо', 'link_sending': 'ссылка отправляется', 'link_send_failed': 'ссылку не удалось отправить',
          'link_sent': 'ссылка/код отправлены', 'link_limit': 'лимит ссылок исчерпан', 'link_lost': 'письмо прочитано, ссылка потеряна',
          'unclear': 'исход отправки неясен', 'failed': 'ошибка', 'expired': 'просрочен', 'skipped': 'пропущен (старый)'}
IMAP_BUDGET, IMAP_WINDOW = 100, 30 * 60        # лимит SmakMail: 120 новых подключений за 30 минут с одного IP; оставляем запас
LINK_ACTIVE = set()                            # заказы, по которым сейчас ждём письмо (параллельно, не больше link_parallel)
THROTTLE = {}                                  # ключ -> время последней записи в журнал (чтобы не засорять его)
ORDERS_POLL = {'t': 0.0}
HOUSE = {'t': 0.0}                             # уборка пулов и проверка остатка не чаще раза в минуту
URGENT = [None]                                # умеет ли app.py запросы с повышенным приоритетом (api.account(fn, urgent=True))
ADDR_RETRIES = 3
SECRET_RE = re.compile(r'[^\s]{8,300}')

STATE_LOCK = threading.RLock()
PENDING_LINKS = {}                             # order_id -> {'link', 'code'} (ТОЛЬКО в памяти, до отправки в чат)
IMAP_LOG = []                                  # время (monotonic) оценочных IMAP-подключений
WARNED = {}                                    # ключ предупреждения -> время

A = None                                       # api, ставится в register()


# ---------------------------------------------------------------- хранилище
def _path(name):
    return os.path.join(A.data_dir, name)


def _read(name, default):
    try:
        with open(_path(name), encoding='utf-8') as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(name, obj):
    p = _path(name)
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def cfg():
    c = dict(DEFAULTS)
    raw = A.settings()
    for k, v in DEFAULTS.items():
        if k in raw and type(raw[k]) is type(v):
            c[k] = raw[k]
    for k, old in OLD_TEXTS.items():
        if raw.get(k) in old:
            c[k] = DEFAULTS[k]
    c['mail_poll_sec'] = max(2, c['mail_poll_sec'])
    c['link_max_age'] = max(60, c['link_max_age'])
    c['orders_poll_sec'] = max(15, c['orders_poll_sec'])
    c['ready_poll_sec'] = max(3, c['ready_poll_sec'])
    c['link_parallel'] = max(1, min(10, c['link_parallel']))
    pools = []
    for n in c['pools']:
        if isinstance(n, str) and POOL_NAME_RE.fullmatch(n) and n not in pools:
            pools.append(n)
    if 'main' in pools:
        pools.remove('main')
    c['pools'] = ['main'] + pools
    c['profiles'] = {n: {k: v for k, v in pr.items() if k in PROFILE_KEYS and isinstance(v, str)}
                     for n, pr in c['profiles'].items() if isinstance(n, str) and n and isinstance(pr, dict)}
    c['lot_rules'] = {k: v for k, v in c['lot_rules'].items() if isinstance(k, str) and isinstance(v, dict)}
    return c


def commands(c):
    return [x.strip().casefold() for x in c['ready_cmd'].split(',') if x.strip()]


def is_command(text, cmds):
    """Сообщение покупателя — команда, если его первое слово совпадает с командой (без учёта регистра)."""
    parts = str(text).strip().casefold().split()
    return bool(parts) and parts[0] in cmds


def norm_title(t):
    return re.sub(r'\s+', ' ', str(t)).strip().casefold()


def match_lot(title, lots):
    """Выбранный лот (из списка настроек), которому соответствует название заказа; None, если ни один. Точное совпадение сильнее."""
    t = norm_title(title)
    pairs = [(norm_title(x), x) for x in lots if str(x).strip()]
    for n, x in pairs:
        if t == n:
            return x
    for n, x in pairs:
        if min(len(t), len(n)) >= 15 and (n in t or t in n):
            return x
    return None


def lot_selected(title, lots_norm):
    """Название заказа совпадает с выбранным лотом: равно или одно содержит другое (короче 15 знаков не считается)."""
    t = norm_title(title)
    for l in lots_norm:
        if t == l or (min(len(t), len(l)) >= 15 and (l in t or t in l)):
            return True
    return False


def db():
    d = _read('orders.json', {})
    d.setdefault('orders', {})
    return d


def save_db(d):
    orders = d['orders']
    if len(orders) > 1500:                      # храним последние 1000 по времени обновления
        keep = sorted(orders.items(), key=lambda kv: kv[1].get('updated', ''))[-1000:]
        d['orders'] = dict(keep)
    _write('orders.json', d)


def now_iso():
    return datetime.datetime.now().isoformat(timespec='seconds')


def upd(oid, **kw):
    with STATE_LOCK:
        d = db()
        o = d['orders'].get(oid)
        if o is None:
            return None
        o.update(kw)
        o['updated'] = now_iso()
        save_db(d)
        return o


def claim(oid, from_states, to_state, **kw):
    """Атомарно переводит заказ из одного из состояний в другое. False, если заказ уже ушёл в работу (защита от двойной отправки)."""
    with STATE_LOCK:
        d = db()
        o = d['orders'].get(oid)
        if o is None or o['state'] not in from_states:
            return False
        o.update(kw)
        o['state'], o['updated'] = to_state, now_iso()
        save_db(d)
        return True


def get(oid):
    return db()['orders'].get(oid)


def rule_for(c, lot):
    """(пул, профиль) для выбранного лота. Неизвестный пул даёт main, неизвестный профиль даёт стандартный ('')."""
    r = c['lot_rules'].get(norm_title(lot or ''), {})
    pn, pr = r.get('pool'), r.get('profile')
    return (pn if pn in c['pools'] else 'main'), (pr if pr in c['profiles'] else '')


def lot_opts(c, lot):
    """Что искать в письме для лота: ссылку и/или код. Шаблон ссылки лота сильнее шаблона профиля, тот сильнее стандартного.
    По умолчанию (ничего не настроено) ищется только ссылка, как раньше."""
    r = c['lot_rules'].get(norm_title(lot or ''), {})
    send_link = r['send_link'] if isinstance(r.get('send_link'), bool) else True
    send_code = r['send_code'] if isinstance(r.get('send_code'), bool) else False
    if not (send_link or send_code):
        send_link = True
    own = str(r.get('link_pattern') or '').strip() if isinstance(r.get('link_pattern'), str) else ''
    prof = profile_values(c, rule_for(c, lot)[1])
    m = r.get('mails')
    mails = m if isinstance(m, int) and not isinstance(m, bool) and 1 <= m <= MAX_MAILS else 1
    return {'send_link': send_link, 'send_code': send_code, 'mails': mails, 'own_link': bool(own), 'link_pattern': own or prof['link_pattern'],
            'code_pattern': str(r.get('code_pattern') or '') if isinstance(r.get('code_pattern'), str) else '',
            'instant_link': bool(r.get('instant_link')) if isinstance(r.get('instant_link'), bool) else False}


def what_text(o):
    return ' + '.join(x for x, on in (('ссылка', o['send_link']), ('код', o['send_code'])) if on)


def acc(fn):
    """Запрос к аккаунту с повышенным приоритетом: не ждёт, пока автопилот закончит свой шаг (иначе выдача шла минутами)."""
    if URGENT[0] is None:
        try:
            URGENT[0] = 'urgent' in inspect.signature(A.account).parameters
        except (TypeError, ValueError):
            URGENT[0] = False
    return A.account(fn, urgent=True) if URGENT[0] else A.account(fn)


def throttle(key, sec):
    t = time.time()
    if t - THROTTLE.get(key, 0) >= sec:
        THROTTLE[key] = t
        return True
    return False


def order_lot(o):
    return o.get('lot') or o.get('title', '')


def mail_key(oid, i):
    """Ключ ящика в пуле: первая почта заказа под номером заказа (как раньше), остальные #2, #3 ... с точкой."""
    return oid if i == 0 else f'{oid}.{i + 1}'


def order_emails(o):
    """Все почты заказа (в старых заказах только поле email)."""
    em = o.get('emails')
    if isinstance(em, list) and em:
        return [str(x) for x in em]
    return [o['email']] if o.get('email') else []


def mail_block(emails):
    """Одна почта строкой; несколько: нумерованный список с новой строки."""
    return emails[0] if len(emails) == 1 else '\n' + '\n'.join(f'{i}) {e}' for i, e in enumerate(emails, 1))


def release_all(P, oid, n):
    """Возвращает в пул первые n ящиков заказа."""
    if P is None:
        return
    for i in range(n):
        try:
            P.release(mail_key(oid, i))
        except Exception:
            pass


def order_pool(o, c=None):
    """Пул заказа: тот, из которого уже выдан ящик, иначе по правилу лота."""
    if o.get('pool') and POOL_NAME_RE.fullmatch(str(o['pool'])):
        return o['pool']
    return rule_for(c or cfg(), order_lot(o))[0]


def profile_values(c, name):
    """Тексты профиля: стандартные из настроек, поверх них собственные поля профиля."""
    v = {k: c[k] for k in PROFILE_KEYS}
    v.update(c['profiles'].get(name, {}))
    return v


def order_cfg(o, c=None):
    """Настройки для заказа: общие, а тексты, команда и шаблон ссылки по профилю его лота."""
    c = dict(c or cfg())
    c.update(profile_values(c, rule_for(c, order_lot(o))[1]))
    return c


# ---------------------------------------------------------------- пул и токен
def token():
    t = os.environ.get('SMAK_API_TOKEN', '').strip()
    if t:
        return t
    try:
        with open(_path('smak_token.txt'), encoding='utf-8') as f:
            return f.read().strip()
    except (OSError, ValueError):              # нет файла или он повреждён: считаем, что токена нет
        return ''


def link_worker_key():
    t = os.environ.get('SMAK_LINK_WORKER_KEY', '').strip()
    if t:
        return t
    try:
        with open(_path('link_worker_key.txt'), encoding='utf-8') as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ''


POOLS = {}
POOLS_LOCK = threading.Lock()


def pool_files(name):
    if name == 'main':
        return 'mailboxes.txt', 'pool_state.json'
    return f'mailboxes_{name}.txt', f'pool_state_{name}.json'


def pool(name='main'):
    if not POOL_NAME_RE.fullmatch(str(name)):
        raise PoolError('Недопустимое имя пула.')
    with POOLS_LOCK:
        P = POOLS.get(name)
        if P is None:
            mb, st = pool_files(name)
            P = POOLS[name] = Pool(token=None, pool_file=_path(mb), state_file=_path(st))
    P._token_override = token() or None
    return P


def secret_file(name, text):
    p = _path(name)
    with open(p, 'w', encoding='utf-8') as f:
        f.write(text)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def warn_once(key, text, hours=6):
    t = time.time()
    if t - WARNED.get(key, 0) > hours * 3600:
        WARNED[key] = t
        A.notify(text)


# ---------------------------------------------------------------- тексты
def render(template, **vals):
    out = template
    for k, v in vals.items():
        out = out.replace('{' + k + '}', str(v))
    return out


def check_text(key, text):
    t = str(text).strip()
    if not t or len(t) > 1500:
        raise_user(f'Текст «{key}»: от 1 до 1500 символов.')
    allowed = TEXT_VARS[key]
    for v in re.findall(r'\{([^{}]*)\}', t):
        if v not in allowed:
            raise_user(f'В тексте «{key}» можно использовать только ' + ', '.join('{' + a + '}' for a in allowed) + f', а есть {{{v}}}.')
    need = {'address_text': 'email', 'link_text': 'link', 'code_text': 'code'}.get(key)
    if need and '{' + need + '}' not in t:
        raise_user(f'В тексте «{key}» должно быть {{{need}}}: без него покупатель не получит нужное.')
    return t


def raise_user(msg):
    raise A.UserError(msg)


# ---------------------------------------------------------------- события: новые заказы
def on_orders(rows, now):
    """Из conf_sync, под замком аккаунта: только запись в файл, никаких запросов."""
    c = cfg()
    lots = [norm_title(x) for x in c['lots'] if str(x).strip()]
    if not lots:
        return
    with STATE_LOCK:
        d = db()
        sig = '|'.join(sorted(lots))
        first = 'seen_at' not in d or d.get('kw') != sig          # первый запуск или смена выбранных лотов: найденное только запоминаем
        d['kw'] = sig
        last_seen = d.get('seen_at')
        gap_long = False
        if last_seen:
            try:
                gap_long = (now - datetime.datetime.fromisoformat(last_seen)).total_seconds() > 3 * 3600
            except ValueError:
                gap_long = True
        changed = False
        for r in rows:
            oid = str(r.get('id') or '').upper()
            if not oid or oid in d['orders'] or r.get('status') != 'paid':
                continue
            title = str(r.get('title') or '')
            lot = match_lot(title, c['lots'])
            if not lot:
                continue
            ts = r.get('ts')
            too_old = ts is None or (now - ts).total_seconds() > c['max_age_hours'] * 3600
            o = {'id': oid, 'buyer': r.get('buyer') or '', 'title': title[:80], 'lot': lot[:300], 'price': r.get('price'),
                 'qty': r['qty'] if isinstance(r.get('qty'), int) and r['qty'] >= 1 else 1,
                 'paid_at': ts.isoformat(timespec='minutes') if ts else '', 'found_at': now_iso(),
                 'attempts': 0, 'links_requested': 0, 'link_errors': 0, 'updated': now_iso()}
            if first or gap_long or too_old:
                o['state'], o['note'] = 'skipped', ('найден при первом запуске' if first else
                                                    'найден после долгого простоя' if gap_long else 'заказ старше лимита или время неизвестно')
            elif not o['buyer']:
                o['state'], o['note'] = 'failed', 'на странице заказов нет ID покупателя'
            else:
                o['state'], o['note'] = 'new', ''
            d['orders'][oid] = o
            changed = True
        d['seen_at'] = now_iso()
        save_db(d)
    if changed:
        A.log('новые заказы занесены в список плагина')


def poll_orders(c):
    """Сам читает страницу заказов (раз в orders_poll_sec) и отдаёт строки в on_orders. Раньше плагин видел новые заказы только
    тогда, когда их читал автопилот (раз в 5–20 минут): отсюда и задержка «после оплаты»."""
    if not hasattr(A, 'orders'):
        if throttle('no_orders_api', 6 * 3600):
            A.log('в app.py нет api.orders: новые заказы приходят только из цикла автопилота (с задержкой). Обновите app.py.', ok=False)
        return
    t = time.monotonic()
    if t - ORDERS_POLL['t'] < c['orders_poll_sec']:
        return
    ORDERS_POLL['t'] = t
    try:
        rows = acc(lambda: A.orders())
    except Exception as e:
        if throttle('orders_err', 600):
            A.log('страница заказов не прочитана: ' + str(e)[:150], ok=False)
        return
    on_orders(rows, datetime.datetime.now())


# ---------------------------------------------------------------- выдача адреса
def buyer_snapshot(node):
    """Сколько сообщений покупателя уже есть в диалоге (до отправки адреса)."""
    msgs = A.chat_history(node)
    buyer = [m for m in msgs if not m.get('mine')]
    return len(buyer), (hash_text(buyer[-1]['text']) if buyer else ''), len(msgs)


def hash_text(t):
    return hashlib.sha1(t.encode('utf-8')).hexdigest()[:12]


def issue_address(oid, manual=False):
    """Выдаёт адрес и отправляет его в чат. Возвращает короткий итог для журнала/кнопки."""
    o = get(oid)
    if o is None:
        raise_user('Такого заказа нет в списке плагина.')
    c = order_cfg(o)
    if not claim(oid, ('new', 'no_mailbox', 'failed', 'skipped', 'unclear') if manual else ('new', 'no_mailbox'), 'new'):
        raise_user('Заказ уже в работе или в другом состоянии: адрес не выдаю.')
    o = get(oid)
    if not o['buyer']:
        upd(oid, state='failed', note='нет ID покупателя')
        raise_user('У заказа нет ID покупателя.')
    if not token():
        upd(oid, note='не задан токен SmakMail')
        raise_user('Не задан токен SmakMail.')
    pname = order_pool(o)
    opts = lot_opts(c, order_lot(o))
    qty = o['qty'] if isinstance(o.get('qty'), int) and o['qty'] >= 1 else 1
    n = opts['mails'] * qty
    if n > MAX_TOTAL_MAILS:
        upd(oid, state='failed', note=f'нужно почт: {n} (штук {qty}), больше лимита {MAX_TOTAL_MAILS}: выдайте вручную')
        A.notify(f'заказ #{oid}: нужно почт {n} (штук в заказе {qty}), это больше лимита {MAX_TOTAL_MAILS}. Выдайте вручную.')
        raise_user(f'Нужно почт: {n}, лимит {MAX_TOTAL_MAILS} на заказ.')
    P, taken = None, []
    try:
        P = pool(pname)
        for i in range(n):
            e = P.take_free(mail_key(oid, i))
            if e is None:
                break
            taken.append(e)
        purge_used()                                     # ящики, в которых уже есть письма, убираем из списка
    except PoolError as e:
        release_all(P, oid, len(taken))
        upd(oid, note='пул: ' + str(e)[:150])
        warn_once('pool_err', 'Пул почт: ' + str(e)[:200])
        raise_user('Пул почт: ' + str(e))
    if len(taken) < n:                                   # выдаём всё или ничего: половина почт заказа покупателю не нужна
        release_all(P, oid, len(taken))
        upd(oid, state='no_mailbox', note=f'свободных почт не хватает (нужно {n})')
        warn_once('pool_empty_' + pname, f'Свободные почты закончились в пуле «{pname}»: пополните его список (заказ #' + oid + ' ждёт адрес).', hours=3)
        raise_user('Свободных ящиков нет.')
    state = {'sent_journal': False}

    def send():
        node = A.buyer_node(o['buyer'])
        cnt, last, _n = buyer_snapshot(node)
        upd(oid, state='sending_addr', email=taken[0], emails=list(taken), done=[], pool=pname, base_count=cnt, base_hash=last, note='')
        state['sent_journal'] = True                     # с этого момента исход неясен, если связь оборвётся
        if opts['instant_link']:
            text = render(c['instant_text'], order=oid, item=o.get('title', ''))
        else:
            text = render(c['address_text'], order=oid, email=mail_block(taken), cmd=commands(c)[0], item=o.get('title', ''))
            if len(taken) > 1:
                text += '\n' + render(c['multi_text'], order=oid, count=len(taken), cmd=commands(c)[0])
        return A.chat_send(node, text)

    try:
        res = acc(send)
    except Exception as e:
        if state['sent_journal']:
            upd(oid, state='unclear', note='связь оборвалась при отправке адреса: проверьте чат')
            A.log(f'заказ #{oid}: исход отправки адреса неясен ({type(e).__name__})', ok=False)
            A.notify(f'заказ #{oid}: адрес мог не дойти (сбой связи). Проверьте чат и нажмите «Выдать адрес» в разделе «Плагины», если его там нет.')
        else:
            release_all(P, oid, len(taken))
            k = int(o.get('attempts', 0)) + 1
            upd(oid, state='new' if k < ADDR_RETRIES else 'failed', attempts=k, email='', emails=[], note='не отправлено: ' + str(e)[:150])
            A.log(f'заказ #{oid}: адрес не отправлен, ящики возвращены ({str(e)[:100]})', ok=False)
        raise_user(str(e))
    if res.get('error_site'):
        release_all(P, oid, len(taken))
        k = int(o.get('attempts', 0)) + 1
        upd(oid, state='new' if k < ADDR_RETRIES else 'failed', attempts=k, email='', emails=[], note='сайт не принял сообщение: ' + res['error_site'][:120])
        A.log(f'заказ #{oid}: сайт не принял сообщение с адресом, ящики возвращены', ok=False)
        raise_user('Сайт не принял сообщение: ' + res['error_site'])
    if opts['instant_link']:
        upd(oid, state='instant_queued', addr_sent_at=now_iso(), links_requested=0, note='')
        A.log(f'заказ #{oid}: почта выдана, ссылка будет получена автоматически' + (f' (почт: {len(taken)})' if len(taken) > 1 else ''))
        return 'Почта выдана, ссылка будет получена автоматически.'
    upd(oid, state='addr_sent', addr_sent_at=now_iso(), note='')
    A.log(f'заказ #{oid}: адрес отправлен покупателю' + (f' (почт: {len(taken)})' if len(taken) > 1 else ''))
    return 'Адрес отправлен.'


# ---------------------------------------------------------------- «готово» от покупателя
def check_ready(oid):
    """Смотрит чат заказа: написал ли покупатель после отправки адреса команду (!ссылка). True = можно брать ссылку."""
    o = get(oid)
    c = order_cfg(o)
    node = A.buyer_node(o['buyer'])
    msgs = acc(lambda: A.chat_history(node))
    buyer = [m for m in msgs if not m.get('mine')]
    base, bhash = int(o.get('base_count', 0)), o.get('base_hash', '')
    if len(msgs) >= 60 and bhash:                 # окно истории заполнено: счёт по числу ненадёжен, ищем последнее известное сообщение
        idx = max([i for i, m in enumerate(buyer) if hash_text(m['text']) == bhash] or [-1])
        new = buyer[idx + 1:] if idx >= 0 else []
    else:
        new = buyer[base:] if len(buyer) > base else []
    cmds = commands(c)
    return any(is_command(m['text'], cmds) for m in new)


def step_addresses(c):
    if not c['auto_send']:
        return
    d = db()
    todo = [o for o in d['orders'].values() if o['state'] in ('new', 'no_mailbox')][:c['max_per_tick']]
    for o in todo:
        try:
            issue_address(o['id'])
        except Exception as e:
            A.log(f'заказ #{o["id"]}: {str(e)[:150]}', ok=False)
            if 'Свободных ящиков нет' in str(e):
                break                              # дальше смысла нет: ящиков нет у всех


def ready_interval(o, c, nowt):
    """Как часто смотреть чат заказа: после адреса часто (ready_poll_sec), потом реже, покупатель обычно пишет в первые минуты."""
    try:
        start = datetime.datetime.fromisoformat(o.get('ready_fast_from') or o.get('addr_sent_at') or o['found_at'])
    except ValueError:
        return c['ready_poll_sec']
    age = (nowt - start).total_seconds()
    if age < 900:
        return c['ready_poll_sec']
    return max(c['ready_poll_sec'], 30 if age < 7200 else 120)


def step_ready(c):
    if not c['auto_link']:
        return
    d = db()
    nowt = datetime.datetime.now()
    for o in list(d['orders'].values()):
        if o['state'] != 'addr_sent':
            continue
        try:
            sent = datetime.datetime.fromisoformat(o.get('addr_sent_at') or o['found_at'])
        except ValueError:
            sent = nowt
        if (nowt - sent).total_seconds() > c['wait_hours'] * 3600:
            upd(o['id'], state='expired', note='покупатель не написал команду за ' + str(c['wait_hours']) + ' ч')
            continue
        last = o.get('ready_checked_at')
        if last and (nowt - datetime.datetime.fromisoformat(last)).total_seconds() < ready_interval(o, c, nowt):
            continue
        upd(o['id'], ready_checked_at=now_iso())
        try:
            if check_ready(o['id']):
                queue_link(o['id'], c)
        except Exception as e:
            A.log(f'заказ #{o["id"]}: чат не прочитан ({str(e)[:120]})', ok=False)
            if 'блокир' in str(e).lower() or 'капч' in str(e).lower():
                return                              # сессия остановлена: остальных не трогаем


def queue_link(oid, c, manual=False):
    o = get(oid)
    if int(o.get('links_requested', 0)) >= c['max_links']:
        if claim(oid, ('addr_sent', 'link_queue'), 'link_limit', note=f'уже {c["max_links"]} попыток получить ссылку'):
            A.notify(f'заказ #{oid}: исчерпан лимит ссылок ({c["max_links"]}). Разберитесь с покупателем вручную.')
        raise_user(f'Лимит попыток получить ссылку ({c["max_links"]}) исчерпан.')
    if not claim(oid, ('addr_sent',), 'link_queue', links_requested=int(o.get('links_requested', 0)) + 1, note=''):
        raise_user('Ссылку по этому заказу можно запросить только после отправки адреса, и не дважды одновременно.')


# ---------------------------------------------------------------- мгновенная ссылка через внешний сервис (VPS)
def worker_submit(url, api_key, email_addr, password, link_pattern):
    """Просит внешний сервис начать получать ссылку для одной почты. Возвращает job_id."""
    body = json.dumps({'email': email_addr, 'password': password, 'link_pattern': link_pattern}).encode('utf-8')
    req = urllib.request.Request(url.rstrip('/') + '/jobs', data=body, method='POST',
                                  headers={'Content-Type': 'application/json', 'X-API-Key': api_key})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode('utf-8', 'replace')).get('error')
        except Exception:
            msg = None
        raise WorkerError(msg or f'сервис ответил {e.code}')
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise WorkerError(f'сервис недоступен: {type(e).__name__}')
    job_id = data.get('job_id')
    if not job_id:
        raise WorkerError('сервис не вернул номер задачи')
    return job_id


def worker_poll(url, api_key, job_id, timeout, poll_sec):
    """Спрашивает у сервиса результат задачи, пока не будет готово, ошибка или не кончится время."""
    deadline = time.monotonic() + max(5, timeout)
    get_url = url.rstrip('/') + '/jobs/' + job_id
    while True:
        req = urllib.request.Request(get_url, method='GET', headers={'X-API-Key': api_key})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode('utf-8', 'replace')).get('error')
            except Exception:
                msg = None
            raise WorkerError(msg or f'сервис ответил {e.code}')
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise WorkerError(f'сервис недоступен: {type(e).__name__}')
        status = data.get('status')
        if status == 'done':
            link = data.get('link')
            if not link:
                raise WorkerError('сервис сообщил «готово», но без ссылки')
            return link
        if status == 'error':
            raise WorkerError(str(data.get('error') or 'ошибка на сервисе')[:200])
        if time.monotonic() >= deadline:
            raise MailTimeout(f'внешний сервис не ответил за {timeout:.0f} с')
        time.sleep(max(1, poll_sec))


def fetch_link_via_worker(c, email_addr, password, link_pattern):
    url = str(c.get('link_worker_url') or '').strip()
    if not url:
        raise WorkerError('адрес внешнего сервиса (link_worker_url) не задан в настройках')
    key = link_worker_key()
    job_id = worker_submit(url, key, email_addr, password, link_pattern)
    return worker_poll(url, key, job_id, c['instant_link_timeout'], c['instant_link_poll_sec'])


# ---------------------------------------------------------------- ссылка
def imap_budget_ok(c, boxes=1):
    """На ожидание письма уходит одно подключение (+ запас на переподключение); лимит SmakMail считается по новым подключениям."""
    t = time.monotonic()
    IMAP_LOG[:] = [x for x in IMAP_LOG if t - x < IMAP_WINDOW]
    need = 2 * max(1, boxes)
    return len(IMAP_LOG) + need <= IMAP_BUDGET, need


def step_instant_links(c):
    """Заказы лотов с «Отправлять ссылку сразу»: почта уже выдана, ждём не команду покупателя, а ответ внешнего сервиса."""
    d = db()
    ready = [o for o in d['orders'].values() if o['state'] == 'instant_queued']
    for o in ready:
        if len(LINK_ACTIVE) >= c['link_parallel']:
            return                                  # делим общий предел параллельности с обычной выдачей ссылок
        if not claim(o['id'], ('instant_queued',), 'link_working'):
            continue
        LINK_ACTIVE.add(o['id'])
        threading.Thread(target=deliver_instant, args=(o['id'], c), daemon=True).start()


def deliver_instant(oid, c):
    """Как deliver(), но вместо писем от покупателя сам входит на сайт через внешний сервис (link_worker_url)
    и получает ссылку. Код в письме в этом режиме не ищется (сервис возвращает только ссылку)."""
    A.as_background()
    try:
        o0 = get(oid)
        cc = order_cfg(o0, c)
        opts = lot_opts(c, order_lot(o0))
        if opts['send_code']:
            warn_once('instant_no_code', 'Лот с «Отправлять ссылку сразу» не умеет присылать код: в этом режиме код из письма не ищется.', hours=24)
        P = pool(order_pool(o0, c))
        done = set(o0.get('done') or [])
        boxes = [(e, P.password_for(e)) for e in order_emails(o0) if e not in done]
        if not boxes or not all(pw for _e, pw in boxes):
            upd(oid, state='failed', note='для заказа нет ящика или пароля в списке почт')
            A.notify(f'заказ #{oid}: для ящика не найден пароль в списке почт.')
            return
        outcome, send_err = {}, {}

        def one(email_addr, password):
            A.as_background()
            try:
                link = fetch_link_via_worker(c, email_addr, password, opts['link_pattern'])
            except MailTimeout:
                outcome[email_addr] = 'timeout'
                A.log(f'заказ #{oid}: внешний сервис не ответил за {c["instant_link_timeout"]} с')
                return
            except WorkerError as e:
                outcome[email_addr] = 'worker'
                A.log(f'заказ #{oid}: внешний сервис: {str(e)[:150]}', ok=False)
                return
            except Exception as e:
                outcome[email_addr] = 'error'
                A.log(f'заказ #{oid}: ошибка автоматической выдачи ссылки: {type(e).__name__}', ok=False)
                return
            with STATE_LOCK:
                PENDING_LINKS.setdefault(oid, {})[email_addr] = {'link': link, 'code': None}
            outcome[email_addr] = 'found'
            err = send_one(oid, email_addr, cc)
            if err:
                send_err[email_addr] = err

        threads = [threading.Thread(target=one, args=b, daemon=True) for b in boxes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kinds = set(outcome.values())
        if 'error' in kinds:
            upd(oid, state='failed', note='ошибка автоматической выдачи ссылки')
            return
        if PENDING_LINKS.get(oid):
            send_failed(oid, next(iter(send_err.values()), 'ошибка отправки'))
            return
        o = get(oid)
        left = [e for e in order_emails(o) if e not in (o.get('done') or [])]
        if not left:
            upd(oid, state='link_sent', note='')
            return
        # оставшиеся почты не ответили вовремя или сервис был недоступен: пробуем ещё раз автоматически
        n = int(o.get('links_requested', 0)) + 1
        if n >= c['max_links']:
            upd(oid, state='link_limit', links_requested=n, note=f'не удалось получить ссылку за {n} попыток')
            A.notify(f'заказ #{oid}: автоматически не удалось получить ссылку ({n} попыток). Проверьте внешний сервис и сайт платформы вручную.')
        else:
            upd(oid, state='instant_queued', links_requested=n,
                note='повтор: ' + ', '.join(f'{e} ({outcome.get(e, "?")})' for e in left))
    except Exception as e:
        A.log(f'заказ #{oid}: ошибка автоматической выдачи ссылки: {type(e).__name__}', ok=False)
        if get(oid) and get(oid)['state'] == 'link_working':
            upd(oid, state='failed', note='ошибка: ' + type(e).__name__)
    finally:
        LINK_ACTIVE.discard(oid)


def step_links(c):
    d = db()
    ready = [o for o in d['orders'].values() if o['state'] in ('link_queue', 'link_send_failed')]
    for o in ready:
        if o['state'] == 'link_send_failed':
            retry_send(o['id'], c)
            continue
        if len(LINK_ACTIVE) >= c['link_parallel']:
            return                                  # ждём, пока освободится место: остальные начнут в следующую проверку
        boxes = len([e for e in order_emails(o) if e not in (o.get('done') or [])])
        ok, need = imap_budget_ok(c, boxes)
        if not ok:
            if throttle('imap_budget', 300):
                A.log('очередь писем ждёт: близок лимит IMAP-подключений SmakMail (120 за 30 минут)')
            return
        if not claim(o['id'], ('link_queue',), 'link_working'):
            continue
        LINK_ACTIVE.add(o['id'])
        IMAP_LOG.extend([time.monotonic()] * need)
        threading.Thread(target=deliver, args=(o['id'], c), daemon=True).start()


def deliver(oid, c):
    """Ждёт письма по всем ещё не выданным почтам заказа (параллельно) и шлёт каждое отдельным сообщением с пометкой почты."""
    A.as_background()
    try:
        o0 = get(oid)
        cc = order_cfg(o0, c)
        opts = lot_opts(c, order_lot(o0))
        P = pool(order_pool(o0, c))
        done = set(o0.get('done') or [])
        boxes = [(e, P.password_for(e)) for e in order_emails(o0) if e not in done]
        if not boxes or not all(pw for _e, pw in boxes):
            upd(oid, state='failed', note='для заказа нет ящика или пароля в списке почт')
            A.notify(f'заказ #{oid}: для ящика не найден пароль в списке почт.')
            return
        try:
            link_re = link_regex(opts['link_pattern']) if opts['send_link'] else None
            code_re = re.compile(opts['code_pattern']) if opts['send_code'] and opts['code_pattern'] else None
        except re.error:
            upd(oid, state='failed', note='шаблон ссылки или кода лота не разобран: поправьте его в настройках')
            A.notify(f'заказ #{oid}: шаблон ссылки или кода для этого лота не разобран. Поправьте его в настройках плагина.')
            return
        outcome, send_err = {}, {}

        def one(email_addr, password):
            A.as_background()
            try:
                found = wait_for_mail(email_addr, password, opts['send_link'], opts['send_code'], link_re, code_re,
                                      timeout=c['link_timeout'], interval=c['mail_poll_sec'], max_age=c['link_max_age'])
            except MailExpired:
                outcome[email_addr] = 'expired'
                A.log(f'заказ #{oid}: письмо просрочено (старше {c["link_max_age"]} с)')
                return
            except MailTimeout:
                outcome[email_addr] = 'timeout'
                A.log(f'заказ #{oid}: письмо не пришло за {c["link_timeout"]} с')
                return
            except AuthError:
                outcome[email_addr] = 'auth'
                A.notify(f'заказ #{oid}: ящик не принял пароль (IMAP). Проверьте строку в списке почт.')
                return
            except MailError as e:
                outcome[email_addr] = 'imap'
                A.log(f'заказ #{oid}: IMAP: {str(e)[:100]}', ok=False)
                return
            except Exception as e:
                outcome[email_addr] = 'error'
                A.log(f'заказ #{oid}: ошибка выдачи письма: {type(e).__name__}', ok=False)
                return
            if opts['send_code'] and not found.get('code'):
                A.log(f'заказ #{oid}: код в письме не найден, отправляю только ссылку (проверьте шаблон кода лота)', ok=False)
            with STATE_LOCK:
                PENDING_LINKS.setdefault(oid, {})[email_addr] = {'link': found.get('link'), 'code': found.get('code')}
            outcome[email_addr] = 'found'
            err = send_one(oid, email_addr, cc)                 # сразу: письмо первой почты не ждёт остальные
            if err:
                send_err[email_addr] = err

        threads = [threading.Thread(target=one, args=b, daemon=True) for b in boxes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kinds = set(outcome.values())
        if 'auth' in kinds:
            upd(oid, state='failed', note='неверный пароль ящика')
            return
        if 'error' in kinds:
            upd(oid, state='failed', note='ошибка выдачи письма')
            return
        if 'imap' in kinds:
            n = int(get(oid).get('link_errors', 0)) + 1
            if n >= 3:
                upd(oid, state='failed', link_errors=n, note='IMAP недоступен')
                A.notify(f'заказ #{oid}: не удалось связаться с почтой SmakMail три раза подряд.')
            else:
                o = get(oid)
                upd(oid, state='link_queue', link_errors=n, links_requested=max(0, int(o.get('links_requested', 1)) - 1), note='сбой IMAP, повтор')
            return
        if PENDING_LINKS.get(oid):
            send_failed(oid, next(iter(send_err.values()), 'ошибка отправки'))
            return
        o = get(oid)
        left = [e for e in order_emails(o) if e not in (o.get('done') or [])]
        if not left:
            upd(oid, state='link_sent', note='')
            return
        # часть почт без письма: покупатель вводит их заново и снова пишет команду (ждём только недостающие)
        upd(oid, state='addr_sent', note='письмо не пришло или просрочено: ' + ', '.join(left), ready_checked_at=now_iso(), ready_fast_from=now_iso(), **_new_baseline(oid))
        for e, k in outcome.items():
            if k not in ('timeout', 'expired'):
                continue
            text = render(cc['expired_text' if k == 'expired' else 'nolink_text'], order=oid, email=e, cmd=commands(cc)[0])
            try:
                acc(lambda t=text: A.chat_send(A.buyer_node(get(oid)['buyer']), t))
            except Exception as ex:
                A.log(f'заказ #{oid}: сообщение «письмо не пришло/просрочено» не отправлено ({str(ex)[:100]})', ok=False)
    except Exception as e:
        A.log(f'заказ #{oid}: ошибка выдачи письма: {type(e).__name__}', ok=False)
        if get(oid) and get(oid)['state'] == 'link_working':
            upd(oid, state='failed', note='ошибка: ' + type(e).__name__)
    finally:
        LINK_ACTIVE.discard(oid)


def _new_baseline(oid):
    """После «письмо не пришло» отсчёт сообщений покупателя начинается заново: следующее «готово» должно быть новым."""
    o = get(oid)
    try:
        cnt, last, _n = acc(lambda: buyer_snapshot(A.buyer_node(o['buyer'])))
        return {'base_count': cnt, 'base_hash': last}
    except Exception:
        return {'base_count': int(o.get('base_count', 0)), 'base_hash': o.get('base_hash', '')}


def send_one(oid, email_addr, cc):
    """Отправляет покупателю письмо ОДНОЙ почты (ссылка и/или код с пометкой почты). Возвращает текст ошибки или ''."""
    o = get(oid)
    got = (PENDING_LINKS.get(oid) or {}).get(email_addr) or {}
    link, code = got.get('link'), got.get('code')
    if not (link or code):
        return 'нет данных'
    parts = []
    if link:
        parts.append(render(cc['link_text'], order=oid, link=link, email=email_addr))
    if code:
        parts.append(render(cc['code_text'], order=oid, code=code, email=email_addr))
    try:
        res = acc(lambda: A.chat_send(A.buyer_node(o['buyer']), '\n'.join(parts)))
        err = res.get('error_site') or ''
    except Exception as e:
        err = str(e)[:120] or 'ошибка'
    if err:
        return err
    with STATE_LOCK:
        pend = PENDING_LINKS.get(oid) or {}
        pend.pop(email_addr, None)
        if not pend:
            PENDING_LINKS.pop(oid, None)
        cur = get(oid) or {}
        upd(oid, done=sorted(set(cur.get('done') or []) | {email_addr}), link_sent_at=now_iso())
    A.log(f'заказ #{oid}: отправлено покупателю: ' + ' + '.join(x for x, v in (('ссылка', link), ('код', code)) if v))
    return ''


def send_failed(oid, err=''):
    """Часть писем прочитана, но в чат не ушла: до трёх повторов, потом ручной разбор."""
    o = get(oid)
    n = int(o.get('send_errors', 0)) + 1
    boxes = ', '.join(PENDING_LINKS.get(oid, {}))
    if n >= 3:
        PENDING_LINKS.pop(oid, None)
        upd(oid, state='link_lost', send_errors=n, note='ссылку/код не удалось отправить три раза')
        A.notify(f'заказ #{oid}: ссылку/код не удалось отправить покупателю. Письма прочитаны, откройте их вручную в ящиках: {boxes or ", ".join(order_emails(o))}.')
    else:
        upd(oid, state='link_send_failed', send_errors=n, note='отправка ссылки/кода не удалась, повтор')
    A.log(f'заказ #{oid}: ссылка/код не отправлены ({err[:100]})', ok=False)


def send_pending(oid, c):
    """Повторная отправка того, что уже прочитано из писем и лежит в памяти (по сообщению на почту)."""
    o = get(oid)
    cc = order_cfg(o, c)
    if not PENDING_LINKS.get(oid):
        upd(oid, state='link_lost', note='письма прочитаны, а данные не сохранились (перезапуск?): откройте ящики вручную')
        A.notify(f'заказ #{oid}: ссылка/код потеряны после перезапуска, письма уже прочитаны. Ящики: {", ".join(order_emails(o)) or "?"}. Откройте письма вручную.')
        return
    err = ''
    for em in list(PENDING_LINKS.get(oid, {})):
        err = send_one(oid, em, cc) or err
    if err:
        send_failed(oid, err)
        return
    o = get(oid)
    left = [e for e in order_emails(o) if e not in (o.get('done') or [])]
    if not left:
        upd(oid, state='link_sent', note='')
    else:
        upd(oid, state='addr_sent', note='часть писем не получена: ' + ', '.join(left), ready_checked_at=now_iso(), ready_fast_from=now_iso(), **_new_baseline(oid))


def retry_send(oid, c):
    if claim(oid, ('link_send_failed',), 'link_sending'):
        send_pending(oid, c)


# ---------------------------------------------------------------- фоновое задание
TICK_LOCK = threading.Lock()


def tick():
    if not TICK_LOCK.acquire(blocking=False):
        return
    try:
        c = cfg()
        if not c['lots']:
            return
        poll_orders(c)
        step_addresses(c)
        step_ready(c)
        step_instant_links(c)
        step_links(c)
        if time.monotonic() - HOUSE['t'] >= 60:                # уборка и проверка остатка почт: раз в минуту, не на каждом быстром тике
            HOUSE['t'] = time.monotonic()
            step_pool_low(c)
            try:
                purge_used()
            except Exception as e:
                A.log(f'очистка пула не удалась ({type(e).__name__})', ok=False)
    finally:
        TICK_LOCK.release()


def pool_counts(name='main'):
    try:
        return pool(name).stats()
    except PoolError:
        return None


def used_pools(c):
    """Пулы, которые назначены выбранным лотам (main, если у лота нет своего правила)."""
    return {rule_for(c, l)[0] for l in c['lots']}


def step_pool_low(c):
    for name in sorted(used_pools(c)):
        s = pool_counts(name)
        if s is None:
            continue
        candidates = s['в файле'] - s['issued'] - s['used'] - s['bad']
        if candidates <= c['pool_low']:
            warn_once('pool_low_' + name, f'Почт в пуле «{name}» почти не осталось: кандидатов {candidates} (порог {c["pool_low"]}). Пополните его список.', hours=12)


# ---------------------------------------------------------------- панель и действия
FIELDS = [
    ('lots', 'Лоты, по которым выдавать почту', 'multi', 'Отметьте лоты. Пока не выбран ни один, плагин ничего не делает. Список берётся из вашего аккаунта кнопкой «Обновить список лотов» ниже.', None, None),
    ('auto_send', 'Сам отправлять адрес покупателю', 'bool', 'Выключено: адрес выдаёте кнопкой в таблице заказов.', None, None),
    ('auto_link', 'Сам отправлять ссылку/код, когда покупатель написал команду', 'bool', 'Выключено: ссылку берёте кнопкой в таблице заказов.', None, None),
    ('ready_cmd', 'Команда, по которой присылать ссылку', 'text', 'По умолчанию !ссылка. Можно несколько через запятую (например: !ссылка, !link). Сообщение покупателя должно начинаться с команды, регистр не важен.', None, None),
    ('link_worker_url', 'Адрес сервиса для мгновенной ссылки (наш VPS)', 'text',
     'Если задан и у лота включено «Отправлять ссылку сразу» ниже — плагин сам входит на сайт через внешний сервис и шлёт ссылку, не дожидаясь покупателя. Например: http://123.45.67.89:8765', None, None),
    ('instant_link_timeout', 'Ждать ответ от внешнего сервиса, секунд (на одну почту)', 'int',
     'Не ответил за это время — попытка считается неудачной (см. «Попыток получить ссылку на заказ»).', 30, 300),
    ('instant_link_poll_sec', 'Спрашивать у сервиса готовность каждые, секунд', 'int', '', 1, 30),
    ('max_age_hours', 'Брать заказы не старше, часов', 'int', '', 1, 168),
    ('max_links', 'Попыток получить ссылку на заказ', 'int', '', 1, 10),
    ('link_timeout', 'Ждать письмо, секунд', 'int', 'Сколько плагин ждёт письмо после команды покупателя. Не пришло: покупателю уйдёт текст «письмо не пришло».', 60, 900),
    ('link_max_age', 'Письмо действует, секунд', 'int', 'Возраст считается по дате самого письма. Старше: письмо не берётся, покупателю уйдёт текст «просрочено». У платформы письмо действует 15 минут, это 900.', 60, 3600),
    ('mail_poll_sec', 'Проверять ящик каждые, секунд (от 2)', 'int', 'Подключение к ящику открывается один раз на всё ожидание, поэтому проверять можно часто: письмо уйдёт покупателю через несколько секунд после прихода.', 2, 60),
    ('link_parallel', 'Сколько писем ждать одновременно', 'int', 'Раньше письма ждали по одному: если у первого покупателя письмо не приходило, остальные ждали до 5 минут.', 1, 10),
    ('orders_poll_sec', 'Как часто проверять новые заказы, секунд (от 15)', 'int', 'Плагин сам читает страницу «Мои заказы». Чаще проверка, быстрее адрес после оплаты; слишком часто нагружает аккаунт.', 15, 600),
    ('link_pattern', 'Какую ссылку искать (стандартно): часть адреса или регулярное выражение', 'text', 'Например: magic-link. Для отдельного лота ссылку можно задать в блоке «Что искать в письме» ниже. По умолчанию ищет «magic-link» в адресе: сверьте с реальным письмом платформы.', None, None),
    ('max_per_tick', 'Адресов за одну проверку', 'int', '', 1, 20),
    ('ready_poll_sec', 'Как часто смотреть чат заказа, секунд', 'int', 'Как быстро плагин заметит команду покупателя. Так часто чат смотрится первые 15 минут после адреса, потом реже (30 с, через 2 часа 120 с), чтобы не нагружать аккаунт.', 3, 600),
    ('wait_hours', 'Ждать «готово» не дольше, часов', 'int', '', 1, 48),
    ('pool_low', 'Предупреждать, когда почт осталось не больше', 'int', '', 0, 1000),
    ('address_text', 'Текст с почтой и инструкцией ({order}, {email}, {item}, {cmd})', 'longtext', '', None, None),
    ('instant_text', 'Текст для мгновенной отправки ({order}, {item})', 'longtext', 'Показывается вместо обычной инструкции, когда у лота включено «Отправлять ссылку сразу».', None, None),
    ('link_text', 'Текст со ссылкой ({order}, {link}, {email})', 'longtext', '{email} это почта, из письма которой взята ссылка: нужна, когда в заказе несколько почт.', None, None),
    ('code_text', 'Текст с кодом ({order}, {code}, {email})', 'longtext', 'Уходит вместе с текстом со ссылкой, если для лота включена отправка кода.', None, None),
    ('nolink_text', 'Текст «письмо не пришло» ({order}, {cmd}, {email})', 'longtext', '', None, None),
    ('expired_text', 'Текст «письмо просрочено» ({order}, {cmd}, {email})', 'longtext', 'Уходит, если письмо было, но старше времени действия, а свежего нет.', None, None),
    ('multi_text', 'Добавка к адресам, когда почт в заказе несколько ({order}, {count}, {cmd})', 'longtext', '', None, None),
]


MB_HELP = ('По ящику на строку. Пароли на экран не выводятся. Что можно: УДАЛИТЬ ящик (сотрите строку), ДОБАВИТЬ (новая строка адрес:пароль), '
           'ИЗМЕНИТЬ пароль (допишите после адреса :новый_пароль). Строка с одним адресом оставляет прежний пароль. '
           'Ящики, уже выданные открытым заказам, удалить нельзя. Ящики, в которых уже есть письма, из списка убираются автоматически '
           '(при сохранении проверяются новые, до 40 за раз; остальные проверяются при выдаче). Один ящик не может быть сразу в двух пулах.')
STD_PROFILE = 'стандартный (настройки выше)'


POOL_WARN = 100          # в панели предупреждаем, когда в используемом пуле осталось меньше стольких почт (только показ, на отправку не влияет)


def pool_left(s):
    """Сколько почт можно ещё выдать: в файле минус выданные, использованные и неисправные (как в step_pool_low)."""
    return s['в файле'] - s['issued'] - s['used'] - s['bad']


def pool_line(s):
    if s is None:
        return 'нет списка ящиков'
    left = pool_left(s)
    return (f'Всего {s["в файле"]} / Выдано {s["issued"] + s["used"]} / Осталось {left}' + (' (МАЛО)' if left < POOL_WARN else '')
            + f'; неисправно {s["bad"]}, не проверялись {s["не проверялись"]}')


def panel():
    c = cfg()
    d = db()
    orders = sorted(d['orders'].values(), key=lambda o: o.get('updated', ''), reverse=True)
    warns = []
    if not c['lots']:
        warns.append('Не выбран ни один лот: плагин ничего не делает. Нажмите «Обновить список лотов» и отметьте лоты в настройках.')
    if not token():
        warns.append('Не задан токен SmakMail (переменная SMAK_API_TOKEN или блок «Настройки плагина»).')
    counts = {n: pool_counts(n) for n in c['pools']}
    for n in sorted(used_pools(c)):
        if counts.get(n) is None:
            warns.append(f'Пул «{n}»: нет списка ящиков. Загрузите ящики в форме «Почты — пул {n}» ниже.')
        elif pool_left(counts[n]) < POOL_WARN:
            warns.append(f'В пуле «{n}» осталось {pool_left(counts[n])} почт (меньше {POOL_WARN}). Пополните список.')
    if c['link_pattern'] == DEFAULT_LINK_PATTERN:
        warns.append('Шаблон ссылки (стандартный профиль) стоит по умолчанию и не сверен с реальным письмом платформы.')
    per_pool = {n: sum(1 for l in c['lots'] if rule_for(c, l)[0] == n) for n in c['pools']}
    per_prof = {n: sum(1 for l in c['lots'] if rule_for(c, l)[1] == n) for n in c['profiles']}
    if not hasattr(A, 'orders'):
        warns.append('Эта версия app.py не умеет сама читать заказы (нет api.orders): адрес после оплаты придёт с задержкой цикла автопилота. Обновите app.py.')
    stat = [['Токен SmakMail', 'задан' if token() else 'нет'],
            ['Новые заказы', f'плагин сам читает страницу заказов каждые {c["orders_poll_sec"]} с' if hasattr(A, 'orders') else 'только из цикла автопилота']]
    for n in c['pools']:
        stat.append([f'Пул «{n}» (лотов: {per_pool[n]})', pool_line(counts[n])])
    stat += [['Автовыдача адреса', 'включена' if c['auto_send'] else 'выключена (кнопками)'],
             ['Автовыдача ссылки', 'включена' if c['auto_link'] else 'выключена (кнопками)'],
             ['Мгновенная ссылка (внешний сервис)', 'настроен' if str(c.get('link_worker_url') or '').strip() else 'не настроен'],
             ['Заказов в списке', len(orders)]]
    rows = []
    for o in orders[:40]:
        b = []
        st = o['state']
        if st in ('new', 'no_mailbox', 'failed', 'skipped'):
            b.append({'label': 'Выдать адрес', 'action': 'give_address', 'data': {'id': o['id']},
                      'confirm': f'Выдать адрес покупателю и отправить ему сообщение по заказу #{o["id"]}?'})
        if st == 'unclear':
            b.append({'label': 'Повторить адрес', 'action': 'give_address', 'data': {'id': o['id']},
                      'confirm': f'Сначала проверьте чат: адреса там нет? Тогда повторю отправку по заказу #{o["id"]}.'})
        if st == 'addr_sent':
            b.append({'label': 'Взять ссылку/код', 'action': 'give_link', 'data': {'id': o['id']},
                      'confirm': f'Ждать письмо и отправить ссылку покупателю по заказу #{o["id"]}? Покупатель уже ввёл адрес на сайте?'})
        has_box = order_emails(o) and st not in ('skipped',)
        rows.append({'cells': ['#' + o['id'], o.get('title', '')[:40], o.get('paid_at', '')[5:16].replace('T', ' '),
                               ', '.join(order_emails(o)) if has_box else '', (o.get('pool') or '') if has_box else '',
                               STATES.get(st, st), o.get('note', '')], 'buttons': b})
    pool_opts = [{'v': n, 'l': n} for n in c['pools']]
    prof_opts = [{'v': '', 'l': STD_PROFILE}] + [{'v': n, 'l': n} for n in sorted(c['profiles'])]
    rule_rows = []
    for lot in c['lots']:
        pn, pr = rule_for(c, lot)
        lo = lot_opts(c, lot)
        rule_rows.append({'cells': [lot[:80],
                                    {'select': {'options': pool_opts, 'value': pn, 'action': 'set_lot_rule', 'data': {'lot': lot, 'kind': 'pool'}}},
                                    {'select': {'options': prof_opts, 'value': pr, 'action': 'set_lot_rule', 'data': {'lot': lot, 'kind': 'profile'}}},
                                    what_text(lo), ('своя: ' if lo['own_link'] else 'общая: ') + lo['link_pattern'][:40] if lo['send_link'] else '—',
                                    'да' if lo['instant_link'] else 'нет'],
                          'buttons': []})
    blocks = []
    for pn in sorted(c['profiles']):
        eff = profile_values(c, pn)
        blocks.append({
            'group': 'profiles',
            'title': f'Профиль текстов «{pn}» (лотов: {per_prof[pn]})',
            'help': 'Поле, которое вы не меняли, совпадает со стандартным (настройки выше) и при его правке тоже меняется. Назначается лоту в таблице «Правила по лотам».',
            'action': 'save_profile', 'data': {'profile': pn},
            'fields': [{'key': k, 'label': lb, 'type': tp, 'help': hp, 'min': mn, 'max': mx, 'value': eff[k]}
                       for k, lb, tp, hp, mn, mx in FIELDS if k in PROFILE_KEYS],
            'buttons': [{'label': f'Удалить профиль «{pn}»', 'action': 'delete_profile', 'data': {'profile': pn},
                         'confirm': f'Удалить профиль «{pn}»? Лотам с этим профилем вернётся стандартный.'}]})
    for lot in c['lots']:
        r = c['lot_rules'].get(norm_title(lot), {})
        lo = lot_opts(c, lot)
        blocks.append({
            'group': 'lots',
            'title': f'Лот «{lot[:70]}»',
            'help': 'Что плагин ищет в письме для этого лота и что присылает покупателю.',
            'action': 'save_lot_opts', 'data': {'lot': lot},
            'fields': [
                {'key': 'mails', 'label': 'Сколько почт выдавать на одну штуку заказа (1–5)', 'type': 'int',
                 'help': 'Покупатель получит все почты сразу, введёт их на сайте и напишет одну команду: письмо от каждой почты придёт отдельным сообщением с пометкой почты. Число штук в заказе плагин читает со страницы заказов: на заказ «5 шт.» при значении 1 выдаётся 5 почт, при значении 2 нужно 10 (больше 10 на заказ не выдаётся, такой заказ уходит на ручной разбор).',
                 'min': 1, 'max': MAX_MAILS, 'value': lo['mails']},
                {'key': 'send_link', 'label': 'Искать и отправлять ссылку', 'type': 'bool', 'help': '', 'min': None, 'max': None, 'value': lo['send_link']},
                {'key': 'send_code', 'label': 'Искать и отправлять код', 'type': 'bool',
                 'help': 'Код берётся из письма. Включена и ссылка, и код: уйдут вместе (если кода в письме нет, уйдёт одна ссылка). Включён только код: ссылка не отправляется.',
                 'min': None, 'max': None, 'value': lo['send_code']},
                {'key': 'link_pattern', 'label': 'Какую ссылку искать в этом лоте (пусто: как в профиле / стандартная)', 'type': 'text',
                 'help': 'Достаточно части адреса, например: magic-link или site.com/login. Можно и регулярное выражение.',
                 'min': None, 'max': None, 'value': str(r.get('link_pattern') or '')},
                {'key': 'code_pattern', 'label': 'Как искать код (пусто: автоматически)', 'type': 'text',
                 'help': 'Регулярное выражение, код берётся из первой группы, например: код[^\\d]*(\\d{6}). Пусто: код ищется рядом со словами «код», «code», «verification».',
                 'min': None, 'max': None, 'value': str(r.get('code_pattern') or '')},
                {'key': 'instant_link', 'label': 'Отправлять ссылку сразу, без команды покупателя', 'type': 'bool',
                 'help': 'Нужен настроенный «Адрес сервиса для мгновенной ссылки» в общих настройках. Плагин сам входит на сайт через внешний сервис и шлёт ссылку сразу после назначения почты; покупателю ничего вводить на сайте не нужно. Код в письме так получить нельзя — выключите «Искать и отправлять код».',
                 'min': None, 'max': None, 'value': lo['instant_link']}],
            'buttons': []})
    forms = [
        {'title': 'Токен SmakMail API', 'help': 'Нужны права mail.read. Токен сохраняется в файл на сервере и обратно на экран не выводится. Если токен попадал в переписку, перевыпустите его.',
         'group': 'connect', 'action': 'set_token', 'kind': 'secret', 'label': 'Токен', 'button': 'Сохранить токен'},
        {'title': 'Ключ внешнего сервиса (мгновенная ссылка)',
         'help': 'Тот же ключ, что задан на VPS переменной SMAK_WORKER_API_KEY. Сохраняется в файл на сервере и обратно на экран не выводится.',
         'group': 'connect', 'action': 'set_link_worker_key', 'kind': 'secret', 'label': 'Ключ', 'button': 'Сохранить ключ'},
        {'title': 'Новый пул почт', 'help': 'Пул это отдельный список ящиков. Лоты с одним и тем же пулом делят этот список между собой; лоты с разными пулами берут почты из разных списков. Имя: буквы, цифры, _ и -, до 24 знаков.',
         'group': 'newpool', 'action': 'add_pool', 'kind': 'text', 'label': 'Имя пула', 'button': 'Создать пул'},
        {'title': 'Новый профиль текстов', 'help': 'Профиль задаёт инструкцию покупателю, команду и шаблон ссылки для лота. Новый профиль сначала повторяет стандартные тексты. Имя: буквы, цифры, _ и -, до 24 знаков.',
         'group': 'profiles', 'action': 'add_profile', 'kind': 'text', 'label': 'Имя профиля', 'button': 'Создать профиль'}]
    for i, n in enumerate(c['pools']):
        forms.append({'title': f'Почты — пул «{n}»', 'group': 'mailboxes', 'kind': 'editor', 'action': 'save_mailboxes', 'data': {'pool': n},
                      'button': f'Сохранить список пула «{n}»', 'value': '\n'.join(a for a, _p in box_pairs(n)),
                      'help': MB_HELP if i == 0 else 'Правила те же, что в первом списке: адрес:пароль, по ящику на строку.'})
    buttons = [{'label': 'Обновить список лотов', 'action': 'refresh_lots', 'data': {}}]
    for n in c['pools']:
        buttons.append({'label': f'Убрать ящики с письмами: пул «{n}» (проверить 30)', 'action': 'clean_pool', 'data': {'limit': 30, 'pool': n},
                        'confirm': f'Проверить до 30 ящиков пула «{n}» по API SmakMail и удалить из списка те, где уже есть письма?'})
        if n != 'main':
            buttons.append({'label': f'Удалить пул «{n}»', 'action': 'delete_pool', 'data': {'pool': n},
                            'confirm': f'Удалить пул «{n}»? Удалится только если он никому не назначен и список ящиков в нём пуст.'})
    return {
        'warnings': warns,
        'status': stat,
        'settings_open': not token(),
        'settings': {'group': 'general', 'action': 'save_settings', 'fields': [
            dict({'key': k, 'label': lb, 'type': tp, 'help': hp, 'min': mn, 'max': mx, 'value': c[k]},
                 **({'options': lot_options(c)} if tp == 'multi' else {})) for k, lb, tp, hp, mn, mx in FIELDS]},
        'blocks': blocks,
        'forms': forms,
        'buttons': buttons,
        'tables': [
            {'title': 'Правила по лотам: пул почт и профиль текстов (выбор применяется сразу)',
             'columns': ['Лот', 'Пул почт', 'Профиль текстов', 'Что присылать', 'Какая ссылка', 'Сразу, без команды'], 'rows': rule_rows},
            {'title': 'Заказы (последние 40)', 'columns': ['Заказ', 'Лот', 'Оплачен', 'Почта', 'Пул', 'Состояние', 'Примечание'], 'rows': rows}],
    }


def clean_text(k, lb, v):
    """Проверка одного текстового поля (общие настройки и профили). Возвращает очищенное значение или бросает UserError."""
    v = str(v).strip()
    if k in TEXT_VARS:
        v = check_text(k, v)
    elif k == 'link_pattern':
        try:
            link_regex(v)
        except re.error as e:
            raise_user(f'Шаблон ссылки не разобран: {e}')
        if not v or len(v) > 300:
            raise_user('Шаблон ссылки: от 1 до 300 символов.')
    elif k == 'ready_cmd':
        parts = [w.strip() for w in v.split(',') if w.strip()]
        if not parts:
            raise_user('Команда: нужна хотя бы одна.')
        for w in parts:
            if not w.startswith('!') or len(w) < 2 or len(w) > 30 or ' ' in w:
                raise_user(f'Команда «{w}»: должна начинаться с «!», без пробелов, до 30 знаков (например !ссылка).')
        v = ', '.join(parts)
    elif k == 'link_worker_url':
        if v and not (v.startswith('http://') or v.startswith('https://')):
            raise_user('Адрес сервиса должен начинаться с http:// или https://.')
        if len(v) > 300:
            raise_user('Адрес сервиса: не длиннее 300 символов.')
    elif len(v) > 300:
        raise_user(f'«{lb}»: не длиннее 300 символов.')
    return v


def save_cfg(c, **changes):
    """Записывает ВСЕ настройки (api.save_settings заменяет файл целиком), меняя только переданные ключи."""
    data = {k: c[k] for k in DEFAULTS}
    data.update(changes)
    A.save_settings(data)


def a_save_settings(b):
    cur, new = cfg(), {}
    for k, lb, tp, hp, mn, mx in FIELDS:
        if k not in b:
            new[k] = cur[k]
            continue
        v = b[k]
        if tp == 'multi':
            if not isinstance(v, list) or len(v) > 100 or not all(isinstance(x, str) for x in v):
                raise_user(f'«{lb}»: нужен список лотов (не больше 100).')
            seen_t, clean = set(), []
            for x in v:
                x = x.strip()
                if x and len(x) <= 300 and norm_title(x) not in seen_t:
                    seen_t.add(norm_title(x))
                    clean.append(x)
            new[k] = clean
            continue
        if tp == 'bool':
            if not isinstance(v, bool):
                raise_user(f'«{lb}»: нужно да/нет.')
        elif tp == 'int':
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not mn <= v <= mx:
                raise_user(f'«{lb}»: число от {mn} до {mx}.')
            v = int(v)
        else:
            v = clean_text(k, lb, v)
        new[k] = v
    for k in ('pools', 'profiles', 'lot_rules'):          # их правят свои действия; здесь сохраняем как есть
        new[k] = cur[k]
    A.save_settings(new)
    A.log('настройки изменены: ' + ', '.join(k for k in b if k in new and new[k] != cur[k]))
    return {'ok': True}


def a_set_token(b):
    t = str(b.get('value', '')).strip()
    if not SECRET_RE.fullmatch(t):
        raise_user('Токен выглядит неверно (пробелы или слишком короткий).')
    secret_file('smak_token.txt', t)
    A.log('токен SmakMail сохранён')
    return {'note': 'Токен сохранён.'}


def a_set_link_worker_key(b):
    t = str(b.get('value', '')).strip()
    if not SECRET_RE.fullmatch(t):
        raise_user('Ключ выглядит неверно (пробелы или слишком короткий).')
    secret_file('link_worker_key.txt', t)
    A.log('ключ внешнего сервиса (мгновенная ссылка) сохранён')
    return {'note': 'Ключ сохранён.'}


# ---------------------------------------------------------------- лоты аккаунта
def lots_cache():
    d = _read('lots_cache.json', [])
    return [x for x in d if isinstance(x, dict) and x.get('title')]


def lot_options(c):
    """Варианты для выбора: лоты из сохранённого списка + уже выбранные, которых в списке нет (чтобы выбор не пропал)."""
    out, seen = [], set()
    for x in lots_cache():
        t = str(x['title'])
        if norm_title(t) in seen:
            continue
        seen.add(norm_title(t))
        out.append({'v': t, 'l': t[:110] + ('  ·  ' + str(x['price']) if x.get('price') else '')})
    for t in c['lots']:
        if norm_title(t) not in seen:
            seen.add(norm_title(t))
            out.append({'v': t, 'l': t[:110] + '  (нет в последнем списке)'})
    return out


def a_refresh_lots(b):
    if not hasattr(A, 'my_lots'):
        raise_user('Эта версия app.py не умеет читать лоты (нет api.my_lots). Обновите app.py.')
    rows = acc(lambda: A.my_lots())
    keep = [{'id': str(r.get('id', ''))[:20], 'title': str(r.get('title', ''))[:300], 'section': str(r.get('section', ''))[:80],
             'price': str(r.get('price', ''))[:20]} for r in rows if r.get('title')]
    _write('lots_cache.json', keep)
    A.log(f'список лотов обновлён: {len(keep)}')
    return {'note': f'Лотов на аккаунте: {len(keep)}. Откройте настройки выше и отметьте нужные.'}


# ---------------------------------------------------------------- пулы почт: список, правка, очистка
def box_pairs(name='main'):
    try:
        return pool(name).read_pool()
    except PoolError:
        return []


def write_boxes(pairs, name='main'):
    p = _path(pool_files(name)[0])
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(''.join(f'{a}:{pw}\n' for a, pw in pairs))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def pool_edit(fn, name='main'):
    """fn(state) меняет состояние пула под его замком."""
    P = pool(name)
    with P._lock:
        st = P._load_state()
        fn(st)
        P._save_state(st)


def pool_state(name='main'):
    P = pool(name)
    with P._lock:
        return P._load_state()


ACTIVE_STATES = ('sending_addr', 'addr_sent', 'link_queue', 'link_working', 'link_sending', 'link_send_failed', 'unclear')


def busy_boxes():
    """Ящики, которые сейчас нужны открытым заказам (удалять их нельзя). Считаются по всем пулам."""
    return {e.lower() for o in db()['orders'].values() if o['state'] in ACTIVE_STATES for e in order_emails(o)}


def drop_boxes(addrs, name='main'):
    """Убирает ящики из списка пула и из его состояния. Выданные открытым заказам не трогает. Возвращает, сколько убрано."""
    addrs = {a.lower() for a in addrs}
    with MB_LOCK:
        addrs -= busy_boxes()
        if not addrs:
            return 0
        pairs = box_pairs(name)
        keep = [(a, pw) for a, pw in pairs if a not in addrs]
        n = len(pairs) - len(keep)
        write_boxes(keep, name)
        pool_edit(lambda st2: [st2['mailboxes'].pop(a, None) for a in addrs], name)
        return n


def purge_used():
    """Ящики, которые пул пометил «в них есть письма», удаляются из списка совсем (во всех пулах)."""
    total = 0
    for name in cfg()['pools']:
        st = pool_state(name)
        used = [a for a, v in st['mailboxes'].items() if v.get('status') == 'used']
        n = drop_boxes(used, name) if used else 0
        if n:
            A.log(f'из пула «{name}» убрано ящиков с письмами: {n}')
        total += n
    return total


def drop_with_mail(pairs, limit, name='main'):
    """Проверяет ящики по API и удаляет те, где есть письма. Возвращает (убрано, проверено)."""
    tk = token()
    if not tk:
        return 0, 0
    found, checked = [], 0
    for addr, pw in pairs[:limit]:
        r = check_mailbox(addr, pw, tk)
        checked += 1
        time.sleep(0.2)
        if r == HAS_MAIL:
            found.append(addr)
    return (drop_boxes(found, name) if found else 0), checked


def pool_arg(b):
    name = str(b.get('pool') or 'main')
    if name not in cfg()['pools']:
        raise_user(f'Пула «{name}» нет.')
    return name


def a_save_mailboxes(b):
    name = pool_arg(b)
    text = str(b.get('value', ''))
    with MB_LOCK:
        old = dict(box_pairs(name))
        busy = busy_boxes()
        elsewhere = {}                                   # ящик -> пул, где он уже лежит (в двух пулах быть нельзя)
        for other in cfg()['pools']:
            if other != name:
                for a, _p in box_pairs(other):
                    elsewhere[a] = other
        new, seen, bad, dup, cross = [], set(), 0, 0, []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            addr, _sep, pw = line.partition(':')
            addr, pw = addr.strip().lower(), pw.strip()
            if '@' not in addr or ' ' in addr or ('' == pw and addr not in old):
                bad += 1
                continue
            if addr in elsewhere:
                cross.append(elsewhere[addr])
                continue
            if addr in seen:
                dup += 1
                continue
            seen.add(addr)
            new.append((addr, pw or old[addr]))
        kept_busy = [a for a in old if a not in seen and a in busy]
        for a in kept_busy:
            new.append((a, old[a]))
        added = [(a, pw) for a, pw in new if a not in old]
        changed = [a for a, pw in new if a in old and old[a] != pw]
        removed = [a for a in old if a not in {x for x, _p in new}]
        write_boxes(new, name)
        def fix_state(st):
            for a in removed:
                st['mailboxes'].pop(a, None)
            for a in changed:
                if st['mailboxes'].get(a, {}).get('status') == 'bad':
                    st['mailboxes'].pop(a, None)          # пароль исправили: ящик проверится заново
        pool_edit(fix_state, name)
    mail_dropped, checked = drop_with_mail(added, 40, name)
    A.log(f'пул «{name}»: добавлено {len(added)}, изменён пароль у {len(changed)}, удалено {len(removed)}, '
          f'убрано с письмами {mail_dropped}, неверных строк {bad}, повторов {dup}, уже в другом пуле {len(cross)}')
    parts = [f'добавлено {len(added) - mail_dropped}', f'пароль изменён у {len(changed)}', f'удалено {len(removed)}']
    if mail_dropped:
        parts.append(f'убрано, потому что в них уже есть письма: {mail_dropped}')
    if added and not token():
        parts.append('токен SmakMail не задан, новые ящики на письма не проверены')
    elif len(added) > checked:
        parts.append(f'проверено на письма {checked} из {len(added)} новых, остальные проверятся при выдаче')
    if kept_busy:
        parts.append(f'не удалены (выданы заказам): {len(kept_busy)}')
    if bad:
        parts.append(f'неверных строк пропущено: {bad} (новый ящик пишется адрес:пароль)')
    if dup:
        parts.append(f'повторов пропущено: {dup}')
    if cross:
        parts.append(f'пропущено, потому что ящик уже в другом пуле: {len(cross)} (в двух пулах ящик быть не может)')
    return {'note': f'Пул «{name}», список сохранён: ' + ', '.join(parts) + '.'}


def a_clean_pool(b):
    if not token():
        raise_user('Не задан токен SmakMail.')
    name = pool_arg(b)
    limit = max(1, min(int(b.get('limit', 30) or 30), 60))
    st = pool_state(name)
    skip = {a for a, v in st['mailboxes'].items() if v.get('status') in ('issued', 'used', 'bad')}
    cs = 'clean_state.json' if name == 'main' else f'clean_state_{name}.json'
    last = _read(cs, {})
    cand = [(a, pw) for a, pw in box_pairs(name) if a not in skip]
    cand.sort(key=lambda x: last.get(x[0], ''))              # сначала ещё не проверявшиеся, потом самые давние
    batch = cand[:limit]
    dropped, checked = drop_with_mail(batch, limit, name)
    stamp = now_iso()
    for a, _pw in batch[:checked]:
        last[a] = stamp
    alive = {a for a, _p in box_pairs(name)}
    _write(cs, {a: t for a, t in last.items() if a in alive})
    A.log(f'проверка пула «{name}»: проверено {checked}, убрано с письмами {dropped}')
    return {'note': f'Пул «{name}»: проверено {checked} из {len(cand)} кандидатов, убрано ящиков с письмами: {dropped}.'}


# ---------------------------------------------------------------- пулы, профили и правила лотов
def new_name(b, what, existing):
    n = str(b.get('value', '')).strip()
    if not POOL_NAME_RE.fullmatch(n):
        raise_user(f'Имя {what}: от 1 до 24 знаков, только буквы, цифры, _ и -.')
    if n.casefold() in {x.casefold() for x in existing} or n.casefold() == 'main':
        raise_user(f'{what.capitalize()} с именем «{n}» уже есть.')
    return n


def a_add_pool(b):
    c = cfg()
    if len(c['pools']) >= MAX_POOLS:
        raise_user(f'Пулов не больше {MAX_POOLS}.')
    n = new_name(b, 'пула', c['pools'])
    if not os.path.exists(_path(pool_files(n)[0])):
        write_boxes([], n)
    save_cfg(c, pools=c['pools'] + [n])
    A.log(f'создан пул «{n}»')
    return {'note': f'Пул «{n}» создан. Загрузите в него ящики (форма «Почты — пул {n}») и назначьте его лотам в таблице правил.'}


def a_delete_pool(b):
    c = cfg()
    n = str(b.get('pool', ''))
    if n == 'main':
        raise_user('Пул main удалить нельзя.')
    if n not in c['pools']:
        raise_user(f'Пула «{n}» нет.')
    lots = [l for l in c['lots'] if rule_for(c, l)[0] == n]
    if lots:
        raise_user(f'Пул «{n}» назначен лотам ({len(lots)}). Сначала назначьте этим лотам другой пул.')
    if any(o.get('pool') == n and o['state'] in ACTIVE_STATES for o in db()['orders'].values()):
        raise_user(f'В пуле «{n}» есть ящики, выданные открытым заказам. Дождитесь их завершения.')
    left = len(box_pairs(n))
    if left:
        raise_user(f'В пуле «{n}» ещё {left} ящиков. Сотрите их из списка и сохраните его (или перенесите в другой пул), потом удаляйте пул.')
    rules = {k: v for k, v in c['lot_rules'].items() if v.get('pool') != n}
    save_cfg(c, pools=[x for x in c['pools'] if x != n], lot_rules=rules)
    A.log(f'удалён пул «{n}»')
    return {'note': f'Пул «{n}» удалён.'}


def a_add_profile(b):
    c = cfg()
    if len(c['profiles']) >= MAX_PROFILES:
        raise_user(f'Профилей не больше {MAX_PROFILES}.')
    n = new_name(b, 'профиля', c['profiles'])
    profiles = dict(c['profiles'])
    profiles[n] = {}
    save_cfg(c, profiles=profiles)
    A.log(f'создан профиль «{n}»')
    return {'note': f'Профиль «{n}» создан: пока он повторяет стандартные тексты. Измените его ниже и назначьте лотам в таблице правил.'}


def a_save_profile(b):
    c = cfg()
    n = str(b.get('profile', ''))
    if n not in c['profiles']:
        raise_user(f'Профиля «{n}» нет.')
    labels = {k: lb for k, lb, _tp, _hp, _mn, _mx in FIELDS}
    old = c['profiles'][n]
    own = dict(old)
    for k in PROFILE_KEYS:
        if k in b:
            own[k] = clean_text(k, labels[k], b[k])
    own = {k: v for k, v in own.items() if v != c[k]}      # хранятся только поля, отличающиеся от стандартных
    profiles = dict(c['profiles'])
    profiles[n] = own
    save_cfg(c, profiles=profiles)
    A.log(f'профиль «{n}» изменён: ' + (', '.join(k for k in PROFILE_KEYS if own.get(k) != old.get(k)) or 'без изменений'))
    return {'note': f'Профиль «{n}» сохранён.'}


def a_delete_profile(b):
    c = cfg()
    n = str(b.get('profile', ''))
    if n not in c['profiles']:
        raise_user(f'Профиля «{n}» нет.')
    profiles = {k: v for k, v in c['profiles'].items() if k != n}
    rules = {}
    for k, v in c['lot_rules'].items():
        v = dict(v)
        if v.get('profile') == n:
            v['profile'] = ''
        rules[k] = v
    save_cfg(c, profiles=profiles, lot_rules=rules)
    A.log(f'удалён профиль «{n}»')
    return {'note': f'Профиль «{n}» удалён, его лотам вернулся стандартный.'}


def a_set_lot_rule(b):
    c = cfg()
    lot, kind, val = str(b.get('lot', '')), str(b.get('kind', '')), str(b.get('value', ''))
    if norm_title(lot) not in {norm_title(x) for x in c['lots']}:
        raise_user('Этот лот не выбран в настройках плагина.')
    if kind == 'pool':
        if val not in c['pools']:
            raise_user(f'Пула «{val}» нет.')
    elif kind == 'profile':
        if val and val not in c['profiles']:
            raise_user(f'Профиля «{val}» нет.')
    else:
        raise_user('Неизвестное правило.')
    rules = {k: dict(v) for k, v in c['lot_rules'].items()}
    r = rules.setdefault(norm_title(lot), {})
    r[kind] = val
    save_cfg(c, lot_rules=rules)
    A.log(f'лот «{lot[:50]}»: {"пул" if kind == "pool" else "профиль"} = {val or "стандартный"}')
    return {'note': f'Лот «{lot[:50]}»: {"пул" if kind == "pool" else "профиль текстов"} «{val or "стандартный"}».'}


def a_save_lot_opts(b):
    c = cfg()
    lot = str(b.get('lot', ''))
    if norm_title(lot) not in {norm_title(x) for x in c['lots']}:
        raise_user('Этот лот не выбран в настройках плагина.')
    for k in ('send_link', 'send_code'):
        if not isinstance(b.get(k), bool):
            raise_user('Галочки «ссылка» и «код»: нужно да/нет.')
    if not (b['send_link'] or b['send_code']):
        raise_user('Включите хотя бы одно: ссылку или код.')
    instant = b.get('instant_link', lot_opts(c, lot)['instant_link'])
    if not isinstance(instant, bool):
        raise_user('«Отправлять ссылку сразу»: нужно да/нет.')
    if instant and b['send_code']:
        raise_user('«Отправлять ссылку сразу» не умеет искать код в письме: выключите код или эту настройку.')
    if instant and not str(c.get('link_worker_url') or '').strip():
        raise_user('Сначала укажите адрес внешнего сервиса в общих настройках плагина («Адрес сервиса для мгновенной ссылки»).')
    mails = b.get('mails', lot_opts(c, lot)['mails'])
    if isinstance(mails, bool) or not isinstance(mails, (int, float)) or not 1 <= mails <= MAX_MAILS:
        raise_user(f'Сколько почт на заказ: число от 1 до {MAX_MAILS}.')
    link_p, code_p = str(b.get('link_pattern', '')).strip(), str(b.get('code_pattern', '')).strip()
    if len(link_p) > 300 or len(code_p) > 300:
        raise_user('Шаблоны: не длиннее 300 символов.')
    if link_p:
        try:
            link_regex(link_p)
        except re.error as e:
            raise_user(f'Шаблон ссылки не разобран: {e}')
    if code_p:
        try:
            re.compile(code_p)
        except re.error as e:
            raise_user(f'Шаблон кода не разобран: {e}')
    rules = {k: dict(v) for k, v in c['lot_rules'].items()}
    r = rules.setdefault(norm_title(lot), {})
    r['send_link'], r['send_code'], r['mails'], r['instant_link'] = b['send_link'], b['send_code'], int(mails), instant
    for k, v in (('link_pattern', link_p), ('code_pattern', code_p)):
        if v:
            r[k] = v
        else:
            r.pop(k, None)
    save_cfg(c, lot_rules=rules)
    A.log(f'лот «{lot[:50]}»: присылать ' + what_text(lot_opts(cfg(), lot)) + f', почт на заказ: {int(mails)}' + (', своя ссылка' if link_p else ''))
    return {'note': f'Лот «{lot[:50]}»: присылать ' + what_text(lot_opts(cfg(), lot)) + '.'}


def a_give_address(b):
    oid = str(b.get('id', '')).upper()
    return {'note': issue_address(oid, manual=True)}


def a_give_link(b):
    oid = str(b.get('id', '')).upper()
    c = cfg()
    if get(oid) is None:
        raise_user('Такого заказа нет в списке плагина.')
    queue_link(oid, c, manual=True)
    return {'note': 'Заказ в очереди на письмо: ждём до ' + str(c['link_timeout']) + ' с, ссылка/код уйдут покупателю в чат.'}


def register(api):
    global A
    A = api
    api.on_orders(on_orders)
    api.every(0.05, tick, 'выдача адресов, ссылок и кодов')       # раз в 3 с (со старым app.py не чаще раза в 15–20 с)
    api.panel(panel)
    api.action('save_settings', a_save_settings)
    api.action('set_token', a_set_token)
    api.action('set_link_worker_key', a_set_link_worker_key)
    api.action('save_mailboxes', a_save_mailboxes)
    api.action('refresh_lots', a_refresh_lots)
    api.action('clean_pool', a_clean_pool)
    api.action('give_address', a_give_address)
    api.action('give_link', a_give_link)
    api.action('save_lot_opts', a_save_lot_opts)
    api.action('add_pool', a_add_pool)
    api.action('delete_pool', a_delete_pool)
    api.action('add_profile', a_add_profile)
    api.action('save_profile', a_save_profile)
    api.action('delete_profile', a_delete_profile)
    api.action('set_lot_rule', a_set_lot_rule)
