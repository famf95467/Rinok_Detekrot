# -*- coding: utf-8 -*-
"""Плагин «Ценовой эксперимент» (price_lab).
Меняет цену выбранных лотов по расписанию (цикл цен), записывает каждый заказ вместе с ценой на момент покупки
и показывает статистику: по каждому уровню цены — сколько заказов (спрос) и суммарная выручка.
Нужны api.my_lots (с node) и api.set_price в app.py."""
import datetime
import os
import re
import threading
import time

PLUGIN = {'id': 'price_lab', 'name': 'Ценовой эксперимент', 'tab': 'Цены', 'version': '1.0',
          'description': 'Меняет цену лотов по циклу и показывает, при какой цене больше спрос и больше выручка.'}

DEFAULTS = {
    'lot_ids': [],        # id лотов в эксперименте (список строк)
    'prices': '',         # цикл цен через запятую: 100,150,200
    'change_hours': 24,   # менять цену раз в N часов
}
PRICE_RE = re.compile(r'\d+(?:\.\d+)?')          # запятая — всегда разделитель списка цен, не десятичная точка


def _read(name, default):
    path = os.path.join(A.data_dir, name) if A else ''
    try:
        import json
        with open(path, encoding='utf-8') as fh:
            d = json.load(fh)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(name, obj):
    import json
    path = os.path.join(A.data_dir, name)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def now_iso():
    return datetime.datetime.now().isoformat(timespec='seconds')


def cfg():
    c = dict(DEFAULTS)
    raw = A.settings() if A else {}
    for k, v in DEFAULTS.items():
        if k in raw and type(raw[k]) is type(v):
            c[k] = raw[k]
    c['change_hours'] = max(1, min(720, int(c['change_hours'])))
    return c


def save_cfg(c, **changes):
    data = {k: c[k] for k in DEFAULTS}
    data.update(changes)
    A.save_settings(data)


def parse_prices(text):
    """Цены из строки «100,150,200» -> [100.0, 150.0, 200.0], без дублей, порядок сохранён."""
    out, seen = [], set()
    for m in PRICE_RE.finditer(str(text or '')):
        v = float(m.group(0).replace(',', '.'))
        if v > 0 and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def state():
    d = _read('state.json', {})
    d.setdefault('cur', {})
    d.setdefault('orders', {})
    d.setdefault('changes', [])
    return d


def save_state(d):
    if len(d['orders']) > 5000:                       # храним последние 5000 заказов
        keep = sorted(d['orders'].items(), key=lambda kv: kv[1].get('ts', ''))[-5000:]
        d['orders'] = dict(keep)
    if len(d['changes']) > 2000:
        d['changes'] = d['changes'][-2000:]
    _write('state.json', d)


def lots_cache():
    rows = _read('lots_cache.json', [])
    return rows if isinstance(rows, list) else []


def parse_price(s):
    m = PRICE_RE.search(re.sub(r'[\s\u00a0]', '', str(s or '')))
    return float(m.group(0)) if m else 0.0


def raise_user(msg):
    raise A.UserError(msg)


# ---------------------------------------------------------------- сбор заказов
def on_orders(rows, now=None):
    """Каждый новый заказ по экспериментируемым лотам записывается вместе с ценой на момент покупки."""
    try:
        c = cfg()
        want = {str(x).strip() for x in c['lot_ids'] if str(x).strip()}
        if not want:
            return
        d = state()
        titles = {str(x.get('title', '')).strip().lower(): str(x.get('id')) for x in lots_cache()}
        changed = False
        for r in rows or []:
            oid = str(r.get('id') or '').strip()
            if not oid or oid in d['orders'] or r.get('status') not in ('paid', 'closed', 'confirmed'):
                continue
            lot = titles.get(str(r.get('title') or '').strip().lower(), '')
            if want and lot not in want:
                continue                                # заказ по лоту вне эксперимента: не считаем
            d['orders'][oid] = {'ts': (r.get('ts') or datetime.datetime.now()).isoformat(timespec='minutes')
                                if hasattr(r.get('ts'), 'isoformat') else str(r.get('ts') or now_iso()),
                                'lot': lot or str(r.get('title') or '?')[:60], 'price': parse_price(r.get('price'))}
            changed = True
        if changed:
            save_state(d)
    except Exception:
        pass


def refresh_nodes(c):
    """Синхронизирует кэш лотов (id -> node, title, цена) раз в час; нужен для смены цены."""
    if _node_throttle():
        return
    try:
        rows = A.account(lambda: A.my_lots())
        keep = [{'id': str(r.get('id', '')), 'node': str(r.get('node', '')), 'title': str(r.get('title', ''))[:200],
                 'price': str(r.get('price', ''))[:20]} for r in rows if r.get('id')]
        _write('lots_cache.json', keep)
    except Exception:
        pass


NODE_T = {'t': 0.0}


def _node_throttle():
    t = time.monotonic()
    if t - NODE_T['t'] < 3600:
        return True
    NODE_T['t'] = t
    return False


def node_for(lot_id):
    for x in lots_cache():
        if str(x.get('id')) == str(lot_id):
            return str(x.get('node') or '')
    return ''


# ---------------------------------------------------------------- смена цены
def apply_next(lot_id, c, force=False):
    """Ставит следующую цену цикла у лота. Возвращает (ок, сообщение)."""
    prices = parse_prices(c['prices'])
    if not prices:
        return False, 'цикл цен пуст'
    node = node_for(lot_id)
    if not node:
        return False, 'нет номера категории лота (нажмите «Обновить список лотов»)'
    d = state()
    cur = d['cur'].get(str(lot_id)) or {'idx': -1}
    idx = (int(cur.get('idx', -1)) + 1) % len(prices)
    price = prices[idx]
    try:
        A.account(lambda: A.set_price(node, str(lot_id), price))
    except Exception as e:
        return False, f'{type(e).__name__}: {str(e)[:120]}'
    cur = {'idx': idx, 'price': price, 'changed_at': now_iso()}
    d['cur'][str(lot_id)] = cur
    d['changes'].append({'ts': now_iso(), 'lot': str(lot_id), 'price': price})
    save_state(d)
    A.log(f'лот {lot_id}: цена поставлена {price:g}')
    return True, f'{price:g}'


def step_prices(c):
    """Тик: для каждого лота из списка, если прошло change_hours — следующая цена цикла."""
    if not c['lot_ids']:
        return
    refresh_nodes(c)
    if not hasattr(A, 'set_price'):
        return
    prices = parse_prices(c['prices'])
    if not prices:
        return
    now = datetime.datetime.now()
    d = state()
    for lot in [str(x).strip() for x in c['lot_ids'] if str(x).strip()]:
        cur = d['cur'].get(lot)
        if cur is None:                              # первый тик: запоминаем текущую цену, НЕ меняем
            d['cur'][lot] = {'idx': -1, 'price': None, 'changed_at': now.isoformat(timespec='seconds')}
            save_state(d)
            continue
        try:
            changed = datetime.datetime.fromisoformat(str(cur.get('changed_at') or ''))
        except ValueError:
            changed = now
        if (now - changed).total_seconds() >= c['change_hours'] * 3600:
            ok, msg = apply_next(lot, c, force=True)
            if not ok:
                cur['changed_at'] = now.isoformat(timespec='seconds')   # не долбим сайт каждый тик при ошибке
                save_state(d)
                A.log(f'лот {lot}: цену не поставлена ({msg})', ok=False)


def tick():
    try:
        step_prices(cfg())
    except Exception:
        pass


# ---------------------------------------------------------------- статистика
def stats_rows(c):
    """По каждому лоту и уровню цены: сколько заказов (спрос) и суммарная выручка.
    Перечисляет ВСЕ цены цикла (спрос 0 тоже виден) + цены, встреченные в заказах. Отметки максимума."""
    d = state()
    cycle = parse_prices(c['prices'])
    per_lot = {}
    for o in d['orders'].values():
        lot, p = str(o.get('lot')), float(o.get('price') or 0)
        agg = per_lot.setdefault(lot, {})
        cell = agg.setdefault(p, {'n': 0, 'rev': 0.0})
        cell['n'] += 1
        cell['rev'] += p
    titles = {str(x.get('id')): str(x.get('title', ''))[:60] for x in lots_cache()}
    lots = sorted({str(x).strip() for x in c['lot_ids'] if str(x).strip()} | set(per_lot))
    tables = []
    for lot in lots:
        cells = per_lot.get(lot, {})
        prices = sorted(set(cycle) | set(cells))       # все цены цикла + цены из заказов (если цикл сменили)
        if not prices:
            continue
        max_n = max((c2['n'] for c2 in cells.values()), default=0)
        max_rev = max((c2['rev'] for c2 in cells.values()), default=0.0)
        rows = []
        for p in prices:
            c2 = cells.get(p) or {'n': 0, 'rev': 0.0}
            marks = []
            if c2['n'] == max_n and max_n > 0:
                marks.append('макс. спрос')
            if c2['rev'] == max_rev and max_rev > 0:
                marks.append('макс. выручка')
            rows.append({'cells': [f'{p:g} ₽', c2['n'], f"{c2['rev']:g}", ', '.join(marks)], 'buttons': []})
        tables.append({'title': f'Лот {lot}' + (f': {titles[lot]}' if titles.get(lot) else ''),
                       'columns': ['Цена', 'Заказов (спрос)', 'Суммарная выручка, ₽', 'Где больше'], 'rows': rows})
    return tables


# ---------------------------------------------------------------- действия и панель
def a_save_settings(b):
    c = cfg()
    if 'lot_ids' in b:
        v = b['lot_ids']
        if not isinstance(v, list) or len(v) > 100 or not all(isinstance(x, str) and re.fullmatch(r'\d{1,15}', x.strip()) for x in v):
            raise_user('«Лоты»: нужен список ID лотов (только цифры).')
        c['lot_ids'] = [x.strip() for x in v]
    if 'prices' in b:
        prices = parse_prices(b['prices'])
        if len(str(b['prices'])) > 300:
            raise_user('«Цены»: слишком длинная строка.')
        c['prices'] = ','.join(f'{p:g}' for p in prices)
    if 'change_hours' in b:
        v = b['change_hours']
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= 720:
            raise_user('«Менять цену раз в часов»: число от 1 до 720.')
        c['change_hours'] = int(v)
    save_cfg(c)
    A.log('настройки сохранены')
    return {'ok': True}


def a_refresh_lots(b):
    if not hasattr(A, 'my_lots'):
        raise_user('Эта версия app.py не умеет читать лоты (нет api.my_lots). Обновите app.py.')
    NODE_T['t'] = 0.0
    refresh_nodes(cfg())
    keep = lots_cache()
    A.log(f'список лотов обновлён: {len(keep)}')
    return {'note': f'Лотов на аккаунте: {len(keep)}. Откройте настройки и отметьте лоты для эксперимента.'}


def a_apply_now(b):
    """Немедленно поставить следующую цену цикла у всех отмеченных лотов (ручной запуск эксперимента)."""
    c = cfg()
    if not hasattr(A, 'set_price'):
        raise_user('Эта версия app.py не умеет менять цену (нет api.set_price). Обновите app.py.')
    if not c['lot_ids']:
        raise_user('Не отмечен ни один лот.')
    res = []
    for lot in [str(x).strip() for x in c['lot_ids'] if str(x).strip()]:
        ok, msg = apply_next(lot, c, force=True)
        res.append(f'лот {lot}: {"цена " + msg if ok else "ошибка: " + msg}')
        time.sleep(6)                                  # пауза между лотами: не долбим FunPay серией POST
    return {'note': '; '.join(res)}


def a_reset_stats(b):
    d = state()
    d['orders'], d['changes'], d['cur'] = {}, [], {}
    save_state(d)
    A.log('статистика сброшена пользователем')
    return {'note': 'Статистика сброшена.'}


def panel():
    c = cfg()
    d = state()
    warns = []
    if not c['lot_ids']:
        warns.append('Не отмечен ни один лот: плагин ничего не делает. Нажмите «Обновить список лотов» и отметьте лоты в настройках.')
    if not parse_prices(c['prices']):
        warns.append('Цены не заданы или пусты: цикл цен пуст, плагин ничего не меняет. Укажите цены через запятую (например: 100,150,200).')
    if not hasattr(A, 'set_price'):
        warns.append('У app.py нет api.set_price: цена не меняется автоматически. Обновите app.py.')
    stat = [['Отмечено лотов', len(c['lot_ids'])],
            ['Цикл цен', c['prices'] or 'пусто'],
            ['Менять цену раз в часов', c['change_hours']],
            ['Заказов записано', len(d['orders'])],
            ['Смен цены', len(d['changes'])]]
    cur = [f"лот {lot}: {float(v.get('price') or 0):g} ₽ ({str(v.get('changed_at', ''))[:16].replace('T', ' ')})"
           for lot, v in sorted(d['cur'].items())]
    if cur:
        stat.append(['Текущая цена в эксперименте', '; '.join(cur[:6]) + ('…' if len(cur) > 6 else '')])
    fields = [
        {'key': 'lot_ids', 'label': 'Лоты в эксперименте', 'type': 'multi',
         'help': 'Отметьте лоты, цены которых хотите экспериментировать. Список — кнопкой «Обновить список лотов».',
         'min': None, 'max': None, 'value': list(c['lot_ids']),
         'options': [{'v': str(x.get('id')), 'l': f"{str(x.get('title', ''))[:80]}  ·  {x.get('price', '')}"} for x in lots_cache()]
                  + [{'v': str(x), 'l': f'{x}  (нет в последнем списке)'} for x in c['lot_ids']
                     if str(x) not in {str(y.get('id')) for y in lots_cache()}]},
        {'key': 'prices', 'label': 'Цены цикла (через запятую)', 'type': 'text',
         'help': 'Порядок циклический: после последней цены снова первая. Пусто = цены не меняются.',
         'min': None, 'max': None, 'value': c['prices']},
        {'key': 'change_hours', 'label': 'Менять цену раз в часов', 'type': 'int',
         'help': 'Как часто сдвигать цену на следующий уровень цикла (1–720).',
         'min': 1, 'max': 720, 'value': c['change_hours']},
    ]
    blocks = [{'title': 'Настройки эксперимента', 'help': 'Какие лоты менять, на какой цикл цен и как часто.',
               'action': 'save_settings', 'data': {}, 'fields': fields,
               'buttons': [{'label': 'Обновить список лотов', 'action': 'refresh_lots', 'data': {}, 'confirm': False},
                           {'label': 'Поставить следующую цену сейчас', 'action': 'apply_now', 'data': {}, 'confirm': True},
                           {'label': 'Сбросить статистику', 'action': 'reset_stats', 'data': {}, 'confirm': True}]}]
    return {'warnings': warns, 'status': stat, 'settings_open': not c['lot_ids'],
            'blocks': blocks, 'forms': [], 'buttons': [], 'tables': stats_rows(c)}


def register(api):
    global A
    A = api
    api.on_orders(on_orders)
    api.every(5, tick, 'смена цены по циклу')
    api.panel(panel)
    api.action('save_settings', a_save_settings)
    api.action('refresh_lots', a_refresh_lots)
    api.action('apply_now', a_apply_now)
    api.action('reset_stats', a_reset_stats)