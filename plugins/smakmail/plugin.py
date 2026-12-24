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
import datetime, difflib, hashlib, imaplib, importlib.util, inspect, itertools, json, os, re, sys, threading, time, traceback
import urllib.parse, urllib.request
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from html import unescape

from mailbox_pool import Pool, PoolError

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


def imap_connect(login, password, timeout=20):
    try:
        conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=timeout)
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


def wait_for_mail(login, password, want_link, want_code, link_re=None, code_re=None, timeout=300, interval=4, grace=CODE_GRACE, max_age=None, after_uid=None, imap_timeout=20, after_time=None, stop=None):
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
    newest_link_stale = False
    last_error = None
    try:
        while True:
            try:
                if conn is None:
                    conn = imap_connect(login, password, timeout=imap_timeout)
                if after_time is None:
                    message_uids = imap_unseen(conn)
                else:
                    status, _ = conn.select('INBOX')
                    if status != 'OK':
                        raise MailError('Не удалось открыть INBOX')
                    status, data = conn.uid('search', None, 'ALL')
                    if status != 'OK':
                        raise MailError('Ошибка поиска писем')
                    message_uids = [int(x) for x in data[0].split()]
                for uid in reversed(message_uids):                         # от новых к старым
                    if after_uid is not None and uid <= after_uid:
                        continue
                    if uid in checked:
                        continue
                    status, data = conn.uid('fetch', str(uid), '(BODY.PEEK[])')
                    if status != 'OK' or not data or not isinstance(data[0], tuple):
                        continue
                    checked.add(uid)                                          # это письмо больше не скачиваем
                    msg = message_from_bytes(data[0][1])
                    raw, clean = mail_parts(msg)
                    if after_time is not None:
                        try:
                            message_time = parsedate_to_datetime(str(msg.get('Date') or ''))
                            if message_time.tzinfo is None:
                                message_time = message_time.replace(tzinfo=datetime.timezone.utc)
                            if message_time < after_time:
                                continue
                        except Exception:
                            continue
                    age = mail_age(msg) if max_age else None
                    if age is not None and age > max_age:                     # письмо просрочено: не берём и не помечаем прочитанным
                        stale_link = want_link and bool(find_link(raw, link_re))
                        stale_code = want_code and bool(find_code(header_text(msg.get('Subject')), clean, code_re))
                        if stale_link:
                            newest_link_stale = True
                        if stale_link or stale_code:
                            stale = True
                        continue
                    taken = False
                    if want_link and not got['link'] and not newest_link_stale:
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
            if stop is not None:
                if stop.wait(interval):
                    raise MailError('Ожидание письма остановлено')
            else:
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



PLUGIN = {'id': 'smakmail', 'name': 'Почты SmakMail', 'tab': 'Почты', 'version': '1.9',
          'description': 'Выдаёт покупателю адрес почты из вашего пула и присылает в чат ссылку и/или код из письма.'}

DEFAULTS = {
    'lots': [],                    # названия выбранных лотов (список из вашего аккаунта); пусто = плагин ничего не делает
    'auto_send': False,            # сам отправлять адрес покупателю
    'auto_link': False,            # сам ждать письмо и отправлять ссылку, когда покупатель написал «готово»
    'ready_cmd': '!ссылка',        # команда покупателя (можно несколько через запятую); сообщение должно НАЧИНАТЬСЯ с неё
    'max_age_hours': 24,           # заказы старше не берутся
    'link_timeout': 300,           # сколько секунд ждать письмо
    'link_max_age': 900,           # письмо действует столько секунд (15 минут); возраст по дате самого письма
    'mail_poll_sec': 4,            # пауза между проверками ящика на ОДНОМ подключении (не меньше 2)
    'link_parallel': 5,            # сколько писем ждём одновременно
    'orders_poll_sec': 30,         # как часто плагин сам читает страницу заказов (не меньше 5)
    'worker_url': '',              # адрес сервиса на VPS, например http://185.214.74.60:8765 (пусто = мгновенная отправка выключена)
    'instant_text': ('Ссылка для входа (почта {email}): {link}\nОна действует 10 минут. Если время вышло — введите эту почту на сайте или в приложении '
                     'и напишите {cmd} в чате заказа, я пришлю новую ссылку.'),
    'link_pattern': DEFAULT_LINK_PATTERN,
    'max_per_tick': 5,             # адресов за одну проверку
    'ready_poll_sec': 5,           # как часто смотреть чат заказа, который ждёт команду (первые 15 минут; потом реже)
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
    'pools': ['main'],             # имена пулов почт; main = прежний mailboxes.txt
    'profiles': {},                # имя профиля -> {поле: значение} (только поля, отличающиеся от стандартных)
    'lot_rules': {},               # название лота (в нижнем регистре) -> {'pool', 'profile', 'send_link', 'send_code', 'link_pattern', 'code_pattern'}
    'review_reward_on': False,     # 1.8: награда за отзыв — бонусные почты покупателю за отзыв
    'review_reward_stars': 5,      # награждать только отзывы с этой оценкой; 0 = любая оценка
    'review_reward_count': 1,       # сколько бонусных почт за один отзыв
    'review_reward_pool': '',      # пул бонусных почт; пусто = тот же пул, что у правила лота
    'review_reward_text': ('Спасибо за отзыв! Награда по заказу #{order} — дополнительная почта:\n{email}\n'
                           'Введите её на сайте платформы, как основную.'),
    'review_poll_sec': 300,        # как часто читать ленту отзывов, секунд
    'review_ask_on': False,        # 1.9: просьба об отзыве после подтверждения заказа — не более 1 раза на покупателя
    'review_ask_text': ('Спасибо за заказ #{order}! Если всё прошло хорошо, пожалуйста, оставьте отзыв — это очень помогает.'),
    'welcome_link_text': ('✅ Заказ #{order} принят! Инструкция:\n'
                          '1. Скоро придёт сообщение со всеми вашими почтами и ссылками для входа (почта 1, почта 2 — по списку).\n'
                          '2. Откройте каждую ссылку сразу: она одноразовая и действует 10 минут — вы сразу войдёте в аккаунт.\n'
                          '3. Почт несколько: входите в аккаунты по одному — после одного выйдите из него (или откройте новое в режиме инкогнито), потом следующий.\n'
                          '4. Ссылка истекла или не пришла — напишите {cmd} в этот чат (не чаще раза в минуту).'),
    'welcome_code_text': ('✅ Заказ #{order} принят! Инструкция:\n'
                          '1. Скоро придёт сообщение с почтой, закреплённой за вашим заказом.\n'
                          '2. Введите эту почту на сайте: Войдите → введите почту → «Продолжить по email».\n'
                          '3. Сайт отправит на эту почту код. Напишите здесь {cmd} — и я пришлю код.\n'
                          '4. Код одноразовый и действует 15 минут: введите его сразу.\n'
                          '5. Почт несколько: обрабатывайте по одной — после одного аккаунта выйдите из него (или инкогнито), потом следующий.'),
}
PROFILE_KEYS = ('address_text', 'link_text', 'code_text', 'nolink_text', 'ready_cmd', 'link_pattern')
POOL_NAME_RE = re.compile(r'[\w-]{1,24}')
MAX_POOLS, MAX_PROFILES = 20, 20
TEXT_VARS = {'address_text': ('order', 'email', 'cmd', 'item'), 'link_text': ('order', 'link', 'email'), 'code_text': ('order', 'code', 'email'),
             'nolink_text': ('order', 'cmd', 'email'), 'expired_text': ('order', 'cmd', 'email'), 'multi_text': ('order', 'count', 'cmd'),
             'instant_text': ('order', 'link', 'email', 'cmd'), 'review_reward_text': ('order', 'email'), 'review_ask_text': ('order',),
             'welcome_link_text': ('order', 'cmd'), 'welcome_code_text': ('order', 'cmd')}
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
          'addr_sent': 'адрес отправлен, ждём «готово»', 'link_queue': 'в очереди на ссылку',
          'link_working': 'ждём письмо', 'link_sending': 'ссылка отправляется', 'link_send_failed': 'ссылку не удалось отправить',
          'link_sent': 'ссылка/код отправлены', 'link_limit': 'лимит ссылок исчерпан', 'link_lost': 'письмо прочитано, ссылка потеряна',
          'unclear': 'исход отправки неясен', 'failed': 'ошибка', 'expired': 'просрочен', 'skipped': 'пропущен (старый)',
           'instant_working': 'мгновенная отправка: ждём ссылку с VPS', 'instant_failed': 'мгновенная отправка не удалась',
           'instant_wait': 'мгновенная отправка: почта ждёт'}
IMAP_BUDGET, IMAP_WINDOW = 100, 30 * 60        # лимит SmakMail: 120 новых подключений за 30 минут с одного IP; оставляем запас
LINK_ACTIVE = set()                            # заказы, по которым сейчас ждём письмо (параллельно, не больше link_parallel)
OWNER_ACTIVE = set()
OWNER_ACTIVE_LOCK = threading.Lock()
OWNER_ASSIGN_LOCK = threading.Lock()
THROTTLE = {}                                  # ключ -> время последней записи в журнал (чтобы не засорять его)
ORDERS_POLL = {'t': 0.0}
HOUSE = {'t': 0.0}                             # проверка остатка пула не чаще раза в минуту
URGENT = [None]                                # умеет ли app.py запросы с повышенным приоритетом (api.account(fn, urgent=True))
ADDR_RETRIES = 3
SECRET_RE = re.compile(r'[^\s]{8,300}')
INSTANT_ACTIVE = set()                          # заказы в мгновенной отправке (ждут ссылку с VPS)
INSTANT_ACTIVE_LOCK = threading.Lock()
INSTANT_LAST = {}                                 # oid -> время последней выдачи (троттлинг команды, 60 с)
INSTANT_JOB_TTL = 30 * 60                         # job на VPS живёт столько: дольше не поллим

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


_WRITE_SEQ = itertools.count(1)


def _write(name, obj):
    p = _path(name)
    tmp = '%s.tmp.%d' % (p, next(_WRITE_SEQ))     # уникальное имя: несколько потоков пишут одновременно
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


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
    c['orders_poll_sec'] = max(5, c['orders_poll_sec'])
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
    c['worker_url'] = str(c.get('worker_url') or '').strip().rstrip('/')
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


# --- реестр выданных: только добавление, никогда не обрезается (защита от двойной выдачи) ---
ISSUED_STATES = ('link_sent', 'addr_sent')

def read_issued():
    """dict реестра; {} если файла ещё нет; None если файл есть, но не читается."""
    try:
        with open(_path('issued.json'), encoding='utf-8') as f:
            reg = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        A.log('issued.json не читается: %s' % e)
        return None
    if not isinstance(reg, dict):
        A.log('issued.json: неверный формат')
        return None
    return reg

def sync_issued(orders):
    """Дописывает в реестр все выданные заказы. False, если реестр повреждён."""
    with STATE_LOCK:
        reg = read_issued()
        if reg is None:
            return False  # повреждённый файл не перезаписываем
        added = False
        for oid, o in orders.items():
            if o.get('state') in ISSUED_STATES and str(oid) not in reg:
                reg[str(oid)] = {'state': o['state'], 'at': o.get('updated') or now_iso()}
                added = True
        if added:
            _write('issued.json', reg)
        return True

def restore_from_issued(d, oid):
    """True, если заказ выдавался ранее и его нельзя заводить как новый."""
    reg = read_issued()
    if reg is None:
        return True  # реестр не читается: не заводим и не выдаём (безопаснее)
    rec = reg.get(str(oid))
    if rec is None:
        return False
    d['orders'][oid] = {'state': 'skipped', 'updated': now_iso(),
                        'note': 'выдавался ранее (issued-реестр)'}
    return True

def save_db(d):
    orders = d['orders']
    safe = sync_issued(orders)  # сначала реестр, потом обрезка
    if safe and len(orders) > 1500:              # храним последние 1000 по времени обновления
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
    owner_flow = r['owner_flow'] if isinstance(r.get('owner_flow'), bool) else True
    return {'send_link': send_link, 'send_code': send_code, 'mails': mails, 'own_link': bool(own), 'link_pattern': own or prof['link_pattern'],
            'code_pattern': str(r.get('code_pattern') or '') if isinstance(r.get('code_pattern'), str) else '',
            'instant_link': bool(r.get('instant_link')) and owner_flow, 'owner_flow': owner_flow}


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


_TEMPLATE_WARNED = set()


def order_cfg(o, c=None):
    """Настройки для заказа: общие, а тексты, команда и шаблон ссылки по профилю его лота."""
    c = dict(c or cfg())
    c.update(profile_values(c, rule_for(c, order_lot(o))[1]))
    # защита: если instant-шаблон без {link}, покупатель не получит ссылку — возвращаем дефолт
    lot_key = str(order_lot(o))
    if lot_key not in _TEMPLATE_WARNED and '{link}' not in str(c.get('instant_text', '')):
        _TEMPLATE_WARNED.add(lot_key)
        try:
            A.notify('Шаблон мгновенной выдачи для лота без {link}: покупатель не видел бы ссылку. Подставлен стандартный шаблон — поправьте instant_text в настройках плагина.')
        except Exception:
            pass
        c['instant_text'] = DEFAULTS['instant_text']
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
    need = {'address_text': 'email', 'link_text': 'link', 'code_text': 'code', 'review_reward_text': 'email'}.get(key)
    if need and '{' + need + '}' not in t:
        raise_user(f'В тексте «{key}» должно быть {{{need}}}: без него покупатель не получит нужное.')
    return t


def raise_user(msg):
    raise A.UserError(msg)


# ---------------------------------------------------------------- мгновенная отправка через VPS-воркер
def worker_cfg(c=None):
    """(url, key) для мгновенной отправки. Пустая строка url = функция выключена."""
    c = c or cfg()
    url = str(c.get('worker_url') or '').strip().rstrip('/')
    key = worker_key()
    return url, key


def worker_request(url, key, job_id=None, body=None, timeout=15):
    """POST /jobs (body=dict) или GET /jobs/<job_id>. Возвращает dict ответа. Бросает исключение при ошибке сети/HTTP."""
    if job_id is None:
        data = json.dumps(body).encode('utf-8')
        req = urllib.request.Request(url + '/jobs', data=data, method='POST')
    else:
        req = urllib.request.Request(url + '/jobs/' + urllib.parse.quote(str(job_id)), method='GET')
    req.add_header('X-API-Key', key)
    req.add_header('Content-Type', 'application/json')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def instant_enabled(o, c=None):
    """Мгновенная отправка для заказа: воркер настроен и у лота включена галочка."""
    url, key = worker_cfg(c)
    return bool(url and key and lot_opts(c or cfg(), order_lot(o)).get('instant_link'))


def instant_command(oid, c):
    """Команда !ссылка у мгновенного заказа: не чаще раза в минуту; берёт ссылки ВСЕХ почт заказа одним сообщением."""
    t = time.time()
    if t - INSTANT_LAST.get(oid, 0) < 60:
        try:
            A.chat_send(A.buyer_node(get(oid)['buyer']), 'Подожди минуту: ссылка уже отправлялась только что.')
        except Exception:
            pass
        return
    INSTANT_LAST[oid] = t
    o = get(oid)
    addrs = [str(x).strip() for x in (o.get('owner_mailboxes') or []) if str(x).strip()]
    if not addrs and str(o.get('owner_mailbox') or '').strip():
        addrs = [str(o['owner_mailbox']).strip()]
    if not addrs:
        upd(oid, state='instant_failed', note='нет почт заказа: нечего выдавать повторно')
        return
    threading.Thread(target=instant_refetch_all, args=(oid, addrs, c), daemon=True, name=f'instant-{oid}').start()


def multi_links_text(oid, links, cmd):
    """Одно структурированное сообщение для заказа с несколькими почтами: почта 1, почта 2, … + один общий хвост."""
    lines = [f'📧 Почты заказа #{oid} — {len(links)} шт. Входите по одной:']
    for i, (em, lnk) in enumerate(links, 1):
        lines.append(f'Почта {i}: {em}\n{lnk}')
    lines.append('Каждая ссылка одноразовая и действует 10 минут — открывайте сразу. '
                 'После входа в один аккаунт выйдите из него (или инкогнито), потом входите в следующий. '
                 f'Ссылка истекла — напишите {cmd} в этот чат (не чаще раза в минуту).')
    return '\n'.join(lines)


def instant_refetch_all(oid, addrs, c):
    """Повторная команда !ссылка: новый job на VPS для КАЖДОЙ почты заказа; все ссылки одним сообщением (не чаще раза в минуту — решает instant_command)."""
    A.as_background()
    try:
        url, key = worker_cfg(c)
        links, errors = [], []
        for em in addrs:
            pw = owner_password_for(em)
            if not pw:
                errors.append(em)
                continue
            link = instant_get_link(oid, em, pw, url, key, c)
            if link:
                links.append((em, link))
            else:
                errors.append(em)
        if not links:
            upd(oid, note='повторная ссылка не получена: сервис не ответил')
            return
        cc = order_cfg(get(oid), c)
        cmd = commands(cc)[0]
        if len(links) > 1:
            text = multi_links_text(oid, links, cmd)
        else:
            em, lnk = links[0]
            text = render(cc['instant_text'], order=oid, link=lnk, email=em, cmd=cmd)
        try:
            A.chat_send(A.buyer_node(get(oid)['buyer']), text)
        except Exception as e:
            upd(oid, note='повторная ссылка не ушла в чат: ' + str(e)[:100])
            return
        note = (', ссылок нет: ' + ', '.join(errors)) if errors else ''
        upd(oid, state='link_sent', instant_sent_at=now_iso(), note=note)
        A.log(f'заказ #{oid}: повторная команда !ссылка: отправлено ссылок {len(links)} из {len(addrs)}')
    except Exception as e:
        A.log(f'заказ #{oid}: ошибка повторной выдачи: {type(e).__name__}', ok=False)


def owner_password_for(addr):
    """Пароль почты из mailboxes_whitelisted.txt (для повторной команды !ссылка)."""
    try:
        rows = read_owner_whitelist()
    except Exception:
        return ''
    for e, p in rows:
        if e.casefold() == str(addr).casefold():
            return p
    return ''


def instant_get_link(oid, email_addr, password, url, key, c):
    """Отправляет job на VPS для одной почты и поллит до готовой ссылки. Возвращает ссылку или None."""
    try:
        try:
            resp = worker_request(url, key, body={'email': email_addr, 'password': password, 'link_pattern': ''})
            job_id = str(resp.get('job_id') or '')
        except Exception as e:
            A.log(f'заказ #{oid}: сервис на VPS не ответил ({type(e).__name__})', ok=False)
            return None
        if not job_id:
            return None
        upd(oid, instant_job=job_id)
        deadline = time.monotonic() + c['link_timeout']
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                job = worker_request(url, key, job_id=job_id, timeout=10)
            except Exception:
                continue
            st = job.get('status')
            if st == 'done':
                return job.get('link')
            if st == 'error':
                A.log(f'заказ #{oid}: сервис сообщил об ошибке: {str(job.get("error") or "")[:100]}', ok=False)
                return None
        return None
    except Exception:
        return None


def instant_worker(oid, c):
    """Берёт qty почт из whitelist (навсегда привязывает к заказу), отправляет job на каждую,
    собирает ссылки и отправляет покупателю одно сообщение со всеми."""
    A.as_background()
    try:
        o = get(oid)
        qty = o['qty'] if isinstance(o.get('qty'), int) and o['qty'] >= 1 else 1
        boxes = reserve_owner_mailboxes(oid, qty)
        if not boxes:
            return
        url, key = worker_cfg(c)
        links, errors = [], []
        for email_addr, password in boxes:
            link = instant_get_link(oid, email_addr, password, url, key, c)
            if link:
                links.append((email_addr, link))
            else:
                errors.append(email_addr)
        if not links:
            upd(oid, state='instant_failed', note='сервис не прислал ни одной ссылки')
            return
        cc = order_cfg(get(oid), c)
        cmd = commands(cc)[0]
        if len(links) > 1:
            messages = [('все', multi_links_text(oid, links, cmd))]
        else:
            em, lnk = links[0]
            messages = [(em, render(cc['instant_text'], order=oid, link=lnk, email=em, cmd=cmd))]
        sent, chat_failed = [], []
        for label, text in messages:
            try:
                res = acc(lambda: A.chat_send(A.buyer_node(get(oid)['buyer']), text))
                err = res.get('error_site') or ''
            except Exception as e:
                err = str(e)[:120] or 'ошибка'
            if err:
                chat_failed.append((label, err))
            else:
                sent.append(label)
                time.sleep(1.0)
        if not sent:
            err0 = chat_failed[0][1] if chat_failed else 'ошибка'
            upd(oid, state='instant_failed', note='ссылки получены, но не ушли в чат: ' + err0)
            A.notify(f'заказ #{oid}: ссылки есть, но чат их не принял: {err0}')
            return
        note = ''
        if chat_failed:
            note = ', ссылок нет: ' + ', '.join(e for e, _ in chat_failed)
        if errors:
            note = (note + '; ссылок нет: ' + ', '.join(errors)) if note else ', ссылок нет: ' + ', '.join(errors)
        upd(oid, state='link_sent', instant_sent_at=now_iso(), note=note)
        INSTANT_LAST[oid] = time.time()
        A.log(f'заказ #{oid}: мгновенная отправка: сообщений {len(sent)}, ссылок {len(links)} из {len(boxes)}' + (f', чат не принял {len(chat_failed)}' if chat_failed else ''))
    except Exception as e:
        upd(oid, state='instant_failed', note='ошибка мгновенной отправки: ' + type(e).__name__)
        A.log(f'заказ #{oid}: ошибка мгновенной отправки: {type(e).__name__}', ok=False)
    finally:
        with INSTANT_ACTIVE_LOCK:
            INSTANT_ACTIVE.discard(oid)


def step_instant(c):
    """Заказы с включённой мгновенной отправкой: state new -> instant_worker. Пачкой до max_per_tick за тик."""
    url, key = worker_cfg(c)
    if not (url and key):
        return
    d = db()
    started = 0
    for o in list(d['orders'].values()):
        if started >= c['max_per_tick']:
            break
        if o['state'] != 'new' or not instant_enabled(o, c):
            continue
        oid = o['id']
        with INSTANT_ACTIVE_LOCK:
            if oid in INSTANT_ACTIVE:
                continue
            INSTANT_ACTIVE.add(oid)
        threading.Thread(target=instant_worker, args=(oid, c), daemon=True, name=f'instant-{oid}').start()
        started += 1


def step_welcome(c):
    """Инструкция после оплаты: одно сообщение на заказ, сразу при появлении state 'new' (до выдачи данных).
    Текст выбирается по типу лота: со ссылкой — welcome_link_text, с кодом — welcome_code_text."""
    if not c['auto_send']:
        return
    d = db()
    for o in list(d['orders'].values()):
        if o['state'] != 'new' or o.get('welcome_at') or not o.get('buyer'):
            continue
        oid = o['id']
        cc = order_cfg(o, c)
        opts = lot_opts(c, order_lot(o))
        text = render(cc['welcome_link_text' if opts['send_link'] else 'welcome_code_text'], order=oid, cmd=commands(cc)[0])
        try:
            res = acc(lambda: A.chat_send(A.buyer_node(o['buyer']), text))
            err = res.get('error_site') or ''
        except Exception as e:
            A.log(f'заказ #{oid}: инструкция не отправлена ({str(e)[:100]})', ok=False)
            continue
        if err:
            continue
        upd(oid, welcome_at=now_iso())
        A.log(f'заказ #{oid}: инструкция после оплаты отправлена')
        time.sleep(1.0)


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
            if not oid or r.get('status') not in ('paid', 'closed', 'confirmed'):
                continue
            if r.get('status') == 'refund':
                continue                                # возврат: заказ не обрабатываем вообще
            if oid in d['orders']:
                if r.get('status') in ('closed', 'confirmed') and not d['orders'][oid].get('confirmed_at'):
                    d['orders'][oid]['confirmed_at'] = now_iso()   # 1.9: заказ подтверждён — один раз просим отзыв
                    d['orders'][oid]['updated'] = now_iso()
                    changed = True
                continue
            if restore_from_issued(d, oid):
                changed = True   # заказ уже выдавался: не заводим как новый, двойную выдачу не делаем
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
            if instant_enabled(o, c) and not too_old and o['buyer']:
                o['state'], o['note'] = 'new', ''          # мгновенная отправка: забираем сразу, даже при первом запуске
            elif first or gap_long or too_old:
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


def sync_lot_titles(c):
    """Автосинхронизация: если выбранный лот переименовали на FunPay, находим новый титул по похожести и сами обновляем выбор.
    Иначе match_lot навсегда остаётся на старом имени и автовыдача молча перестаёт работать."""
    try:
        real = [str(x.get('title', '')).strip() for x in acc(lambda: A.my_lots())]
        real = [x for x in real if x]
        selected = list(c.get('lots') or [])
        if not real or not selected:
            return
        norms = set(norm_title(x) for x in real)
        new, changed = [], False
        for old in selected:
            n = norm_title(old)
            if n in norms:                      # точное совпадение — не трогаем
                new.append(old)
                continue
            best, score = None, 0.0             # самый похожий реальный титул
            for r in real:
                s = difflib.SequenceMatcher(None, n, norm_title(r)).ratio()
                if s > score:
                    best, score = r, s
            if best is not None and score >= 0.5:
                new.append(best)
                changed = True
                warn_once('lot_renamed_' + str(old)[:40],
                         f'Лот переименован: «{str(old)[:80]}» → «{best[:80]}». Синхронизировано автоматически.')
            else:
                new.append(old)                  # не угадываем — оставляем как есть
        if not changed:
            return
        seen, res = set(), []                    # убираем дубли, порядок сохраняем
        for x in new:
            k = norm_title(x)
            if k not in seen:
                seen.add(k)
                res.append(x)
        save_cfg(c, lots=res)
        c['lots'] = res
    except Exception:
        return                                    # ошибка чтения лотов не должна ломать tick


def poll_orders(c):
    """Сам читает страницу заказов (раз в orders_poll_sec) и отдаёт строки в on_orders. Раньше плагин видел новые заказы только
    тогда, когда их читал автопилот (раз в 5–20 минут): отсюда и задержка «после оплаты»."""
    if throttle('lot_sync', 1800):                  # раз в 30 минут: авто-синк названий лотов
        sync_lot_titles(c)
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
    return len(buyer), (hash_message(buyer[-1]) if buyer else ''), len(msgs)


def hash_text(t):
    return hashlib.sha1(t.encode('utf-8')).hexdigest()[:12]


def hash_message(m):
    """Текст вместе со временем отличает повторные одинаковые команды в чате."""
    return hashlib.sha1((str(m.get('text') or '') + '\0' + str(m.get('time') or '')).encode('utf-8')).hexdigest()[:12]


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
    qty = o['qty'] if isinstance(o.get('qty'), int) and o['qty'] >= 1 else 1
    n = lot_opts(c, order_lot(o))['mails'] * qty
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
        # «Товар:» показываем как имя выбранного лота (o['lot']) — в o['title'] со страницы заказов прилипает категория («Продажа», «Без подписки» и т.п.)
        text = render(c['address_text'], order=oid, email=mail_block(taken), cmd=commands(c)[0], item=order_lot(o))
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
    if len(msgs) >= 60 and bhash:                 # окно истории заполнено: ищем последнее известное сообщение
        idx = max([i for i, m in enumerate(buyer)
                   if hash_message(m) == bhash or hash_text(m['text']) == bhash] or [-1])  # совместимость со старыми записями
        new = buyer[idx + 1:] if idx >= 0 else []
    else:
        new = buyer[base:] if len(buyer) > base else []
    cmds = commands(c)
    matched = any(is_command(m['text'], cmds) for m in new)
    if matched:
        # После обработки команды старые сообщения не должны запускать ссылку повторно.
        upd(oid, base_count=len(buyer), base_hash=hash_message(buyer[-1]) if buyer else '')
    return matched


def owner_whitelist_path():
    root = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(root, 'mailboxes_whitelisted.txt'),
        os.path.join(os.path.dirname(root), 'mailboxes_whitelisted.txt'),
        os.path.join(os.path.dirname(os.path.dirname(root)), 'mailboxes_whitelisted.txt'),
        _path('mailboxes_whitelisted.txt'),
    ]
    seen = set()
    for path in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(path):
            return path
    return None


def read_owner_whitelist():
    path = owner_whitelist_path()
    if not path:
        raise MailError('mailboxes_whitelisted.txt was not found')
    rows, seen = [], set()
    with open(path, 'r', encoding='utf-8-sig', errors='replace') as fh:
        for raw in fh:
            row = raw.strip()
            if not row or row.startswith('#'):
                continue
            email_addr, sep, password = row.partition(':')
            email_addr, password = email_addr.strip(), password.strip()
            key = email_addr.casefold()
            if not sep or not password or not re.fullmatch(r'[^\s:@]+@[^\s:@]+\.[^\s:@]+', email_addr) or key in seen:
                continue
            seen.add(key)
            rows.append((email_addr, password))
    return rows


def reserve_owner_mailboxes(oid, needed):
    try:
        rows = read_owner_whitelist()
    except Exception as e:
        upd(oid, state='owner_link_failed', note='Whitelist unavailable: ' + type(e).__name__)
        A.notify(f'Order #{oid}: mailbox whitelist is unavailable.')
        return None
    if not rows:
        upd(oid, state='owner_link_no_mailbox', note='Whitelist has no usable email:password rows')
        A.notify(f'Order #{oid}: no usable mailbox is available in the whitelist.')
        return None

    with OWNER_ASSIGN_LOCK:
        d = db()
        order = d['orders'].get(oid) or {}
        existing = [str(x) for x in (order.get('owner_mailboxes') or []) if x]
        if not existing and order.get('owner_mailbox'):
            existing = [str(order['owner_mailbox'])]
        existing_keys = {x.casefold() for x in existing}
        used = set()
        for other_id, item in d['orders'].items():
            if other_id == oid:
                continue
            used.update(str(x).casefold() for x in (item.get('owner_mailboxes') or []) if x)
            if item.get('owner_mailbox'):
                used.add(str(item['owner_mailbox']).casefold())
        by_key = {email_addr.casefold(): (email_addr, password) for email_addr, password in rows}
        selected = [by_key[key] for key in existing_keys if key in by_key]
        selected_keys = {email_addr.casefold() for email_addr, _ in selected}
        for email_addr, password in rows:
            key = email_addr.casefold()
            if len(selected) >= needed:
                break
            if key in used or key in selected_keys:
                continue
            selected.append((email_addr, password))
            selected_keys.add(key)
        if len(selected) < needed:
            upd(oid, state='owner_link_no_mailbox', note=f'Whitelist has {len(selected)} usable mailbox(es); {needed} required')
            A.notify(f'Order #{oid}: need {needed} mailbox(es), but only {len(selected)} unused mailbox(es) are available.')
            return None
        addresses = [email_addr for email_addr, _ in selected]
        if claim(oid, ('new',), 'owner_link_working', owner_mailbox=addresses[0], owner_mailboxes=addresses, note=''):
            return selected
        return None

    upd(oid, state='owner_link_no_mailbox', note='No unused whitelist mailbox remains')
    A.notify(f'Order #{oid}: no unused mailbox remains in the whitelist.')
    return None


OWNER_PAGE_CFG_LOCK = threading.Lock()
OWNER_PAGE_CFG_CACHE = {}        # {'module': ...} или {'error': ...}; заполняется один раз под блокировкой


def owner_auth_page_config():
    module_name = '_smakmail_validator_config'
    with OWNER_PAGE_CFG_LOCK:
        if 'module' in OWNER_PAGE_CFG_CACHE:
            return OWNER_PAGE_CFG_CACHE['module']
        if 'error' in OWNER_PAGE_CFG_CACHE:
            raise OWNER_PAGE_CFG_CACHE['error']
        try:
            root = os.path.dirname(os.path.abspath(__file__))
            candidates = [
                os.path.join(root, 'validate_mailboxes_playwright.py'),
                os.path.join(os.path.dirname(root), 'validate_mailboxes_playwright.py'),
                os.path.join(os.path.dirname(os.path.dirname(root)), 'validate_mailboxes_playwright.py'),
                _path('validate_mailboxes_playwright.py'),
            ]
            script = next((p for p in candidates if os.path.isfile(p)), None)
            if not script:
                raise MailError('validate_mailboxes_playwright.py was not found')
            spec = importlib.util.spec_from_file_location(module_name, script)
            if spec is None or spec.loader is None:
                raise MailError('Could not load local authentication-page settings')
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module    # регистрируем ДО выполнения: это нужно модулям с @dataclass
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                raise
            required = (
                'LOGIN_URL', 'EMAIL_SELECTORS', 'SUBMIT_SELECTORS',
                'SENT_STEP_SELECTOR', 'SENT_ADDRESS_SELECTOR', 'EMAIL_LINK_SENT_RE',
            )
            if any(not hasattr(module, name) for name in required):
                sys.modules.pop(module_name, None)
                raise MailError('Authentication-page settings are incomplete')
        except Exception as e:
            OWNER_PAGE_CFG_CACHE['error'] = e
            raise
        OWNER_PAGE_CFG_CACHE['module'] = module
        return module


def owner_visible_locator(page, selectors):
    for selector in selectors:
        try:
            matches = page.locator(selector)
            for index in range(matches.count()):
                candidate = matches.nth(index)
                if candidate.is_visible():
                    return candidate
        except Exception:
            continue
    return None


def latest_unseen_uid(email_addr, password):
    conn = imap_connect(email_addr, password, timeout=8)
    try:
        return max(imap_unseen(conn), default=0)
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def owner_debug_dir():
    # Папка проекта (рядом с fake_funpay.py): plugins/smakmail/plugin.py -> два уровня вверх.
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return root if os.path.isdir(root) and os.access(root, os.W_OK) else A.data_dir


OWNER_DEBUG_SHOTS = os.environ.get('SMAK_DEBUG_SCREENSHOT') == '1'   # сохранять снимки страницы на каждом шаге, не только при ошибке


def owner_debug_shot(page, oid, stage, email_addr=None):
    """Сохраняет снимок страницы на указанном шаге (только если включено SMAK_DEBUG_SCREENSHOT=1)."""
    if not OWNER_DEBUG_SHOTS or page is None:
        return
    try:
        folder = owner_debug_dir()
        png = os.path.join(folder, f'owner_shot_{oid}_{stage}.png')
        mask = [page.locator('input')]
        if email_addr:
            mask.append(page.get_by_text(email_addr, exact=False))
        page.screenshot(path=png, timeout=8000, mask=mask)
        A.log(f'Order #{oid}: saved page screenshot for step "{stage}" (owner_shot_{oid}_{stage}.png)')
    except Exception:
        pass


def owner_scrub(text, email_addr=None):
    if email_addr:
        text = re.sub(re.escape(email_addr), '[email]', text, flags=re.IGNORECASE)
    text = re.sub(r'https?://\S+', '[url]', text)
    return text


def owner_debug_trace(oid, email_addr, note=''):
    """Сохраняет полную трассировку текущего исключения (без адреса почты и URL) в owner_trace_<заказ>.txt."""
    try:
        text = owner_scrub(traceback.format_exc(), email_addr)
        path = os.path.join(owner_debug_dir(), f'owner_trace_{oid}.txt')
        with open(path, 'a', encoding='utf-8') as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {note}\n{text}\n{'-' * 40}\n")
        A.log(f'Order #{oid}: saved error trace (owner_trace_{oid}.txt)')
    except Exception:
        pass


def owner_debug_snapshot(page, oid, email_addr):
    """При ошибке сохраняет скриншот и видимый текст страницы без адреса почты и URL в папку проекта."""
    if page is None:
        return
    try:
        folder = owner_debug_dir()
        png = os.path.join(folder, f'owner_debug_{oid}.png')
        page.screenshot(
            path=png, timeout=8000,
            mask=[page.locator('input'), page.get_by_text(email_addr, exact=False)],
        )
        try:
            steps = page.eval_on_selector_all(
                '[data-step]',
                'els => els.map(e => (e.getAttribute("data-step") || "") + ":" + (e.offsetParent !== null ? "visible" : "hidden"))',
            )
        except Exception:
            steps = []
        try:
            text = page.inner_text('body', timeout=3000)
        except Exception:
            text = ''
        text = re.sub(re.escape(email_addr), '[email]', text, flags=re.IGNORECASE)
        text = re.sub(r'https?://\S+', '[url]', text)
        with open(os.path.join(folder, f'owner_debug_{oid}.txt'), 'w', encoding='utf-8') as f:
            f.write('data-step: ' + ', '.join(steps) + '\n\n' + text[:4000])
        A.log(f'Order #{oid}: saved debug screenshot and text to project folder (owner_debug_{oid}.png/.txt)')
    except Exception:
        pass


def owner_timer(oid):
    """Возвращает mark(этап): пишет в журнал и в owner_timing.csv время этапа, шаг и итого от старта."""
    t0 = time.perf_counter()
    prev = [t0]
    started = datetime.datetime.now().isoformat(timespec='milliseconds')

    def mark(stage, extra=''):
        now = time.perf_counter()
        step, total = now - prev[0], now - t0
        prev[0] = now
        wall = datetime.datetime.now()
        wall_text = wall.strftime('%H:%M:%S.') + f'{wall.microsecond // 1000:03d}'
        try:
            A.log(f'Order #{oid}: TIMING {stage}{extra}: at {wall_text}, step {step:.2f}s, total {total:.2f}s')
        except Exception:
            pass
        try:
            path = os.path.join(owner_debug_dir(), 'owner_timing.csv')
            new_file = not os.path.exists(path)
            with open(path, 'a', encoding='utf-8') as f:
                if new_file:
                    f.write('order;run_started;stage;wall_time;step_sec;total_sec\n')
                f.write(f'{oid};{started};{stage}{extra};{wall.isoformat(timespec="milliseconds")};{step:.3f};{total:.3f}\n')
        except Exception:
            pass

    return mark


def owner_env_float(name, default):
    try:
        return float(os.environ.get(name, '') or default)
    except ValueError:
        return default


OWNER_WORKERS = int(max(1, min(3, owner_env_float('SMAK_OWNER_WORKERS', 1))))   # сколько почт одного заказа обрабатывать одновременно
OWNER_CHALLENGE_WAIT = owner_env_float('SMAK_CHALLENGE_WAIT', 90)              # сколько секунд ждать прохождения проверки браузера
OWNER_SENT_WAIT = owner_env_float('SMAK_SENT_WAIT', 30)                        # сколько ждать подтверждения отправки после нажатия кнопки
OWNER_MAIL_WAIT = owner_env_float('SMAK_MAIL_WAIT', 60)                        # сколько ждать письмо после подтверждения отправки
OWNER_MAIL_INTERVAL = owner_env_float('SMAK_MAIL_INTERVAL', 2)                 # пауза между проверками почты (минимум 2 секунды)
OWNER_CHALLENGE_RE = re.compile(
    r'just a moment|checking your browser|verify(?:ing)? you are (?:a )?human|security verification|'
    r'performing security|attention required|enable javascript and cookies|'
    r'подтвердите,? что вы (?:не робот|человек)|проверка (?:браузера|безопасности)',
    re.IGNORECASE,
)


def owner_challenge_active(page):
    """True, если страница выглядит как проверка браузера (по заголовку или видимому тексту)."""
    try:
        if OWNER_CHALLENGE_RE.search(page.title() or ''):
            return True
    except Exception:
        pass
    try:
        if OWNER_CHALLENGE_RE.search(page.inner_text('body', timeout=500)[:3000]):
            return True
    except Exception:
        pass
    return False


def owner_challenge_assist(page):
    """Пытается нажать галочку проверки Cloudflare, если она есть. Не гарантирует прохождение."""
    try:
        for frame in page.frames:
            if 'challenges.cloudflare.com' in (frame.url or ''):
                try:
                    frame.locator('input[type="checkbox"]').first.click(timeout=1500)
                    return
                except Exception:
                    continue
    except Exception:
        pass


def owner_extend_for_challenge(page, deadline, state, mark):
    """Если открыта проверка браузера, один раз продлевает срок, ждёт её прохождения и пробует нажать галочку."""
    now = time.monotonic()
    if not state.get('active') and now - state.get('checked', 0) < 1.0:
        return deadline                                               # проверяем не чаще раза в секунду
    state['checked'] = now
    if not owner_challenge_active(page):
        if state.get('active'):
            state['active'] = False
            mark('challenge_passed')
        return deadline
    if not state.get('active'):
        state['active'] = True
        state['seen'] = True
        mark('challenge_detected')
        deadline = max(deadline, now + OWNER_CHALLENGE_WAIT)
    if now - state.get('assist', 0) >= 3:
        state['assist'] = now
        owner_challenge_assist(page)
    return deadline


OWNER_BLOCKED_RESOURCE_TYPES = {'image', 'font', 'media'}
if os.environ.get('SMAK_BLOCK_STYLESHEETS', '0') != '0':        # поставьте '1', чтобы снова попробовать блокировать стили (проверить осторожно)
    OWNER_BLOCKED_RESOURCE_TYPES.add('stylesheet')
OWNER_BLOCK_THIRDPARTY_SCRIPTS = os.environ.get('SMAK_BLOCK_THIRDPARTY_SCRIPTS', '0') != '0'   # поставьте '1', чтобы снова попробовать блокировать сторонние скрипты
OWNER_BROWSER_ARGS = [
    '--disable-gpu', '--disable-dev-shm-usage', '--disable-extensions',
    '--disable-background-networking', '--disable-default-apps', '--disable-sync',
    '--no-first-run', '--mute-audio', '--disable-backgrounding-occluded-windows',
    '--disable-renderer-backgrounding', '--metrics-recording-only',
]
# Сторонние хосты, чьи скрипты НЕ блокируются, даже когда блокировка сторонних скриптов включена:
# без них может не пройти проверка браузера (Cloudflare/recaptcha/hCaptcha).
OWNER_ALLOWED_SCRIPT_HOSTS = {
    'challenges.cloudflare.com', 'www.google.com', 'www.gstatic.com',
    'recaptcha.net', 'hcaptcha.com', 'js.hcaptcha.com', 'newassets.hcaptcha.com',
}
OWNER_ALLOWED_SCRIPT_HOSTS.update(
    h.strip().lower() for h in os.environ.get('SMAK_ALLOWED_SCRIPT_HOSTS', '').split(',') if h.strip()
)


def owner_host_allowed(host, allowed_hosts):
    host = (host or '').lower()
    for allowed in allowed_hosts:
        allowed = allowed.lower().lstrip('.')
        if host == allowed or host.endswith('.' + allowed):
            return True
    return False


def owner_make_request_filter(own_host):
    # own_host: домен страницы входа - его скрипты не блокируются как сторонние.
    def handler(route, request):
        rtype = request.resource_type
        if rtype in OWNER_BLOCKED_RESOURCE_TYPES:
            try:
                route.abort()
                return
            except Exception:
                pass
        elif rtype == 'script' and OWNER_BLOCK_THIRDPARTY_SCRIPTS and own_host:
            try:
                req_host = urllib.parse.urlsplit(request.url).hostname or ''
            except Exception:
                req_host = ''
            is_own = req_host and (req_host == own_host or req_host.endswith('.' + own_host))
            if req_host and not is_own and not owner_host_allowed(req_host, OWNER_ALLOWED_SCRIPT_HOSTS):
                try:
                    route.abort()
                    return
                except Exception:
                    pass
        try:
            route.continue_()
        except Exception:
            pass
    return handler


def owner_close_shared(shared):
    browser, manager = shared.pop('browser', None), shared.pop('manager', None)
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    if manager is not None:
        try:
            manager.stop()
        except Exception:
            pass


def owner_magic_link_for_mailbox(oid, email_addr, password, shared=None):
    """Получает ссылку для одной почты. shared: словарь с уже запущенным браузером (общий на несколько почт)."""
    own_shared = shared is None
    if own_shared:
        shared = {}
    context = page = None
    keep_open = False
    mark = owner_timer(oid)
    mark('start')
    mail_stop = threading.Event()
    challenge = {}
    try:
        page_cfg = owner_auth_page_config()
        browser = shared.get('browser')
        if browser is None or not browser.is_connected():
            owner_close_shared(shared)
            from patchright.sync_api import sync_playwright

            shared['manager'] = sync_playwright().start()
            shared['browser'] = browser = shared['manager'].chromium.launch(headless=False, args=OWNER_BROWSER_ARGS)
        context = browser.new_context()
        try:
            own_host = urllib.parse.urlsplit(page_cfg.LOGIN_URL).hostname
        except Exception:
            own_host = None
        context.route('**/*', owner_make_request_filter(own_host))
        page = context.new_page()
        mark('browser_started')
        page.goto(page_cfg.LOGIN_URL, wait_until='domcontentloaded', timeout=30000)
        mark('page_loaded')
        owner_debug_shot(page, oid, 'page_loaded')

        field_deadline = time.monotonic() + 15
        field = None
        while time.monotonic() < field_deadline:
            field = owner_visible_locator(page, page_cfg.EMAIL_SELECTORS)
            if field is not None:
                break
            field_deadline = owner_extend_for_challenge(page, field_deadline, challenge, mark)
            time.sleep(0.1)
        if field is None:
            raise MailError('Browser check was not passed in time' if challenge.get('seen') else 'Visible email input was not found')
        mark('email_field_found')
        field.fill(email_addr, timeout=10000)
        mark('email_filled')

        submit_deadline = time.monotonic() + 10
        submit = None
        while time.monotonic() < submit_deadline:
            submit = owner_visible_locator(page, page_cfg.SUBMIT_SELECTORS)
            if submit is not None and submit.is_enabled():
                break
            submit_deadline = owner_extend_for_challenge(page, submit_deadline, challenge, mark)
            time.sleep(0.1)
        if submit is None or not submit.is_enabled():
            raise MailError('Browser check was not passed in time' if challenge.get('seen') else 'Visible email submit button was not ready')
        mark('submit_ready')

        order = get(oid) or {}
        options = lot_opts(order_cfg(order), order_lot(order))
        pattern = options.get('link_pattern') or DEFAULT_LINK_PATTERN
        request_started_at = datetime.datetime.now(datetime.timezone.utc)
        mail_holder = {}

        def fetch_mail():
            # Почту проверяем сразу после нажатия кнопки, параллельно с ожиданием подтверждения на странице.
            try:
                mail_holder['found'] = wait_for_mail(
                    email_addr, password, True, False, link_regex(pattern),
                    timeout=OWNER_SENT_WAIT + OWNER_CHALLENGE_WAIT + OWNER_MAIL_WAIT + 30,
                    interval=OWNER_MAIL_INTERVAL, max_age=300, imap_timeout=8,
                    after_time=request_started_at, stop=mail_stop,
                )
            except Exception as exc:
                mail_holder['err'] = exc

        mail_thread = threading.Thread(target=fetch_mail, daemon=True)
        mail_thread.start()
        submit.click(timeout=10000)
        mark('submit_clicked')

        sent_deadline = time.monotonic() + OWNER_SENT_WAIT
        sent_confirmed = False
        while time.monotonic() < sent_deadline:
            sent_step = owner_visible_locator(page, (page_cfg.SENT_STEP_SELECTOR,))
            sent_address = owner_visible_locator(
                page,
                (page_cfg.SENT_ADDRESS_SELECTOR, '[data-step="sent"] [data-address]'),
            )
            if sent_step is not None:
                try:
                    sent_text = sent_step.inner_text(timeout=1000)
                except Exception:
                    sent_text = ''
                try:
                    shown_address = sent_address.inner_text(timeout=1000).strip() if sent_address is not None else ''
                except Exception:
                    shown_address = ''
                address_matches = (
                    shown_address.casefold() == email_addr.casefold()
                    or email_addr.casefold() in sent_text.casefold()
                )
                sent_message_matches = (
                    page_cfg.EMAIL_LINK_SENT_RE.search(sent_text)
                    or re.search(
                        r'to\s+continue,\s*(?:follow|click|open|use|tap)\s+(?:on\s+)?the\s+link\s+sent\s+to',
                        sent_text,
                        re.IGNORECASE,
                    )
                )
                if sent_message_matches and address_matches:
                    sent_confirmed = True
                    break
            else:
                sent_deadline = owner_extend_for_challenge(page, sent_deadline, challenge, mark)
            time.sleep(0.1)
        if not sent_confirmed:
            raise MailError('Browser check was not passed in time' if challenge.get('seen') else 'Login page did not confirm that the email was sent')
        mark('sent_confirmed')
        owner_debug_shot(page, oid, 'sent_confirmed', email_addr)

        mail_thread.join(timeout=OWNER_MAIL_WAIT)
        if mail_thread.is_alive():
            raise MailTimeout('Timeout waiting for email')
        if 'err' in mail_holder:
            raise mail_holder['err']
        link = (mail_holder.get('found') or {}).get('link')
        if not link:
            raise MailTimeout('Timeout waiting for email')
        mark('mail_received')
        mark('link_ready')

        return link
    except Exception as e:
        mark('failed', f' ({type(e).__name__})')
        owner_debug_trace(oid, email_addr)
        owner_debug_snapshot(page, oid, email_addr)
        # On servers using xvfb there is no visible window to close manually.
        # Keep the browser only when explicitly requested for local debugging.
        keep_open = shared.get('browser') is not None and os.environ.get('SMAK_DEBUG_KEEP_BROWSER') == '1'
        raise
    finally:
        mail_stop.set()
        browser = shared.get('browser')
        if keep_open and browser is not None and browser.is_connected() and page is not None:
            while browser.is_connected():
                try:
                    page.wait_for_timeout(1000)
                except Exception:
                    break
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if own_shared:
            owner_close_shared(shared)


def owner_run_batch(oid, items, total, in_thread):
    """Обрабатывает свои почты одним браузером. Возвращает [(номер, адрес, ссылка или None, ошибка или None)]."""
    if in_thread:
        A.as_background()
    shared, out = {}, []
    try:
        for index, email_addr, password in items:
            try:
                link = owner_magic_link_for_mailbox(oid, email_addr, password, shared)
                out.append((index, email_addr, link, None))
                A.log(f'Order #{oid}: retrieved owner-only link {index}/{total}')
            except Exception as e:
                out.append((index, email_addr, None, e))
                try:
                    error_text = str(e).replace(email_addr, '[email]')[:250]
                    A.notify(
                        f'Order #{oid}: failed to retrieve link for mailbox '
                        f'{index}/{total} '
                        f'({type(e).__name__}: {error_text}).'
                    )
                except Exception:
                    pass
    finally:
        owner_close_shared(shared)
    return out


def owner_magic_link_worker(oid, mailboxes):
    A.as_background()
    order_t0 = time.perf_counter()
    try:
        links, failures = [], []
        indexed = [(i, e, p) for i, (e, p) in enumerate(mailboxes, 1)]
        workers = max(1, min(OWNER_WORKERS, len(indexed)))
        if workers <= 1:
            results = owner_run_batch(oid, indexed, len(indexed), False)
        else:
            results, holders = [], [[] for _ in range(workers)]
            def run(chunk, holder):
                holder.extend(owner_run_batch(oid, chunk, len(indexed), True))
            threads = [threading.Thread(target=run, args=(indexed[k::workers], holders[k]), daemon=True) for k in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            for h in holders:
                results.extend(h)
        for index, email_addr, link, err in sorted(results, key=lambda r: r[0]):
            if err is None:
                links.append((email_addr, link))
            else:
                failures.append((email_addr, err))
        if links:
            details = '\n'.join(f'{i}. {email_addr}: {link}' for i, (email_addr, link) in enumerate(links, 1))
            if failures:
                state = 'owner_link_partial'
                note = f'{len(links)} of {len(mailboxes)} links retrieved; {len(failures)} failed'
                details += '\nFailed: ' + ', '.join(email_addr for email_addr, _ in failures)
            else:
                state, note = 'owner_link_sent', ''
            upd(oid, state=state, owner_link_sent_at=now_iso(), note=note)
            A.notify(f'Order #{oid}: login links for you:\n{details}')
        else:
            errors = [error for _, error in failures]
            timed_out = bool(errors) and all(isinstance(error, MailTimeout) for error in errors)
            message = 'Timeout waiting for email' if timed_out else 'Could not retrieve login links'
            upd(oid, state='owner_link_timeout' if timed_out else 'owner_link_failed', note=message)
            A.notify(f'Order #{oid}: {message}.')
    finally:
        try:
            A.log(f'Order #{oid}: TIMING order_total {time.perf_counter() - order_t0:.2f}s for {len(mailboxes)} mailbox(es)')
        except Exception:
            pass
        with OWNER_ACTIVE_LOCK:
            OWNER_ACTIVE.discard(oid)


def step_owner_links(c):
    if not c['auto_send']:
        return
    with OWNER_ACTIVE_LOCK:
        if OWNER_ACTIVE:
            return
        d = db()
        todo = [o for o in d['orders'].values() if o.get('state') == 'new' and not instant_enabled(o, c)
                and lot_opts(c, order_lot(o)).get('owner_flow', True)][:c['max_per_tick']]
        for order in todo:
            oid = order['id']
            qty = order.get('qty') if isinstance(order.get('qty'), int) and order.get('qty') >= 1 else 1
            needed = qty * lot_opts(c, order_lot(order))['mails']
            if needed > MAX_TOTAL_MAILS:
                upd(oid, state='owner_link_failed', note=f'{needed} mailboxes required; limit is {MAX_TOTAL_MAILS}')
                A.notify(f'Order #{oid}: {needed} mailboxes required, exceeding the per-order limit of {MAX_TOTAL_MAILS}.')
                break
            reserved = reserve_owner_mailboxes(oid, needed)
            if reserved is None:
                break
            OWNER_ACTIVE.add(oid)
            try:
                threading.Thread(
                    target=owner_magic_link_worker,
                    args=(oid, reserved),
                    daemon=True,
                    name=f'owner-link-{oid}',
                ).start()
            except Exception as e:
                OWNER_ACTIVE.discard(oid)
                upd(oid, state='owner_link_failed', note=f'Could not start worker: {type(e).__name__}')
                A.notify(f'Order #{oid}: could not start the owner link worker.')
            break


def step_addresses(c):
    if not c['auto_send']:
        return
    d = db()
    # выдача адреса после оплаты без браузера (сценарий ChatGPT: owner_flow=False).
    # Лоты с owner_flow=True не трогаем: там заказ ведёт браузерная ветка step_owner_links.
    todo = [o for o in d['orders'].values() if o['state'] in ('new', 'no_mailbox')
            and not lot_opts(c, order_lot(o))['owner_flow']][:c['max_per_tick']]
    for o in todo:
        try:
            issue_address(o['id'])
        except Exception as e:
            A.log(f'заказ #{o["id"]}: {str(e)[:150]}', ok=False)
            if 'Свободных ящиков нет' in str(e):
                break                              # дальше смысла нет: ящиков нет у всех


def order_too_old(o, c, nowt):
    """Заказ старше max_age_hours (по paid_at/found_at) — не обрабатывать: не спамить «просрочено» старым покупателям."""
    for key in ('paid_at', 'found_at'):
        v = o.get(key)
        if not v:
            continue
        try:
            return (nowt - datetime.datetime.fromisoformat(v)).total_seconds() > c['max_age_hours'] * 3600
        except (ValueError, TypeError):
            continue
    return False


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
    instant_any = any(instant_enabled(o, c) for o in db()['orders'].values())
    if not c['auto_link'] and not instant_any:
        return
    d = db()
    nowt = datetime.datetime.now()
    for o in list(d['orders'].values()):
        if o['state'] not in ('addr_sent', 'link_sent', 'expired', 'link_lost', 'link_limit'):
            continue
        if order_too_old(o, c, nowt):
            continue                                      # заказ старше max_age_hours: не пишем покупателю «просрочено»
        if not c['auto_link'] and not instant_enabled(o, c):
            continue
        last = o.get('ready_checked_at')
        if last and (nowt - datetime.datetime.fromisoformat(last)).total_seconds() < ready_interval(o, c, nowt):
            continue
        upd(o['id'], ready_checked_at=now_iso())
        try:
            if check_ready(o['id']):
                if instant_enabled(get(o['id']), c):
                    instant_command(o['id'], c)
                else:
                    queue_link(o['id'], c)
        except Exception as e:
            A.log(f'заказ #{o["id"]}: чат не прочитан ({str(e)[:120]})', ok=False)
            if 'блокир' in str(e).lower() or 'капч' in str(e).lower():
                return                              # сессия остановлена: остальных не трогаем


def queue_link(oid, c, manual=False):
    o = get(oid)
    updates = {'links_requested': int(o.get('links_requested', 0)) + 1,
               'done': [], 'ready_checked_at': now_iso(), 'note': ''}
    if manual:
        updates.update(_new_baseline(oid))
    if not claim(oid, ('addr_sent', 'link_sent', 'expired', 'link_lost', 'link_limit'), 'link_queue', **updates):
        raise_user('Ссылку по этому заказу можно запросить после отправки адреса, если другой запрос сейчас не выполняется.')


# ---------------------------------------------------------------- ссылка
def imap_budget_ok(c, boxes=1):
    """На ожидание письма уходит одно подключение (+ запас на переподключение); лимит SmakMail считается по новым подключениям."""
    t = time.monotonic()
    IMAP_LOG[:] = [x for x in IMAP_LOG if t - x < IMAP_WINDOW]
    need = 2 * max(1, boxes)
    return len(IMAP_LOG) + need <= IMAP_BUDGET, need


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


# 1.8: награда за отзыв — бонусная почта покупателю, оставившему отзыв по заказу из списка плагина
def step_review_rewards(c):
    try:
        if not c['review_reward_on']:
            return
        if not throttle('review_feed', max(30, int(c['review_poll_sec']))):
            return
        if not hasattr(A, 'my_reviews'):
            warn_once('review_api', 'награда за отзыв: в app.py нет api.my_reviews — обновите app.py')
            return
        try:
            reviews = acc(lambda: A.my_reviews())
        except Exception:
            warn_once('review_feed_err', 'награда за отзыв: не удалось прочитать ленту отзывов')
            return
        d = db()
        miss = 0
        rewarded = list(_read('rewarded_orders.json', []))     # глобальный дедуп наград: переживает удаление/слёт записи заказа
        rewarded_set = set(rewarded)
        done = set()                                  # заказы, обработанные в этом проходе (лента могла повторить заказ)
        for r in reviews or []:
            oid = str(r.get('order') or '').strip().upper()
            if not oid or oid in done or oid in rewarded_set:
                continue
            o = d['orders'].get(oid)
            if o is None:
                miss += 1                               # отзыв по заказу вне списка плагина: считаем, не спамим
                continue
            if o.get('reward_at'):
                continue                                  # награда уже выдана
            if not o.get('buyer'):
                continue                                  # нет ID покупателя — некому писать
            need = int(c['review_reward_stars'])
            if need > 0 and int(r.get('rating') or 0) < need:
                continue                                  # оценка ниже порога (награда за оценку N и выше)
            n = max(1, min(5, int(c['review_reward_count'])))
            pname = str(c['review_reward_pool'])
            if pname not in c['pools']:
                pname = rule_for(c, order_lot(o))[0]      # пул награды: заданный или как у лота заказа
            P = pool(pname)
            keys = [f'REVIEW-{oid}-{i + 1}' for i in range(n)]
            taken = [P.take_free(k) for k in keys]
            if any(t is None for t in taken):
                for k, t in zip(keys, taken):             # всё или ничего: взятое возвращаем, повтор в следующем проходе
                    if t is not None:
                        P.release(k)
                warn_once('reward_pool_' + pname, 'награда за отзыв: в пуле «' + pname + '» свободных почт не хватает для награды за отзыв', hours=3)
                continue
            text = render(c['review_reward_text'], order=oid, email=mail_block(taken))
            try:
                acc(lambda: A.chat_send(A.buyer_node(o['buyer']), text))
            except Exception as e:
                for k in keys:
                    P.release(k)
                warn_once('reward_send_err', 'награда за отзыв: не удалось отправить сообщение покупателю')
                A.log(f'заказ #{oid}: награда за отзыв не отправлена ({type(e).__name__})', ok=False)
                continue
            upd(oid, reward_at=now_iso(), reward_emails=list(taken), reward_pool=pname, reward_count=len(taken))
            done.add(oid)
            rewarded_set.add(oid)
            rewarded.append(oid)
            _write('rewarded_orders.json', rewarded[-1000:])    # держим последние 1000 наградных заказов
            A.log(f'заказ #{oid}: награда за отзыв отправлена ({len(taken)} почт)')
        if miss > 0:
            A.log(f'награда за отзыв: отзывов по заказам вне списка плагина: {miss} (награды не выдавались)')
    except Exception as e:
        A.log(f'награда за отзыв: ошибка {type(e).__name__}', ok=False)


# 1.9: просьба об отзыве — одно сообщение покупателю после подтверждения его заказа, не более 1 раза на клиента
def step_review_asks(c):
    try:
        if not c['review_ask_on']:
            return
        d = db()
        asked = list(d.get('asked_buyers') or [])
        asked_set = set(asked)
        sent, changed = 0, False
        for oid in sorted(d['orders']):
            o = d['orders'][oid]
            if o.get('ask_at'):
                continue                                  # просьба уже отправлена по этому заказу
            if not o.get('confirmed_at'):
                continue                                  # заказ ещё не подтверждён
            buyer = str(o.get('buyer') or '')
            if not buyer:
                continue
            if buyer in asked_set:
                o['ask_at'] = now_iso()                   # клиенту уже просили отзыв по другому заказу — помечаем без отправки
                o['updated'] = now_iso()
                changed = True
                continue
            if float(o.get('ask_retry_at') or 0) > time.time():
                continue                                  # после ошибки отправки ждём 10 минут (rate-limit FunPay)
            text = render(c['review_ask_text'], order=oid)
            try:
                acc(lambda: A.chat_send(A.buyer_node(buyer), text))
            except Exception as e:
                o['ask_retry_at'] = time.time() + 600     # повтор через 10 минут
                o['updated'] = now_iso()
                changed = True
                warn_once('ask_send_err', 'просьба об отзыве: не удалось отправить сообщение покупателю')
                A.log(f'заказ #{oid}: просьба об отзыве не отправлена ({type(e).__name__})', ok=False)
                continue
            o['ask_at'] = now_iso()
            o['updated'] = now_iso()
            asked_set.add(buyer)
            asked.append(buyer)
            sent += 1
            changed = True
            A.log(f'заказ #{oid}: просьба об отзыве отправлена покупателю (не более 1 раза)')
        if changed:
            d['asked_buyers'] = asked[-500:]              # храним последних 500 покупателей
            save_db(d)
        if sent:
            A.notify(f'просьба об отзыве: отправлено {sent}')
    except Exception as e:
        A.log(f'просьба об отзыве: ошибка {type(e).__name__}', ok=False)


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
    if link:
        try:
            if mark_box_link_sent(email_addr, order_pool(o)):
                A.log(f'заказ #{oid}: ящик {email_addr} помечен использованным и оставлен закреплённым за заказом')
        except Exception as e:
            A.log(f'заказ #{oid}: magic link отправлен, но статус ящика {email_addr} не обновлён ({type(e).__name__})', ok=False)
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
        step_welcome(c)
        step_instant(c)
        step_addresses(c)
        step_owner_links(c)
        step_ready(c)
        step_links(c)
        step_review_rewards(c)
        step_review_asks(c)
        if time.monotonic() - HOUSE['t'] >= 60:                # проверка остатка почт: раз в минуту, не на каждом быстром тике
            HOUSE['t'] = time.monotonic()
            step_pool_low(c)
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
    ('auto_link', 'Сам отправлять ссылку/код, когда покупатель написал команду', 'bool', 'Каждая новая команда запускает отдельный запрос свежего письма; число запросов не ограничено. Выключено: ссылку берёте кнопкой в таблице заказов.', None, None),
    ('ready_cmd', 'Команда, по которой присылать ссылку', 'text', 'По умолчанию !ссылка. Можно несколько через запятую (например: !ссылка, !link). Каждая новая команда покупателя начинает новый запрос; сообщение должно начинаться с команды, регистр не важен.', None, None),
    ('max_age_hours', 'Брать заказы не старше, часов', 'int', '', 1, 168),
    ('link_timeout', 'Ждать письмо, секунд', 'int', 'Сколько плагин ждёт письмо после команды покупателя. Не пришло: покупателю уйдёт текст «письмо не пришло».', 60, 900),
    ('link_max_age', 'Письмо действует, секунд', 'int', 'Возраст считается по дате самого письма. Старше: письмо не берётся, покупателю уйдёт текст «просрочено». У платформы письмо действует 15 минут, это 900.', 60, 3600),
    ('mail_poll_sec', 'Проверять ящик каждые, секунд (от 2)', 'int', 'Подключение к ящику открывается один раз на всё ожидание, поэтому проверять можно часто: письмо уйдёт покупателю через несколько секунд после прихода.', 2, 60),
    ('link_parallel', 'Сколько писем ждать одновременно', 'int', 'Раньше письма ждали по одному: если у первого покупателя письмо не приходило, остальные ждали до 5 минут.', 1, 10),
    ('orders_poll_sec', 'Как часто проверять новые заказы, секунд (от 5)', 'int', 'Плагин сам читает страницу «Мои заказы». Чаще проверка, быстрее адрес после оплаты; слишком часто нагружает аккаунт.', 15, 600),
    ('link_pattern', 'Какую ссылку искать (стандартно): часть адреса или регулярное выражение', 'text', 'Например: magic-link. Для отдельного лота ссылку можно задать в блоке «Что искать в письме» ниже. По умолчанию ищет «magic-link» в адресе: сверьте с реальным письмом платформы.', None, None),
    ('max_per_tick', 'Адресов за одну проверку', 'int', '', 1, 20),
    ('ready_poll_sec', 'Как часто смотреть чат заказа, секунд', 'int', 'Как быстро плагин заметит команду покупателя. Так часто чат смотрится первые 15 минут после адреса, потом реже (30 с, через 2 часа 120 с), чтобы не нагружать аккаунт.', 3, 600),
    ('pool_low', 'Предупреждать, когда почт осталось не больше', 'int', '', 0, 1000),
    ('address_text', 'Текст с почтой и инструкцией ({order}, {email}, {item}, {cmd})', 'longtext', '', None, None),
    ('link_text', 'Текст со ссылкой ({order}, {link}, {email})', 'longtext', '{email} это почта, из письма которой взята ссылка: нужна, когда в заказе несколько почт.', None, None),
    ('code_text', 'Текст с кодом ({order}, {code}, {email})', 'longtext', 'Уходит вместе с текстом со ссылкой, если для лота включена отправка кода.', None, None),
    ('nolink_text', 'Текст «письмо не пришло» ({order}, {cmd}, {email})', 'longtext', '', None, None),
    ('expired_text', 'Текст «письмо просрочено» ({order}, {cmd}, {email})', 'longtext', 'Уходит, если письмо было, но старше времени действия, а свежего нет.', None, None),
    ('multi_text', 'Добавка к адресам, когда почт в заказе несколько ({order}, {count}, {cmd})', 'longtext', '', None, None),
    ('worker_url', 'Адрес сервиса мгновенной отправки на VPS', 'text', 'Например: http://185.214.74.60:8765. Пусто = мгновенная отправка выключена.', None, None),
    ('instant_text', 'Текст мгновенной выдачи ({order}, {link}, {email}, {cmd})', 'longtext', 'Уходит сразу после оплаты, если у лота включена мгновенная отправка. При нескольких почтах в заказе вместо него уходит одно общее сообщение «Почта 1… Почта 2…».', None, None),
    ('welcome_link_text', 'Инструкция после оплаты — лоты со ссылкой ({order}, {cmd})', 'longtext', 'Уходит покупателю один раз сразу после оплаты: что делать с ссылкой. Плейсхолдеры: {order}, {cmd}.', None, None),
    ('welcome_code_text', 'Инструкция после оплаты — лоты с кодом ({order}, {cmd})', 'longtext', 'Уходит покупателю один раз сразу после оплаты: как ввести почту и получить код. Плейсхолдеры: {order}, {cmd}.', None, None),
    ('review_reward_on', 'Давать бонусную почту за отзыв', 'bool', 'Покупатель оставил отзыв по заказу из списка плагина — плагин сам пришлёт ему в чат заказа дополнительную почту (в том же формате, что и обычная выдача). Нужен api.my_reviews в app.py.', None, None),
    ('review_reward_stars', 'Порог оценки: награждать за оценку N и выше', 'int', 'Награда выдаётся, если оценка покупателя не ниже указанного порога (например, 4 = за 4 и 5 звёзд, 5 = только за 5). 0 = награждать за любой отзыв.', 0, 5),
    ('review_ask_on', 'Просить отзыв после подтверждения заказа', 'bool', '1.9: когда покупатель подтвердил заказ, плагин один раз пришлёт ему в чат заказа просьбу об отзыве. Не более одного раза на покупателя.', None, None),
    ('review_ask_text', 'Текст просьбы об отзыве ({order})', 'longtext', '', None, None),
    ('review_reward_count', 'Бонусных почт за один отзыв', 'int', '', 1, 5),
    ('review_reward_pool', 'Пул бонусных почт', 'text', 'Пусто = тот же пул, что назначен лоту заказа. Укажите имя пула из списка ниже, если награду нужно брать из другого пула.', None, None),
    ('review_reward_text', 'Текст награды за отзыв ({order}, {email})', 'longtext', '{email} — бонусные почты в том же формате, что и обычная выдача (одна строкой, несколько — списком).', None, None),
    ('review_poll_sec', 'Как часто проверять отзывы, секунд', 'int', 'Один запрос страницы профиля с отзывами за проход.', 60, 3600),
]


# 1.7: настройки панели разбиты на смысловые группы (вместо одной плоской формы из 22 полей).
SETTINGS_GROUPS = [
    ('Выбор лотов и автоотправка', 'Какие лоты обслуживать и какие автоотправки включать.',
     ['lots', 'auto_send', 'auto_link', 'ready_cmd', 'orders_poll_sec', 'ready_poll_sec', 'max_per_tick', 'max_age_hours']),
    ('Письма и сервис ссылок', 'Подключение к ящикам SmakMail, сколько ждать письмо и как искать ссылку.',
     ['worker_url', 'pool_low', 'link_timeout', 'link_max_age', 'mail_poll_sec', 'link_parallel', 'link_pattern']),
    ('Тексты для покупателя', 'Что уходит покупателю в чат заказа. Плейсхолдеры {order}, {email}, {cmd}, {link}, {code} подставляются автоматически.',
     ['address_text', 'link_text', 'code_text', 'nolink_text', 'expired_text', 'multi_text', 'instant_text', 'welcome_link_text', 'welcome_code_text']),
    ('Награды за отзывы', 'Бонусная почта покупателю за отзыв по заказу из списка плагина: оценка, количество, пул и период проверки.',
     ['review_reward_on', 'review_reward_stars', 'review_reward_count', 'review_reward_pool', 'review_reward_text', 'review_poll_sec', 'review_ask_on', 'review_ask_text']),
]


def settings_blocks(c):
    """Группированные блоки настроек вместо одной плоской формы: каждая группа — отдельный блок со своим заголовком и кнопкой «Сохранить».
    a_save_settings merge-ит только переданные ключи, поэтому частичное сохранение безопасно."""
    by_key = {k: (k, lb, tp, hp, mn, mx) for k, lb, tp, hp, mn, mx in FIELDS}
    out = []
    for title, help_, keys in SETTINGS_GROUPS:
        fields = []
        for k in keys:
            k, lb, tp, hp, mn, mx = by_key[k]
            fields.append(dict({'key': k, 'label': lb, 'type': tp, 'help': hp, 'min': mn, 'max': mx, 'value': c[k]},
                               **({'options': lot_options(c)} if tp == 'multi' else {})))
        out.append({'group': 'general', 'title': title, 'help': help_,
                    'action': 'save_settings', 'data': {}, 'fields': fields, 'buttons': []})
    return out


MB_HELP = ('По ящику на строку. Пароли на экран не выводятся. После первой отправки magic link ящик помечается использованным и не выдаётся другим заказам, '
           'но остаётся закреплён за исходным заказом, чтобы повторная команда !ссылка могла получить новое письмо. Наличие письма само по себе ящик не удаляет. '
           'Что можно: УДАЛИТЬ ящик (сотрите строку), ДОБАВИТЬ (новая строка адрес:пароль), '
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
    if c['worker_url'] and not worker_key():
        warns.append('Адрес сервиса мгновенной отправки задан, но ключ не задан: мгновенная отправка выключена. Сохраните ключ в форме выше.')
    if not c['worker_url']:
        warns.append('Адрес сервиса мгновенной отправки не задан: работает прежняя схема (адрес -> команда -> письмо).')
    if c['review_reward_on'] and not hasattr(A, 'my_reviews'):
        warns.append('Награда за отзыв включена, но у app.py нет api.my_reviews: награды не выдаются. Обновите app.py.')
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
             ['Награда за отзыв', ('выключена' if not c['review_reward_on'] else
                                   f"включена: {'любая оценка' if not c['review_reward_stars'] else 'оценка ' + str(c['review_reward_stars']) + '★ и выше'}, "
                                   f"{c['review_reward_count']} почт за отзыв, проверка каждые {c['review_poll_sec']} с, "
                                   f"выдано наград: {sum(1 for o in orders if o.get('reward_at'))}")],
             ['Просьба об отзыве', ('выключена' if not c['review_ask_on'] else
                                     f"включена: после подтверждения заказа, не более 1 раза на клиента, отправлено: {sum(1 for o in orders if o.get('ask_at'))}")],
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
        if st in ('addr_sent', 'link_sent', 'expired', 'link_lost', 'link_limit'):
            b.append({'label': 'Взять новую ссылку/код', 'action': 'give_link', 'data': {'id': o['id']},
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
                                    what_text(lo), ('своя: ' if lo['own_link'] else 'общая: ') + lo['link_pattern'][:40] if lo['send_link'] else '—'],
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
                {'key': 'instant_link', 'label': 'Отправлять ссылку сразу, без команды покупателя', 'type': 'bool',
                 'help': 'После оплаты плагин сразу берёт почту из whitelist, получает ссылку на VPS и отправляет её покупателю. Команда !ссылка остаётся (не чаще раза в минуту).',
                 'min': None, 'max': None, 'value': lo['instant_link']},
                {'key': 'send_code', 'label': 'Искать и отправлять код', 'type': 'bool',
                 'help': 'Код берётся из письма. Включена и ссылка, и код: уйдут вместе (если кода в письме нет, уйдёт одна ссылка). Включён только код: ссылка не отправляется.',
                 'min': None, 'max': None, 'value': lo['send_code']},
                {'key': 'owner_flow', 'label': 'Регистрировать аккаунт в браузере (owner flow)', 'type': 'bool',
                 'help': 'Включено: плагин сам открывает браузер, вводит почту на сайте платформы и ловит ссылку/код из письма. Выключено (сценарий ChatGPT): покупатель сам вводит выданную почту на сайте, а по его команде плагин присылает код из письма — браузер не открывается.',
                 'min': None, 'max': None, 'value': lo['owner_flow']},
                {'key': 'link_pattern', 'label': 'Какую ссылку искать в этом лоте (пусто: как в профиле / стандартная)', 'type': 'text',
                 'help': 'Достаточно части адреса, например: magic-link или site.com/login. Можно и регулярное выражение.',
                 'min': None, 'max': None, 'value': str(r.get('link_pattern') or '')},
                {'key': 'code_pattern', 'label': 'Как искать код (пусто: автоматически)', 'type': 'text',
                 'help': 'Регулярное выражение, код берётся из первой группы, например: код[^\\d]*(\\d{6}). Пусто: код ищется рядом со словами «код», «code», «verification».',
                 'min': None, 'max': None, 'value': str(r.get('code_pattern') or '')}],
            'buttons': []})
    forms = [
        {'title': 'Токен SmakMail API', 'help': 'Нужны права mail.read. Токен сохраняется в файл на сервере и обратно на экран не выводится. Если токен попадал в переписку, перевыпустите его.',
         'group': 'connect', 'action': 'set_token', 'kind': 'secret', 'label': 'Токен', 'button': 'Сохранить токен'},
        {'title': 'Ключ сервиса мгновенной отправки (VPS)', 'help': 'Значение SMAK_WORKER_API_KEY из настроек сервиса link-worker на VPS. Сохраняется в файл и обратно на экран не выводится.',
         'group': 'connect', 'action': 'set_worker_key', 'kind': 'secret', 'label': 'Ключ', 'button': 'Сохранить ключ'},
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
        if n != 'main':
            buttons.append({'label': f'Удалить пул «{n}»', 'action': 'delete_pool', 'data': {'pool': n},
                            'confirm': f'Удалить пул «{n}»? Удалится только если он никому не назначен и список ящиков в нём пуст.'})
    return {
        'warnings': warns,
        'status': stat,
        'settings_open': not token(),
        'blocks': settings_blocks(c) + blocks,
        'forms': forms,
        'buttons': buttons,
        'tables': [
            {'title': 'Правила по лотам: пул почт и профиль текстов (выбор применяется сразу)',
             'columns': ['Лот', 'Пул почт', 'Профиль текстов', 'Что присылать', 'Какая ссылка'], 'rows': rule_rows},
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


def worker_key():
    try:
        with open(_path('link_worker_key.txt'), encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return ''


def a_set_worker_key(b):
    t = str(b.get('value', '')).strip()
    if not SECRET_RE.fullmatch(t):
        raise_user('Ключ выглядит неверно (пробелы или слишком короткий).')
    secret_file('link_worker_key.txt', t)
    A.log('ключ сервиса мгновенной отправки сохранён')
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


ACTIVE_STATES = ('sending_addr', 'addr_sent', 'link_queue', 'link_working', 'link_sending', 'link_send_failed',
                 'link_sent', 'link_lost', 'link_limit', 'expired', 'unclear')


def busy_boxes():
    """Ящики заказов, где покупатель ещё может повторить запрос ссылки."""
    return {
        e.lower()
        for o in db()['orders'].values()
        if o['state'] in ACTIVE_STATES
        for e in order_emails(o)
    }


def mark_box_link_sent(email_addr, name='main'):
    """Снимает ящик с выдачи новым заказам, сохраняя пароль для повторных ссылок текущего заказа."""
    P = pool(name)
    if not isinstance(P, Pool):                    # в fake_funpay используется отдельный пул в памяти
        return False
    addr = str(email_addr).strip().lower()
    with P._lock:
        state = P._load_state()
        entry = state['mailboxes'].get(addr)
        if not entry:
            return False
        entry.update(status='used', ts=now_iso())
        P._save_state(state)
    return True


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
        if not n:
            return 0
        write_boxes(keep, name)
        def forget(st):
            for a in addrs:
                st['mailboxes'].pop(a, None)
            st['orders'] = {oid: a for oid, a in st['orders'].items() if a not in addrs}
        pool_edit(forget, name)
        return n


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
    A.log(f'пул «{name}»: добавлено {len(added)}, изменён пароль у {len(changed)}, удалено {len(removed)}, '
          f'неверных строк {bad}, повторов {dup}, уже в другом пуле {len(cross)}')
    parts = [f'добавлено {len(added)}', f'пароль изменён у {len(changed)}', f'удалено {len(removed)}']
    if kept_busy:
        parts.append(f'не удалены (выданы заказам): {len(kept_busy)}')
    if bad:
        parts.append(f'неверных строк пропущено: {bad} (новый ящик пишется адрес:пароль)')
    if dup:
        parts.append(f'повторов пропущено: {dup}')
    if cross:
        parts.append(f'пропущено, потому что ящик уже в другом пуле: {len(cross)} (в двух пулах ящик быть не может)')
    return {'note': f'Пул «{name}», список сохранён: ' + ', '.join(parts) + '.'}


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
    for k in ('send_link', 'send_code', 'owner_flow'):
        if not isinstance(b.get(k), bool):
            raise_user('Галочки «ссылка», «код» и «браузер (owner flow)»: нужно да/нет.')
    if not (b['send_link'] or b['send_code']):
        raise_user('Включите хотя бы одно: ссылку или код.')
    instant_link = bool(b.get('instant_link', False))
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
    r['send_link'], r['send_code'], r['mails'] = b['send_link'], b['send_code'], int(mails)
    r['owner_flow'] = bool(b.get('owner_flow', True))
    if instant_link:
        r['instant_link'] = True
    else:
        r.pop('instant_link', None)
    for k, v in (('link_pattern', link_p), ('code_pattern', code_p)):
        if v:
            r[k] = v
        else:
            r.pop(k, None)
    save_cfg(c, lot_rules=rules)
    A.log(f'лот «{lot[:50]}»: присылать ' + what_text(lot_opts(cfg(), lot)) + f', почт на заказ: {int(mails)}' + (', своя ссылка' if link_p else '') + ('' if b.get('owner_flow', True) else ', без браузерной регистрации'))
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
    api.action('set_worker_key', a_set_worker_key)
    api.action('save_mailboxes', a_save_mailboxes)
    api.action('refresh_lots', a_refresh_lots)
    api.action('give_address', a_give_address)
    api.action('give_link', a_give_link)
    api.action('save_lot_opts', a_save_lot_opts)
    api.action('add_pool', a_add_pool)
    api.action('delete_pool', a_delete_pool)
    api.action('add_profile', a_add_profile)
    api.action('save_profile', a_save_profile)
    api.action('delete_profile', a_delete_profile)
    api.action('set_lot_rule', a_set_lot_rule)
