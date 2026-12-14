#!/usr/bin/env python3
"""Тест плагина «Ценовой эксперимент» (price_lab 1.0). Без сети. Только stdlib."""
import datetime
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = (HERE.parent / "fakefunpay" / "plugins" / "price_lab").resolve()
sys.path.insert(0, str(PLUGIN_DIR))
import plugin as pl  # noqa: E402

OK = []


class UserError(Exception):
    pass


class FakeApi:
    UserError = UserError

    def __init__(self, data_dir):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self._cfg = {}
        self.sent_prices = []          # (node, offer, price)
        self.logs = []
        self.notes = []
        self.lots = [{'id': '111', 'node': '1112', 'title': 'Тест лот', 'section': 'Раздел', 'price': '100 ₽'}]
        self.order_handlers = []
        self.jobs = []
        self.actions = {}
        self.panel_fn = None

    def settings(self):
        return dict(self._cfg)

    def save_settings(self, d):
        self._cfg = dict(d)

    def log(self, text, ok=True):
        self.logs.append((str(text), ok))

    def notify(self, text):
        self.notes.append(str(text))

    def on_orders(self, fn):
        self.order_handlers.append(fn)

    def every(self, *a, **k):
        pass

    def panel(self, fn):
        self.panel_fn = fn

    def action(self, name, fn):
        self.actions[name] = fn

    def account(self, fn, urgent=False):
        return fn()

    def my_lots(self):
        return list(self.lots)

    def set_price(self, node, offer, price):
        self.sent_prices.append((str(node), str(offer), float(price)))
        return {'changed': True}


def check(name, cond, detail=""):
    OK.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ((" — " + str(detail)) if detail and not cond else ""))


def setup():
    tmp = tempfile.mkdtemp(prefix="plab_")
    api = FakeApi(tmp)
    pl.A = api
    pl.NODE_T['t'] = 0.0
    return api, tmp


def t_cycle():
    api, tmp = setup()
    pl.register(api)
    # настройки: лот 111, цены 100/150/200, смена раз в 24 ч
    api.actions['save_settings']({'lot_ids': ['111'], 'prices': '100,150,200', 'change_hours': 24})
    c = pl.cfg()
    check("настройки сохранены", c['lot_ids'] == ['111'] and c['prices'] == '100,150,200' and c['change_hours'] == 24, c)
    pl.tick()                                    # первый тик: запоминает, НЕ меняет цену
    check("первый тик не меняет цену", not api.sent_prices, api.sent_prices)
    check("cur записан", '111' in pl.state()['cur'])
    # форсируем смену: changed_at в прошлое (state перечитываем заново каждый раз — как это делает плагин)
    def backdate():
        d = pl.state()
        d['cur']['111']['changed_at'] = (datetime.datetime.now() - datetime.timedelta(hours=25)).isoformat()
        pl.save_state(d)
    backdate()
    pl.tick()
    check("после интервала цена сдвинута на 100", [p for _n, _o, p in api.sent_prices] == [100.0], api.sent_prices)
    backdate()
    pl.tick()
    check("следующий тик — цена 150", [p for _n, _o, p in api.sent_prices][-1] == 150.0, api.sent_prices)
    # цикл по кругу: 200 -> снова 100
    for want in (200.0, 100.0):
        backdate()
        pl.tick()
    check("цикл цен по кругу (200, потом 100)", [p for _n, _o, p in api.sent_prices] == [100.0, 150.0, 200.0, 100.0], api.sent_prices)
    check("node и offer передаются верно", all(n == '1112' and o == '111' for n, o, _p in api.sent_prices), api.sent_prices)
    shutil.rmtree(tmp, ignore_errors=True)


def t_orders_stats():
    api, tmp = setup()
    pl.register(api)
    api.actions['save_settings']({'lot_ids': ['111'], 'prices': '100,150,200', 'change_hours': 24})
    api.actions['refresh_lots']({})
    rows = [{'id': 'AAA1', 'status': 'paid', 'title': 'Тест лот', 'price': '150 ₽', 'ts': datetime.datetime.now()},
            {'id': 'AAA2', 'status': 'closed', 'title': 'Тест лот', 'price': '150 ₽', 'ts': datetime.datetime.now()},
            {'id': 'AAA3', 'status': 'paid', 'title': 'Тест лот', 'price': '200 ₽', 'ts': datetime.datetime.now()},
            {'id': 'AAA4', 'status': 'paid', 'title': 'Тест лот', 'price': '150 ₽', 'ts': datetime.datetime.now()},
            {'id': 'BBB1', 'status': 'paid', 'title': 'Другой лот', 'price': '999 ₽', 'ts': datetime.datetime.now()},
            {'id': 'AAA5', 'status': 'paid', 'title': 'Тест лот', 'price': '150 ₽', 'ts': datetime.datetime.now()}]
    pl.on_orders(rows)
    pl.on_orders(rows)                             # повтор: дедуп по id заказа
    d = pl.state()
    check("заказы записаны без дублей, чужой лот отброшен", len(d['orders']) == 5, d['orders'].keys())
    tables = pl.stats_rows(pl.cfg())
    check("таблица статистики построена", len(tables) == 1, tables)
    t = tables[0]
    by_price = {r['cells'][0]: r['cells'] for r in t['rows']}
    check("спрос и выручка по каждой цене", by_price.get('150 ₽') == ['150 ₽', 4, '600', 'макс. спрос, макс. выручка'], by_price)
    check("200 ₽: 1 заказ", by_price.get('200 ₽', [None, 0])[1] == 1, by_price)
    shutil.rmtree(tmp, ignore_errors=True)


def t_reset_and_settings_guard():
    api, tmp = setup()
    pl.register(api)
    api.actions['save_settings']({'lot_ids': ['111'], 'prices': '100,150', 'change_hours': 6})
    pl.on_orders([{'id': 'X1', 'status': 'paid', 'title': 'Тест лот', 'price': '100 ₽'}])
    api.actions['reset_stats']({})
    check("сброс статистики очищает заказы", not pl.state()['orders'], pl.state())
    try:
        api.actions['save_settings']({'lot_ids': ['abc']})
        bad = False
    except UserError:
        bad = True
    check("неличные ID лотов отклоняются", bad)
    try:
        api.actions['save_settings']({'change_hours': 0})
        bad = False
    except UserError:
        bad = True
    check("change_hours=0 отклоняется", bad)
    shutil.rmtree(tmp, ignore_errors=True)


def t_panel():
    api, tmp = setup()
    pl.register(api)
    p = api.panel_fn()
    check("панель строится", isinstance(p, dict) and 'blocks' in p and 'tables' in p)
    check("предупреждение о пустых ценах есть", any('Цены не заданы' in w for w in p['warnings']), p['warnings'])
    f = {x['key']: x for x in p['blocks'][0]['fields']}
    check("поля настроек на месте", set(f) == {'lot_ids', 'prices', 'change_hours'}, set(f))
    check("multi-поле лотов имеет options", isinstance(f['lot_ids'].get('options'), list))
    shutil.rmtree(tmp, ignore_errors=True)


def main():
    for fn in (t_cycle, t_orders_stats, t_reset_and_settings_guard, t_panel):
        fn()
    total, good = len(OK), sum(OK)
    print(f"\nИТОГ: {good}/{total}")
    sys.exit(0 if good == total else 1)


if __name__ == "__main__":
    main()